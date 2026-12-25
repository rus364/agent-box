"""GitHub transport and the GraphQL that reads Projects v2 and their issues.

Projects v2 exist only in GraphQL, and an issue's relations, its project item
and that item's field values come back in one GraphQL read, so issues are read
there too. Every operation carries a name: it is what a test fixture dispatches
on, and what a provider error names when it is reported.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, wait
import gzip
import http.client
import json
import re
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit
import zlib

from .core import TrackerError, retry_read
from .transport import build_opener

DEFAULT_API = "https://api.github.com"
REST_ISSUES_PAGE_SIZE = 100
NODES_BATCH_SIZE = 50
SEARCH_CONCURRENCY = 4

REF = "number repository { nameWithOwner }"
ITEM = """id updatedAt project { id }
fieldValues(first: 50) {
  totalCount
  nodes { ... on ProjectV2ItemFieldSingleSelectValue { name optionId field { ... on ProjectV2FieldCommon { id } } } }
}"""
#: An issue's lists, each read to its end: a list read in part would make a
#: blocker, a child or the card on the bound board silently vanish. Project
#: items pages are small because each carries its field values, and GitHub
#: refuses a query that could return more than 500,000 nodes.
CONNECTIONS = {"labels": (100, "", "name"), "assignees": (100, "", "login"), "subIssues": (100, "", REF),
               "blockedBy": (100, "", REF), "relatesTo": (100, "", REF),
               "projectItems": (20, ", includeArchived: false", ITEM)}


def connection(name):
    size, arguments, selection = CONNECTIONS[name]
    return (f"{name}(first: {size}, after: $after{arguments}) "
            f"{{ totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ {selection} }} }}")


ISSUE_EVIDENCE = "id number title body state stateReason url updatedAt repository { nameWithOwner }"
ISSUE_RELATIONS = (f" parent {{ {REF} }} duplicateOf {{ {REF} }} "
                   + " ".join(connection(name).replace(", after: $after", "") for name in CONNECTIONS))
ISSUE = ISSUE_EVIDENCE + ISSUE_RELATIONS
ISSUE_WITHOUT_BODY = "id number title state stateReason url updatedAt repository { nameWithOwner }" + ISSUE_RELATIONS
PROJECT = """
id number title url closed
owner { ... on User { login } ... on Organization { login } }
fields(first: 100) {
  totalCount
  nodes { ... on ProjectV2FieldCommon { id name dataType } ... on ProjectV2SingleSelectField { options { id name color description } } }
}
workflows(first: 50) { nodes { name enabled } }
"""


def items_query(operation, fields, *, page_size=50):
    """Title resolution and board order need only light identity fields; full search also returns task details."""
    return f"""query {operation}($project: ID!, $query: String, $after: String) {{
  node(id: $project) {{ ... on ProjectV2 {{ items(first: {page_size}, after: $after, query: $query) {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ type content {{ __typename ... on Issue {{ {fields} }} }} }}
  }} }} }}
}}"""


QUERIES = {
    "Viewer": "query Viewer { viewer { login } }",
    "Project": f"""query Project($owner: String!, $number: Int!) {{
  repositoryOwner(login: $owner) {{ ... on ProjectV2Owner {{ projectV2(number: $number) {{ {PROJECT} }} }} }}
}}""",
    "Projects": """query Projects($owner: String!, $after: String) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectsV2(first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { number title closed owner { ... on User { login } ... on Organization { login } } }
  } } }
}""",
    "Issue": f"""query Issue($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ issue(number: $number) {{ {ISSUE} }} }}
}}""",
    "ContextNeighbor": f"""query ContextNeighbor($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ issue(number: $number) {{ {ISSUE_EVIDENCE} }} }}
}}""",
    "ContextMemberships": """query ContextMemberships($id: ID!, $after: String) {
  node(id: $id) { ... on Issue { projectItems(first: 100, after: $after, includeArchived: false) {
    totalCount pageInfo { hasNextPage endCursor } nodes { id project { id } }
  } } }
}""",
    "ContextItem": f"""query ContextItem($id: ID!) {{ node(id: $id) {{ ... on ProjectV2Item {{ {ITEM} }} }} }}""",
    "ContextOriginal": f"""query ContextOriginal($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ issue(number: $number) {{ duplicateOf {{ {REF} }} }} }}
}}""",
    "ContextHierarchy": f"""query ContextHierarchy($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ issue(number: $number) {{ state stateReason parent {{ {REF} }} duplicateOf {{ {REF} }} }} }}
}}""",
    "ContextLinks": f"""query ContextLinks($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{ issue(number: $number) {{
    id blocking(first: 100) {{ totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ {REF} }} }}
    {" ".join(connection(name).replace(", after: $after", "") for name in ("subIssues", "blockedBy", "relatesTo"))}
  }} }}
}}""",
    "IssueBlocking": f"""query IssueBlocking($id: ID!, $after: String) {{
  node(id: $id) {{ ... on Issue {{ blocking(first: 100, after: $after) {{
    totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ {REF} }}
  }} }} }}
}}""",
    "Items": items_query("Items", ISSUE),
    "BoardIssueIds": items_query("BoardIssueIds", "id " + REF, page_size=100),
    "IssuesByIds": f"""query IssuesByIds($ids: [ID!]!) {{
  nodes(ids: $ids) {{ __typename ... on Issue {{ {ISSUE_WITHOUT_BODY} }} }}
}}""",
    "ContextTitles": items_query("ContextTitles", REF + " title url"),
    **{"Issue" + name[0].upper() + name[1:]:
       f"query Issue{name[0].upper() + name[1:]}($id: ID!, $after: String) {{ node(id: $id) {{ ... on Issue {{ {connection(name)} }} }} }}"
       for name in CONNECTIONS},
    "Repository": """query Repository($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) { id label(name: $label) { id name } }
}""",
    "RepositoryId": """query RepositoryId($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    id databaseId
    issues { totalCount }
    pullRequests { totalCount }
  }
}""",
    **{name: f"mutation {name}($input: {kind}Input!) {{ {field}(input: $input) {{ {result} }} }}"
       for name, kind, field, result in (
           ("CreateIssue", "CreateIssue", "createIssue", "issue { id number }"),
           ("UpdateIssue", "UpdateIssue", "updateIssue", "issue { id }"),
           ("CloseIssue", "CloseIssue", "closeIssue", "issue { id }"),
           ("ReopenIssue", "ReopenIssue", "reopenIssue", "issue { id }"),
           ("ReplaceAssignees", "ReplaceActorsForAssignable", "replaceActorsForAssignable", "clientMutationId"),
           ("AddItem", "AddProjectV2ItemById", "addProjectV2ItemById", "item { id }"),
           ("SetField", "UpdateProjectV2ItemFieldValue", "updateProjectV2ItemFieldValue", "projectV2Item { id }"),
           ("ClearField", "ClearProjectV2ItemFieldValue", "clearProjectV2ItemFieldValue", "projectV2Item { id }"),
           ("AddSubIssue", "AddSubIssue", "addSubIssue", "issue { id }"),
           ("RemoveSubIssue", "RemoveSubIssue", "removeSubIssue", "issue { id }"),
           ("AddBlockedBy", "AddBlockedBy", "addBlockedBy", "clientMutationId"),
           ("RemoveBlockedBy", "RemoveBlockedBy", "removeBlockedBy", "clientMutationId"),
           ("AddRelatesTo", "AddRelatesTo", "addRelatesTo", "clientMutationId"),
           ("RemoveRelatesTo", "RemoveRelatesTo", "removeRelatesTo", "clientMutationId"),
           ("UnmarkDuplicate", "UnmarkIssueAsDuplicate", "unmarkIssueAsDuplicate", "clientMutationId"),
           ("AddComment", "AddComment", "addComment", "commentEdge { node { id url body } }"),
           ("CreateLabel", "CreateLabel", "createLabel", "label { id }"),
           ("AddLabels", "AddLabelsToLabelable", "addLabelsToLabelable", "clientMutationId"),
           ("RemoveLabels", "RemoveLabelsFromLabelable", "removeLabelsFromLabelable", "clientMutationId"),
           ("UpdateField", "UpdateProjectV2Field", "updateProjectV2Field", "clientMutationId"),
           ("CreateField", "CreateProjectV2Field", "createProjectV2Field", "clientMutationId"),
           ("ConvertDraft", "ConvertProjectV2DraftIssueItemToIssue", "convertProjectV2DraftIssueItemToIssue",
            "item { id content { ... on Issue { number } } }"))},
    "Drafts": """query Drafts($project: ID!, $after: String) {
  node(id: $project) { ... on ProjectV2 { items(first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { id type content { ... on DraftIssue { title body } } }
  } } }
}""",
    "Comments": """query Comments($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) { issue(number: $number) { comments(first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { id url body createdAt updatedAt author { login } }
  } } }
}""",
}


class APIError(TrackerError):
    """A refused or lost request, categorized for the command that made it.

    A write whose reply was lost may have been applied, so it reports an unknown
    outcome rather than inviting a retry that would duplicate an issue or a comment.
    """

    def __init__(self, status, detail, *, write=False, kind=None, rate_limited=False):
        self.status = status
        self.detail = detail
        self.kind = kind
        transient = rate_limited or status in (0, 408, 500, 502, 503, 504)
        # An unreadable success reply is as unknown as a lost one: the write may have landed.
        unknown = write and not rate_limited and (status in (0, 408) or status >= 500 or 200 <= status < 300)
        suffix = ""
        if unknown:
            suffix = ". Write outcome unknown; the server may have applied it. Do not repeat the write; reread task state/comments first"
        elif rate_limited:
            suffix = ". GitHub rate limit reached; retry after it resets"
        elif transient and not write:
            suffix = ". Retry only the failed read; the command may have completed earlier writes"
        prefix = f"GitHub API HTTP {status}" if status else "GitHub transport"
        # GitHub answers an exhausted rate limit with 403, which is not a denial.
        category = ("unknown-outcome" if unknown else "transport" if rate_limited
                    else "not-found" if status == 404 or kind == "NOT_FOUND"
                    else "authentication" if status in (401, 403) or kind in ("FORBIDDEN", "INSUFFICIENT_SCOPES")
                    else "transport" if transient else "provider")
        super().__init__(f"{prefix}: {detail}{suffix}", category, transient and not unknown)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The token belongs to the configured endpoint, never a redirect destination.
        return None


def endpoints(server):
    """The REST base, the GraphQL endpoint and the web host of one GitHub instance.

    github.com serves its API from a separate host; GitHub Enterprise Server serves
    it under /api/v3 of its own host, with GraphQL beside it at /api/graphql.
    """
    base = (server or DEFAULT_API).rstrip("/")
    parts = urlsplit(base)
    if parts.hostname == "api.github.com":
        return base, base + "/graphql", "github.com"
    if not parts.path.endswith("/api/v3"):
        raise TrackerError("A GitHub Enterprise Server URL ends with /api/v3", "configuration")
    return base, base[:-len("/v3")] + "/graphql", parts.hostname


def _header(headers, name):
    if not headers:
        return None
    if hasattr(headers, "get_all"):
        values = headers.get_all(name)
        return ", ".join(values) if values else None
    for key, value in headers.items():
        if key.casefold() == name.casefold():
            return value
    return None


def _is_gzip(headers):
    encoding = _header(headers, "Content-Encoding")
    return bool(encoding and any(part.strip().casefold() in ("gzip", "x-gzip") for part in encoding.split(",")))


class GitHubClient:
    def __init__(self, url, token, timeout=30, opener=None):
        self.url, self.graphql_url, self.web_host = endpoints(url)
        self.token = token
        self.timeout = timeout
        self.opener = opener or build_opener(NoRedirect())

    def request(self, method, url, body=None, *, write=False):
        headers = {"Accept": "application/vnd.github+json", "Accept-Encoding": "gzip",
                   "Authorization": "Bearer " + self.token,
                   "User-Agent": "agent-box-tracker/1", "X-GitHub-Api-Version": "2022-11-28"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)

        def send():
            with self.opener(request, timeout=self.timeout) as response:
                return response.read(), getattr(response, "status", 200), getattr(response, "headers", None)

        try:
            payload, status, response_headers = retry_read(send, write=write, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            try:
                raw_bytes = exc.read()
                if _is_gzip(exc.headers) and raw_bytes:
                    raw_bytes = gzip.decompress(raw_bytes)
                raw = raw_bytes.decode("utf-8", "replace")
            except (OSError, EOFError, zlib.error, http.client.HTTPException):
                raw = ""
            finally:
                exc.close()
            try:
                problem = json.loads(raw)
            except json.JSONDecodeError:
                problem = {}
            detail = (problem.get("message") if isinstance(problem, dict) else None) or exc.reason
            limited = exc.code == 429 or exc.code == 403 and (
                _header(exc.headers, "x-ratelimit-remaining") == "0"
                or _header(exc.headers, "retry-after") is not None
                or "rate limit" in str(detail).lower())
            raise APIError(exc.code, self.redact(detail), write=write, rate_limited=limited) from None
        except (OSError, http.client.HTTPException) as exc:
            raise APIError(0, f"request failed: {self.redact(exc)}", write=write) from None
        if not payload and status in (204, 205):
            return None
        if _is_gzip(response_headers):
            try:
                payload = gzip.decompress(payload)
            except (OSError, EOFError, zlib.error):
                raise APIError(status, "invalid JSON response", write=write) from None
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise APIError(status, "invalid JSON response", write=write) from None

    def redact(self, value):
        return str(value).replace(self.token, "[redacted]") if self.token else str(value)

    def graphql(self, query, variables=None, *, partial_error=None):
        """Run one named operation; GraphQL reports refusals inside a 200 reply.

        A mutation refused that way was not applied, so only a lost reply makes
        its outcome unknown.
        """
        operation = re.match(r"\s*(query|mutation)\s+(\w+)", query)
        write = bool(operation and operation[1] == "mutation")
        reply = self.request("POST", self.graphql_url, {"query": query, "variables": variables or {}}, write=write)
        errors = reply.get("errors") if isinstance(reply, dict) else None
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {}
            kind = first.get("type")
            name = operation[2] if operation else "GraphQL"
            error = APIError(200, f"{name}: {self.redact(first.get('message') or 'request refused')}",
                             kind=kind, rate_limited=kind == "RATE_LIMITED")
            data = reply.get("data")
            if partial_error is None or not isinstance(data, dict) or not (
                    (data.get("repository") or {}).get("issue") or data.get("node")
                    or isinstance(data.get("nodes"), list)):
                raise error
            # Several inaccessible nodes repeat one refusal; report each distinct refusal once.
            for item_kind, message in dict.fromkeys(
                    (item.get("type"), item.get("message") or "request refused") if isinstance(item, dict)
                    else (kind, first.get("message") or "request refused") for item in errors):
                partial_error(APIError(200, f"{name}: {self.redact(message)}",
                                       kind=item_kind, rate_limited=item_kind == "RATE_LIMITED"))
        if not isinstance(reply, dict) or not isinstance(reply.get("data"), dict):
            raise APIError(200, "GraphQL reply carries no data", write=write)
        return reply["data"]


def complete(connection, what):
    """Nodes of a list GitHub caps below one page, refusing one it cut short anyway.

    A project item's field values are bounded by the project's limit of 50 fields.
    """
    nodes = (connection or {}).get("nodes") or []
    if (connection or {}).get("totalCount", len(nodes)) > len(nodes):
        raise TrackerError(f"GitHub returned only part of {what}; it is too long to read completely", "provider")
    return nodes


def all_nodes(client, raw, name, *, operation=None, partial_error=None):
    """Every node of one of an issue's lists, following its cursor past the first page."""
    found = raw.get(name)
    cursors = set()
    reported_counts = set()
    received = 0
    operation = operation or "Issue" + name[0].upper() + name[1:]
    for _ in range(10000):
        info = (found or {}).get("pageInfo") or {}
        rows = (found or {}).get("nodes")
        if partial_error and (found or {}).get("totalCount") is not None:
            reported_counts.add(found["totalCount"])
        if isinstance(rows, list):
            received += len(rows)
            for row in rows:
                if row is not None:
                    yield row
                elif partial_error:
                    partial_error(TrackerError(f"GitHub returned an unreadable {name} entry", "provider"))
                else:
                    raise TrackerError(f"GitHub returned an incomplete {name} connection", "provider")
        if not isinstance(rows, list) or not isinstance(info.get("hasNextPage"), bool):
            raise TrackerError(f"GitHub returned an incomplete {name} connection", "provider")
        if not info["hasNextPage"]:
            if reported_counts and reported_counts != {received}:
                partial_error(TrackerError(f"GitHub returned {received} {name} entries; "
                                           f"reported counts: {sorted(reported_counts)}", "provider"))
            return
        after = info.get("endCursor")
        if not after or after in cursors:
            raise TrackerError(f"GitHub returned an incomplete {name} continuation", "provider")
        cursors.add(after)
        options = {"partial_error": partial_error} if partial_error is not None else {}
        data = client.graphql(QUERIES[operation], {"id": raw["id"], "after": after}, **options)
        found = (data.get("node") or {}).get(name)
    raise APIError(200, f"pagination of an issue's {name} did not converge")


