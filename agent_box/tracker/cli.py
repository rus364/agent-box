"""The public tracker command; provider extensions stay explicitly named."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import sys
from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from functools import cache
from pathlib import Path

from ..config import effective_config, session_check_note
from .. import migrations
from ..errors import AgentBoxError
from ..paths import WORKFLOW_STATE
from ..repo_binding import (BINDING_FILE, Binding, NoWorktree, commit_setup, one_command, repository_root, server_identity,
                            write_binding, write_setup)
from .audit import audit_project
from .core import (DESCRIPTION_CHANGED_HINT, NORMALIZED_LABEL, STATES, AmbiguousReference, ContextLinks,
                   InvalidTaskReference, Task, TrackerError, after_write, check_claim, check_readiness, checklist_revision,
                   check_transition, checkboxes, claim, error_detail, evidence_fields, ready_tasks, root_task,
                   set_checkboxes, start_path, sync_progress, task_context, task_lookup, write_batch)
from .registry import make_adapter


def text_file(path):
    # The model shell can change locale. Read the agreed bytes directly,
    # including CRLF used in the digest of a verified description.
    if path != "-":
        return Path(path).read_bytes().decode("utf-8")
    stream = getattr(sys.stdin, "buffer", sys.stdin)
    text = stream.read()
    return text.decode("utf-8") if isinstance(text, bytes) else text


def emit(value):
    text = json.dumps(value.to_dict() if isinstance(value, Task) else value, ensure_ascii=False, indent=2)
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write((text + "\n").encode("utf-8"))
    else:
        print(text)


def parser():
    p = argparse.ArgumentParser(prog="agent-box tracker", description=(
        "Read and maintain tracker tasks. Output is JSON by default; no --json flag is needed. "
        "get accepts a user reference directly; other task commands take the canonical ID it returns."))
    p.add_argument("--provider", help="Override the configured provider")
    p.add_argument("--adoption", type=Path, help="Use a receipt's staging scope without changing the repository binding")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show account, repository binding and lifecycle columns",
                   description="Show account, repository binding and lifecycle columns as JSON.")
    cmd = sub.add_parser("audit", help="Check project workflow structure without changes")
    cmd.add_argument("--project", help="Audit this project without saving a binding")
    cmd.add_argument("--recursive", action="store_true")
    projects = sub.add_parser("projects", help="List projects, optionally filtering their titles")
    projects.add_argument("query", nargs="?", default="")
    cmd = sub.add_parser("resolve", help="Resolve a visible number, exact title or task URL to a canonical ID")
    cmd.add_argument("reference", help="Visible number (21 or #21), exact title or task URL")
    cmd.add_argument("--title", action="store_true", help="Treat the reference as an exact title, including numeric titles")
    cmd.add_argument("--project", help="Narrow resolution to one project inside the binding")
    for name in ("search", "ready", "next"):
        description = {"search": "Find open tasks; return compact summaries",
                       "ready": "List Ready tasks eligible for the current user",
                       "next": "Select the first eligible Ready task"}[name]
        cmd = sub.add_parser(name, help=description, description=description + "; output is JSON.")
        if name == "search":
            cmd.add_argument("query", nargs="?", default="",
                             help="One case-insensitive substring in title/description, not comments; search distinct terms separately")
            cmd.add_argument("--include-done", action="store_true", help="Include completed tasks for history or relation discovery")
            cmd.add_argument("--exclude-label", help="Exclude tasks carrying this exact label before output")
        cmd.add_argument("--project")
        cmd.add_argument("--recursive", action="store_true")
    for name in ("get", "comments", "checklist", "claim", "update", "state", "check", "comment", "tier", "relation", "normalized"):
        description = {"get": "Read a full task, including requirements, relations and comments",
                       "comments": "Read task comments",
                       "checklist": "Read the checklist: its revision, item indices and text",
                       "claim": "Claim an eligible task and enter In progress",
                       "update": "Update selected task fields",
                       "state": "Move tasks to a lifecycle state (In progress runs claim outside staging)",
                       "check": "Check or uncheck checklist items in one write",
                       "comment": "Append a human journal comment from a file or stdin",
                       "tier": "Set the task's execution tier",
                       "normalized": "Mark completed normalization; --undo makes the task a candidate again",
                       "relation": "Add or remove a task relation"}[name]
        cmd = sub.add_parser(name, help=description, description=description + "; output is JSON.")
        several = {"state": "+", "normalized": "*"}
        cmd.add_argument("task", **({"nargs": several[name]} if name in several else {}),
                         help="Visible number, exact title, task URL or canonical ID" if name == "get"
                         else "Canonical task ID returned by resolve/get/search")
        if name == "get":
            pages = cmd.add_mutually_exclusive_group()
            pages.add_argument("--canonical-id", action="store_true",
                               help="Read the exact ID from a tracker result without visible-number lookup")
            pages.add_argument("--context", dest="context_page", action="store_const", const=1,
                               help="Read task evidence and the first page of directly linked descriptions")
            pages.add_argument("--context-page", type=int, metavar="N",
                               help="Read page N of directly linked tasks (starts at 1)")
            cmd.add_argument("--comments", action=argparse.BooleanOptionalAction, default=True,
                             help="Include the task journal in output (default); ordinary Jira get also reads comments for revision checks")
        elif name == "claim":
            cmd.add_argument("--resume", action="store_true")
        elif name == "state":
            cmd.add_argument("state", choices=STATES)
            cmd.add_argument("--reason", help="Close tasks that were never implemented, journaling this reason")
        elif name == "check":
            cmd.add_argument("index", type=int, nargs="+")
            cmd.add_argument("--revision", required=True, help="Revision printed by tracker checklist")
            cmd.add_argument("--undo", action="store_true")
        elif name == "comment":
            cmd.add_argument("--file", required=True, help="UTF-8 text file, or - for stdin")
        elif name == "normalized":
            cmd.add_argument("--undo", action="store_true")
            cmd.add_argument("--done", action="store_true",
                             help="Select every completed task in scope instead of naming tasks")
            cmd.add_argument("--project")
            cmd.add_argument("--recursive", action="store_true")
        elif name == "tier":
            cmd.add_argument("tier", type=int, choices=(1, 2, 3))
        elif name == "relation":
            cmd.add_argument("kind", choices=("parent", "child", "blocks", "blocked-by", "related", "duplicate"))
            cmd.add_argument("other")
            cmd.add_argument("--remove", action="store_true")
        elif name == "update":
            cmd.add_argument("--revision", help="Revision read with tracker get; refuse a stale description")
            cmd.add_argument("--title")
            cmd.add_argument("--description-file", help="UTF-8 description file, or - for stdin")
            cmd.add_argument("--priority", type=int, choices=range(6))
    description = ("Move tasks with all their subtasks into another bound project, keeping each lifecycle state; "
                   "under --adoption, between staging projects only")
    cmd = sub.add_parser("move", help=description, description=description + "; output is JSON.")
    cmd.add_argument("task", nargs="+", help="Canonical task ID returned by resolve/get/search")
    cmd.add_argument("--project", required=True,
                     help="Target project inside the repository binding, or inside staging under --adoption")
    description = ("Delete an empty subproject of the binding, one with no tasks and no child projects; "
                   "under --adoption, an emptied staging subproject, recorded in the receipt")
    cmd = sub.add_parser("delete-project", help=description, description=description + "; output is JSON.")
    cmd.add_argument("project", help="Project ID or path inside the binding, or inside staging under --adoption")
    cmd = sub.add_parser("create", help="Create a task from a title and description file")
    cmd.add_argument("--project")
    cmd.add_argument("--title", required=True)
    cmd.add_argument("--description-file", required=True)
    cmd.add_argument("--parent")
    cmd.add_argument("--priority", type=int, choices=range(6), default=0,
                     help="0 unset, 1 low, 2 medium, 3 high, 4 urgent, 5 immediate")
    cmd.add_argument("--tier", type=int, choices=(1, 2, 3))
    cmd = sub.add_parser("setup", help="Preview repository binding; save with --apply")
    cmd.add_argument("--project", required=True)
    cmd.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=None,
                     help="Include child projects; omission preserves the same binding's scope, otherwise root only")
    cmd.add_argument("--apply", action="store_true", help="Save binding and, when Workflow is enabled, managed instructions")
    cmd = sub.add_parser("adopt", help="Clone, normalize or activate a staging project tree")
    cmd.add_argument("operation", choices=("clone", "boards", "cutover"))
    cmd.add_argument("--project", help="Source project for clone; for boards, select one staging project ID")
    cmd.add_argument("--receipt", type=Path,
                     help="Default in workflow state: clone uses <repository key>/<source ID>.json; "
                          "boards and cutover use the repository's only receipt")
    cmd.add_argument("--apply", action="store_true")
    cmd.add_argument("--mapping", type=Path, help="boards: build one staging board plan from a lifecycle mapping JSON")
    cmd.add_argument("--plan", type=Path, help="boards: preview a saved staging board plan; write with --apply")
    cmd.add_argument("--sample", help="boards: explicitly read one small sample from this staging bucket ID")
    cmd.add_argument("--limit", type=int, choices=range(1, 11), default=3, help="boards --sample: maximum tasks (default 3)")
    cmd = sub.add_parser("provider", help="Run an explicitly provider-specific command")
    cmd.add_argument("provider", choices=("vikunja", "github"))
    cmd.add_argument("arguments", nargs=argparse.REMAINDER)
    return p


def context(provider=None, require_binding=False, adoption=None, *, setup=False):
    """``setup`` commands choose the next binding, so one to another provider does not limit them."""
    binding = None
    try:
        root = repository_root()
    except AgentBoxError:
        root = None
    if adoption:
        from .adoption import check_receipt, staging_context
        if root is None:
            raise TrackerError("Adoption needs a repository")
        adapter, binding, root = staging_context(check_receipt(adoption), root)
        if provider and provider != binding.provider:
            raise TrackerError("Provider differs from the adoption receipt", "conflict")
        return adapter, binding, root
    if root:
        binding = Binding.session(root)
        if setup and binding and provider and provider != binding.provider:
            binding = None
    if require_binding and binding is None:
        raise TrackerError("This operation needs a repository binding; run ab-setup")
    return make_adapter(binding, provider), binding, root


def _in_git_checkout(root):
    if root is None:
        return False
    try:
        repository_root(root, require_inside=True)
    except NoWorktree:
        return False
    return True


def _uses_workflow_storage(root):
    from ..runtime import bound_workflow_checkout

    return _in_git_checkout(root) and bound_workflow_checkout(effective_config(project_root=root), root)


def move_journal(root):
    """A move's pending states live in workflow state, beside the repository's other runs.

    After the project changes the card already sits in the default column, so
    this file is the only record of the column it left. It exists only while a
    move is unfinished; workflow state survives a recreated box.
    """
    from ..workflow_state import repository_key
    return WORKFLOW_STATE / "moves" / f"{repository_key(root)}.json"


def move(adapter, root, tasks, project, adoption=None):
    from ..workflow_state import lock
    path = move_journal(root)
    # One move at a time: a concurrent one would overwrite or unlink the
    # other's journal, and with it the only record of the columns it left.
    with lock(root, "move"):
        if adoption:
            from .adoption import freeze_tasks
            adapter = staging_locked(root, adoption)
            # Before the first write renumbers a task.
            freeze_tasks(root, adoption, adapter)
        else:
            # Recheck the scope resolved before the move lock.
            adapter.invalidate_projects()
        journal = migrations.read(path, migrations.MOVE_JOURNAL) if path.exists() else {"project": project, "tasks": {}}
        if journal["project"] != project:
            raise TrackerError(f"An interrupted move of tasks {', '.join(journal['tasks'])} into project "
                               f"{journal['project']} is unfinished; rerun that move first. Only if it can "
                               f"no longer run (its target project is gone), delete {path}", "conflict")

        def checkpoint(pending):
            if pending:
                migrations.write(path, {"project": project, "tasks": pending}, migrations.MOVE_JOURNAL)
            else:
                path.unlink(missing_ok=True)

        return adapter.move(tasks, project, journal["tasks"], checkpoint)


def staging_locked(root, receipt):
    """Recheck staging under the move lock that cutover also takes.

    The context was read before the lock; a cutover finishing in between would
    leave this command writing to the adopted tree with no staging rerun left.
    """
    from .adoption import staging_context
    return staging_context(receipt, root)[0]


def unintegrated(root, get, task):
    """Name the branch whose commits closing this task would abandon, if there is one.

    Closing without implementation is meant for work that was never built, so
    the only question Git has to answer is whether the task's branch still holds
    commits the base, or the parent branch it was cut from, does not contain.
    """
    from .. import git_workflow as gw
    try:
        parent = root_task(task, get)
        if not gw.has_origin(root):
            # Without a remote no other clone can hold this task's commits, and
            # no base can be derived either, so the question Git can still answer
            # is whether this checkout kept a branch of its own.
            left = gw.task_branches(root, task.id)
            return (f"Task {task.id} branch {', '.join(left)} exists in this checkout, which has no origin "
                    f"to judge it against; land or delete it before Done") if left else None
        targets = [gw.default_base(root)]
        if parent.id != task.id:
            targets.append(gw.task_branch(root, parent))
        targets = [name for name in targets if name]
        left = gw.abandoned_work(root, task.id, targets)
    except TrackerError:
        raise
    except AgentBoxError as exc:
        raise TrackerError(str(exc), "configuration") from None
    if left["unfetched"]:
        return (f"Origin has commits on {', '.join(left['unfetched'])} that this checkout has not fetched; "
                f"fetch origin before deciding that task {task.id} has nothing left to land")
    if left["unmerged"]:
        return (f"Task {task.id} branch {', '.join(left['unmerged'])} has commits that "
                f"{' and '.join(targets)} do not contain. Use agent-box workflow inspect {task.id} "
                "for the next integration step")
    return None


class SyncScopeError(TrackerError):
    """A refused write outside the assignment must not look like a stale revision."""


class SyncReadScopeError(TrackerError):
    """Only a verified task exclusion can excuse a missing sync read."""

    def __init__(self):
        super().__init__("Task is outside the assigned Plan sync read scope", "conflict")


def sync_readable(projects, task, get):
    parent = os.environ["AGENT_BOX_SYNC_PARENT"]
    return task.project in projects and (not parent or root_task(task, get).id == parent)


def task_comments(adapter, task):
    # A journal used to calculate a revision must describe that same snapshot, even when empty.
    journal = getattr(task, "revision_comments", None)
    return journal if journal is not None else adapter.comments(task.id)


def sync_task(adapter, binding, args):
    """Apply the same authorization to a single record and each suggested retry ID."""
    get = cache(adapter.get)

    @cache
    def projects():
        return set(adapter.subtree(binding.project, binding.recursive))

    @cache
    def linked():
        links = ContextLinks()
        for origin in dict.fromkeys((os.environ.get("AGENT_BOX_SYNC_SOURCE"), os.environ["AGENT_BOX_SYNC_PARENT"])):
            if origin:
                with links.reading(origin):
                    adapter.context_relations(origin, links)
        return links

    def read(reference, *, url=False):
        try:
            task = get(reference)
            readable = sync_readable(projects(), task, get)
        except TrackerError:
            # Linked requirements remain evidence without a working board.
            task = adapter.context_neighbor(reference)
            # A known other project is outside the scope even without a working board;
            # an unknown project or membership within a bound one stays unverified.
            try:
                readable = False if task.project and task.project not in projects() else None
            except TrackerError:
                readable = None
        if not readable:
            links = linked()
            if not any(task.id in ids for ids in links.by_kind.values()):
                if links.errors:
                    raise TrackerError("Cannot verify Plan sync read scope from incomplete links", "provider")
                if readable is None:
                    raise TrackerError("Cannot verify Plan sync task membership", "provider")
                raise SyncReadScopeError
        # URLs may use a different repository casing from the canonical ID.
        if not url and task.id != reference:
            raise InvalidTaskReference(reference, "Use the exact canonical task ID", "conflict")
        return task

    if args.command == "comments" or args.canonical_id:
        return read(args.task)
    reference = args.task.strip()
    if reference.startswith(("https://", "http://")):
        return read(adapter.task_url_id(reference), url=True)
    try:
        resolved = adapter.resolve(reference, binding.project, binding.recursive, canonical=True, evidence=True,
                                   preserve_collisions=True)
    except AmbiguousReference as exc:
        visible = []
        unresolved = False
        for candidate in dict.fromkeys(exc.ids):
            try:
                visible.append(read(candidate).id)
            except SyncReadScopeError:
                continue
            except TrackerError:
                unresolved = True
        # Even a single visible candidate may be the wrong interpretation.
        if not visible:
            if unresolved or not exc.ids:
                raise TrackerError("Cannot verify Plan sync task membership", "provider") from None
            raise SyncReadScopeError from None
        raise AmbiguousReference("Ambiguous task reference", *visible) from None
    return read(resolved.id)


def claim_tasks(root, adapter, tasks, *, resume=False):
    from ..workflow_state import lock, task_lock

    by_id = {task.id: task for task in tasks}
    with ExitStack() as reservation:
        # A tracker-only box can outlive a host workflow change. Reserve the same
        # family locks as workflow, including every target of a batch start.
        locks = ([task_lock(root, task_id, "claim") for task_id in by_id] if _in_git_checkout(root)
                 else [lock(root, "claim")])
        for guard in locks:
            try:
                reservation.enter_context(guard)
            except OSError as exc:
                if not isinstance(exc, PermissionError) and exc.errno not in (errno.EROFS, errno.EACCES):
                    raise
                # Tracker-side claim checks still apply when the sandbox denies local storage.
        if len(by_id) > 1:
            user = str(adapter.identity()["id"])
            get = cache(adapter.get)
            for task in by_id.values():
                check_claim(task, user, get, resume)
                start_path(adapter, task)
        return write_batch(by_id, lambda task: claim(adapter, task.id, resume)[0])


def select_project(config, provider, reference, recursive, *, adapter=None):
    binding = Binding(provider, config.tracker.connection(provider).url, reference)
    # Staging has already verified the tree on this server before the explicit audit.
    current = adapter.binding if adapter is not None else None
    if not current or current.provider != provider or server_identity(current.server) != server_identity(binding.server):
        adapter = make_adapter(binding, provider)
    binding.project = str(adapter.project(reference)["id"])
    binding.recursive = bool(recursive)
    adapter.binding = binding
    return adapter, binding


@one_command()
def dispatch(args):
    if "AGENT_BOX_SYNC_PARENT" in os.environ:
        if (args.adoption or args.provider or args.command not in {"get", "comments", "search", "comment", "update"}
                or getattr(args, "project", None) or getattr(args, "recursive", False)
                or getattr(args, "context_page", None) is not None):
            raise TrackerError("Plan sync only reads tasks, updates descriptions and adds comments", "conflict")
        if args.command == "update" and (not args.revision or not args.description_file
                                         or args.title is not None or args.priority is not None):
            raise TrackerError("Plan sync requires a revision and a description-only update", "conflict")
    if args.adoption and args.command not in {"audit", "status", "search", "resolve", "get", "comments", "checklist",
                                             "update", "tier", "relation", "comment", "check", "state", "normalized",
                                             "move", "delete-project"}:
        raise TrackerError("Staging adoption only reads, normalizes and moves existing staging tasks "
                           "and deletes emptied staging subprojects")
    if args.command == "adopt":
        from . import adoption
        if args.operation != "boards" and (args.mapping or args.plan or args.sample):
            raise TrackerError("--mapping, --plan and --sample belong to adopt boards")
        root = repository_root()
        receipt = args.receipt and adoption.check_receipt(args.receipt)
        if args.operation == "clone":
            if not args.project:
                raise TrackerError("Clone needs --project with an exact source ID or path")
            return adoption.start(root, args.project, receipt, args.provider, args.apply)
        args.receipt = receipt or adoption.locate(root)
        if args.provider:
            _, source, _ = adoption.load(args.receipt, root)
            if args.provider != source.provider:
                raise TrackerError("Provider differs from the adoption receipt", "conflict")
        if args.operation == "cutover":
            return adoption.cutover(root, args.receipt, args.apply)
        adapter, binding, _ = adoption.staging_context(args.receipt, root)
        from . import vikunja_board
        projects = adapter.subtree(binding.project, True)
        if args.project:
            if args.project not in projects:
                raise TrackerError("Board project is outside staging", "conflict")
            projects = [args.project]
        return vikunja_board.run(adapter, projects, mapping=args.mapping, plan=args.plan,
                                 sample=args.sample, limit=args.limit, apply=args.apply)
    if args.command == "provider":
        if args.provider == "github":
            from .github_extensions import run
        else:
            from .extensions import run
        adapter, _, _ = context(args.provider, setup=args.arguments[:1] == ["board"])
        return run(adapter, args.arguments)
    if args.command == "setup":
        from ..project_config import effective_path, load
        root = repository_root(fallback=not args.apply)
        source = effective_path(root)
        config = effective_config(project_root=root)
        adapter, binding = select_project(config, args.provider or config.tracker.provider, args.project, args.recursive)
        binding.validate()
        if args.recursive is None and "project" in load(source).get("tracker", {}):
            previous = Binding.load(source.parent)
            if (previous.provider == binding.provider and previous.project == binding.project
                    and server_identity(previous.server) == server_identity(binding.server)):
                binding.recursive = previous.recursive
        # Binding stores only the project; the boards are checked here so a
        # misconfigured column is reported at setup rather than mid-workflow.
        report = adapter.lifecycle_report()
        if not args.apply:
            return {"binding": asdict(binding), "lifecycle": report, "apply": False}
        broken = [entry for entry in report if entry["problems"]]
        if broken:
            raise TrackerError("Fix the board lifecycle first: " + "; ".join(
                f"project {entry['project']}: {', '.join(entry['problems'])}" for entry in broken),
                "configuration")
        outcome, deferred = None, None
        if config.workflow.merge_mode == "local":
            from ..project_commit import ProjectCommitDeferred

            try:
                written, outcome = commit_setup(root, binding, workflow_enabled=config.workflow.enabled)
            except ProjectCommitDeferred as exc:
                deferred = str(exc)
        if outcome is None:
            if config.workflow.enabled:
                written = write_setup(root, binding)
            else:
                write_binding(root, binding)
                written = [str(root / BINDING_FILE)]
            outcome = {"commit_on_branch": written}
            if deferred is not None:
                outcome["commit_deferred"] = deferred
        note = session_check_note()
        return {"written": written, **outcome, "binding": asdict(binding), "lifecycle": report,
                **({"note": note} if note else {})}
    task_writes = {"update", "tier", "relation", "comment", "check", "state", "normalized", "claim", "move"}
    needs_binding = args.command in task_writes or args.command in {"ready", "next", "create", "delete-project"}
    sync = "AGENT_BOX_SYNC_PARENT" in os.environ
    adapter, binding, root = context(args.provider, needs_binding and not sync, args.adoption,
                                     setup=args.command == "projects")
    if sync and not binding:
        raise SyncScopeError("Plan sync requires a repository binding", "conflict")
    if sync and "AGENT_BOX_SYNC_SCOPE" in os.environ:
        from ..plan_sync import tracker_scope
        if not root or tracker_scope(root, binding, adapter) != os.environ["AGENT_BOX_SYNC_SCOPE"]:
            raise SyncScopeError("Plan sync requires the assigned repository and tracker binding", "conflict")
    if sync and args.command in {"get", "comments"}:
        task = sync_task(adapter, binding, args)
        if args.command == "comments":
            return task_comments(adapter, task)
        result = task.to_dict()
        if args.comments:
            result["comments"] = task_comments(adapter, task)
        return result
    if args.command == "status":
        user = adapter.identity()
        config = effective_config(project_root=root)
        return {"provider": args.provider or (binding.provider if binding else config.tracker.provider),
                "user": {"id": str(user["id"]), "username": user.get("username")},
                "capabilities": sorted(adapter.capabilities), "binding": asdict(binding) if binding else None,
                "lifecycle": adapter.lifecycle_report() if binding else [],
                "language": config.workflow.languages().tracker}
    if args.command == "audit":
        if args.project:
            config = effective_config(project_root=root)
            provider = args.provider or (binding.provider if binding else config.tracker.provider)
            adapter, binding = select_project(config, provider, args.project, args.recursive, adapter=adapter)
        if binding is None:
            raise TrackerError("Pass --project to audit a project, or run ab-setup")
        return audit_project(adapter, binding.project, binding.recursive or args.recursive,
                             effective_config(project_root=root).workflow.languages().tracker)
    if args.command == "projects":
        return [{"id": str(p["id"]), "title": p["title"], "parent": str(p.get("parent_project_id") or "")}
                for p in adapter.projects() if args.query.casefold() in p["title"].casefold()]
    if args.command == "delete-project":
        if "delete_project" not in adapter.capabilities:
            raise TrackerError("This provider cannot delete projects", "configuration")
        from ..workflow_state import lock
        # The move lock: a delete must not interleave with a move into the
        # project or with a cutover renaming the tree around it.
        with lock(root, "move"):
            if args.adoption:
                from .adoption import delete_project
                adapter = staging_locked(root, args.adoption)
                return delete_project(root, args.adoption, adapter, args.project)
            return adapter.delete_project(args.project, lambda _: None)
    if args.command == "resolve":
        if binding is None:
            raise TrackerError("Task resolution needs a repository binding; run ab-setup")
        project = binding.project
        recursive = binding.recursive
        if args.project:
            project = str(adapter.project(args.project)["id"])
            if project not in adapter.subtree(binding.project, binding.recursive):
                raise TrackerError("Resolution project is outside the repository binding")
            recursive = False
        return adapter.resolve(args.reference, project, recursive, title=args.title)
    if args.command in ("search", "ready", "next", "create"):
        project = args.project or (binding.project if binding else None)
        if not project:
            raise TrackerError("Resolve a project first: pass --project or run ab-setup")
        if args.command == "create":
            project = str(adapter.project(project)["id"])
            if binding and project not in adapter.subtree(binding.project, binding.recursive):
                raise TrackerError("Create the task inside the repository binding; an outside project "
                                   "stays readable and could not be maintained from here")
            task = adapter.create(project, args.title,
                                  text_file(args.description_file), args.parent, priority=args.priority)
            if args.tier:
                with after_write(f"Created task {task.id}. Do not create it again. Check its tier."):
                    return adapter.set_tier(task.id, args.tier)
            return task
        if args.command in ("ready", "next"):
            check_readiness(adapter, project)
        tasks = adapter.search(project, getattr(args, "query", ""), args.recursive or bool(binding and binding.recursive),
                               open_only=not getattr(args, "include_done", False))
        if sync:
            projects = set(adapter.subtree(binding.project, binding.recursive))
            get_ancestor = task_lookup(adapter.get, tasks)
            tasks = [task for task in tasks if sync_readable(projects, task, get_ancestor)]
        if args.command == "search" and args.exclude_label:
            tasks = [task for task in tasks if args.exclude_label not in task.labels]
        if args.command in ("ready", "next"):
            tasks = ready_tasks(tasks, adapter.get, str(adapter.identity()["id"]))
        results = [task.to_dict(full=False) for task in tasks]
        return (results[0] if results else None) if args.command == "next" else results
    if args.command == "comments":
        return adapter.comments(args.task)
    if args.command == "normalized" and bool(args.task) == args.done:
        raise TrackerError("Mark the tasks you name, or pass --done for every completed task in scope")
    if args.command == "normalized" and args.done:
        if binding is None:
            raise TrackerError("Marking a whole project needs a repository binding; run ab-setup")
        # Selecting a project by name must not reach past the binding: outside
        # projects stay readable, and this command writes to every task it finds.
        scope = set(adapter.subtree(binding.project, binding.recursive or bool(args.adoption)))
        project = str(adapter.project(args.project or binding.project)["id"])
        if project not in scope:
            raise TrackerError("Selected project is outside the repository binding")
        # --recursive widens the search inside the binding; it can never widen the
        # binding itself, so what the search finds beyond it is read and dropped.
        tasks = [found for found in adapter.search(project, "", args.recursive or binding.recursive)
                 if found.project in scope and found.state == "Done"
                 and (NORMALIZED_LABEL in found.labels) == args.undo]
    elif args.command == "get" and args.context_page is not None:
        task = (adapter.resolve(args.task, binding.project, binding.recursive, canonical=True, evidence=True)
                if binding else adapter.context_root(args.task))
        result = evidence_fields(task)
        result["context"] = task_context(task, adapter, args.context_page)
        if args.comments:
            try:
                result["comments"] = task_comments(adapter, task)
            except TrackerError as exc:
                result["comments_error"] = error_detail(exc)
        return result
    elif args.command == "get" and binding is not None and not args.canonical_id:
        tasks = [adapter.resolve(args.task, binding.project, binding.recursive, canonical=True)]
    elif args.command == "relation":
        endpoint = task_lookup(adapter.read_task, key=adapter.task_key)
        source = endpoint(args.task)
        tasks = [source.task]
    else:
        get = adapter.get
        if isinstance(args.task, list):
            # A batch can spell the same ID as 1, 001 or a repository-qualified number.
            key = adapter.task_key if hasattr(type(adapter), "task_key") else str
            get = task_lookup(get, key=key)
        tasks = [get(reference) for reference in
                 (args.task if isinstance(args.task, list) else [args.task])]
    task = tasks[0] if tasks else None
    # One boundary for every task write: a project outside the binding stays
    # readable, and naming a task by ID is not a way past that.
    if binding and args.command in task_writes:
        scope = set(adapter.subtree(binding.project, binding.recursive or bool(args.adoption)))
        outside = [found.id for found in tasks if found.project not in scope]
        if outside:
            error = SyncScopeError if sync else TrackerError
            raise error(("Adoption can only change staging tasks: " if args.adoption else
                         "Tasks outside the repository binding: ") + ", ".join(outside), "conflict")
        if args.command == "relation":
            target = endpoint(args.other)
            if target.task.project not in scope:
                raise TrackerError("Adoption relations must stay inside staging" if args.adoption else
                                   "Relations must stay inside the repository binding", "conflict")
            if args.adoption:
                from . import adoption
                adoption.record_relation(root, args.adoption, task.id, args.kind, args.other, args.remove)
            elif binding.provider == "github" and args.kind == "duplicate" and not args.remove:
                if reason := unintegrated(root, lambda ident: endpoint(ident).task, task):
                    raise TrackerError(reason, "conflict")
            return adapter._relate_checked(source, args.kind, target, args.remove)
    # Check the same resolved task the write will use. An earlier get could
    # resolve a different reference or miss a state or parent change.
    resolution = {}
    digest = None
    if sync and args.command in {"comment", "update"}:
        parent = os.environ["AGENT_BOX_SYNC_PARENT"]
        is_open = task.state in STATES and task.state != "Done" or task.state == "Unknown" and task.open_confirmed
        if (not binding or not is_open
                or parent and root_task(task, adapter.get).id != parent):
            raise SyncScopeError("Plan sync requires an open task in the assigned scope", "conflict")
        if task.id != args.task:
            resolution = {"resolved_from": args.task, "canonical_id": task.id}
            args.resolution = resolution
        if "AGENT_BOX_SYNC_JOURNALS" in os.environ:
            journals = json.loads(os.environ["AGENT_BOX_SYNC_JOURNALS"])
            digest = journals.get(task.id)
            if args.command == "update" and task.id in journals:
                raise TrackerError("Verify and journal the previous update first", "conflict")
            if args.command == "comment" and not digest:
                raise TrackerError("Verify the updated task before journaling", "conflict")
    if args.command == "get":
        if args.canonical_id and task.id != args.task:
            raise TrackerError("Use the exact canonical task ID", "conflict")
        result = task.to_dict()
        if args.comments:
            result["comments"] = task_comments(adapter, task)
        return result
    if args.command == "checklist":
        return {"task": task.id, "revision": checklist_revision(task.description),
                "items": [{key: item[key] for key in ("index", "checked", "text")}
                          for item in checkboxes(task.description)]}
    if args.command == "claim":
        return claim_tasks(root, adapter, tasks, resume=args.resume)[0]
    if args.command in {"update", "check"}:
        from ..workflow_state import description_update_lock

        checking = args.command == "check"
        guarded = (checking or bool(args.description_file)) and _uses_workflow_storage(root)
        # Reading stdin can take arbitrarily long and does not need the destination lock.
        description = text_file(args.description_file) if guarded and not checking else None
        reservation = description_update_lock(root, task.id) if guarded else nullcontext()
        reread = "reread tracker get before updating"
        with reservation:
            # The authorized snapshot may have changed while another writer held the lock.
            if checking:
                task = adapter.get(task.id)
                # Item numbers stay valid while the items do, whatever else changed in the task.
                if args.revision not in (checklist_revision(task.description), task.revision or None):
                    raise TrackerError("The checklist changed since that revision; reread tracker checklist before editing",
                                       "conflict")
            elif guarded and adapter.get(task.id) != task:
                raise TrackerError(f"Task changed; {reread}", "conflict")
            if not checking and args.revision is not None and (not task.revision or task.revision != args.revision):
                raise TrackerError(f"Task changed since that revision; {reread}", "conflict")
            if checking:
                return adapter.update(task, {"description": set_checkboxes(task.description, args.index, not args.undo)})
            fields = {name: value for name in ("title", "priority") if (value := getattr(args, name)) is not None}
            if args.description_file:
                fields["description"] = text_file(args.description_file) if description is None else description
                # Empty input is a failed heredoc or pipe far more often than an intent to erase.
                if not fields["description"].strip():
                    raise TrackerError("Refusing to replace the description with empty text; nothing was written")
                if sync and sync_progress(fields["description"]) != sync_progress(task.description):
                    raise TrackerError("Plan sync must preserve checklist progress and completed requirements", "conflict")
            if not fields:
                raise TrackerError("Specify --title, --description-file or --priority to update a task")
            # Jira reads unknown priorities as 0, but writing 0 clears the field.
            changes = {key: value for key, value in fields.items() if key == "priority" or value != getattr(task, key)}
            if not changes:
                return {**task.to_dict(), "unchanged": True, **resolution}
            args.adapter_called = True
            updated = adapter.update(task, changes)
            return {**updated.to_dict(), **resolution} if resolution else updated
    if args.command == "state":
        if args.reason is not None and (not args.reason.strip() or args.state != "Done"):
            raise TrackerError("A reason records closing a task without implementation; "
                               "it belongs to Done and must say something")
        # Everything this command can see is judged before the first task moves:
        # a batch that stops halfway leaves the user reconstructing what it did.
        # Resolving each board here is what the move would do anyway, so a board
        # that cannot express the lifecycle stops the batch before it starts. It
        # is asked directly: a report would fold a provider outage into the same
        # answer as a misconfigured column and mislabel a retryable failure.
        for project in sorted({found.project for found in tasks}):
            adapter.board(project)
        if args.state == "In progress" and not args.adoption:
            return [{**started.to_dict(full=False), "action": "claim"}
                    for started in claim_tasks(root, adapter, tasks)]
        for found in tasks if args.state == "Done" else []:
            if args.adoption:
                if found.state != "Done":
                    raise TrackerError("Staging adoption cannot mark unfinished work Done")
            elif not args.reason:
                raise TrackerError(f"Use agent-box workflow inspect {found.id} for the next step toward Done, "
                                   "or pass --reason TEXT to close a task that was never implemented")
            elif reason := unintegrated(root, get, found):
                raise TrackerError(reason, "conflict")
        by_id = {found.id: found for found in tasks}
        if args.reason or len(by_id) > 1:
            for found in by_id.values():
                check_transition(adapter, found, args.state)

        def transition(found):
            if not args.reason:
                return adapter.set_state(found, args.state)
            # A task closed without its reason would defeat the purpose of this command.
            adapter.comment(found.id, args.reason)
            with after_write(f"Task {found.id} already has the reason comment. Check its state."):
                return adapter.set_state(adapter.get(found.id), args.state, unimplemented=True)

        changed = write_batch(by_id, transition, journaled=bool(args.reason))
        return [row.to_dict(full=False) for row in changed]
    if args.command == "move":
        if "move" not in adapter.capabilities:
            raise TrackerError("This provider cannot move tasks between projects", "configuration")
        project = str(adapter.project(args.project)["id"])
        if project not in scope:
            raise TrackerError("Adoption can only move tasks inside staging" if args.adoption else
                               "Target project is outside the repository binding", "conflict")
        return move(adapter, root, tasks, project, args.adoption)
    if args.command == "comment":
        text = text_file(args.file)
        args.adapter_called = True
        if not sync:
            return adapter.comment(task.id, text)
        result = adapter.comment(task.id, text, expected=task)
        if resolution:
            result = {**result, **resolution}
        if digest is not None and hashlib.sha256(task.description.encode()).hexdigest() != digest:
            return {**result, "hint": DESCRIPTION_CHANGED_HINT}
        return result
    if args.command == "normalized":
        changed = write_batch({found.id: found for found in tasks},
                              lambda found: adapter.set_normalized(found.id, not args.undo))
        return [row.to_dict(full=False) for row in changed]
    if args.command == "tier":
        return adapter.set_tier(task.id, args.tier)
    raise TrackerError("Unsupported tracker operation")


@one_command()
def main(argv):
    args = None
    try:
        # A direct tracker invocation can inherit a named API. Restore transport
        # without importing model credentials from the external API baseline.
        if "AGENT_BOX_SYNC_PARENT" in os.environ and "AGENT_BOX_API_BASELINE" in os.environ:
            from ..external_launch import builtin_environment, tracker_transport
            original = builtin_environment(os.environ)
            for key in tuple(os.environ):
                if tracker_transport(key):
                    del os.environ[key]
            os.environ.update({k: v for k, v in original.items() if tracker_transport(k)})
        args = parser().parse_args(argv)
        result = dispatch(args)
        emit(result)
        if isinstance(result, dict) and result.get("ok") is False and "errors" in result:
            return 3
        return 0
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "category": "input"}), file=sys.stderr)
        return 2
    except TrackerError as exc:
        detail = error_detail(exc)
        if isinstance(exc, SyncReadScopeError):
            detail["outside_sync_scope"] = True
        if (args and args.command in {"update", "comment"} and "AGENT_BOX_SYNC_PARENT" in os.environ
                and (exc.write_refused or not getattr(args, "adapter_called", False))):
            detail["write_dispatched"] = False
            detail.update(getattr(args, "resolution", {}))
            if isinstance(exc, SyncScopeError):
                detail["outside_sync_scope"] = True
        if (isinstance(exc, InvalidTaskReference) and "AGENT_BOX_SYNC_PARENT" in os.environ
                and args and exc.reference == getattr(args, "task", None)):
            detail["invalid_reference"] = True
        if isinstance(exc, AmbiguousReference) and "AGENT_BOX_SYNC_PARENT" in os.environ:
            detail = {"error": "Use an explicit task reference", "ambiguous_ids": exc.ids}
        print(json.dumps(detail), file=sys.stderr)
        return 2
