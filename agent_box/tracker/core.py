"""Workflow semantics live here, never in product adapters or skill copies."""
from __future__ import annotations

import io
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

from ..errors import AgentBoxError
from ..markdown import BLOCK_TAG_NAME, INLINE_TARGET, OPEN_TAG_END, code_spans, escaped

NORMALIZED_LABEL = "ab:normalized"

STATES = ("Backlog", "Ready", "In progress", "In review", "Done")


class TrackerError(AgentBoxError):
    write_refused = False

    def __init__(self, message, category="invalid", retryable=False):
        super().__init__(message)
        self.category = category
        self.retryable = retryable


@contextmanager
def write_preflight():
    """Only failures before the first mutation rule out a lost write reply."""
    try:
        yield
    except TrackerError as exc:
        exc.write_refused = True
        raise


class DescriptionConflict(TrackerError):
    """The comment was refused before dispatch because its verified text changed."""


def confirmed_comment(result):
    """A successful transport alone does not establish which comment was saved."""
    key = result.get("id") if isinstance(result, dict) else None
    if type(key) is int and key > 0 or isinstance(key, str) and key.strip() and key.strip() != "0":
        return result
    raise TrackerError("Comment reply contains no valid ID; write outcome unknown. "
                       "Reread comments before repeating it", "unknown-outcome")


def check_journal_task(current, expected):
    """Any later adapter read must still agree with the task authorized by Plan sync."""
    if expected is not None and current != expected:
        if current.description != expected.description:
            raise DescriptionConflict("Task description changed before journaling", "conflict")
        raise TrackerError("Task changed before journaling", "conflict")


class AmbiguousReference(TrackerError):
    """A scoped reader may retry with either explicit identity without exposing task text."""

    def __init__(self, message, *ids):
        super().__init__(message, "conflict")
        self.ids = ids


def error_detail(exc: TrackerError) -> dict:
    return {"error": str(exc), "category": exc.category, "retryable": exc.retryable}


def relation_key(task_id, kind, other):
    """Use one portable orientation for an adoption's intended relation edit."""
    if kind not in {"parent", "child", "blocks", "blocked-by", "related", "duplicate"} or task_id == other:
        raise TrackerError("Invalid relation")
    if kind in {"parent", "blocked-by"}:
        task_id, other = other, task_id
        kind = {"parent": "child", "blocked-by": "blocks"}[kind]
    if kind == "related" and task_id > other:
        task_id, other = other, task_id
    return task_id, kind, other


@dataclass
class Task:
    id: str
    project: str
    title: str
    description: str = ""
    state: str = "Backlog"
    assignees: list[str] = field(default_factory=list)
    parent: str | None = None
    children: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    related: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    priority: int = 0
    revision: str = ""
    url: str = ""
    number: int | None = None
    # Why state is Unknown, from the board itself, or how a provider that records
    # it closed a Done task other than as completed; None otherwise.
    state_reason: str | None = None
    # An unmapped column can coexist with authoritative native open evidence.
    open_confirmed: bool = False

    @property
    def tier(self):
        values = {label.rsplit(":", 1)[-1] for label in self.labels if label.startswith("ab:tier:")}
        if not values:
            return None
        if len(values) != 1 or not values <= {"1", "2", "3"}:
            raise TrackerError(f"Task {self.id} has conflicting or invalid tier labels")
        return int(next(iter(values)))

    def to_dict(self, full=True):
        data = asdict(self)
        if self.state != "Unknown" or not self.open_confirmed:
            data.pop("open_confirmed")
        data["tier"] = self.tier
        if not full:
            data.pop("description")
            data.pop("revision")
        return data