def ref(node):
    return (node["repository"]["nameWithOwner"], int(node["number"])) if node else None


def project_item(item):
    values = {}
    for value in complete(item.get("fieldValues"), "a project item's field values"):
        field = (value or {}).get("field") or {}
        if field.get("id") and value.get("optionId"):
            values[field["id"]] = {"name": value.get("name") or "", "option": value["optionId"]}
    return {"id": item["id"], "project": item["project"]["id"],
            "updated_at": item.get("updatedAt") or "", "values": values}


def issue_project_items(client, raw):
    return [project_item(item) for item in all_nodes(client, raw, "projectItems")]


def context_membership(client, node_id, project_id):
    """A positive membership is conclusive; only a complete read can establish absence."""
    errors = []
    query = "ContextMemberships"
    page = client.graphql(QUERIES[query], {"id": node_id, "after": None}, partial_error=errors.append)
    raw = {"id": node_id, **(page.get("node") or {})}
    for item in all_nodes(client, raw, "projectItems", operation=query, partial_error=errors.append):
        project = (item.get("project") or {}).get("id")
        if project == project_id:
            return item
        if not project:
            errors.append(TrackerError("GitHub returned an unidentified project card", "provider"))
    if errors:
        raise errors[0]
    return None


def context_item(client, membership):
    raw = client.graphql(QUERIES["ContextItem"], {"id": membership["id"]}).get("node")
    if not raw or raw.get("id") != membership["id"] or raw.get("project") != membership["project"]:
        raise TrackerError("GitHub project card changed during the context read", "conflict")
    return project_item(raw)


