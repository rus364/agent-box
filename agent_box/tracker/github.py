"""GitHub Projects translates a project board and its issues; the core owns workflow decisions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from functools import partial
import re
import time
from urllib.parse import urlsplit

from .core import (NORMALIZED_LABEL, STATES, AmbiguousReference, InvalidTaskReference, Task, TaskRead, TrackerError,
                   after_write, check_journal_task, confirmed_comment, neighbor_lifecycle, write_preflight)
from . import github_api as api

#: Priority options, highest first, as the board lists them: the board sorts and
#: groups by option order, so this order is part of what the names mean.
PRIORITIES = ("Immediate", "Urgent", "High", "Medium", "Low")
PRIORITY_VALUES = {name.casefold(): 5 - index for index, name in enumerate(PRIORITIES)}
CLOSE_REASONS = {"NOT_PLANNED": "closed as not planned", "DUPLICATE": "closed as a duplicate"}
#: What board init renames when the agreed name is missing: GitHub's Board template
#: says Todo for work not yet started, and its Priority field counts P0 down.
RENAMES = {"Status": {"todo": "Backlog"}, "Priority": {"p0": "Urgent", "p1": "High", "p2": "Medium"}}
#: Built-in workflows that move a card when a pull request links or merges.
PULL_REQUEST_WORKFLOWS = ("Pull request linked to issue", "Pull request merged")
RELATIONS = ("parent", "child", "blocks", "blocked-by", "related", "duplicate")
#: Pauses before rereading a write; GitHub applies project workflows a few seconds late.
CONFIRM_DELAYS = (0, 1, 2, 4)
#: How long a reopened issue waits for a board workflow its recent close triggered:
#: on the sandbox those workflows landed 2-5 seconds after the write, so this keeps a margin.
SETTLE = 8


def repository_from_url(url, web_host):
    """owner/name of a Git remote on this GitHub instance, or None."""
    if not url:
        return None
    match = None if "://" in url else re.fullmatch(r"git@([^:/]+):(.+)", url)
    if match:
        host, path = match[1], match[2]
    else:
        parts = urlsplit(url)
        if parts.scheme not in ("https", "ssh") or parts.password:
            return None
        host, path = parts.hostname, parts.path.lstrip("/")
    path = path.removesuffix("/").removesuffix(".git")
    if (host or "").casefold() != web_host.casefold() or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
        return None
    return path


def duplicate_original(raw, *, expected):
    original = raw.get("duplicateOf")
    if expected and not original:
        raise TrackerError("GitHub marks the issue as a duplicate but supplied no original reference", "provider")
    return original


class GitHubAdapter:
    """A binding names one project; its tasks are the issues of this repository on it.

    The repository is read from origin rather than stored: the binding file lives
    in that repository, so a second copy could only disagree with it. Issues of
    other repositories on the same board stay readable, as blockers for example,
    and are never written from here.
    """
    capabilities = frozenset({"tasks", "projects", "comments", "checklists", "relations", "assignees", "boards"})

    def __init__(self, url, token, binding=None, client=None, repository=None):
        self.binding = binding
        self.check_binding()
        self.client = client or api.GitHubClient(url, token)
        self._repository = repository
        # Fields and options are read once per process, never persisted: an option
        # ID kept in the repository would outlive the option it names.
        self._projects = {}
        self._label_ids = {}
        self._identity = None
        self._repo_info = None
        self.sleep = time.sleep

    def check_binding(self):
        # Setup can only restore the saved recursion setting after resolving the project.
        if self.binding and self.binding.recursive:
            raise TrackerError("GitHub projects have no subprojects; bind without recursive", "configuration")

    def repository(self):
        if self._repository is None:
            from ..git_workflow import effective_push_url
            from ..repo_binding import repository_root
            try:
                url = effective_push_url(repository_root())
            except Exception:
                url = None
            found = repository_from_url(url, self.client.web_host)
            if not found:
                raise TrackerError(f"A GitHub tracker binding needs an origin on {self.client.web_host}; "
                                   "its issues are this repository's issues", "configuration")
            self._repository = found
        return self._repository

    def project_key(self, reference):
        """owner/number from a key or a project URL."""
        text = str(reference).strip()
        if text.startswith(("http://", "https://")):
            parts = urlsplit(text)
            match = re.match(r"/(?:users|orgs)/([^/]+)/projects/([0-9]+)(?:/|$)", parts.path)
            if (parts.hostname or "").casefold() != self.client.web_host.casefold() or not match:
                raise TrackerError(f"Use a project URL from {self.client.web_host}")
            return f"{match[1]}/{match[2]}"
        match = re.fullmatch(r"([A-Za-z0-9-]+)/([0-9]+)", text)
        if not match:
            raise TrackerError("Name a GitHub project as owner/number or by its URL")
        return f"{match[1]}/{match[2]}"

    def project(self, reference):
        key = self.project_key(reference)
        if key.casefold() not in self._projects:
            owner, number = key.split("/")
            project = api.project(self.client, owner, number)
            self._projects[key.casefold()] = self._projects[project["id"].casefold()] = project
        return self._projects[key.casefold()]

    def projects(self):
        owners = [self.identity()["id"]]
        if self.binding:
            owners.append(self.project_key(self.binding.project).split("/")[0])
        found = {}
        for owner in dict.fromkeys(owner.casefold() for owner in owners):
            for project in api.projects(self.client, owner):
                found.setdefault(project["id"].casefold(), project)
        return list(found.values())

    def subtree(self, project, recursive=False):
        self.check_binding()
        if recursive:
            raise TrackerError("GitHub projects have no subprojects; drop --recursive")
        return [self.project(project)["id"]]

    def bound_project(self):
        self.check_binding()
        if not self.binding:
            raise TrackerError("This operation needs a repository binding; run ab-setup")
        return self.project(self.binding.project)

    def single_select(self, project, name):
        """The project's single-select field with this name, ignoring case, or a problem."""
        found = [field for field in project["fields"] if field["name"].casefold() == name.casefold()]
        if len(found) > 1:
            return None, f"several fields are named {name}"
        if not found or found[0]["type"] != "SINGLE_SELECT":
            return None, f"no single-select {name} field"
        return found[0], None

    def lifecycle(self, project):
        """The project's Status field and which option means which state.

        Options are matched by name, ignoring case. GitHub's Board template says
        Todo where the workflow says Backlog and Ready; a synonym table would be
        one more mapping to keep right, so board init renames the option instead.
        """
        resolved = self.project(project)
        field, problem = self.single_select(resolved, "Status")
        if not field:
            return {"project": resolved["id"], "field": None, "options": [], "states": {},
                    "missing": list(STATES), "problems": [problem]}
        names = {}
        for option in field["options"]:
            names.setdefault(option["name"].casefold(), []).append(option["id"])
        states, missing, ambiguous = {}, [], []
        for state in STATES:
            found = names.get(state.casefold(), [])
            if len(found) == 1:
                states[state] = found[0]
            elif found:
                ambiguous.append(state)
            else:
                missing.append(state)
        problems = []
        if missing:
            problems.append("no Status option for " + ", ".join(missing))
        if ambiguous:
            problems.append("several Status options match " + ", ".join(ambiguous))
        return {"project": resolved["id"], "field": field["id"], "options": field["options"], "states": states,
                "missing": missing, "problems": problems}

    def board(self, project):
        """Reading tolerates a broken board; moving a card across one does not."""
        resolved = self.lifecycle(project)
        if resolved["problems"]:
            raise TrackerError(f"Project {resolved['project']} board cannot express the workflow lifecycle: "
                               + "; ".join(resolved["problems"]), "configuration")
        return resolved

    def lifecycle_report(self, projects=None):
        report = []
        for project in projects or [self.bound_project()["id"]]:
            try:
                resolved = self.lifecycle(project)
                report.append({"project": resolved["project"], "field": resolved["field"],
                               "states": resolved["states"], "problems": resolved["problems"],
                               "warnings": self.warnings(project)})
            except TrackerError as exc:
                report.append({"project": str(project), "field": None, "states": {}, "problems": [str(exc)],
                               "warnings": []})
        return report

    def warnings(self, project):
        """Board workflows that move cards behind agent-box's back; returned, never printed.

        Linking a pull request with a closing keyword moves its issue back to In
        progress, and merging one closes it before workflow finish has proved
        anything. agent-box writes no closing keywords, but a person may.
        """
        return [f"Project {self.project(project)['id']} workflow '{workflow['name']}' is enabled; it moves cards when "
                "a pull request links or merges. Turn it off under the project's Workflows"
                for workflow in self.project(project)["workflows"]
                if workflow["enabled"] and workflow["name"] in PULL_REQUEST_WORKFLOWS]

    def board_plan(self, project):
        """What repairing one project's Status and Priority would change, without changing it."""
        resolved = self.project(project)
        fields = [self.field_plan(resolved, "Status", STATES), self.field_plan(resolved, "Priority", PRIORITIES)]
        return {"project": resolved["id"], "fields": fields, "applied": False,
                "problems": self.lifecycle(project)["problems"], "warnings": self.warnings(project)}

    def field_plan(self, project, name, names):
        """Add missing options in lifecycle order and rename template ones, keeping every ID.

        An option keeps its ID through a rename, so every card keeps its value; an
        option agent-box does not recognize is listed and left where it is.
        """
        field, problem = self.single_select(project, name)
        if problem and any(other["name"].casefold() == name.casefold() for other in project["fields"]):
            return {"field": name, "blocked": problem.replace("no single-select", "a non single-select")}
        existing = [dict(option) for option in field["options"]] if field else []
        present = {option["name"].casefold() for option in existing}
        renames = []
        for option in existing:
            target = RENAMES[name].get(option["name"].casefold())
            if target and target.casefold() not in present:
                renames.append({"from": option["name"], "to": target})
                present.add(target.casefold())
                option["name"] = target
        repeated = sorted({option["name"] for option in existing
                           if sum(other["name"].casefold() == option["name"].casefold() for other in existing) > 1})
        if repeated:
            return {"field": name, "blocked": f"several {name} options share the name {', '.join(repeated)}; "
                                              "merge them on GitHub first"}
        missing = [wanted for wanted in names if wanted.casefold() not in present]
        # Agreed options take the agreed order, since views sort and group by it;
        # an unknown option stays right after the agreed one it followed.
        known = {wanted.casefold(): wanted for wanted in names}
        by_name = {option["name"].casefold(): option for option in existing if option["name"].casefold() in known}
        anchored, anchor = {}, None
        for option in existing:
            if option["name"].casefold() in known:
                anchor = option["name"].casefold()
            else:
                anchored.setdefault(anchor, []).append(option)
        order = list(anchored.get(None, []))
        for wanted in names:
            order.append(by_name.get(wanted.casefold(), {"name": wanted}))
            order += anchored.get(wanted.casefold(), [])
        reorder = [option["id"] for option in order if "id" in option] != [option["id"] for option in existing]
        return {"field": name, "exists": bool(field), "id": field["id"] if field else None,
                "before": [dict(option) for option in field["options"]] if field else [],
                "rename": renames, "add": missing, "reorder": reorder, "order": [option["name"] for option in order],
                "unrecognized": [option["name"] for option in existing if option["name"].casefold() not in known],
                "options": order}

    def initialize_boards(self, projects, apply=False):
        """Plan every project first, then write; a field the plan cannot describe is left alone."""
        plans = [self.board_plan(project) for project in projects]
        if not apply:
            return [self.public_plan(plan) for plan in plans]
        return [self.public_plan(self.apply_board_plan(plan)) for plan in plans]

    def public_plan(self, plan):
        return {**plan, "fields": [{key: value for key, value in field.items() if key not in ("options", "id", "before")}
                                   for field in plan["fields"]]}

    def apply_board_plan(self, plan):
        project = self.project(plan["project"])
        changed = False
        for field in plan["fields"]:
            if field.get("blocked") or field["exists"] and not (field["rename"] or field["add"] or field["reorder"]):
                continue
            options = [{key: option[key] for key in ("id", "name", "color", "description") if key in option}
                       for option in field["options"]]
            for option in options:
                option.setdefault("color", "GRAY")
                option.setdefault("description", "")
            if field["exists"]:
                # GitHub replaces the whole list: an option left out takes every card's value
                # with it, and a stale one overwrites its owner's edit. The field is read again
                # right before the write and must still be exactly what the plan was made from.
                fresh, _ = self.single_select(api.project(self.client, project["owner"], project["number"]),
                                              field["field"])
                if not fresh or fresh["options"] != field["before"]:
                    raise TrackerError(f"Project {project['id']} {field['field']} options changed since the plan; "
                                       "rerun board init", "conflict")
                api.mutate(self.client, "UpdateField", fieldId=field["id"], singleSelectOptions=options)
            else:
                api.mutate(self.client, "CreateField", projectId=project["node"], dataType="SINGLE_SELECT",
                           name=field["field"], singleSelectOptions=options)
            changed = True
        after = plan
        if changed:
            self._projects = {key: value for key, value in self._projects.items() if value is not project}
            after = self.board_plan(plan["project"])
        pending = [field["field"] for field in after["fields"]
                   if field.get("rename") or field.get("add") or field.get("reorder")]
        if pending:
            raise TrackerError("Board init was not confirmed for " + ", ".join(pending), "conflict")
        return {**after, "applied": True}

    def identity(self):
        # An adapter serves one command, and its token does not change hands meanwhile.
        if self._identity is None:
            login = api.viewer(self.client)["login"]
            self._identity = {"id": login, "username": login}
        return self._identity

    def task_id(self, reference):
        """The canonical ID of an issue: its number here, owner/name#number elsewhere."""
        repository, number = reference
        return str(number) if repository.casefold() == self.repository().casefold() else f"{repository}#{number}"

    def issue_ref(self, task_id):
        text = str(task_id).strip()
        if re.fullmatch(r"[0-9]+", text):
            return self.repository(), int(text)
        match = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)", text)
        if not match:
            raise InvalidTaskReference(task_id, "Use a canonical GitHub task ID: an issue number of this repository "
                                                "or owner/name#number; run tracker resolve for user references")
        return match[1], int(match[2])

    def task_key(self, task_id):
        repository, number = self.issue_ref(task_id)
        return repository.casefold(), number

    def evidence_task(self, raw):
        return Task(self.task_id((raw["repository"], raw["number"])), "", raw["title"],
                    description=raw["body"], url=raw["url"], number=raw["number"])

    def read_issue_state(self, task, raw, items, bound):
        item = next((item for item in items if bound and item["project"] == bound["node"]), None)
        if item and raw["repository"].casefold() == self.repository().casefold():
            task.project = bound["id"]
        task.state, task.state_reason = self.issue_state(raw, item, bound)
        task.open_confirmed = raw["state"] == "OPEN"
        return item

    def normalize(self, raw, board=None):
        """``board`` is the project a search reads; otherwise the bound one gives the column."""
        task = self.evidence_task(raw)
        bound = board or (self.bound_project() if self.binding else None)
        item = self.read_issue_state(task, raw, raw["items"], bound)
        if item:
            field, _ = self.single_select(bound, "Priority")
            value = item["values"].get(field["id"]) if field else None
            task.priority = PRIORITY_VALUES.get((value or {}).get("name", "").casefold(), 0)
        task.assignees = list(raw["assignees"])
        task.parent = self.task_id(raw["parent"]) if raw["parent"] else None
        task.children = [self.task_id(child) for child in raw["children"]]
        task.blockers = [self.task_id(blocker) for blocker in raw["blocked_by"]]
        task.related = [self.task_id(other) for other in raw["related"]]
        task.labels = list(raw["labels"])
        task.revision = f"{raw['updated_at']}|{item['updated_at'] if item else ''}"
        return task

    def issue_state(self, raw, item, bound):
        """Closed means Done; an open issue's state is its Status option.

        The issue's own state wins because GitHub keeps the two apart: reopening
        leaves the card in Done, and a closed issue may sit anywhere once the
        board's Item closed workflow is off. An open issue in Done is reported
        rather than read either way.
        """
        if raw["state"] == "CLOSED":
            if raw["state_reason"] == "DUPLICATE" and raw["duplicate_of"]:
                return "Done", f"closed as a duplicate of {self.task_id(raw['duplicate_of'])}"
            return "Done", CLOSE_REASONS.get(raw["state_reason"])
        if not item:
            return "Unknown", ("issue is not on the project" if bound
                               else "no project is bound, so the issue has no lifecycle column")
        resolved = self.lifecycle(bound["id"])
        if resolved["problems"]:
            return "Unknown", "project board: " + "; ".join(resolved["problems"])
        value = item["values"].get(resolved["field"])
        if not value:
            return "Unknown", "issue has no Status on the project"
        state = next((name for name, option in resolved["states"].items() if option == value["option"]), None)
        if state == "Done":
            return "Unknown", "issue is open but its Status is Done; close it or move it"
        if state:
            return state, None
        return "Unknown", f"Status {value['name']!r} maps to no lifecycle state"

    def get(self, task_id):
        return self.read_task(task_id).task

    def read_task(self, task_id):
        raw = api.issue(self.client, *self.issue_ref(task_id))
        return TaskRead(self.normalize(raw), raw)

    def context_neighbor(self, task_id):
        return self.context_root(task_id, describe_original=True)

    def context_root(self, task_id, *, scoped=False, describe_original=False):
        repository, number = self.issue_ref(task_id)
        node = api.issue_node(self.client, repository, number, "ContextNeighbor")
        raw = api.issue_fields(node)
        task = self.evidence_task(raw)
        # The root discovers its original with the other links. A terminal duplicate
        # still needs that reference to explain closure, without fetching the original.
        original_error = None
        if describe_original and raw["state"] == "CLOSED" and raw["state_reason"] == "DUPLICATE":
            try:
                original = api.issue_node(self.client, repository, number, "ContextOriginal")
                raw["duplicate_of"] = api.ref(duplicate_original(original, expected=True))
            except TrackerError as exc:
                original_error = exc
        # Closure is authoritative on the issue even if the board is unreadable.
        fallback = self.issue_state(raw, None, None) if raw["state"] == "CLOSED" else ("Unknown", None)
        with nullcontext() if scoped else neighbor_lifecycle(task, fallback=fallback):
            bound = self.bound_project() if self.binding else None
            membership = api.context_membership(self.client, node["id"], bound["node"]) if bound else None
            if membership and repository.casefold() == self.repository().casefold():
                task.project = bound["id"]
            with neighbor_lifecycle(task, fallback=fallback):
                item = api.context_item(self.client, membership) if membership and raw["state"] != "CLOSED" else None
                task.state, task.state_reason = self.issue_state(raw, item, bound)
        if original_error:
            task.state_reason = f"{task.state_reason}; duplicate original unavailable: {original_error}"
        return task

    def context_relations(self, task_id, links):
        repository, number = self.issue_ref(task_id)

        def read(operation):
            return api.issue_node(self.client, repository, number, operation, partial_error=partial(links.report, operation))

        def add(kind, node):
            if isinstance(node, dict) and node.get("number") and (node.get("repository") or {}).get("nameWithOwner"):
                task_id = self.task_id(api.ref(node))
                if not links.add(kind, task_id):
                    links.report(kind, TrackerError(f"GitHub repeated issue {task_id} in the {kind} connection", "provider"))
            else:
                links.report(kind, TrackerError(f"GitHub returned an unreadable {kind} reference", "provider"))

        with links.reading("parent and duplicate original"):
            raw = read("ContextHierarchy")
            if raw.get("parent"):
                add("parent", raw["parent"])
            with links.reading("duplicateOf"):
                original = duplicate_original(raw, expected=raw.get("state") == "CLOSED" and raw.get("stateReason") == "DUPLICATE")
                if original:
                    add("duplicate", original)
        with links.reading("issue connections"):
            raw = read("ContextLinks")
            for kind, field in (("blocked-by", "blockedBy"), ("child", "subIssues"),
                                ("blocks", "blocking"), ("related", "relatesTo")):
                with links.reading(field):
                    for node in api.all_nodes(self.client, raw, field, partial_error=partial(links.report, field)):
                        add(kind, node)

    def task_url_id(self, text):
        parts = urlsplit(text)
        match = re.fullmatch(r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/([0-9]+)/?", parts.path)
        if (parts.hostname or "").casefold() != self.client.web_host.casefold() or not match:
            raise InvalidTaskReference(text, f"Use an issue URL from {self.client.web_host}")
        return self.task_id((match[1], int(match[2])))

    def resolve(self, reference, project, recursive=False, *, title=False, canonical=False, evidence=False,
                preserve_collisions=False):
        """Visible numbers are canonical IDs here, so a bare number has one reading.

        It names an issue of this repository; only the board check differs between
        a canonical ID, readable anywhere, and a visible number on the board.
        """
        text = reference.strip()
        if not text:
            raise TrackerError("Pass a visible task number, exact title or task URL")

        def read(repository, number):
            if evidence:
                return self.context_root(self.task_id((repository, number)), scoped=True)
            return self.found(repository, number)

        if evidence and canonical and not recursive and not title and re.fullmatch(
                r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#)?[0-9]+", text):
            return self.context_root(text)
        scope = set(self.subtree(project, recursive))
        if not title and text.startswith(("http://", "https://")):
            task = read(*self.issue_ref(self.task_url_id(text)))
            if task.project not in scope:
                raise TrackerError("Task URL is outside the selected project scope")
            return task
        if not title and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+", text):
            # Another repository's issue is read by its canonical ID, never written.
            return read(*self.issue_ref(text))
        number = re.fullmatch(r"#?([0-9]+)", text) if not title else None
        if number:
            task = read(self.repository(), int(number[1]))
            # A bare number given as a canonical ID reads like any other ID, on
            # the board or not; #N and resolve still name a card on the board.
            if task.project not in scope and not (canonical and not text.startswith("#")):
                raise TrackerError(f"Issue #{number[1]} is not on project {', '.join(sorted(scope))}", "not-found")
            return task
        if evidence:
            nodes = api.pages(self.client, "ContextTitles", {"project": self.project(project)["node"], "query": None},
                              ("node", "items"), "project items")
            matches = []
            for node in nodes:
                row = node.get("content") or {}
                if node["type"] == "ISSUE" and row.get("title") == text and (
                        row["repository"]["nameWithOwner"].casefold() == self.repository().casefold()):
                    matches.append(Task(str(row["number"]), project, text, number=row["number"], url=row["url"]))
        else:
            matches = [task for task in self.search(project, text) if task.title == text]
        if not matches:
            raise TrackerError("No exact task match; specify an exact title, issue number or URL", "not-found")
        if len(matches) > 1:
            raise AmbiguousReference("Ambiguous task reference: " + "; ".join(
                f"#{task.number} {task.title} ({task.url})" for task in matches) + ". Use the issue number",
                *(task.id for task in matches))
        if evidence:
            task = self.context_root(matches[0].id, scoped=True)
            if task.project not in scope or task.title != text:
                raise TrackerError("The matching issue changed during resolution; reread the task", "conflict")
            return task
        return matches[0]

    def found(self, repository, number):
        try:
            return self.normalize(api.issue(self.client, repository, number))
        except api.APIError as exc:
            if exc.category == "not-found":
                raise TrackerError(f"No issue {repository}#{number}", "not-found") from None
            raise

    def repository_info(self):
        if self._repo_info is None:
            self._repo_info = api.repository_id(self.client, self.repository())
        return self._repo_info

    def search(self, project, query="", recursive=False, *, open_only=False):
        """This repository's issues on the board; a substring of title or body narrows them.

        GitHub's own filter only matches words, so the substring is applied here;
        open and empty-query searches read the board via GraphQL, while non-empty
        history searches scan gzip-compressed REST issues alongside board IDs and
        hydrate only matching board items without re-fetching bodies.
        """
        resolved = self.project(self.subtree(project, recursive)[0])
        needle = query.casefold()
        if open_only or not query:
            raws = api.project_issues(self.client, resolved["node"], "is:open" if open_only else "")
            tasks = [self.normalize(raw, resolved) for raw in raws
                     if raw["repository"].casefold() == self.repository().casefold()
                     and (needle in raw["title"].casefold() or needle in raw["body"].casefold())]
            return [task for task in tasks if not open_only or task.state != "Done"]
        repo = self.repository_info()
        bound_name = self.repository().casefold()
        with ThreadPoolExecutor(max_workers=api.SEARCH_CONCURRENCY) as pool:
            matched, board_entries = api.scan_issues_and_board(
                self.client, repo["database_id"], repo["total_items"], resolved["node"], needle, executor=pool)
            ordered_ids = list(dict.fromkeys(
                node_id for node_id, repo_name in board_entries
                if repo_name.casefold() == bound_name and node_id in matched
            ))
            if not ordered_ids:
                return []
            raws = api.issues_by_ids(self.client, ordered_ids, matched, executor=pool)
        by_id = {
            raw["id"]: raw for raw in raws
            if raw["repository"].casefold() == bound_name
            and any(item["project"] == resolved["node"] for item in raw["items"])
        }
        return [self.normalize(by_id[node_id], resolved) for node_id in ordered_ids if node_id in by_id]

    def comments(self, task_id):
        repository, number = self.issue_ref(task_id)
        return api.comments(self.client, repository, number)

    # Writes. Only this repository's issues on the bound board are written, and
    # every write is confirmed by reading it back.

    def writable(self, task_id):
        """The issue, its card on the bound board and the board, or a refusal before any write."""
        repository, number = self.issue_ref(task_id)
        raw = api.issue(self.client, repository, number)
        bound = self.bound_project()
        item = next((item for item in raw["items"] if item["project"] == bound["node"]), None)
        if raw["repository"].casefold() != self.repository().casefold() or not item:
            raise TrackerError(f"Task {task_id} is outside the repository binding: only this repository's issues "
                               f"on project {bound['id']} are written", "conflict")
        return raw, item, bound

    def column(self, raw, bound):
        """The Status option name of the issue's card on the bound board, or None."""
        item = next((item for item in raw["items"] if item["project"] == bound["node"]), None)
        field, _ = self.single_select(bound, "Status")
        value = (item or {}).get("values", {}).get(field["id"]) if field else None
        return value["name"] if value else None

    def confirm(self, task_id, check, message):
        """Reread until the write shows; a board workflow may land a few seconds after it.

        ``check`` sees the task and its card's Status: a closed issue reads as Done
        wherever its card sits, so a Done transition has to look at the card too.
        """
        task, _ = self._confirm(task_id, lambda task, column, raw: check(task, column), message)
        return task

    def _confirm(self, task_id, check, message):
        bound = self.bound_project()
        for delay in CONFIRM_DELAYS:
            self.sleep(delay)
            raw = api.issue(self.client, *self.issue_ref(task_id))
            task = self.normalize(raw)
            column = self.column(raw, bound)
            if check(task, column, raw):
                return task, column
        raise TrackerError(f"{message}; inspect task {task_id} in the tracker", "conflict")

    def choice(self, bound, name, option):
        """The field and option to write, resolved before the first write; None option clears."""
        field, problem = self.single_select(bound, name)
        if not field:
            raise TrackerError(f"Project {bound['id']}: {problem}; run tracker provider github board init", "configuration")
        if option is None:
            return field["id"], None
        found = [entry for entry in field["options"] if entry["name"].casefold() == option.casefold()]
        if len(found) != 1:
            raise TrackerError(f"Project {bound['id']} has no single {name} option {option}; "
                               "run tracker provider github board init", "configuration")
        return field["id"], found[0]["id"]

    def set_option(self, bound, item, choice):
        field, option = choice
        if option is None:
            api.mutate(self.client, "ClearField", projectId=bound["node"], itemId=item["id"], fieldId=field)
        else:
            api.mutate(self.client, "SetField", projectId=bound["node"], itemId=item["id"], fieldId=field,
                       value={"singleSelectOptionId": option})

    def priority_choice(self, bound, priority):
        return self.choice(bound, "Priority", PRIORITIES[5 - int(priority)] if priority else None)

    def set_state(self, task, state, unimplemented=False):
        """Done is a closed issue and the Done column; agent-box writes both.

        The card moves first. A failure between the two writes then leaves an
        open issue in Done, which reads as Unknown and is finished by any rerun;
        the other order would leave a closed issue in its old column reading as
        Done, which nothing would revisit. The board's Auto-close workflow may
        close the issue as completed in between; closing it again still sets
        the reason given here, as GitHub lets a closed issue's reason change.
        Leaving Done reopens the issue, because reopening leaves the card where it was.

        A board workflow can also land after our write and overwrite it, such as
        Item closed after a quick close and reopen; the transition is then
        written once more from the current state before it is reported.
        """
        if state not in STATES:
            raise TrackerError(f"Unknown lifecycle state: {state}")
        expected = None
        for attempt in range(2):
            raw, item, bound = self.writable(task.id)
            status = self.option_name(bound, state)
            target = self.choice(bound, "Status", status)
            reopened = state != "Done" and raw["state"] == "CLOSED"
            if reopened:
                api.mutate(self.client, "ReopenIssue", issueId=raw["id"])
            self.set_option(bound, item, target)
            # Closing without implementation also corrects an issue the board
            # already closed as completed, for instance when our own close was lost.
            if state == "Done" and (raw["state"] == "OPEN" or unimplemented and raw["state_reason"] != "NOT_PLANNED"):
                reason = "NOT_PLANNED" if unimplemented else "COMPLETED"
                api.mutate(self.client, "CloseIssue", issueId=raw["id"], stateReason=reason)
                expected = (CLOSE_REASONS.get(reason),)
            def landed(current, column):
                return (current.state == state and column == status
                        and (expected is None or current.state_reason == expected[0]))
            try:
                found = self.confirm(task.id, landed, f"State transition not confirmed: expected {state}")
                if reopened and not attempt:
                    # The close this undoes may still have Item closed pending; it lands
                    # within seconds, so one settled reread catches it.
                    self.sleep(SETTLE)
                    found = self.confirm(task.id, landed, f"State transition not confirmed: expected {state}")
                return found
            except TrackerError as exc:
                if attempt or exc.category != "conflict":
                    raise

    def update(self, task, fields):
        with write_preflight():
            raw, item, bound = self.writable(task.id)
            if self.normalize(raw, bound) != task:
                raise TrackerError("Task changed; reread before updating", "conflict")
            fields = dict(fields)
            unsupported = fields.keys() - {"title", "description", "priority", "assignees"}
            if unsupported:
                raise TrackerError(f"Unsupported task fields: {sorted(unsupported)}")
            priority = self.priority_choice(bound, fields["priority"]) if "priority" in fields else None
            text = {name: fields[key] for key, name in (("title", "title"), ("description", "body")) if key in fields}
        if text:
            api.mutate(self.client, "UpdateIssue", id=raw["id"], **text)
        if priority:
            self.set_option(bound, item, priority)
        if "assignees" in fields:
            api.mutate(self.client, "ReplaceAssignees", assignableId=raw["id"], actorLogins=list(fields["assignees"]))
        expected = {"title": "title", "description": "description", "priority": "priority", "assignees": "assignees"}
        return self.confirm(task.id, lambda found, _: all(getattr(found, expected[key]) == value
                                                       for key, value in fields.items()),
                            "Task update not confirmed")

    def create(self, project, title, description="", parent=None, priority=0):
        """A new issue here, on the bound board in Backlog; everything is checked before it exists."""
        bound = self.bound_project()
        if self.project(project)["id"] != bound["id"]:
            raise TrackerError("Create the task on the bound project")
        self.board(bound["id"])
        target = self.choice(bound, "Status", self.option_name(bound, "Backlog"))
        option = self.priority_choice(bound, priority) if priority else None
        if parent:
            self.writable(parent)
        repository = api.repository(self.client, self.repository())
        created = api.mutate(self.client, "CreateIssue", repositoryId=repository["id"], title=title, body=description)
        for key in ("createIssue", "issue"):
            created = created.get(key) if isinstance(created, dict) else None
        number = created.get("number") if isinstance(created, dict) else None
        if type(number) is not int or number <= 0:
            raise TrackerError("GitHub returned no issue number. Check the repository for the new issue "
                               "before repeating the write", "unknown-outcome")
        task_id = str(number)
        # The issue can still be off the board, where search would miss it.
        with after_write(f"Issue #{task_id} ({self.repository()}) was created. Do not create it again. "
                         f"Check project {bound['id']} and its Backlog column on GitHub."):
            try:
                added = api.mutate(self.client, "AddItem", projectId=bound["node"], contentId=created["id"])
                item = added["addProjectV2ItemById"]["item"]
            except api.APIError as exc:
                if exc.status != 200 or exc.detail != "AddItem: Content already exists in this project":
                    raise
                # The project's auto-add workflow placed the issue before our mutation.
                _, item, _ = self.writable(task_id)
            self.set_option(bound, item, target)
            if option:
                self.set_option(bound, item, option)
            backlog = self.option_name(bound, "Backlog")

            def initialized(task, column):
                return task.state == "Backlog" and column == backlog and task.priority == priority

            if parent:
                task, column = self._relate(task_id, "parent", parent, False)
                if initialized(task, column):
                    return task
            return self.confirm(task_id, initialized, "New task's Backlog column was not confirmed")

    def option_name(self, bound, state):
        resolved = self.board(bound["id"])
        return next(option["name"] for option in resolved["options"] if option["id"] == resolved["states"][state])

    def comment(self, task_id, text, *, expected=None):
        with write_preflight():
            if not text.strip():
                raise TrackerError("Comment must not be empty")
            raw, _, bound = self.writable(task_id)
            hints = check_journal_task(self.normalize(raw, bound), expected) if expected is not None else {}
        node = api.mutate(self.client, "AddComment", subjectId=raw["id"], body=text)
        for key in ("addComment", "commentEdge", "node"):
            node = node.get(key) if isinstance(node, dict) else None
        confirmed_comment(node)
        return {"id": node["id"], "url": node.get("url"), "comment": node.get("body", text), **hints}

    def related_to(self, task_id, kind, other):
        task, raw = self.read_task(task_id)
        return self._related(task, kind, other, raw)

    def _related(self, task, kind, other, raw, target=None):
        if kind == "parent":
            return task.parent == other
        if kind == "child":
            return other in task.children
        if kind == "blocks":
            return task.id in (target or self.get(other)).blockers
        if kind == "blocked-by":
            return other in task.blockers
        if kind == "related":
            return other in task.related
        return bool(raw["duplicate_of"]) and self.task_id(raw["duplicate_of"]) == other

    def relate(self, task_id, kind, other, remove=False):
        """Every relation is GitHub's own: sub-issues, dependencies, relates-to and duplicates.

        A duplicate is a closing reason on GitHub, so marking one closes the task
        as Done, and only an open issue can be marked. Removing the mark leaves
        the issue closed, as GitHub does; reopening is a state change.
        """
        task, _ = self._relate(task_id, kind, other, remove)
        return task

    def _relate_checked(self, source, kind, target, remove):
        task, _ = self._relate(source.task.id, kind, target.task.id, remove, endpoints=(source, target))
        return task

    def _relate(self, task_id, kind, other, remove, *, endpoints=None):
        task_id = self.task_id(self.issue_ref(task_id))
        other = self.task_id(self.issue_ref(other))
        if kind not in RELATIONS or task_id == other:
            raise TrackerError("Invalid relation")
        if endpoints is None:
            raw, item, bound = self.writable(task_id)
            other_raw, _, _ = self.writable(other)
            task, target_task = self.normalize(raw, bound), self.normalize(other_raw, bound)
        else:
            (task, raw), (target_task, other_raw) = endpoints
            bound = self.bound_project()
            item = next(item for item in raw["items"] if item["project"] == bound["node"])
        # A duplicate closes the issue, so its Done column is resolved before any
        # write, and a rerun after a broken board finishes moving the card.
        done = self.option_name(bound, "Done") if kind == "duplicate" and not remove else None
        done_choice = self.choice(bound, "Status", done) if done else None
        if self._related(task, kind, other, raw, target_task) == (not remove):
            if done and self.column(raw, bound) != done:
                self.set_option(bound, item, done_choice)
                return self._confirm(task_id, lambda task, column, raw: column == done,
                                     "Duplicate's Done column was not confirmed")
            return task, self.column(raw, bound)
        if not remove and kind in ("parent", "child", "blocks", "blocked-by"):
            origin, target = (other, task_id) if kind in ("child", "blocks") else (task_id, other)
            endpoints = {task_id: task, other: target_task}
            if kind in ("parent", "child"):
                existing = endpoints[origin]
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
                found = endpoints.get(node) or self.get(node)
                pending.extend(([found.parent] if found.parent else []) if kind in ("parent", "child") else found.blockers)
        if kind == "duplicate" and not remove and raw["state"] == "CLOSED":
            raise TrackerError("GitHub marks only an open issue as a duplicate; reopen it first", "conflict")
        mine, theirs = raw["id"], other_raw["id"]
        verb = "Remove" if remove else "Add"
        if kind in ("parent", "child"):
            parent, child = (theirs, mine) if kind == "parent" else (mine, theirs)
            api.mutate(self.client, verb + "SubIssue", issueId=parent, subIssueId=child)
        elif kind in ("blocks", "blocked-by"):
            blocked, blocking = (theirs, mine) if kind == "blocks" else (mine, theirs)
            api.mutate(self.client, verb + "BlockedBy", issueId=blocked, blockingIssueId=blocking)
        elif kind == "related":
            api.mutate(self.client, verb + "RelatesTo", issueId=mine, relatedIssueId=theirs)
        elif remove:
            api.mutate(self.client, "UnmarkDuplicate", duplicateId=mine, canonicalId=theirs)
        else:
            api.mutate(self.client, "CloseIssue", issueId=mine, stateReason="DUPLICATE", duplicateIssueId=theirs)
            self.set_option(bound, item, done_choice)
        return self._confirm(task_id, lambda task, column, raw: self._related(task, kind, other, raw) == (not remove)
                             and (not done or column == done), "Relation change was not confirmed")

    def label(self, name, create=True):
        if name in self._label_ids:
            return self._label_ids[name]
        found = api.repository(self.client, self.repository(), name)
        ident = (found["label"] or {}).get("id")
        if not found["label"] and create:
            ident = api.mutate(self.client, "CreateLabel", repositoryId=found["id"], name=name,
                               color="ededed")["createLabel"]["label"]["id"]
        if ident:
            self._label_ids[name] = ident
        return ident

    def set_labels(self, task_id, add, remove):
        """Attach and detach this repository's labels by name; other labels stay."""
        def matches(labels):
            return (not add or add in labels) and not any(map(remove, labels))

        raw, _, _ = self.writable(task_id)
        if matches(raw["labels"]):
            return self.normalize(raw)
        detach = [ident for name in raw["labels"] if remove(name) and (ident := self.label(name, False))]
        if add and add not in raw["labels"]:
            api.mutate(self.client, "AddLabels", labelableId=raw["id"], labelIds=[self.label(add)])
            if detach:
                self.confirm(task_id, lambda task, _: add in task.labels, "Label attachment was not confirmed")
        if detach:
            api.mutate(self.client, "RemoveLabels", labelableId=raw["id"], labelIds=detach)
        return self.confirm(task_id, lambda task, _: matches(task.labels), "Label change was not confirmed")

    def set_tier(self, task_id, tier):
        if tier not in (1, 2, 3):
            raise TrackerError("Task tier must be 1, 2, or 3")
        title = f"ab:tier:{tier}"
        return self.set_labels(task_id, title, lambda name: name.startswith("ab:tier:") and name != title)

    def set_normalized(self, task_id, normalized=True):
        """The marker records completed processing, independently of task readiness."""
        return self.set_labels(task_id, NORMALIZED_LABEL if normalized else None,
                               lambda name: not normalized and name == NORMALIZED_LABEL)

    def drafts(self, project):
        return api.drafts(self.client, self.project(project)["node"])

    def convert_draft(self, item):
        """Turn a draft card on the bound board into an issue of this repository, keeping its column.

        Drafts have no number, comments or relations, so normalization makes them
        tasks before anything else.
        """
        bound = self.bound_project()
        if item not in {draft["item"] for draft in self.drafts(bound["id"])}:
            raise TrackerError(f"{item} is not a draft item on project {bound['id']}", "not-found")
        repository = api.repository(self.client, self.repository())
        converted = api.mutate(self.client, "ConvertDraft", itemId=item, repositoryId=repository["id"])
        number = converted["convertProjectV2DraftIssueItemToIssue"]["item"]["content"]["number"]
        return self.confirm(str(number), lambda task, _: task.project == bound["id"], "Draft conversion was not confirmed")