class Adapter(Protocol):
    capabilities: frozenset[str]

    def task_url_id(self, text: str) -> str: ...
    def get(self, task_id: str) -> Task: ...
    def context_root(self, task_id: str) -> Task: ...
    def context_neighbor(self, task_id: str) -> Task: ...
    def context_relations(self, task_id: str, links: ContextLinks) -> None: ...
    def resolve(self, reference: str, project: str, recursive: bool = False, *, title: bool = False,
                canonical: bool = False, evidence: bool = False, preserve_collisions: bool = False) -> Task: ...
    def search(self, project: str, query: str = "", recursive: bool = False, *, open_only: bool = False) -> list[Task]: ...
    def update(self, task: Task, fields: dict) -> Task: ...
    def create(self, project: str, title: str, description: str = "", parent: str | None = None,
               priority: int = 0) -> Task: ...
    def set_state(self, task: Task, state: str, unimplemented: bool = False) -> Task: ...
    def comment(self, task_id: str, text: str, *, expected: Task | None = None) -> dict: ...
    def identity(self) -> dict: ...
    def projects(self) -> list[dict]: ...
    def project(self, reference: str) -> dict: ...
    def subtree(self, project: str, recursive: bool = False) -> list[str]: ...
    def board(self, project: str) -> dict: ...
    def lifecycle_report(self, projects=None) -> list[dict]: ...
    def comments(self, task_id: str) -> list[dict]: ...
    def relate(self, task_id: str, kind: str, other: str, remove=False) -> Task: ...
    def set_tier(self, task_id: str, tier: int) -> Task: ...
    def set_normalized(self, task_id: str, normalized: bool = True) -> Task: ...
    def move(self, tasks: list[Task], project: str, pending: dict,
             checkpoint: Callable[[dict], None]) -> list[dict]: ...
    def delete_project(self, project: str, checkpoint: Callable[[str], None]) -> dict: ...
    def rename_project(self, project_id: str, title: str) -> dict: ...
    def clone_project_tree(self, source: str, title: str, progress: dict,
                           checkpoint: Callable[[dict], None], apply=False) -> dict: ...
    def preserve_external_relations(self, relations: list[dict], apply=False) -> list[dict]: ...


@contextmanager
def neighbor_lifecycle(task, *, fallback=("Unknown", None)):
    """A missing board may obscure lifecycle without invalidating readable issue evidence."""
    try:
        yield
    except TrackerError as exc:
        task.state, reason = fallback
        diagnostic = f"Project lifecycle unavailable: {exc}"
        task.state_reason = f"{reason}; {diagnostic}" if reason else diagnostic


CONTEXT_PAGE_SIZE = 3


@dataclass
class ContextLinks:
    by_kind: dict[str, set[str]] = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)

    def add(self, kind, task_id):
        neighbors = self.by_kind.setdefault(kind, set())
        if task_id in neighbors:
            return False
        neighbors.add(task_id)
        return True

    def report(self, source, exc):
        self.errors.append({"source": source, **error_detail(exc)})

    @contextmanager
    def reading(self, source):
        """Independent link sources can fail after yielding useful records."""
        try:
            yield
        except TrackerError as exc:
            self.report(source, exc)


def evidence_fields(task: Task) -> dict:
    return {key: getattr(task, key) for key in
            ("id", "project", "number", "url", "title", "state", "state_reason", "description")}


def task_context(task: Task, adapter: Adapter, page: int) -> dict:
    """Bound provider reads to one hop and page; retain every reason a neighbor matters."""
    relations: dict[str, list[str]] = {}
    if page < 1:
        raise TrackerError(f"No context page {page} for task {task.id}; pages start at 1")
    links = ContextLinks()
    with links.reading("task relations"):
        adapter.context_relations(task.id, links)
    for kind in ("parent", "duplicate", "blocked-by", "child", "blocks", "related", "duplicated-by"):
        ids = links.by_kind.get(kind, [])
        for task_id in sorted(ids):
            if task_id != task.id:
                relations.setdefault(task_id, []).append(kind)

    total = len(relations)
    start = (page - 1) * CONTEXT_PAGE_SIZE
    if page != 1 and start >= total and not links.errors:
        raise TrackerError(f"No context page {page} for task {task.id} ({total} directly linked tasks)")
    end = start + CONTEXT_PAGE_SIZE
    entries = []
    for task_id in list(relations)[start:end]:
        entry = {"id": task_id, "relations": relations[task_id]}
        try:
            linked = adapter.context_neighbor(task_id)
        except TrackerError as exc:
            entry.update(error_detail(exc))
        else:
            entry.update(evidence_fields(linked))
        entries.append(entry)
    result = {"page": page, "total": total, "next_page": page + 1 if end < total else None, "tasks": entries}
    if links.errors:
        result.update(total=None, known_total=total, discovery_errors=links.errors)
    return result