def issue_fields(raw):
    return {"id": raw["id"], "repository": raw["repository"]["nameWithOwner"], "number": int(raw["number"]),
            "title": raw.get("title") or "", "body": raw.get("body") or "", "state": raw["state"],
            "state_reason": raw.get("stateReason"), "url": raw.get("url") or "",
            "updated_at": raw.get("updatedAt") or "", "duplicate_of": ref(raw.get("duplicateOf"))}


def issue_record(client, raw):
    return {**issue_fields(raw), "items": issue_project_items(client, raw),
            "labels": [label["name"] for label in all_nodes(client, raw, "labels")],
            "assignees": [user["login"] for user in all_nodes(client, raw, "assignees")],
            "parent": ref(raw.get("parent")),
            "children": [ref(node) for node in all_nodes(client, raw, "subIssues")],
            "blocked_by": [ref(node) for node in all_nodes(client, raw, "blockedBy")],
            "related": [ref(node) for node in all_nodes(client, raw, "relatesTo")]}


def project_record(raw):
    fields = []
    for node in complete(raw.get("fields"), "a project's fields"):
        if node.get("id"):
            fields.append({"id": node["id"], "name": node.get("name") or "", "type": node.get("dataType"),
                           "options": [{"id": option["id"], "name": option["name"], "color": option.get("color") or "GRAY",
                                        "description": option.get("description") or ""}
                                       for option in node.get("options") or []]})
    owner = (raw.get("owner") or {}).get("login") or ""
    return {"node": raw["id"], "id": f"{owner}/{raw['number']}", "owner": owner, "number": int(raw["number"]),
            "title": raw.get("title") or "", "url": raw.get("url") or "", "closed": bool(raw.get("closed")),
            "parent": "", "fields": fields,
            "workflows": [{"name": node["name"], "enabled": bool(node.get("enabled"))}
                          for node in (raw.get("workflows") or {}).get("nodes") or []]}


