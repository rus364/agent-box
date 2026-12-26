"""Vikunja translates products and endpoints; the core owns workflow decisions."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .core import (NORMALIZED_LABEL, AmbiguousReference, InvalidTaskReference, Task, TaskRead, TrackerError, STATES,
                   after_write, check_journal_task, confirmed_comment, neighbor_lifecycle, root_task, task_lookup,
                   write_batch, write_preflight)
from . import vikunja_api as api


class VikunjaAdapter:
    capabilities = frozenset({"tasks", "projects", "comments", "checklists", "relations",
                              "assignees", "boards", "optimistic_checks", "import", "bulk",
                              "clone_project_tree", "rename_project", "move", "delete_project"})

    def __init__(self, url, token, binding=None, client=None, *, server=None):
        self.client = client or api.VikunjaClient(url, token)
        self.binding = binding
        # Links and checkpoints need the configured identity even before setup binds a project.
        self.server = (binding.server if binding else server or self.client.url).rstrip("/")
        # Views and buckets are read once per process, never persisted: a cached
        # ID in the repository would outlive the column it names.
        self._boards = {}
        self.invalidate_projects()
        self._identity = None
        self._marker_id = None

    def invalidate_projects(self):
        # The project list drives both task filters and write scope. Discard both after tree edits.
        self._projects = None
        self._project_details = {}
        self._scope = None

    def projects_in_scope(self):
        """A recursive binding governs the root project and every project under it.

        Anything outside stays readable but unwritable, so a subtree binding can
        never move a card in an unrelated project that happens to be reachable.
        """
        if self._scope is None:
            if not self.binding:
                self._scope = frozenset()
            elif not str(self.binding.project).isdigit() or int(self.binding.project) <= 0:
                raise TrackerError("A Vikunja binding needs a positive project ID", "configuration")
            elif self.binding.recursive:
                self._scope = frozenset(str(ident) for ident in
                                        api.descendants(self.projects(), int(self.binding.project)))
            else:
                self._scope = frozenset({str(self.binding.project)})
        return self._scope

    def require_project(self, project, *, prepare_board=False):
        if not self.binding:
            raise TrackerError("This write needs a repository binding. Run ab-setup first", "configuration")
        if str(project) in self.projects_in_scope():
            return
        # Setup validates child boards before it can expand a root-only binding.
        if prepare_board and not self.binding.recursive and str(project) in self.subtree(self.binding.project, True):
            return
        raise TrackerError(f"Project {project} is outside the repository binding", "conflict")

    def require_subproject(self, project):
        self.require_project(project)
        if int(project) == int(self.binding.project):
            raise TrackerError(f"Project {project} is the root of the binding. Only a subproject can be deleted",
                               "conflict")

    def writable(self, task_id, *, expanded=False):
        raw = self._raw_task(task_id) if expanded else self.client.get(f"/tasks/{int(task_id)}")
        self.require_project(raw["project_id"])
        return raw

    def lifecycle(self, project, view=None, *, views=None, buckets=None):
        """The project's own board, its columns, and what they mean.

        Vikunja already knows which bucket means done, so that one is taken from
        the view rather than guessed from a title. The remaining states are
        matched by their exact title, ignoring case; anything ambiguous is
        reported, never resolved. Board preparation can rename arbitrary titles
        through a user-approved plan, rather than retaining an alias table whose
        meaning would drift away from the tracker.

        A project with no kanban view, or several, is reported the same way. It
        used to raise, which made every read of every task in that project fail,
        including the audit whose whole job is to describe boards like this one.
        """
        project = str(project)
        key = (project, str(view or ""))
        if key not in self._boards:
            try:
                selected = api.resolve_kanban_view(self.client, project, view, views=views)
            except (api.NotFound, api.AmbiguousMatch) as exc:
                self._boards[key] = {"view": None, "buckets": [], "states": {},
                                     "missing": list(STATES), "problems": [str(exc)]}
                return self._boards[key]
            if buckets is None:
                buckets = api.view_buckets(self.client, project, selected["id"])
            titles = {}
            for bucket in buckets:
                titles.setdefault(str(bucket.get("title") or "").casefold(), []).append(str(bucket["id"]))
            known = {str(bucket["id"]) for bucket in buckets}
            states, missing, ambiguous = {}, [], []
            done = selected.get("done_bucket_id")
            if done and str(done) in known:
                states["Done"] = str(done)
            for state in STATES:
                if state in states:
                    continue
                found = titles.get(state.casefold(), [])
                if len(found) == 1:
                    states[state] = found[0]
                elif found:
                    ambiguous.append(state)
                else:
                    missing.append(state)
            problems = []
            if selected.get("bucket_configuration_mode") == "filter":
                problems.append("board builds its columns from filters instead of manual buckets")
            if missing:
                problems.append("no column for " + ", ".join(missing))
            if ambiguous:
                problems.append("several columns match " + ", ".join(ambiguous))
            if len(set(states.values())) != len(states):
                problems.append("one column is claimed by more than one state")
            self._boards[key] = {"view": selected, "buckets": buckets, "states": states,
                                 "missing": missing, "problems": problems}
        return self._boards[key]

    def refresh_lifecycle(self, project):
        """Re-read a board after changing it; a cached view would report the old one."""
        self._boards.pop((str(project), ""), None)
        return self.lifecycle(project)

    def board(self, project):
        """Reading tolerates a broken board; moving a card across one does not."""
        resolved = self.lifecycle(project)
        if resolved["problems"]:
            raise TrackerError(f"Project {project} board cannot express the workflow lifecycle: "
                               + "; ".join(resolved["problems"]), "configuration")
        return resolved

    def subtree(self, project, recursive=False):
        """The project and, when asked, everything under it, as string IDs."""
        if not recursive:
            return [str(self.project(project)["id"])]
        projects = self.projects()
        if str(project).isdigit():
            # The list usually holds the root already; one it leaves out is asked for by itself.
            root = next((p for p in projects if int(p["id"]) == int(project)), None) or self.project(project)
        else:
            root = api.ProjectIndex(projects).resolve(str(project))
        return [str(ident) for ident in sorted(api.descendants(projects, root["id"]))]

    def lifecycle_report(self, projects=None):
        """Per-project diagnostics, returned for rendering.

        Defaults to the bound subtree; an explicit list is what setup and board
        repair need, because both run before a binding exists.
        """
        report = []
        for project in sorted(projects or self.projects_in_scope(), key=lambda value: int(value)):
            try:
                resolved = self.lifecycle(project)
                report.append({"project": project,
                               "view": resolved["view"]["id"] if resolved["view"] else None,
                               "states": resolved["states"], "problems": resolved["problems"]})
            except TrackerError as exc:
                report.append({"project": project, "view": None, "states": {}, "problems": [str(exc)]})
        return report

    def identity(self):
        # An adapter serves one command, and its token does not change hands meanwhile.
        if self._identity is None:
            self._identity = self.client.get("/user")
        return self._identity

    def projects(self):
        if self._projects is None:
            self._projects = [{**p, "parent": str(p.get("parent_project_id") or "")}
                              for p in api.projects_from_client(self.client)]
        return self._projects

    def project(self, reference):
        if str(reference).isdigit():
            ident = int(reference)
            if ident not in self._project_details:
                project = self.client.get(f"/projects/{ident}")
                self._project_details[ident] = {**project, "parent": str(project.get("parent_project_id") or "")}
            return self._project_details[ident]
        return api.ProjectIndex(self.projects()).resolve(str(reference))

    def rename_project(self, project_id, title):
        if not title.strip() or len(title) > 250:
            raise TrackerError("Project title must contain 1-250 characters")
        self.invalidate_projects()
        current = self.project(project_id)
        if current["title"] != title:
            self.invalidate_projects()
            self.client.patch(f"/projects/{int(project_id)}", {"title": title})
            current = self.project(project_id)
        if current["title"] != title:
            raise TrackerError(f"Project {project_id} rename was not confirmed", "conflict")
        return current

    def delete_project(self, project, checkpoint):
        """Delete an emptied subproject of the binding.

        Vikunja deletes a project's tasks and child projects with it and has no
        undo, so only an empty leaf goes, never the binding's root: collapsing a
        tree means moving its tasks out first. Its delete is unconditional, so
        the project is archived before the emptiness is checked again: Vikunja
        refuses to create or move in a task, or a child project, under an
        archived one, which closes the window a concurrent writer would
        otherwise have between check and delete. ``checkpoint`` runs after that
        check and before the delete, so a caller can record the intent that an
        interrupted delete would otherwise lose; a refusal unarchives again.
        """
        target = self.project(project)
        ident = str(target["id"])
        self.require_subproject(ident)

        def check_empty():
            children = [p["id"] for p in self.projects() if p["parent"] == ident]
            if children:
                raise TrackerError(f"Project {ident} still has child projects "
                                   f"{', '.join(str(c) for c in children)}; delete or move them first", "conflict")
            tasks = api.collect_tasks(self.client, project=ident)
            if tasks:
                raise TrackerError(f"Project {ident} still has {len(tasks)} tasks; move them out with "
                                   "agent-box tracker move first", "conflict")

        check_empty()
        archived = bool(target.get("is_archived"))
        self.invalidate_projects()
        if not archived:
            self.client.patch(f"/projects/{ident}", {"title": target["title"], "is_archived": True})
        try:
            check_empty()
            checkpoint(ident)
        except BaseException:
            if not archived:
                self.invalidate_projects()
                self.client.patch(f"/projects/{ident}", {"title": target["title"], "is_archived": False})
            raise
        try:
            self.invalidate_projects()
            self.client.delete(f"/projects/{ident}")
        except TrackerError as exc:
            # Unarchiving here would reopen the window, and a delete whose answer
            # was lost may already have happened; a rerun settles both.
            raise TrackerError(f"Deleting archived project {ident} failed: {exc}. Rerun agent-box tracker "
                               f"delete-project {ident}; the archive keeps tasks out until then. If the rerun finds no "
                               f"project {ident}, this delete already happened",
                               exc.category, exc.retryable) from exc
        if ident in {str(p["id"]) for p in self.projects()}:
            raise TrackerError(f"Deletion of project {ident} was not confirmed", "conflict")
        return {"deleted": ident, "title": target["title"]}

    def clone_project_tree(self, source, title, progress, checkpoint, apply=False):
        from .vikunja_clone import clone
        try:
            return clone(self, source, title, progress, checkpoint, apply)
        finally:
            # A separate apply must never inherit an earlier preview's project permissions or tree.
            self.invalidate_projects()

    def inspect_staging(self, source, title, progress, target):
        """Use verified copies for the first audit only when they cover the whole staging tree."""
        from .vikunja_clone import clone
        staged = {}
        copied = clone(self, source, title, progress, lambda _: None, staged=staged)
        projects = self.projects()
        root = api.ProjectIndex(projects).resolve(target)
        if api.descendants(projects, root["id"]) != staged.keys():
            return copied, self.search(target, recursive=True)
        rows = sorted((row for group in staged.values() for row in group), key=lambda row: int(row["id"]))
        return copied, [self.normalize(row) for row in rows]

    def preserve_external_relations(self, relations, apply=False, *, targets=None):
        from .vikunja_relations import preserve
        return preserve(self, relations, apply, targets=targets)

    def evidence_task(self, raw):
        return Task(str(raw["id"]), str(raw["project_id"]), raw["title"], description=raw.get("description") or "",
                    url=f"{self.server}/tasks/{raw['id']}", number=raw.get("index"))

    def normalize(self, raw):
        task = self.evidence_task(raw)
        task.state, task.state_reason = self.board_state(raw)
        task.open_confirmed = raw.get("done") is False
        related = raw.get("related_tasks") or {}
        parent = related.get("parenttask") or []
        if len(parent) > 1:
            raise TrackerError(f"Task {raw['id']} has multiple parents", "conflict")
        task.assignees = [str(u["id"]) for u in raw.get("assignees") or []]
        task.parent = str(parent[0]["id"]) if parent else None
        task.children = [str(t["id"]) for t in related.get("subtask") or []]
        task.blockers = [str(t["id"]) for t in related.get("blocked") or []]
        task.related = [str(t["id"]) for t in related.get("related") or []]
        task.labels = [label["title"] for label in raw.get("labels") or []]
        task.priority = raw.get("priority") or 0
        task.revision = self.client.revisions.get(f"/tasks/{raw['id']}", "")
        return task

    def board_state(self, raw):
        """Where the card sits on its own project's board, and why that names no state.

        Every project resolves its own board, inside the binding or not: reading a
        column writes nothing, and a blocker in another project whose lifecycle read
        as Unknown looked unfinished forever. Writes stay confined to the binding.
        """
        # Done is Vikunja's own flag; the other states are where the card sits.
        if raw.get("done"):
            return "Done", None
        resolved = self.lifecycle(str(raw.get("project_id")))
        if resolved["problems"]:
            return "Unknown", "project board: " + "; ".join(resolved["problems"])
        bucket = api.task_bucket_in_view(raw, resolved["view"]["id"])
        if not bucket:
            return "Unknown", "card sits in no column of its project board"
        state = next((name for name, ident in resolved["states"].items() if str(bucket["id"]) == ident), None)
        if state:
            return state, None
        title = next((item.get("title") for item in resolved["buckets"] if str(item["id"]) == str(bucket["id"])), "")
        return "Unknown", f"column {title or bucket['id']!r} maps to no lifecycle state"

    def task_key(self, task_id):
        try:
            return str(int(task_id))
        except ValueError:
            raise InvalidTaskReference(task_id, "Use a canonical numeric Vikunja task ID; "
                                                "run tracker resolve for user references") from None

    def _raw_task(self, task_id):
        task_id = self.task_key(task_id)
        return self.client.get(f"/tasks/{task_id}?format=markdown&expand=buckets&expand=subtasks")

    def get(self, task_id):
        return self.read_task(task_id).task

    def read_task(self, task_id):
        raw = self._raw_task(task_id)
        return TaskRead(self.normalize(raw), raw)

    def context_neighbor(self, task_id):
        try:
            path = f"/tasks/{int(task_id)}?format=markdown"
        except ValueError:
            raise InvalidTaskReference(task_id, "Use a canonical numeric Vikunja task ID; "
                                                "run tracker resolve for user references") from None
        raw = self.client.get(path)
        task = self.evidence_task(raw)
        with neighbor_lifecycle(task):
            if not raw.get("done") and not raw.get("buckets"):
                raw = self.client.get(path + "&expand=buckets")
            task.state, task.state_reason = self.board_state(raw)
        return task

    context_root = context_neighbor

    def context_relations(self, task_id, links):
        path = f"/tasks/{int(task_id)}?format=markdown"
        try:
            raw = self.client.get(path + "&expand=subtasks")
        except TrackerError as exc:
            links.report("subtasks", exc)
            raw = self.client.get(path)
        related = raw.get("related_tasks") or {}
        kinds = {"parenttask": "parent", "subtask": "child", "blocked": "blocked-by", "related": "related",
                 "blocking": "blocks", "duplicateof": "duplicate", "duplicates": "duplicated-by"}
        for native, kind in kinds.items():
            for row in related.get(native) or []:
                links.add(kind, str(row["id"]))

    def task_url_id(self, text):
        link, server = urlsplit(text), urlsplit(self.server)
        match = re.fullmatch(re.escape(server.path.rstrip("/")) + r"/tasks/([0-9]+)/?", link.path)
        if (link.scheme, link.netloc) != (server.scheme, server.netloc) or not match:
            raise InvalidTaskReference(text, "Use a task URL from the configured tracker")
        return match[1]

    def resolve(self, reference, project, recursive=False, *, title=False, canonical=False, evidence=False,
                preserve_collisions=False, _scope=None, _by_id=None):
        """User references resolve once; internal reads keep their canonical IDs.

        With ``canonical`` (``tracker get``) a bare number may also be a canonical
        ID. Preferring either reading would silently return the wrong task when a
        scoped canonical ID and a visible number differ, so that case is refused;
        a canonical ID outside the binding still reads when no visible number matches.
        """
        text = reference.strip()
        read = self.context_neighbor if evidence else self.get
        if canonical and not title and re.fullmatch(r"[0-9]+", text):
            try:
                by_id = read(text)
            except api.APIError as exc:
                if exc.category != "not-found":
                    raise
                by_id = None
            # Plan sync authorizes each candidate separately, including
            # direct links outside the binding. Do not pick a winner here.
            def collides(visible_ids):
                return (by_id is not None and by_id.id not in visible_ids
                        and (preserve_collisions or by_id.project in scope))

            try:
                scope = set(self.subtree(project, recursive))
                by_number = self.resolve(text, project, recursive, evidence=evidence, _scope=scope, _by_id=by_id)
            except AmbiguousReference as exc:
                if collides(exc.ids):
                    raise AmbiguousReference(f"{exc}. Canonical ID {text} also exists", *exc.ids, by_id.id) from exc
                raise
            except TrackerError as exc:
                if exc.category != "not-found" or by_id is None:
                    raise
                return by_id
            if not collides((by_number.id,)):
                return by_number
            raise AmbiguousReference(
                f"Ambiguous task reference {text}: canonical ID {by_id.id} is #{by_id.number} {by_id.title} "
                f"({by_id.url}); visible #{text} is ID {by_number.id} {by_number.title} ({by_number.url}). "
                f"Pass \"#{text}\" for the visible number or a task URL", by_id.id, by_number.id)
        if not text:
            raise TrackerError("Pass a visible task number, exact title or task URL")
        scope = _scope if _scope is not None else set(self.subtree(project, recursive))
        if not title and text.startswith(("http://", "https://")):
            task = read(self.task_url_id(text))
            if task.project not in scope:
                raise TrackerError("Task URL is outside the selected project scope")
            return task
        number = re.fullmatch(r"#?([0-9]+)", text) if not title else None
        if number:
            tasks = []
            for project_id in sorted(scope):
                try:
                    expand = "" if evidence else "&expand=buckets&expand=subtasks"
                    raw = self.client.get(
                        f"/projects/{project_id}/tasks/by-index/{int(number[1])}"
                        f"?format=markdown{expand}")
                except api.APIError as exc:
                    # Only a missing task is absence; incomplete reads cannot prove uniqueness.
                    if exc.category == "not-found":
                        continue
                    raise
                tasks.append(self.evidence_task(raw) if evidence else self.normalize(raw))
        elif evidence:
            tasks = [self.evidence_task(raw) for raw in api.collect_tasks(
                self.client, query=text, project=project, recursive=recursive, buckets=False, projects=self._projects)]
        else:
            tasks = self.search(project, query=text, recursive=recursive)
        matches = [task for task in tasks if task.project in scope and (
            task.number == int(number[1]) if number else task.title == text)]
        if not matches:
            raise TrackerError("No exact task match; specify a project, exact title or task URL", "not-found")
        if len(matches) > 1:
            projects = {str(p["id"]): p["title"] for p in self.projects()}
            choices = "; ".join(
                f"{projects.get(task.project, task.project)} (project {task.project}): "
                f"#{task.number} {task.title} (ID {task.id}, {task.url})" for task in matches)
            raise AmbiguousReference(f"Ambiguous task reference: {choices}. Use --project or a task URL",
                                     *(task.id for task in matches))
        if _by_id is not None and _by_id.id == matches[0].id:
            return _by_id
        return read(matches[0].id)

    def search(self, project, query="", recursive=False, *, open_only=False):
        tasks = [self.normalize(raw) for raw in api.collect_tasks(
            self.client, query=query, project=project, recursive=recursive,
            projects=self.projects() if project and (recursive or not str(project).isdigit()) else None,
            filter_expr="done = false" if open_only else None)]
        return [task for task in tasks if not open_only or task.state != "Done"]

    def update(self, task, fields):
        with write_preflight():
            current = self.get(task.id)
            self.require_project(current.project)
            if current != task:
                raise TrackerError("Task changed; reread before updating", "conflict")
            fields = dict(fields)
            assignments = fields.pop("assignees", None)
            allowed = {"title", "description", "priority", "done", "due_date", "start_date", "end_date", "percent_done"}
            if fields.keys() - allowed:
                raise TrackerError(f"Unsupported task fields: {sorted(fields.keys() - allowed)}")
        if fields:
            self.client.revisions[f"/tasks/{task.id}"] = task.revision
            self.client.patch(f"/tasks/{task.id}", fields, markdown="description" in fields)
        if assignments is not None:
            # A separate PATCH gives another writer time to change ownership.
            if fields:
                current = self.get(task.id)
                self.require_project(current.project)
                if current.assignees != task.assignees:
                    raise TrackerError("Assignment changed; reread before updating", "conflict")
            self.client.put(f"/tasks/{task.id}/assignees/bulk",
                            {"assignees": [{"id": int(user)} for user in assignments]})
        return self.get(task.id)

    def set_state(self, task, state, unimplemented=False):
        """``unimplemented`` changes nothing here: Vikunja's done flag has no reason."""
        if state not in STATES:
            raise TrackerError(f"Unknown lifecycle state: {state}")
        if task.project not in self.projects_in_scope():
            raise TrackerError("Changing state requires a task inside the bound project subtree")
        if str(self.writable(task.id)["project_id"]) != task.project:
            raise TrackerError(f"Task {task.id} changed projects before the move", "conflict")
        resolved = self.board(task.project)
        bucket = api.resolve_bucket(resolved["buckets"], resolved["states"][state])
        api.place_in_bucket(self.client, task.project, resolved["view"], bucket, task.id)
        current = self.get(task.id)
        if (state == "Done") != (current.state == "Done"):
            current = self.update(current, {"done": state == "Done"})
        if current.state != state:
            raise TrackerError(f"State transition not confirmed: expected {state}, got {current.state}", "conflict")
        return current

    def move(self, tasks, project, pending, checkpoint):
        """Move tasks with their whole subtree into another bound project.

        Vikunja keeps a moved task's ID, relations and journal but gives it the
        next visible number and drops the card into the target's default column;
        it ignores a bucket sent with the project change. The state read
        beforehand is therefore put back by a second write, and ``pending``
        (task ID -> state and number, saved by ``checkpoint`` before the project
        changes) is the only place that state survives an interruption between
        the two: the card itself already says Backlog. Everything else is judged
        before the first write, and a rerun of the same move finishes it.
        """
        target = str(project)
        scope = self.projects_in_scope()
        if target not in scope:
            raise TrackerError(f"Target project {target} is outside the repository binding", "conflict")
        self.board(target)
        found, queue = {}, [task.id for task in tasks]
        while queue:
            ident = queue.pop()
            if ident not in found:
                task = self.get(ident)
                found[task.id] = task
                queue.extend(task.children)
        orphans = [task.id for task in found.values() if task.parent and task.parent not in found]
        if orphans:
            raise TrackerError("A subtask moves only with its parent; move the parent instead: "
                               + ", ".join(orphans), "conflict")
        outside = [task.id for task in found.values() if task.project not in scope]
        if outside:
            raise TrackerError("Tasks outside the repository binding: " + ", ".join(outside), "conflict")
        for ident in sorted(pending.keys() - found.keys(), key=int):
            # A deleted task has no column left to restore; keeping its entry
            # would refuse every later move with no way out.
            try:
                self.get(ident)
            except api.APIError as exc:
                if exc.category != "not-found":
                    raise
                del pending[ident]
                checkpoint(pending)
        unfinished = sorted(pending.keys() - found.keys(), key=int)
        if unfinished:
            raise TrackerError("An interrupted move of tasks " + ", ".join(unfinished) + f" into project {target} "
                               "is unfinished; rerun that move first", "conflict")
        moving = [task for task in found.values() if task.project != target]
        unknown = [task.id for task in moving if task.state not in STATES]
        if unknown:
            raise TrackerError("Lifecycle state unknown, so the target column cannot follow it: "
                               + ", ".join(unknown), "conflict")
        # Parents first: the provider keeps parent and child in one project, and a
        # rerun must meet a parent that already moved rather than an orphan.
        order, stack = [], sorted((t.id for t in found.values() if not t.parent), key=int, reverse=True)
        while stack:
            ident = stack.pop()
            if found[ident] not in order:
                order.append(found[ident])
                stack.extend(sorted(found[ident].children, key=int, reverse=True))
        if len(order) != len(found):
            raise TrackerError("Parent relation cycle", "conflict")
        before = {task.id: self._move_fingerprint(task) for task in moving}

        def restore(task, state, fingerprint):
            moved = f"Task {task.id} is already in project {target}"
            with after_write(f"{moved}, but its {state} state is not confirmed. Rerun the same move to finish it."):
                after = self.set_state(task, state)
            with after_write(f"{moved} in {state}, but its other fields were not verified. "
                             "Rerun the same move to finish it."):
                found = self._move_fingerprint(after)
            # A confirmed loss is reported once. Its journal entry would refuse every later move.
            with after_write(f"{moved} in {state}. Only the local move journal was not updated. "
                             "Rerun the same move to clear it."):
                del pending[task.id]
                checkpoint(pending)
            if found != fingerprint:
                raise TrackerError(f"Task {task.id} lost relations, labels, comments, priority or "
                                   "assignees while moving; inspect it in the tracker", "conflict")
            return after

        def move_one(task):
            if task.project == target:
                recorded = pending[task.id]
                after = restore(task, recorded["state"], recorded["fingerprint"])
                return {**after.to_dict(full=False), "previous_number": recorded["number"]}
            current = self.get(task.id)
            if (current.project != task.project or current.state != task.state
                    or self._move_fingerprint(current) != before[task.id]):
                raise TrackerError(f"Task {task.id} changed while moving; reread and rerun", "conflict")
            pending[task.id] = {"state": task.state, "number": task.number, "fingerprint": before[task.id]}
            checkpoint(pending)
            self.client.patch(f"/tasks/{task.id}", {"project_id": int(target)})
            after = self.get(task.id)
            if after.project != target:
                raise TrackerError(f"Task {task.id} move was not confirmed", "conflict")
            # Unconditional: Done is read from the task's flag, not its card, so a
            # done card left in the default column would still read as Done.
            after = restore(after, task.state, before[task.id])
            return {**after.to_dict(full=False), "previous_number": task.number}

        try:
            return write_batch({task.id: task for task in order if task.project != target or task.id in pending}, move_one)
        finally:
            self.invalidate_projects()

    def _move_fingerprint(self, task):
        """What a move must leave untouched; the visible number and column may change.

        A list, not a tuple: it is saved in the move journal and must compare
        equal after a JSON round trip.
        """
        # Every relation kind, not only the ones Task models: a lost duplicate or
        # ordering edge is as much a loss as a lost blocker.
        related = self.client.get(f"/tasks/{int(task.id)}").get("related_tasks") or {}
        relations = sorted([kind, sorted(str(other["id"]) for other in others)]
                           for kind, others in related.items() if others)
        return [relations, sorted(task.labels), task.priority, sorted(task.assignees), len(self.comments(task.id))]

    def create(self, project, title, description="", parent=None, priority=0):
        self.require_project(project)
        self.board(project)
        if parent:
            parent_task = self.get(parent)
            if parent_task.project != str(project):
                raise TrackerError("Parent and child must belong to the same project")
            root_task(parent_task, self.get)
        raw = self.client.post(f"/projects/{int(project)}/tasks?format=markdown",
                               {"title": title, "description": description, "priority": priority})
        ident = raw.get("id") if isinstance(raw, dict) else None
        if type(ident) is not int or ident <= 0:
            raise TrackerError("Create returned no valid task ID. Search by title with --include-done "
                               "before repeating the write", "unknown-outcome")
        with after_write(f"Created Vikunja task {ident}. Do not create it again. Check its parent and state."):
            created = self.read_task(str(ident))
            task = created.task
            if task.project != str(project):
                raise TrackerError("New task is outside the selected project", "conflict")
            if parent:
                # Only the parent's previous check predates the creation.
                peer = self.writable(parent_task.id, expanded=True)
                task = self._relate_checked(created, "parent", TaskRead(self.normalize(peer), peer), False)
            return self.set_state(task, "Backlog")

    def comments(self, task_id):
        return self.client.paginate(f"/tasks/{int(task_id)}/comments", {"format": "markdown"})

    def comment(self, task_id, text, *, expected=None):
        with write_preflight():
            if not text.strip():
                raise TrackerError("Comment must not be empty")
            task = self.get(task_id)
            self.require_project(task.project)
            hints = check_journal_task(task, expected)
        return {**self._post_comment(task.id, text), **hints}

    def _post_comment(self, task_id, text):
        result = self.client.post(f"/tasks/{int(task_id)}/comments?format=markdown", {"comment": text})
        return confirmed_comment(result)

    def relate(self, task_id, kind, other, remove=False):
        task_id, other = self.task_key(task_id), self.task_key(other)
        peer = self.writable(other, expanded=True)
        raw = peer if task_id == other else self.writable(task_id, expanded=True)
        endpoints = {str(raw["id"]): raw, other: peer}

        def get(ident):
            return self.normalize(endpoints[ident]) if ident in endpoints else self.get(ident)

        return self._relate(raw, kind, other, remove, get=get).task

    def _relate_checked(self, source, kind, target, remove):
        # Read scope also resolves names and padded IDs. Only a canonical binding
        # is known to give the same write scope without further validation.
        if not self.binding or not re.fullmatch(r"[1-9][0-9]*", str(self.binding.project)):
            self.require_project(target.task.project)
        get = task_lookup(self.get, (source.task, target.task))
        return self._relate(source.raw, kind, target.task.id, remove, get=get).task

    def _relate(self, raw, kind, other, remove=False, *, get):
        from .vikunja_relations import contains

        task_id, other = str(raw["id"]), str(other)
        mapping = api.TASK_RELATION_KINDS
        if kind not in mapping or task_id == other:
            raise TrackerError("Invalid relation")
        relation = mapping[kind]
        if contains(raw, relation, other) == (not remove):
            return TaskRead(get(task_id), raw)
        if not remove and kind in ("parent", "child", "blocks", "blocked-by"):
            origin, target = (other, task_id) if kind in ("child", "blocks") else (task_id, other)
            parent_link = kind in ("parent", "child")
            if parent_link:
                existing = get(origin)
                if existing.parent and existing.parent != target:
                    raise TrackerError("Task already has a different parent", "conflict")
            pending, seen = [target], set()
            while pending:
                node = pending.pop()
                if node == origin:
                    raise TrackerError("Relation would introduce a cycle", "conflict")
                if node in seen:
                    continue
                seen.add(node)
                task = get(node)
                if parent_link and node == target and existing.project != task.project:
                    raise TrackerError("Parent and child must belong to the same project")
                pending.extend(([task.parent] if task.parent else []) if parent_link else task.blockers)
        if remove:
            self.client.delete(f"/tasks/{int(task_id)}/relations/{relation}/{int(other)}")
        else:
            self.client.post(f"/tasks/{int(task_id)}/relations", {"other_task_id": int(other), "relation_kind": relation})
        raw = self._raw_task(task_id)
        if contains(raw, relation, other) != (not remove):
            raise TrackerError("Relation change was not confirmed", "conflict")
        return TaskRead(self.normalize(raw), raw)

    def set_tier(self, task_id, tier):
        if tier not in (1, 2, 3):
            raise TrackerError("Task tier must be 1, 2, or 3")
        raw = self.writable(task_id)
        title = f"ab:tier:{tier}"
        labels = self.client.paginate("/labels", {"q": title})
        exact = [label for label in labels if label["title"] == title]
        if len(exact) > 1:
            raise TrackerError(f"Ambiguous label: {title}", "conflict")
        attached = raw.get("labels") or []
        obsolete = [label for label in attached if label["title"].startswith("ab:tier:") and label["title"] != title]
        label = exact[0] if exact else self.client.post("/labels", {"title": title})
        if not any(old["id"] == label["id"] for old in attached):
            api.attach_label(self.client, task_id, label["id"])
            if obsolete and not any(row["id"] == label["id"] for row in self.writable(task_id).get("labels") or []):
                raise TrackerError("Tier attachment was not confirmed", "conflict")
        for old in obsolete:
            self.client.delete(f"/tasks/{int(task_id)}/labels/{old['id']}")
        task = self.get(task_id)
        if [name for name in task.labels if name.startswith("ab:tier:")] != [title]:
            raise TrackerError("Tier change was not confirmed", "conflict")
        return task

    def set_normalized(self, task_id, normalized=True):
        """The marker records completed processing, independently of task readiness."""
        raw = self.writable(task_id)
        attached = [label for label in raw.get("labels") or [] if label["title"] == NORMALIZED_LABEL]
        if normalized and not attached:
            if self._marker_id is None:
                labels = self.client.paginate("/labels", {"q": NORMALIZED_LABEL})
                matches = [label for label in labels if label["title"] == NORMALIZED_LABEL]
                if len(matches) > 1:
                    raise TrackerError(f"Ambiguous label: {NORMALIZED_LABEL}", "conflict")
                label = matches[0] if matches else self.client.post("/labels", {"title": NORMALIZED_LABEL})
                self._marker_id = label["id"]
            api.attach_label(self.client, task_id, self._marker_id)
        elif not normalized:
            for label in attached:
                self.client.delete(f"/tasks/{int(task_id)}/labels/{label['id']}")
        task = self.get(task_id)
        if (NORMALIZED_LABEL in task.labels) != normalized:
            raise TrackerError("Normalization marker change was not confirmed", "conflict")
        return task
