"""Explicit product operations that do not belong to the portable task contract."""
import argparse
import json
from pathlib import Path

from . import vikunja_api as api
from .core import TrackerError, write_batch


def parser():
    p = argparse.ArgumentParser(prog="agent-box tracker provider vikunja")
    sub = p.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("import")
    cmd.add_argument("operation", choices=("validate", "plan"))
    cmd.add_argument("file", type=Path)
    cmd.add_argument("--state-dir", type=Path, default=api.DEFAULT_STATE_DIR)
    cmd.add_argument("--apply", action="store_true")
    cmd.add_argument("--create-root", action="store_true", help="Allow a new tree before binding a project")
    cmd.add_argument("--project", help="Import into this existing target tree; its ID also scopes the checkpoint")
    cmd = sub.add_parser("bulk-update")
    cmd.add_argument("file", type=Path)
    cmd.add_argument("--apply", action="store_true")
    cmd = sub.add_parser("board")
    cmd.add_argument("operation", choices=("show", "buckets", "move", "init", "sample"))
    cmd.add_argument("project")
    cmd.add_argument("--view")
    cmd.add_argument("--recursive", action="store_true",
                     help="Include every project under this one")
    cmd.add_argument("--apply", action="store_true", help="Apply the saved, user-confirmed --plan")
    cmd.add_argument("--mapping", type=Path, help="Build a plan from JSON: each lifecycle state maps to a bucket ID or null")
    cmd.add_argument("--plan", type=Path, help="Preview a saved board plan; add --apply after user confirmation")
    cmd.add_argument("--task")
    cmd.add_argument("--bucket")
    cmd.add_argument("--limit", type=int, choices=range(1, 11), default=3,
                     help="sample: maximum tasks in one explicitly requested page (default 3)")
    cmd = sub.add_parser("projects")
    cmd.add_argument("operation", choices=("tree", "children", "create", "update", "delete"))
    cmd.add_argument("project", nargs="?")
    cmd.add_argument("--parent")
    cmd.add_argument("--title")
    cmd.add_argument("--description-file", type=Path)
    cmd.add_argument("--recursive", action="store_true")
    cmd.add_argument("--archived", choices=("true", "false"))
    cmd.add_argument("--force", action="store_true")
    cmd = sub.add_parser("labels", description="Use remove LABEL --task ID to detach a label. "
                                               "Global deletion cannot be scoped to the binding.")
    cmd.add_argument("operation", choices=("list", "create", "add", "remove", "delete"))
    cmd.add_argument("label", nargs="?")
    cmd.add_argument("--task")
    cmd.add_argument("--force", action="store_true")
    cmd = sub.add_parser("task-fields")
    cmd.add_argument("task")
    cmd.add_argument("--file", type=Path, required=True)
    cmd = sub.add_parser("delete-task")
    cmd.add_argument("task")
    cmd.add_argument("--force", action="store_true")
    return p