def pages(client, operation, variables, path, what, *, cancelled=None):
    """Every node of a paginated connection found at ``path`` in each reply."""
    after, nodes = None, []
    for _ in range(10000):
        if cancelled is not None and cancelled.is_set():
            return nodes
        data = client.graphql(QUERIES[operation], {**variables, "after": after})
        connection = data
        for key in path:
            connection = (connection or {}).get(key)
        if connection is None:
            raise APIError(404, f"{what} not found", kind="NOT_FOUND")
        nodes.extend(connection.get("nodes") or [])
        info = connection.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return nodes
        after = info.get("endCursor")
    raise APIError(200, f"pagination of {what} did not converge")


def viewer(client):
    return client.graphql(QUERIES["Viewer"])["viewer"]


def project(client, owner, number):
    data = client.graphql(QUERIES["Project"], {"owner": owner, "number": int(number)})
    raw = ((data.get("repositoryOwner") or {}).get("projectV2"))
    if not raw:
        raise APIError(404, f"project {owner}/{number} not found", kind="NOT_FOUND")
    return project_record(raw)


def projects(client, owner):
    nodes = pages(client, "Projects", {"owner": owner}, ("repositoryOwner", "projectsV2"), f"projects of {owner}")
    return [{"id": f"{(node.get('owner') or {}).get('login') or owner}/{node['number']}",
             "title": node.get("title") or "", "closed": bool(node.get("closed")), "parent": ""} for node in nodes]