def root_task(task: Task, get: Callable[[str], Task]) -> Task:
    seen = {task.id}
    while task.parent:
        if task.parent in seen:
            raise TrackerError("Parent relation cycle", "conflict")
        seen.add(task.parent)
        task = get(task.parent)
    return task


def blocking_reasons(task: Task, get: Callable[[str], Task]) -> list[str]:
    reasons = []
    try:
        own_root = root_task(task, get)
        checked, visiting = set(), set()

        def visit(node):
            if node.id in visiting:
                raise TrackerError("Dependency relation cycle", "conflict")
            if node.id in checked:
                return
            visiting.add(node.id)
            for task_id in node.blockers:
                dependency = get(task_id)
                visit(dependency)
                if dependency.state != "Done":
                    reasons.append(f"Dependency {task_id} is not Done")
                dependency_root = root_task(dependency, get)
                if dependency_root.id != own_root.id and dependency_root.state != "Done":
                    reasons.append(f"Dependency {task_id} awaits parent {dependency_root.id} merge")
            visiting.remove(node.id)
            checked.add(node.id)

        current = task
        while True:
            visit(current)
            if not current.parent:
                break
            current = get(current.parent)
    except (KeyError, TrackerError) as exc:
        reasons.append(f"Dependency cannot be verified: {exc}")
    return list(dict.fromkeys(reasons))


def ready_tasks(tasks: list[Task], get: Callable[[str], Task], user: str | None = None):
    ready = []
    for task in tasks:
        if task.state != "Ready" or (task.assignees and task.assignees != [user]):
            continue
        try:
            parent = root_task(task, get)
            if parent.assignees and parent.assignees != [user]:
                continue
            if not blocking_reasons(task, get):
                ready.append(task)
        except (KeyError, TrackerError):
            continue
    return sorted(ready, key=lambda t: (-t.priority, t.project, t.id))


def _thematic_break(text):
    return re.fullmatch(r"([-*_])(?: *\1){2,}", text.rstrip(" \r\n"))


_LIST_MARKER = re.compile(r"(?:[-+*]|(?P<number>[0-9]{1,9})[.)])(?P<space> +|(?=\r?\n?$))")
_BLOCK_TAG = re.compile(r"</?" + BLOCK_TAG_NAME + r"(?:\s|/?>|$)", re.I | re.ASCII)
_TAG_LINE = re.compile(
    r"(?:</[a-zA-Z][a-zA-Z0-9-]*\s*>|<[a-zA-Z][a-zA-Z0-9-]*" + OPEN_TAG_END + r")[ \f]*$", re.ASCII)
_HTML_BLOCKS = (
    (re.compile(r"<(?:script|pre|style|textarea)(?:\s|>|$)", re.I | re.ASCII),
     re.compile(r"</(?:script|pre|style|textarea)>", re.I | re.ASCII)),
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<\?"), re.compile(r"\?>")),
    (re.compile(r"<![a-zA-Z]"), re.compile(">")),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>")),
)
_BLANK = re.compile(r"^ *$")


def _html_end(text, paragraph):
    """Raw blocks use terminators, other HTML blocks run to the next blank line."""
    if text.startswith("<"):
        for start, end in _HTML_BLOCKS:
            if start.match(text):
                return end
        # A complete inline tag alone cannot interrupt a paragraph.
        if _BLOCK_TAG.match(text) or (not paragraph and _TAG_LINE.match(text)):
            return _BLANK


def _fence(text):
    match = re.match(r"(`{3,}|~{3,})", text)
    if match and (match[1][0] == "~" or "`" not in text[match.end():]):
        return match[1]


def _interrupts(text, *, paragraph=True):
    return (_LIST_MARKER.match(text) or _fence(text) or _thematic_break(text)
            or re.match(r"#{1,6}(?: |$)|>", text) or _html_end(text, paragraph))


