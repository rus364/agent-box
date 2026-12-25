"""A fake GitHub that answers the adapter's named GraphQL operations in GitHub's own shapes.

Dispatching on the operation name keeps the fixture independent of query text,
while replies go through the same parsing as live ones. An operation the fake
does not know is an AssertionError, so a new call is visible.
"""
import copy
import re
import threading
from urllib.parse import parse_qs, urlsplit

from agent_box.repo_binding import Binding
from agent_box.tracker.github import GitHubAdapter

REPO = "octo/app"
STATUS = ("Backlog", "Ready", "In progress", "In review", "Done")


def field(ident, name, options, data_type="SINGLE_SELECT"):
    return {"id": ident, "name": name, "dataType": data_type,
            "options": [{"id": f"{ident}-{index}", "name": option} for index, option in enumerate(options)]}


def project(number=2, owner="octo", status=STATUS, priority=("Immediate", "Urgent", "High", "Medium", "Low"),
            workflows=()):
    fields = [{"id": "F-title", "name": "Title", "dataType": "TITLE"}]
    if status is not None:
        fields.append(field("F-status", "Status", status))
    if priority is not None:
        fields.append(field("F-priority", "Priority", priority))
    return {"id": f"P-{owner}-{number}", "number": number, "title": f"Board {number}", "closed": False,
            "url": f"https://github.com/users/{owner}/projects/{number}", "owner": {"login": owner},
            "fields": {"totalCount": len(fields), "nodes": fields},
            "workflows": {"nodes": [{"name": name, "enabled": enabled} for name, enabled in workflows]}}


def issue(number, repo=REPO, **values):
    """An issue; ``status``/``priority`` name options on project 2, ``on`` lists project numbers."""
    return {"repo": repo, "number": number, "title": values.get("title", f"Issue {number}"),
            "body": values.get("body", ""), "state": values.get("state", "OPEN"),
            "stateReason": values.get("reason"), "updatedAt": values.get("updated", "2026-01-01T00:00:00Z"),
            "labels": values.get("labels", []), "assignees": values.get("assignees", []),
            "parent": values.get("parent"), "children": values.get("children", []),
            "blocking": values.get("blocking", []), "blockedBy": values.get("blocked_by", []), "relatesTo": values.get("related", []),
            "duplicateOf": values.get("duplicate_of"), "on": values.get("on", [2] if "status" in values else []),
            "status": values.get("status"), "priority": values.get("priority"),
            "itemUpdatedAt": values.get("item_updated", "2026-01-01T00:00:00Z")}