def issue_node(client, repository, number, operation, *, partial_error=None):
    owner, name = repository.split("/", 1)
    options = {"partial_error": partial_error} if partial_error is not None else {}
    data = client.graphql(QUERIES[operation], {"owner": owner, "name": name, "number": int(number)}, **options)
    raw = (data.get("repository") or {}).get("issue")
    if not raw:
        raise APIError(404, f"issue {repository}#{number} not found", kind="NOT_FOUND")
    return raw


def issue(client, repository, number):
    return issue_record(client, issue_node(client, repository, number, "Issue"))


def project_issues(client, project_node, query=""):
    """Issues on a project's board; draft items and pull requests are not issues."""
    nodes = pages(client, "Items", {"project": project_node, "query": query or None}, ("node", "items"), "project items")
    return [issue_record(client, node["content"]) for node in nodes
            if node.get("type") == "ISSUE" and (node.get("content") or {}).get("__typename") == "Issue"]


def repository_id(client, repository):
    """Numeric repository ID and total item count; REST by ID needs no redirect after a rename."""
    owner, name = repository.split("/", 1)
    found = client.graphql(QUERIES["RepositoryId"], {"owner": owner, "name": name})["repository"]
    if not found:
        raise APIError(404, f"repository {repository} not found", kind="NOT_FOUND")
    database_id = found.get("databaseId")
    if type(database_id) is not int or database_id <= 0:
        raise APIError(200, f"repository {repository} returned no numeric ID")
    issues_count = (found.get("issues") or {}).get("totalCount")
    prs_count = (found.get("pullRequests") or {}).get("totalCount")
    total_items = (issues_count if type(issues_count) is int and issues_count >= 0 else 0) + (
        prs_count if type(prs_count) is int and prs_count >= 0 else 0)
    return {"id": found["id"], "database_id": database_id, "total_items": total_items}