def _quoted_paragraph(text):
    """Only paragraph content can continue without a quote marker or list indentation."""
    while text.startswith(">"):
        text = text[1:]
        spaces = len(text) - len(text.lstrip(" "))
        if spaces > 4:
            return False
        text = text[spaces:]
        while (bullet := _LIST_MARKER.match(text)) and not _thematic_break(text):
            if len(bullet["space"]) > 4:
                return False
            text = text[bullet.end():]
    return bool(text and not _interrupts(text, paragraph=False))


def _table_delimiter(header, text):
    """GFM requires one alignment cell per column of the preceding line."""
    if text[0] not in "|:-" or _LIST_MARKER.match(text):
        return False
    cells = text.rstrip(" ").removeprefix("|").removesuffix("|").split("|")
    if not all(re.fullmatch(r" *:?-+:? *", cell) for cell in cells):
        return False
    columns = header.replace("\\|", "x").rstrip(" ").removeprefix("|").removesuffix("|")
    return len(cells) == columns.count("|") + 1


def _checkbox(line, offset, index):
    # Only the prefix was expanded for indentation. Keep literal tabs
    # and offsets in the text that the tracker will edit.
    match = re.match(r"\[([ xX])\](?:[ \t]+(.*))?$", line[line.index("["):].rstrip("\r\n"))
    if match:
        return {"index": index, "checked": match[1].lower() == "x", "text": match[2] or "",
                "offset": offset, "line": line}


@dataclass
class _ListBlock:
    indent: int
    claim: list[str] | None = None
    label: list[str] | None = None
    headings: tuple = ()

    def heading(self, level, text):
        # A sibling closes the previous section and all its subsections.
        self.headings = tuple(h for h in self.headings if h[0] < level) + ((level, text),)


