"""Workflow semantics live here, never in product adapters or skill copies."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import re
import shlex
import ssl
import time
import urllib.error
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, NamedTuple, Protocol

from ..errors import AgentBoxError
from ..markdown import INLINE_TARGET, code_spans, escaped, fence_marker, table_line
from ..markdown import REFERENCE as _REFERENCE, DEFINITION as _DEFINITION, reference_key as _reference_key
from ..markdown import html_end as _html_end, interrupts as _interrupts, quoted_block, quoted_fence_line
from ..markdown import LIST_MARKER as _LIST_MARKER, thematic_break as _thematic_break

NORMALIZED_LABEL = "ab:normalized"

STATES = ("Backlog", "Ready", "In progress", "In review", "Done")


READ_RETRY_DELAYS = (0.5, 2)


def retry_read(send, *, write, timeout):
    """Repeat a read after a failed connection; a failed write may have landed, so it is sent once.

    The time limit allows a second attempt after a timeout but not a third.
    """
    if write:
        return send()
    started = time.monotonic()
    for delay in READ_RETRY_DELAYS:
        try:
            return send()
        except urllib.error.HTTPError as exc:
            if exc.code not in (502, 503, 504) or time.monotonic() - started >= 2 * timeout:
                raise
            exc.close()
        except (OSError, http.client.HTTPException) as exc:
            if (isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError)
                    or time.monotonic() - started >= 2 * timeout):
                raise
        time.sleep(delay)
    return send()


class TrackerError(AgentBoxError):
    write_refused = False
    batch = None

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


DESCRIPTION_CHANGED_HINT = "The description changed after your update. Confirm your edit is still present."


def confirmed_comment(result):
    """A successful transport alone does not establish which comment was saved."""
    key = result.get("id") if isinstance(result, dict) else None
    if type(key) is int and key > 0 or isinstance(key, str) and key.strip() and key.strip() != "0":
        return result
    raise TrackerError("Comment reply contains no valid ID; write outcome unknown. "
                       "Reread comments before repeating it", "unknown-outcome")


def check_journal_task(current, expected):
    """A journal appends a note. A new description and its revision cannot redirect the write."""
    if expected is None or current == expected:
        return {}
    if (current.description != expected.description
            and replace(current, description=expected.description, revision=expected.revision) == expected):
        return {"hint": DESCRIPTION_CHANGED_HINT}
    raise TrackerError("Task changed before journaling", "conflict")


class InvalidTaskReference(TrackerError):
    """Identify bad caller input without treating a malformed linked task as a hint."""

    def __init__(self, reference, message, category="invalid"):
        super().__init__(message, category)
        self.reference = reference


class AmbiguousReference(TrackerError):
    """A scoped reader may retry with either explicit identity without exposing task text."""

    def __init__(self, message, *ids):
        super().__init__(message, "conflict")
        self.ids = ids


def error_detail(exc: TrackerError) -> dict:
    detail = {"error": str(exc), "category": exc.category, "retryable": exc.retryable}
    if exc.batch is not None:
        detail["batch"] = exc.batch
    return detail


_WRITE_FAILURES = (KeyError, IndexError, TypeError, ValueError, AttributeError, OSError)


def _write_error(exc):
    if isinstance(exc, TrackerError):
        return exc
    # Raw exception text can contain provider data. The failed step may have committed.
    return TrackerError(f"Write outcome unknown ({type(exc).__name__}). Inspect the task before retrying.", "unknown-outcome")


@contextmanager
def after_write(message):
    """A later request can fail independently of a confirmed write."""
    try:
        yield
    except TrackerError as exc:
        raise TrackerError(f"{message} {exc}", exc.category, exc.retryable) from exc
    except _WRITE_FAILURES as exc:
        # A malformed follow-up response must not hide the receipt or expose raw provider data.
        raise TrackerError(f"{message} Follow-up failed ({type(exc).__name__})", "provider") from exc


def write_batch(items, write, *, journaled=False):
    """Only later IDs are untouched. The failing request may itself have committed."""
    results = []
    for ident, item in items.items():
        try:
            results.append(write(item))
        except (TrackerError, *_WRITE_FAILURES) as exc:
            if len(items) == 1:
                raise
            error = _write_error(exc)
            changed, unchanged = [], []
            for (key, before), result in zip(items.items(), results):
                # The journal is separate from the task snapshot on some providers.
                if not journaled and result == before:
                    unchanged.append(key)
                else:
                    changed.append(key)
            error.batch = {"changed": changed, "failed": ident, "untouched": list(items)[len(results) + 1:]}
            if unchanged:
                error.batch["unchanged"] = unchanged
            if error is exc:
                raise
            raise error from exc
    return results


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
        # Keep routing and audit strict without losing a completed write receipt.
        try:
            data["tier"] = self.tier
        except TrackerError as exc:
            data.update(tier=None, tier_error=str(exc))
        if not full:
            data.pop("description")
            data.pop("revision")
        return data


class TaskRead(NamedTuple):
    """Keep native link IDs with the checked task, outside its portable output and revision."""
    task: Task
    raw: dict


class Adapter(Protocol):
    capabilities: frozenset[str]

    def task_url_id(self, text: str) -> str: ...
    def get(self, task_id: str) -> Task: ...
    def read_task(self, task_id: str) -> TaskRead: ...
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
    def _relate_checked(self, source: TaskRead, kind: str, target: TaskRead, remove: bool) -> Task: ...
    def set_tier(self, task_id: str, tier: int) -> Task: ...
    def set_normalized(self, task_id: str, normalized: bool = True) -> Task: ...
    def move(self, tasks: list[Task], project: str, pending: dict,
             checkpoint: Callable[[dict], None]) -> list[dict]: ...
    def delete_project(self, project: str, checkpoint: Callable[[str], None]) -> dict: ...
    def rename_project(self, project_id: str, title: str) -> dict: ...
    def clone_project_tree(self, source: str, title: str, progress: dict,
                           checkpoint: Callable[[dict], None], apply=False) -> dict: ...
    def inspect_staging(self, source: str, title: str, progress: dict, target: str) -> tuple[dict, list[Task]]: ...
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


def task_lookup(get, tasks=(), *, key=str):
    """Reuse successful reads within one traversal. Failed lookups can be retried."""
    known = {key(task.id): task for task in tasks}

    def lookup(ident):
        request = key(ident)
        if request not in known:
            known[request] = get(ident)
        return known[request]

    return lookup


def blocking_reasons(task: Task, get: Callable[[str], Task], *, raise_transport=False, known=()) -> list[str]:
    get = task_lookup(get, [*known, task])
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
        if raise_transport and isinstance(exc, TrackerError) and exc.category == "transport":
            raise
        reasons.append(f"Dependency cannot be verified: {exc}")
    return list(dict.fromkeys(reasons))


def ready_tasks(tasks: list[Task], get: Callable[[str], Task], user: str | None = None):
    # Reuse the search snapshot, including open parents. Only missing links need a detail read.
    known = {task.id: task for task in tasks}

    def lookup(ident):
        if ident not in known:
            try:
                known[ident] = get(ident)
            except (KeyError, TrackerError):
                known[ident] = None
                raise
        if known[ident] is None:
            raise KeyError(ident)
        return known[ident]

    ready = []
    for task in tasks:
        if task.state != "Ready" or (task.assignees and task.assignees != [user]):
            continue
        try:
            parent = root_task(task, lookup)
            if parent.assignees and parent.assignees != [user]:
                continue
            if not blocking_reasons(task, lookup, raise_transport=True):
                ready.append(task)
        except (KeyError, TrackerError) as exc:
            if isinstance(exc, TrackerError) and exc.category == "transport":
                raise
            continue
    return sorted(ready, key=lambda t: (-t.priority, t.project, t.id))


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
    fence = html_end = quote_fence = None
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
            fence = html_end = quote_fence = None
            table = False
            paragraph = False
        # A quoted paragraph accepts lazy text, but cannot prevent a new
        # list or HTML block outside the quote from starting.
        continuing, paragraph = paragraph, False
        if not continuing:
            quoted = None
        definition_start = False
        block_indent = containers[-1].indent <= indent < containers[-1].indent + 4
        table = block_indent and table_line(table, previous if continuing and not quoted else "", stripped)
        if continuing and not quoted and block_indent and stripped:
            # Setext takes precedence over a single empty dash marker.
            if re.fullmatch(r"(?:=+|-+) *", stripped):
                containers[-1].heading(1 if stripped.startswith("=") else 2,
                                       body[paragraph_start:offset + len(line)].rstrip("\r\n"))
                stripped = ""
        if quote_fence:
            inside, quote_fence = quoted_fence_line(expanded[containers[-1].indent:], quote_fence)
            if inside:
                # Keep the original line as evidence for its owner, but
                # never parse a reference or checkbox from the example.
                stripped = ""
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
                fence = fence_marker(stripped)
                html_end = _html_end(stripped, continuing and not quoted)
                if html_end and html_end.search(stripped):
                    html_end = None
                if stripped.startswith(">"):
                    quoted, quote_fence, definition_start = quoted_block(stripped, quoted)
                    paragraph = bool(quoted)
                else:
                    paragraph = bool(stripped and not _interrupts(stripped) and not html_end)
                    definition_start = paragraph and not continuing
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
        # A multiline label, destination or title cannot cross a block
        # boundary. The destination may still stand without a later title.
        if definitions and offset < definition_end and (not continuing or not paragraph or definition_start):
            pending = definitions.pop()
            if shorter := _DEFINITION.match(body, pending.start(), offset - 1):
                definitions.append(shorter)
            definition_end = 0
        if (definitions is not None and (definition_start or paragraph and offset == definition_end)
                and (definition := _DEFINITION.match(body, offset))):
            definitions.append(definition)
            definition_end = definition.end() + 1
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


def reference_definitions(text):
    """Keep source offsets: identical lines can be definitions or ordinary prose."""
    definitions = []
    _checklist(text, definitions)
    return definitions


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
    matches = []
    items, claims = _checklist(body.replace("\r\n", "\n").replace("\r", "\n").removeprefix("\ufeff"), matches)
    definitions = {}
    for match in matches:
        definitions.setdefault(_reference_key(match[1]), []).append(match[0])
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


def checklist_revision(body: str) -> str:
    """Identify the numbered items with their details, so an unrelated edit or a ticked box does not make them stale."""
    items = checkboxes(body)
    ends = [item["offset"] for item in items[1:]] + [len(body)]
    # Wrapped lines and nested bullets belong to the requirement; the next heading ends it.
    texts = [[item["text"], re.split(r"^#{1,6}[ \t]", body[item["offset"] + len(item["line"]):end], maxsplit=1,
                                     flags=re.MULTILINE)[0].strip()] for item, end in zip(items, ends)]
    return "checklist-" + hashlib.sha256(json.dumps(texts).encode()).hexdigest()[:16]


# An explicit start is the decision that a Backlog task is ready.
START_STATES = ("Backlog", "Ready")


def check_claim(task: Task, user: str, get: Callable[[str], Task], resume=False, *, resume_command="tracker claim",
                allow_claimed=False):
    """A batch must check every start before it assigns the first task."""
    if any(assignee != user for assignee in task.assignees):
        raise TrackerError(f"Task {task.id} is assigned to another user. Inspect ownership before taking over", "conflict")
    if task.state in ("In progress", "In review"):
        if task.assignees != [user]:
            raise TrackerError(f"Task {task.id} is already {task.state} and is not assigned solely to you. "
                               "Inspect ownership before taking over", "conflict")
        if not (resume or fresh_start(task, resume, allow_claimed)):
            raise TrackerError(f"Task {task.id} is already {task.state}. Check existing work and ownership before "
                               f"running agent-box {resume_command} {shlex.quote(task.id)} --resume", "conflict")
    elif task.state not in START_STATES:
        raise TrackerError(f"Task must be Backlog or Ready, currently {task.state}", "conflict")
    blockers = blocking_reasons(task, get, raise_transport=True)
    if blockers:
        raise TrackerError("; ".join(blockers), "conflict")


def fresh_start(task: Task, resume, allow_claimed):
    """Only workflow begin can establish a fresh start after a separate tracker claim."""
    return allow_claimed and not resume and task.state == "In progress"


def check_transition(adapter, task, state):
    """Some providers restrict transitions per issue even on a valid board."""
    check = getattr(adapter, "check_transition", None)
    if check:
        check(task, state)


def start_path(adapter, task):
    """The states that lead to In progress; some boards let a Backlog task start only through Ready."""
    prepare = getattr(adapter, "transition_check", None)
    check = prepare(task) if prepare else lambda state: check_transition(adapter, task, state)
    try:
        check("In progress")
        return ("In progress",)
    except TrackerError as exc:
        if task.state != "Backlog" or exc.category != "configuration":
            raise
    check("Ready")
    return ("Ready", "In progress")


def check_readiness(adapter, project):
    """A lifecycle that reads every task as Unknown is a setup error, not an empty queue."""
    check = getattr(adapter, "check_readiness", None)
    if check:
        check(project)


def claim(adapter: Adapter, task_id: str, resume=False, *, resume_command="tracker claim",
          allow_claimed=False) -> tuple[Task, bool]:
    """Return the confirmed task and whether this claim observed a new start."""
    task = adapter.get(task_id)
    user = str(adapter.identity()["id"])
    check_claim(task, user, adapter.get, resume, resume_command=resume_command, allow_claimed=allow_claimed)
    if task.state not in START_STATES:
        return ((adapter.set_state(task, "In progress") if task.state == "In review" else task),
                fresh_start(task, resume, allow_claimed))
    path = start_path(adapter, task)
    try:
        assigned = adapter.update(task, {"assignees": [user]})
        if assigned.assignees != [user]:
            raise TrackerError("Assignment was not confirmed", "conflict")
    except (TrackerError, *_WRITE_FAILURES) as exc:
        error = _write_error(exc)
        if error.write_refused or isinstance(exc, PermissionError):
            raise
        raise TrackerError(f"Task {task.id}'s assignment may already be in place. "
                           f"The move to In progress was not attempted. {error}",
                           error.category, error.retryable) from exc
    with after_write(f"Task {task.id} was assigned. Check its state before continuing."):
        task = assigned
        for state in path:
            task = adapter.set_state(task, state)
        if task.assignees != [user] or task.state != "In progress":
            raise TrackerError("Claim was not confirmed", "conflict")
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
    if checklist:
        incomplete = [(entry.id, index) for entry in tasks
                      for index, item in enumerate(checkboxes(entry.description), 1) if not item["checked"]]
        if incomplete:
            reason = "Acceptance or validation checklist remains incomplete"
            children = [(task_id, index) for task_id, index in incomplete if task_id != task.id]
            if children:
                details = ", ".join(f"{task_id} item {index}" for task_id, index in children[:12])
                if len(children) > 12:
                    details += f" and {len(children) - 12} more"
                reason += f" ({details})"
            reasons.append(reason)
    return reasons