class FakeGitHub:
    web_host = "github.com"
    url = "https://api.github.com"

    def __init__(self, issues=(), projects=None, drafts=0, pulls=0, page=50, list_page=None, login="octocat",
                 repo_id=101, canonical_repo=None, rest_pulls=()):
        self.projects = projects or {2: project()}
        self.list_page = list_page
        self.issues = {(raw["repo"], raw["number"]): raw for raw in copy.deepcopy(list(issues))}
        self.drafts, self.pulls, self.page, self.login = drafts, pulls, page, login
        self.repo_id, self.canonical_repo = repo_id, canonical_repo
        self.rest_pulls = list(rest_pulls)
        self._lock = threading.Lock()
        self.operations = []
        self.rest_requests = []

    def ref(self, value):
        repo, number = (REPO, value) if isinstance(value, int) else value
        return {"number": number, "repository": {"nameWithOwner": repo}}

    def option(self, number, name, value):
        fields = self.projects[number]["fields"]["nodes"]
        found = next((f for f in fields if f["name"] == name), None)
        option = next((o for o in (found or {}).get("options", []) if o["name"] == value), None)
        return {"name": value, "optionId": option["id"], "field": {"id": found["id"]}} if option else {}

    def lists(self, raw):
        """Every list of an issue in full; ``connection`` serves them a page at a time."""
        items = []
        for number in raw["on"]:
            values = [self.option(number, "Status", raw["status"]) if raw["status"] else {},
                      self.option(number, "Priority", raw["priority"]) if raw["priority"] else {}]
            items.append({"id": f"I-{number}-{raw['number']}", "updatedAt": raw["itemUpdatedAt"],
                          "project": {"id": self.projects[number]["id"]},
                          "fieldValues": {"totalCount": len(values), "nodes": values}})
        return {"labels": [{"name": n} for n in raw["labels"]], "assignees": [{"login": n} for n in raw["assignees"]],
                "blocking": [self.ref(v) for v in raw["blocking"]],
                "subIssues": [self.ref(v) for v in raw["children"]], "blockedBy": [self.ref(v) for v in raw["blockedBy"]],
                "relatesTo": [self.ref(v) for v in raw["relatesTo"]], "projectItems": items}

    def connection(self, nodes, after=None):
        start = int(after or 0)
        size = self.list_page or len(nodes) or 1
        return {"totalCount": len(nodes), "pageInfo": {"hasNextPage": start + size < len(nodes),
                                                       "endCursor": str(start + size)},
                "nodes": nodes[start:start + size]}

    def render(self, raw):
        return {"id": f"N-{raw['repo']}-{raw['number']}", "number": raw["number"], "title": raw["title"],
                "body": raw["body"], "state": raw["state"], "stateReason": raw["stateReason"],
                "url": f"https://github.com/{raw['repo']}/issues/{raw['number']}", "updatedAt": raw["updatedAt"],
                "repository": {"nameWithOwner": raw["repo"]},
                "parent": self.ref(raw["parent"]) if raw["parent"] else None,
                "duplicateOf": self.ref(raw["duplicateOf"]) if raw["duplicateOf"] else None,
                **{name: self.connection(nodes) for name, nodes in self.lists(raw).items()}}

    def graphql(self, query, variables=None, **options):
        operation = re.match(r"\s*(?:query|mutation)\s+(\w+)", query)[1]
        variables = variables or {}
        with self._lock:
            self.operations.append((operation, variables))
        handler = getattr(self, "op_" + operation, None)
        if handler is None and operation.startswith("Issue") and operation != "Issue":
            name = operation[5].lower() + operation[6:]
            raw = next(raw for raw in self.issues.values() if f"N-{raw['repo']}-{raw['number']}" == variables["id"])
            return {"node": {name: self.connection(self.lists(raw)[name], variables["after"])}}
        if handler is None:
            raise AssertionError(operation)
        return handler(**variables)

    def op_Viewer(self):
        return {"viewer": {"login": self.login}}

    def op_Project(self, owner, number):
        found = self.projects.get(number)
        return {"repositoryOwner": {"projectV2": copy.deepcopy(found) if found and
                                    found["owner"]["login"].casefold() == owner.casefold() else None}}

    def op_Projects(self, owner, after):
        nodes = [{"number": p["number"], "title": p["title"], "closed": p["closed"], "owner": p["owner"]}
                 for p in self.projects.values() if p["owner"]["login"].casefold() == owner.casefold()]
        return {"repositoryOwner": {"projectsV2": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}}

    def op_ContextNeighbor(self, owner, name, number):
        raw = self.op_Issue(owner, name, number)["repository"]["issue"]
        fields = ("id", "number", "title", "body", "state", "stateReason", "url", "updatedAt",
                  "repository")
        return {"repository": {"issue": {key: raw[key] for key in fields}}}

    def op_ContextMemberships(self, id, after):
        raw = next(row for row in self.issues.values() if f"N-{row['repo']}-{row['number']}" == id)
        items = [{"id": item["id"], "project": item["project"]} for item in self.lists(raw)["projectItems"]]
        return {"node": {"projectItems": self.connection(items, after)}}

    def op_ContextItem(self, id):
        for raw in self.issues.values():
            for item in self.lists(raw)["projectItems"]:
                if item["id"] == id:
                    return {"node": item}
        return {"node": None}

    def op_ContextTitles(self, project, query, after):
        return self.op_Items(project, query, after)

    def op_ContextOriginal(self, owner, name, number):
        return self.op_Issue(owner, name, number)

    def op_ContextHierarchy(self, owner, name, number):
        return self.op_Issue(owner, name, number)

    def op_ContextLinks(self, owner, name, number):
        return self.op_Issue(owner, name, number)

    def op_Issue(self, owner, name, number):
        raw = self.issues.get((f"{owner}/{name}", number))
        if raw is None:
            from agent_box.tracker.github_api import APIError
            raise APIError(200, f"Issue: Could not resolve to an Issue with the number of {number}.", kind="NOT_FOUND")
        return {"repository": {"issue": self.render(raw)}}

    def op_RepositoryId(self, owner, name):
        canonical = self.canonical_repo or f"{owner}/{name}"
        target_repo = canonical.casefold()
        issue_count = sum(1 for raw in self.issues.values() if raw["repo"].casefold() == target_repo)
        pr_count = len(self.rest_pulls) + self.pulls
        return {"repository": {"id": f"R-{canonical}", "databaseId": self.repo_id, "nameWithOwner": canonical,
                               "issues": {"totalCount": issue_count},
                               "pullRequests": {"totalCount": pr_count}}}

    def op_BoardIssueIds(self, project, query, after):
        page = self.op_Items(project, query, after)
        items = page["node"]["items"]
        light = []
        for node in items["nodes"]:
            if node["type"] == "ISSUE":
                content = node["content"]
                light.append({"type": "ISSUE", "content": {
                    "__typename": "Issue", "id": content["id"], "number": content["number"],
                    "repository": content["repository"],
                }})
            else:
                light.append(node)
        items["nodes"] = light
        return page

    def op_IssuesByIds(self, ids):
        by_id = {f"N-{raw['repo']}-{raw['number']}": raw for raw in self.issues.values()}
        return {"nodes": [
            {"__typename": "Issue", **{k: v for k, v in self.render(by_id[ident]).items() if k != "body"}}
            if ident in by_id else None
            for ident in ids
        ]}

    def request(self, method, url, body=None, *, write=False):
        parts = urlsplit(url)
        query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        with self._lock:
            self.rest_requests.append((method, parts.path, query))
        prefix = urlsplit(self.url).path.rstrip("/")
        assert method == "GET" and parts.path == f"{prefix}/repositories/{self.repo_id}/issues", (method, url)
        target_repo = (self.canonical_repo or REPO).casefold()
        rows = [{"number": raw["number"], "node_id": f"N-{raw['repo']}-{raw['number']}",
                 "title": raw["title"], "body": raw["body"]}
                for raw in self.issues.values() if raw["repo"].casefold() == target_repo]
        rows.extend({"number": 9000 + index, "node_id": f"PR-{index}",
                     "title": pr.get("title", f"PR {index}"), "body": pr.get("body", ""),
                     "pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/{9000 + index}"}}
                    for index, pr in enumerate(self.rest_pulls, 1))
        rows.extend({"number": 8000 + index, "node_id": f"PR-auto-{index}",
                     "title": f"Pull {index}", "body": "",
                     "pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/{8000 + index}"}}
                    for index in range(1, self.pulls + 1))
        if query.get("sort") == "created":
            rows.sort(key=lambda row: row["number"], reverse=query.get("direction") == "desc")
        per_page = int(query.get("per_page", 100))
        page = int(query.get("page", 1))
        start = (page - 1) * per_page
        return rows[start:start + per_page]

    def op_Items(self, project, query, after):
        number = next(n for n, p in self.projects.items() if p["id"] == project)
        nodes = [{"type": "DRAFT_ISSUE", "content": {"__typename": "DraftIssue"}} for _ in range(self.drafts)]
        nodes += [{"type": "PULL_REQUEST", "content": {"__typename": "PullRequest"}} for _ in range(self.pulls)]
        nodes += [{"type": "ISSUE", "content": {"__typename": "Issue", **self.render(raw)}}
                  for raw in self.issues.values() if number in raw["on"]
                  and not (query == "is:open" and raw["state"] != "OPEN")]
        start = int(after or 0)
        chunk = nodes[start:start + self.page]
        more = start + self.page < len(nodes)
        return {"node": {"items": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page)},
                                   "nodes": chunk}}}

    def op_Comments(self, owner, name, number, after):
        raw = self.issues[(f"{owner}/{name}", number)]
        nodes = [{"id": f"C{index}", "url": "", "body": body, "createdAt": "", "updatedAt": "", "author": {"login": "octocat"}}
                 for index, body in enumerate(raw.get("comments", []))]
        return {"repository": {"issue": {"comments": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}}}