def _cancel_all(cancelled, pending):
    cancelled.set()
    for future in pending:
        future.cancel()


def _run_or_cancel(cancelled, fn, /, *args, **kwargs):
    if cancelled.is_set():
        return None
    try:
        return fn(*args, **kwargs)
    except BaseException:
        cancelled.set()
        raise


def _wait_step(pending, cancelled):
    done, _ = wait(pending, return_when=FIRST_COMPLETED)
    for future in done:
        if future.exception() is not None:
            _cancel_all(cancelled, pending)
            future.result()
    ready = []
    for future in done:
        tag = pending.pop(future)
        if not cancelled.is_set():
            ready.append((tag, future.result()))
    return ready


def _rest_issues_page(client, database_id, page, per_page):
    params = urlencode({"state": "all", "per_page": per_page, "sort": "created",
                        "direction": "asc", "page": page})
    rows = client.request("GET", f"{client.url}/repositories/{database_id}/issues?{params}")
    if not isinstance(rows, list):
        raise APIError(200, "invalid repository issues response")
    return rows


def scan_issues_and_board(client, database_id, total_items, project_node, needle, *, executor):
    """Scan gzip-compressed REST issue pages concurrently with board IDs; follow full overflow pages."""
    per_page = REST_ISSUES_PAGE_SIZE
    planned = min(max(1, (total_items + per_page - 1) // per_page), 10000)
    cancelled = threading.Event()
    pending = {
        executor.submit(_run_or_cancel, cancelled, board_issue_ids, client, project_node, cancelled=cancelled):
            ("board", None),
    }
    for page in range(1, planned + 1):
        pending[executor.submit(_run_or_cancel, cancelled, _rest_issues_page,
                                client, database_id, page, per_page)] = ("page", page)
    last_page = planned
    pages_by_num = {}
    board_entries = []
    while pending:
        for (kind, key), result in _wait_step(pending, cancelled):
            if kind == "board":
                board_entries = result
            else:
                pages_by_num[key] = result
                if key == last_page and len(result) >= per_page:
                    next_page = last_page + 1
                    if next_page > 10000:
                        _cancel_all(cancelled, pending)
                        raise APIError(200, "pagination of repository issues did not converge")
                    last_page = next_page
                    pending[executor.submit(_run_or_cancel, cancelled, _rest_issues_page,
                                            client, database_id, next_page, per_page)] = ("page", next_page)
    seen = set()
    matched = {}
    for page in range(1, last_page + 1):
        for row in pages_by_num[page]:
            if not isinstance(row, dict):
                raise APIError(200, "invalid repository issues response")
            if row.get("pull_request") is not None:
                continue
            number = row.get("number")
            if type(number) is not int:
                raise APIError(200, "invalid repository issues response")
            if number in seen:
                continue
            seen.add(number)
            title = row.get("title") or ""
            body = row.get("body") or ""
            if needle in title.casefold() or needle in body.casefold():
                node_id = row.get("node_id")
                if not isinstance(node_id, str) or not node_id:
                    raise APIError(200, "invalid repository issues response")
                matched[node_id] = body
    return matched, board_entries


def board_issue_ids(client, project_node, *, cancelled=None):
    """Board item order and issue IDs without descriptions or field values."""
    nodes = pages(client, "BoardIssueIds", {"project": project_node, "query": None},
                  ("node", "items"), "project items", cancelled=cancelled)
    result = []
    for node in nodes:
        content = node.get("content") or {}
        if node.get("type") == "ISSUE" and content.get("__typename") == "Issue":
            result.append((content["id"], content["repository"]["nameWithOwner"]))
    return result


def _hydrate_batch(client, batch, bodies, cancelled):
    errors = []
    data = client.graphql(QUERIES["IssuesByIds"], {"ids": batch}, partial_error=errors.append)
    for error in errors:
        if error.kind != "NOT_FOUND":
            raise error
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        raise APIError(200, "IssuesByIds: GraphQL reply carries no nodes")
    records = []
    for node in nodes:
        if isinstance(node, dict) and node.get("__typename") == "Issue":
            if cancelled.is_set():
                return []
            record = issue_record(client, node)
            record["body"] = bodies.get(record["id"], "")
            records.append(record)
    return records


def issues_by_ids(client, node_ids, bodies, *, executor):
    """Hydrate matched issue nodes without bodies in GraphQL batches, attaching REST bodies and skipping deleted nodes."""
    batches = [node_ids[start:start + NODES_BATCH_SIZE] for start in range(0, len(node_ids), NODES_BATCH_SIZE)]
    if not batches:
        return []
    cancelled = threading.Event()
    if len(batches) == 1:
        return _hydrate_batch(client, batches[0], bodies, cancelled)
    pending = {executor.submit(_run_or_cancel, cancelled, _hydrate_batch, client, batch, bodies, cancelled): index
               for index, batch in enumerate(batches)}
    results = {}
    while pending:
        for index, result in _wait_step(pending, cancelled):
            results[index] = result
    return [record for index in range(len(batches)) for record in results[index]]


def comments(client, repository, number):
    owner, name = repository.split("/", 1)
    nodes = pages(client, "Comments", {"owner": owner, "name": name, "number": int(number)},
                  ("repository", "issue", "comments"), f"comments of {repository}#{number}")
    return [{"id": node["id"], "author": (node.get("author") or {}).get("login"), "created": node.get("createdAt"),
             "updated": node.get("updatedAt"), "url": node.get("url"), "comment": node.get("body") or ""}
            for node in nodes]


def mutate(client, operation, /, **values):
    """Run one input-object mutation; omitted fields stay untouched by GitHub."""
    return client.graphql(QUERIES[operation], {"input": values})


def repository(client, repository, label=""):
    """The repository's node and, when named, one of its labels."""
    owner, name = repository.split("/", 1)
    found = client.graphql(QUERIES["Repository"], {"owner": owner, "name": name, "label": label})["repository"]
    if not found:
        raise APIError(404, f"repository {repository} not found", kind="NOT_FOUND")
    return found


def drafts(client, project_node):
    """A board's draft items: cards with a title and body but no issue behind them."""
    nodes = pages(client, "Drafts", {"project": project_node}, ("node", "items"), "project items")
    return [{"item": node["id"], "title": (node.get("content") or {}).get("title") or "",
             "body": (node.get("content") or {}).get("body") or ""}
            for node in nodes if node.get("type") == "DRAFT_ISSUE"]