def _checklist(body, definitions=None):
    """Track items and completed text together so sync and landing agree on list boundaries."""
    items, claims = [], []
    # Each list container inherits the enclosing completed claim until
    # a nested checkbox establishes its own (possibly pending) requirement.
    containers = [_ListBlock(0)]
    paragraph_start = 0
    definition_end = 0
    fence = html_end = None
    paragraph = quoted = empty_item = table = False
    previous = ""
    offset = 0
    # Markdown uses LF, CR or CRLF. Preserve the terminators for exact edits.
    for line in io.StringIO(body, newline=""):
        content = line.removeprefix("\ufeff") if offset == 0 else line
        expanded = content.rstrip("\r\n").expandtabs(4)
        stripped = expanded.lstrip(" ")
        indent = len(expanded) - len(stripped)
        if empty_item and not stripped:
            containers.pop()
        empty_item = False
        # Only ordinary paragraph text can continue at a lesser indentation.
        # A block opener belongs to the enclosing item even without a blank.
        if stripped and indent < containers[-1].indent and (not paragraph or _interrupts(stripped, paragraph=False)):
            while indent < containers[-1].indent:
                containers.pop()
            fence = html_end = None
            table = False
            paragraph = False
        # A quoted paragraph accepts lazy text, but cannot prevent a new
        # list or HTML block outside the quote from starting.
        continuing, paragraph = paragraph, False
        quoted = quoted and continuing
        block_indent = containers[-1].indent <= indent < containers[-1].indent + 4
        if table and (not stripped or not block_indent or _interrupts(stripped, paragraph=False)):
            table = False
        if continuing and not quoted and block_indent and stripped:
            # Setext takes precedence over a single empty dash marker.
            if re.fullmatch(r"(?:=+|-+) *", stripped):
                containers[-1].heading(1 if stripped.startswith("=") else 2,
                                       body[paragraph_start:offset + len(line)].rstrip("\r\n"))
                stripped = ""
            elif _table_delimiter(previous, stripped):
                table = True
        if fence is not None:
            if (indent < containers[-1].indent + 4 and stripped.startswith(fence)
                    and not stripped.rstrip(" ").strip(fence[0])):
                fence = None
        elif html_end is not None:
            if html_end.search(stripped):
                html_end = None
        elif stripped and not table:
            list_item = False
            while indent < containers[-1].indent + 4:
                # A thematic break takes precedence over stacked markers.
                bullet = _LIST_MARKER.match(stripped)
                if not bullet or _thematic_break(stripped):
                    break
                # A noninitial number can start a sibling after dedent,
                # but cannot interrupt the current item's paragraph.
                empty = bullet.end() == len(stripped)
                if continuing and not quoted and (empty or bullet["number"] and int(bullet["number"]) != 1):
                    paragraph = True
                    break
                empty_item = empty
                list_item, continuing, quoted = True, False, False
                padding = len(bullet["space"])
                column = indent + bullet.start("space") + (padding if not empty_item and padding <= 4 else 1)
                containers.append(_ListBlock(column, containers[-1].claim, []))
                indent += bullet.end()
                stripped = stripped[bullet.end():]
            if indent >= containers[-1].indent + 4:
                # Indented code cannot interrupt a paragraph either.
                paragraph = continuing
            elif not paragraph:
                # Only a block start or a preceding definition can introduce
                # a reference. A fenced example must not shadow a live link.
                if (definitions is not None and (not continuing or offset == definition_end or stripped.startswith(">"))
                        and (definition := _DEFINITION.match(body, offset))):
                    definitions.setdefault(_reference_key(definition[1]), []).append(definition[0])
                    definition_end = definition.end() + 1
                fence = _fence(stripped)
                html_end = _html_end(stripped, continuing and not quoted)
                if html_end and html_end.search(stripped):
                    html_end = None
                if stripped.startswith(">"):
                    quoted = paragraph = _quoted_paragraph(stripped)
                else:
                    paragraph = bool(stripped and not _interrupts(stripped) and not html_end)
                if heading := re.match(r"(#{1,6})(?: |$)", stripped):
                    containers[-1].heading(len(heading[1]), stripped)
                if list_item and stripped.startswith("[") and (item := _checkbox(line, offset, len(items) + 1)):
                    items.append(item)
                    claim = [] if item["checked"] else None
                    if claim is not None:
                        scope = tuple((tuple(block.label or ()), block.headings) for block in containers[:-1])
                        claims.append((scope, claim))
                    # A checkbox changes who owns the evidence, but its label
                    # still scopes completed descendants like any list item.
                    containers[-1].claim = claim
        if paragraph and not continuing:
            paragraph_start = offset
        if paragraph and (label := containers[-1].label) is not None:
            label.append(line.rstrip("\r\n"))
        previous = stripped
        if (owner := containers[-1].claim) is not None:
            owner.append(line.rstrip("\r\n"))
        offset += len(line)
    return items, claims


def checkboxes(body: str):
    return _checklist(body)[0]


_REFERENCE = re.compile(r"\[((?:\\.|[^\[\]\\]){1,999})\]")
_DEFINITION = re.compile(
    r"^(?:[ \t>]|(?:[-+*]|[0-9]{1,9}[.)])[ \t])*" + _REFERENCE.pattern +
    r":[ \t]*(?:\n[ \t>]*)?(?:<[^>\n]*>|\S+)"
    r"""(?:(?:[ \t]+|[ \t]*\n[ \t>]*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?[ \t]*$""", re.M)


def _reference_key(label):
    # Continuation quote markers belong to the container, not the label.
    label = re.sub(r"\n[ \t>]*", " ", label)
    return " ".join(label.casefold().split())


def _claim_references(text):
    # The second label of a full reference supplies its key. Collapsed
    # and shortcut links use their caption, as do reference images.
    # A claim can span unrelated Markdown blocks. Only an unambiguous
    # same-line code span can exempt a label from reference protection.
    spans = code_spans(text)
    span = next(spans, None)
    for match in _REFERENCE.finditer(text):
        while span and span[1] <= match.start():
            span = next(spans, None)
        if span and span[0] <= match.start() or escaped(text, match.start()):
            continue
        full = match.start() > 0 and text[match.start() - 1] == "]"
        if not full:
            if INLINE_TARGET.match(text, match.end() - 1):
                continue
            # A blank second label reuses the caption. Across block
            # boundaries the caption can stand as its own reference.
            right = _REFERENCE.match(text, match.end())
            if right and "\n" not in right[1] and right[1].strip():
                continue
        yield _reference_key(match[1])