def run(adapter, arguments):
    args = parser().parse_args(arguments)
    operation = getattr(args, "operation", "")
    client = adapter.client
    if args.command == "import":
        plan = api.parse_plan(args.file)
        if operation == "validate":
            return api.validation_summary(plan)
        importer = api.Importer(client, plan, args.state_dir, allow_create_root=args.create_root,
                                project=args.project, server=adapter.server, get_projects=adapter.projects)
        if not args.apply:
            return importer.dry_run()
        try:
            return importer.apply(scope=adapter.projects_in_scope(),
                                  recursive=bool(adapter.binding and adapter.binding.recursive))
        finally:
            adapter.invalidate_projects()
    if args.command == "bulk-update":
        tasks = api.collect_tasks(client)
        actions = api.plan_bulk_updates(json.loads(args.file.read_text()), tasks)
        if args.apply:
            by_id = {str(task["id"]): task for task in tasks}
            for action in actions:
                adapter.require_project(by_id[action.key]["project_id"])

            def update(action):
                current = adapter.writable(action.key)
                if current.get("updated") != by_id[action.key].get("updated"):
                    raise TrackerError(f"Task {action.key} changed during bulk update", "conflict")
                changes = action.details["changes"]
                client.patch(f"/tasks/{action.key}", changes, markdown="description" in changes)

            write_batch({action.key: action for action in actions}, update)
        return {**api.summarize_actions(actions), "dry_run": not args.apply, "applied": len(actions) if args.apply else 0}
    if args.command == "board":
        if operation == "init":
            from . import vikunja_board
            if args.view or args.task or args.bucket:
                raise TrackerError("Board init resolves one kanban view per project; do not pass --view, --task or --bucket")
            projects = adapter.subtree(args.project, args.recursive)
            if args.apply and adapter.binding:
                for project in projects:
                    adapter.require_project(project, prepare_board=True)
            return vikunja_board.run(adapter, projects, mapping=args.mapping, plan=args.plan, apply=args.apply)
        if args.mapping or args.plan or args.apply:
            raise TrackerError("--mapping, --plan and --apply belong to board init")
        if operation == "sample":
            from . import vikunja_board
            if not args.bucket or args.view or args.task or args.recursive:
                raise TrackerError("Board sample requires --bucket ID on one unambiguous board")
            project = adapter.project(args.project)
            return vikunja_board.sample_bucket(adapter, project["id"], args.bucket, args.limit)
        project = adapter.project(args.project)
        views = api.kanban_views(client, project["id"])
        view = api.resolve_kanban_view(client, project["id"], args.view, views=views)
        if operation == "show":
            return {"project": project["id"], "view": view, "columns": api.board_columns(client, project["id"], view["id"])}
        buckets = api.view_buckets(client, project["id"], view["id"])
        if operation == "buckets":
            return buckets
        if not args.task or not args.bucket:
            raise TrackerError("Board move requires --task and --bucket")
        # A named view never resolves an ambiguous default for the task's lifecycle.
        adapter.lifecycle(project["id"], views=views, buckets=buckets)
        task = adapter.get(args.task)
        adapter.require_project(task.project)
        if task.project != str(project["id"]):
            raise TrackerError("Task is outside the selected project")
        bucket = api.resolve_bucket(buckets, args.bucket)
        api.place_in_bucket(client, project["id"], view, bucket, task.id)
        return adapter.get(task.id).to_dict()
    if args.command == "projects":
        projects = adapter.projects()
        if operation == "tree":
            return api.project_tree(projects)
        if operation == "children":
            return api.project_children(projects, args.project, args.recursive)
        if operation == "create":
            if not args.title:
                raise TrackerError("Project creation requires --title")
            body = {"title": args.title}
            if args.parent:
                body["parent_project_id"] = adapter.project(args.parent)["id"]
            if adapter.binding:
                if not args.parent or not adapter.binding.recursive:
                    raise TrackerError("New projects must be children inside a recursive binding", "conflict")
                adapter.require_project(body["parent_project_id"])
            if args.description_file:
                body["description"] = args.description_file.read_text()
            adapter.invalidate_projects()
            return client.post("/projects?format=markdown", body)
        project = api.ProjectIndex(projects).resolve(args.project or "")
        if operation == "delete":
            adapter.require_subproject(project["id"])
            if not args.force:
                raise TrackerError("Project deletion includes its tasks and children; inspect the project tree and pass --force")
            adapter.invalidate_projects()
            client.delete(f"/projects/{project['id']}")
            return {"deleted": project["id"]}
        adapter.require_project(project["id"])
        fields = {}
        if args.title is not None:
            fields["title"] = args.title
        if args.description_file:
            fields["description"] = args.description_file.read_text()
        if args.archived is not None:
            fields["is_archived"] = args.archived == "true"
        if not fields:
            raise TrackerError("No project changes requested")
        client.get(f"/projects/{project['id']}")
        adapter.invalidate_projects()
        return client.patch(f"/projects/{project['id']}", fields, markdown="description" in fields)
    if args.command == "labels":
        labels = client.paginate("/labels")
        if operation == "list":
            return labels
        if not adapter.binding:
            raise TrackerError("Label writes need a repository binding. Run ab-setup first", "configuration")
        if operation == "delete":
            raise TrackerError("Global label deletion cannot respect the repository binding. "
                               "Use labels remove LABEL --task ID", "conflict")
        if not args.label:
            raise TrackerError("Label title or ID is required")
        if operation == "create":
            return client.post("/labels", {"title": args.label})
        matches = [label for label in labels if str(label["id"]) == args.label or label["title"] == args.label]
        if len(matches) != 1:
            raise TrackerError("Resolve one exact label first")
        label = matches[0]
        if not args.task:
            raise TrackerError("Pass --task")
        task = adapter.writable(args.task)
        if operation == "add":
            api.attach_label(client, task["id"], label["id"])
        else:
            client.delete(f"/tasks/{task['id']}/labels/{label['id']}")
        return {"operation": operation, "label": label["id"]}
    task = adapter.get(args.task)
    adapter.require_project(task.project)
    if args.command == "delete-task":
        if not args.force:
            raise TrackerError("Inspect the task and pass --force to delete it")
        client.delete(f"/tasks/{task.id}")
        return {"deleted": task.id}
    fields = json.loads(args.file.read_text())
    if not isinstance(fields, dict) or fields.keys() - {"due_date", "start_date", "end_date", "percent_done", "hex_color", "is_favorite"}:
        raise TrackerError("task-fields accepts only product-specific scheduling, color and favorite fields"
                           + ("; move tasks with agent-box tracker move"
                              if isinstance(fields, dict) and "project_id" in fields else ""))
    client.patch(f"/tasks/{task.id}", fields)
    return adapter.get(task.id).to_dict()