def adapter(issues=(), *, bound="octo/2", **options):
    client = FakeGitHub(issues, **options)
    binding = Binding("github", "https://api.github.com", bound) if bound else None
    return GitHubAdapter(client.url, "token", binding, client=client, repository=REPO), client


class WritableGitHub(FakeGitHub):
    """Applies the adapter's mutations; ``lag`` reads pass before a Status write shows.

    The lag stands in for GitHub's project workflows, which land seconds after
    the write that triggered them.
    """

    def __init__(self, *args, lag=0, labels=(), auto_close=False, fail=(), draft_items=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.draft_items = [dict(draft) for draft in draft_items]
        self.lag, self.pending = lag, []
        self.auto_close, self.fail = auto_close, list(fail)
        self.labels = set(labels)
        self.writes = []

    def graphql(self, query, variables=None, **options):
        operation = re.match(r"\s*(query|mutation)\s+(\w+)", query)
        if operation[1] == "mutation":
            if operation[2] in self.fail:
                self.fail.remove(operation[2])
                from agent_box.tracker.github_api import APIError
                raise APIError(502, "Bad Gateway", write=True)
            with self._lock:
                self.writes.append(operation[2])
                self.operations.append((operation[2], variables))
            return getattr(self, "op_" + operation[2])(**variables["input"])
        if operation[2] == "Issue":
            # Each read brings a lagging write one step closer to visible.
            for entry in list(self.pending):
                entry[0] -= 1
                if entry[0] < 0:
                    entry[1]()
                    self.pending.remove(entry)
        return super().graphql(query, variables)

    def node(self, ident):
        return next(raw for raw in self.issues.values() if f"N-{raw['repo']}-{raw['number']}" == ident)

    def key(self, raw):
        return raw["number"] if raw["repo"] == REPO else (raw["repo"], raw["number"])

    def touch(self, raw):
        raw["updatedAt"] = raw["updatedAt"][:-1] + "1Z" if raw["updatedAt"].endswith("0Z") else raw["updatedAt"][:-2] + "0Z"

    def op_Repository(self, owner, name, label):
        return {"repository": {"id": f"R-{owner}/{name}",
                               "label": {"id": f"L-{label}", "name": label} if label in self.labels else None}}

    def op_CreateIssue(self, repositoryId, title, body):
        number = max([n for (repo, n) in self.issues if repo == REPO] + [0]) + 1
        self.issues[(REPO, number)] = issue(number, title=title, body=body)
        return {"createIssue": {"issue": {"id": f"N-{REPO}-{number}", "number": number}}}

    def op_UpdateIssue(self, id, **fields):
        raw = self.node(id)
        raw.update({key: value for key, value in fields.items() if key in ("title", "body")})
        self.touch(raw)
        return {"updateIssue": {"issue": {"id": id}}}

    def op_CloseIssue(self, issueId, stateReason, duplicateIssueId=None):
        raw = self.node(issueId)
        if raw["state"] == "OPEN" and duplicateIssueId:
            raw["duplicateOf"] = self.key(self.node(duplicateIssueId))
        raw.update(state="CLOSED", stateReason=stateReason)
        self.touch(raw)
        return {"closeIssue": {"issue": {"id": issueId}}}

    def op_ReopenIssue(self, issueId):
        # GitHub drops the duplicate mark on reopen (checked live on the sandbox).
        self.node(issueId).update(state="OPEN", stateReason="REOPENED", duplicateOf=None)
        return {"reopenIssue": {"issue": {"id": issueId}}}

    def op_ReplaceAssignees(self, assignableId, actorLogins):
        self.node(assignableId)["assignees"] = list(actorLogins)
        return {"replaceActorsForAssignable": {"clientMutationId": None}}

    def op_AddItem(self, projectId, contentId):
        raw = self.node(contentId)
        number = next(n for n, p in self.projects.items() if p["id"] == projectId)
        if number not in raw["on"]:
            raw["on"].append(number)
        return {"addProjectV2ItemById": {"item": {"id": f"I-{number}-{raw['number']}"}}}

    def op_SetField(self, projectId, itemId, fieldId, value):
        number, issue_number = (int(part) for part in itemId.split("-")[1:])
        raw = self.issues[(REPO, issue_number)]
        field = next(f for f in self.projects[number]["fields"]["nodes"] if f["id"] == fieldId)
        name = next(o["name"] for o in field["options"] if o["id"] == value["singleSelectOptionId"])

        def apply():
            raw[field["name"].lower()] = name
            raw["itemUpdatedAt"] = "2026-03-03T00:00:00Z"
            if self.auto_close and field["name"] == "Status" and name == "Done" and raw["state"] == "OPEN":
                raw.update(state="CLOSED", stateReason="COMPLETED")
        if field["name"] == "Status" and self.lag:
            self.pending.append([self.lag, apply])
        else:
            apply()
        return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": itemId}}}

    def op_ClearField(self, projectId, itemId, fieldId):
        raw = self.issues[(REPO, int(itemId.split("-")[2]))]
        field = next(f for p in self.projects.values() for f in p["fields"]["nodes"] if f["id"] == fieldId)
        raw[field["name"].lower()] = None
        return {"clearProjectV2ItemFieldValue": {"projectV2Item": {"id": itemId}}}

    def op_AddSubIssue(self, issueId, subIssueId):
        parent, child = self.node(issueId), self.node(subIssueId)
        parent["children"].append(self.key(child))
        child["parent"] = self.key(parent)
        return {"addSubIssue": {"issue": {"id": issueId}}}

    def op_RemoveSubIssue(self, issueId, subIssueId):
        parent, child = self.node(issueId), self.node(subIssueId)
        parent["children"].remove(self.key(child))
        child["parent"] = None
        return {"removeSubIssue": {"issue": {"id": issueId}}}

    def op_AddBlockedBy(self, issueId, blockingIssueId):
        self.node(issueId)["blockedBy"].append(self.key(self.node(blockingIssueId)))
        return {"addBlockedBy": {"clientMutationId": None}}

    def op_RemoveBlockedBy(self, issueId, blockingIssueId):
        self.node(issueId)["blockedBy"].remove(self.key(self.node(blockingIssueId)))
        return {"removeBlockedBy": {"clientMutationId": None}}

    def op_AddRelatesTo(self, issueId, relatedIssueId):
        one, other = self.node(issueId), self.node(relatedIssueId)
        one["relatesTo"].append(self.key(other))
        other["relatesTo"].append(self.key(one))
        return {"addRelatesTo": {"clientMutationId": None}}

    def op_RemoveRelatesTo(self, issueId, relatedIssueId):
        one, other = self.node(issueId), self.node(relatedIssueId)
        one["relatesTo"].remove(self.key(other))
        other["relatesTo"].remove(self.key(one))
        return {"removeRelatesTo": {"clientMutationId": None}}

    def op_UnmarkDuplicate(self, duplicateId, canonicalId):
        self.node(duplicateId)["duplicateOf"] = None
        return {"unmarkIssueAsDuplicate": {"clientMutationId": None}}

    def op_AddComment(self, subjectId, body):
        raw = self.node(subjectId)
        raw.setdefault("comments", []).append(body)
        self.touch(raw)
        return {"addComment": {"commentEdge": {"node": {"id": f"C{len(raw['comments'])}", "url": "", "body": body}}}}

    def op_CreateLabel(self, repositoryId, name, color):
        self.labels.add(name)
        return {"createLabel": {"label": {"id": f"L-{name}"}}}

    def op_AddLabels(self, labelableId, labelIds):
        raw = self.node(labelableId)
        raw["labels"] += [ident[2:] for ident in labelIds if ident[2:] not in raw["labels"]]
        return {"addLabelsToLabelable": {"clientMutationId": None}}

    def op_RemoveLabels(self, labelableId, labelIds):
        raw = self.node(labelableId)
        raw["labels"] = [name for name in raw["labels"] if f"L-{name}" not in labelIds]
        return {"removeLabelsFromLabelable": {"clientMutationId": None}}

    def op_UpdateField(self, fieldId, singleSelectOptions):
        field = next(f for p in self.projects.values() for f in p["fields"]["nodes"] if f["id"] == fieldId)
        known = {option["id"]: option["name"] for option in field["options"]}
        assert all(option.get("id") in known for option in singleSelectOptions if "id" in option)
        # Cards hold option IDs on GitHub; this fake holds names, so a rename carries them over.
        renamed = {known[o["id"]]: o["name"] for o in singleSelectOptions if o.get("id") and known[o["id"]] != o["name"]}
        for raw in self.issues.values():
            key = field["name"].lower()
            if raw.get(key) in renamed:
                raw[key] = renamed[raw[key]]
        field["options"] = [{"id": option.get("id") or f"{fieldId}-new-{index}", "name": option["name"]}
                            for index, option in enumerate(singleSelectOptions)]
        return {"updateProjectV2Field": {"clientMutationId": None}}

    def op_CreateField(self, projectId, dataType, name, singleSelectOptions):
        board = next(p for p in self.projects.values() if p["id"] == projectId)
        board["fields"]["nodes"].append(field(f"F-{name.lower()}", name, [o["name"] for o in singleSelectOptions]))
        board["fields"]["totalCount"] += 1
        return {"createProjectV2Field": {"clientMutationId": None}}

    def op_Drafts(self, project, after):
        nodes = [{"id": draft["item"], "type": "DRAFT_ISSUE", "content": {"title": draft["title"], "body": ""}}
                 for draft in self.draft_items]
        nodes.append({"id": "I-2-1", "type": "ISSUE", "content": {}})
        return {"node": {"items": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}}

    def op_ConvertDraft(self, itemId, repositoryId):
        draft = next(draft for draft in self.draft_items if draft["item"] == itemId)
        self.draft_items.remove(draft)
        number = max([n for (repo, n) in self.issues if repo == REPO] + [0]) + 1
        self.issues[(REPO, number)] = issue(number, title=draft["title"], status=draft["status"])
        return {"convertProjectV2DraftIssueItemToIssue": {"item": {"id": itemId, "content": {"number": number}}}}


def writable(issues=(), **options):
    client = WritableGitHub(issues, **options)
    tracker = GitHubAdapter(client.url, "token", Binding("github", "https://api.github.com", "octo/2"),
                            client=client, repository=REPO)
    tracker.sleep = lambda seconds: None
    return tracker, client