def sync_progress(body):
    """Pending requirements may be clarified. Completed work keeps its original claim."""
    definitions = {}
    items, claims = _checklist(body.replace("\r\n", "\n").replace("\r", "\n").removeprefix("\ufeff"), definitions)
    completed = [(scope, "\n".join(lines).rstrip("\n")) for scope, lines in claims]
    labels = set()
    for scope, text in completed:
        labels.update(_claim_references(text.partition("]")[2]))
        for paragraphs, headings in scope:
            labels.update(_claim_references("\n".join(paragraphs)))
            for _, heading in headings:
                labels.update(_claim_references(heading))
    # A definition elsewhere in the description can redirect an unchanged
    # claim. Preserve duplicate order because the first definition wins.
    return [item["checked"] for item in items], completed, {k: definitions[k] for k in labels & definitions.keys()}


def set_checkboxes(body: str, indices, checked: bool) -> str:
    """Rewrite every named item at once, so one decision costs one description write.

    Quoting each item's current text back proved nothing the task's own revision
    does not prove for the whole description, and it forced one write, and one
    race with it, per checked item.
    """
    items = checkboxes(body)
    unknown = sorted({index for index in indices if not 1 <= index <= len(items)})
    if unknown:
        raise TrackerError(f"Checklist has {len(items)} items; no item "
                           + ", ".join(str(index) for index in unknown))
    for index in sorted(set(indices), reverse=True):
        target = items[index - 1]
        offset = target["offset"]
        line = re.sub(r"\[[ xX]\]", "[x]" if checked else "[ ]", target["line"], count=1)
        body = body[:offset] + line + body[offset + len(target["line"]):]
    return body


def claim(adapter: Adapter, task_id: str, resume=False) -> tuple[Task, bool]:
    """Return the confirmed task and whether this claim observed a new Ready start."""
    task = adapter.get(task_id)
    user = str(adapter.identity()["id"])
    if any(assignee != user for assignee in task.assignees):
        raise TrackerError(f"Task {task_id} is assigned to another user", "conflict")
    if task.state in ("In progress", "In review"):
        if not resume or task.assignees != [user]:
            raise TrackerError("Task is already In progress; use --resume after checking existing work", "conflict")
        blockers = blocking_reasons(task, adapter.get)
        if blockers:
            raise TrackerError("; ".join(blockers), "conflict")
        return (adapter.set_state(task, "In progress") if task.state == "In review" else task), False
    if task.state != "Ready":
        raise TrackerError(f"Task must be Ready, currently {task.state}", "conflict")
    blockers = blocking_reasons(task, adapter.get)
    if blockers:
        raise TrackerError("; ".join(blockers), "conflict")
    task = adapter.update(task, {"assignees": [user]})
    task = adapter.set_state(task, "In progress")
    if task.assignees != [user] or task.state != "In progress":
        raise TrackerError("Claim was not confirmed; inspect the task before continuing", "conflict")
    return task, True


def completion_reasons(task, tasks, user, *, states=("In progress", "In review"), checklist=True):
    """Why this task cannot be completed yet; `checklist` belongs to landing alone.

    An item only the user can close, such as a check that cannot run from a
    container, used to block every step from the round that judges the code to
    the merge that needs the check done. Only the merge asks for it now, and it
    reads the whole tree, so a subtask's open item still stops it.
    """
    reasons = []
    if task.state not in states:
        reasons.append("Task must be " + " or ".join(states))
    if task.assignees != [user]:
        reasons.append("Task must remain assigned to the current API-key user")
    if any(child.state != "Done" for child in tasks if child.id != task.id):
        reasons.append("All subtasks must remain Done")
    if checklist and any(not item["checked"] for child in tasks for item in checkboxes(child.description)):
        reasons.append("Acceptance or validation checklist remains incomplete")
    return reasons
