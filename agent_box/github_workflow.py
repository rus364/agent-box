"""GitHub PR primitives; ab-land owns the bounded, sequential fix conversation."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from urllib.parse import quote

from .errors import AgentBoxError
from .tracker.core import completion_reasons, blocking_reasons
from . import git_workflow as gw
from .branch_cleanup import _merged_head, after_done, merged_identity


class GitHubRefusal(AgentBoxError):
    """Only a definite refusal makes a paid request safe to repeat."""


def gh(root, *args, json_output=False, stdin=None):
    try:
        result = subprocess.run(["gh", *map(str, args)], cwd=root, capture_output=True,
                                input=stdin, encoding="utf-8", timeout=90)
    except subprocess.TimeoutExpired:
        raise AgentBoxError("GitHub CLI timed out") from None
    except OSError as exc:
        # A pipe error after launch cannot rule out a successful POST.
        if exc.filename is not None or isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError)):
            raise GitHubRefusal("GitHub CLI unavailable") from None
        raise AgentBoxError("GitHub CLI communication failed") from None
    if result.returncode:
        status = re.search(r"\bHTTP ([0-9]{3})\b", result.stderr)
        error = GitHubRefusal if status and status[1].startswith("4") else AgentBoxError
        raise error("GitHub command failed: " + result.stderr.strip()[:1500])
    if json_output:
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise AgentBoxError("GitHub returned malformed JSON") from None
    return result.stdout.strip()


def find_pr(root, repo, branch, base):
    """The PR is whatever GitHub has for this head and base, not a saved number.

    Storing the number in the tracker made a comment authoritative over GitHub;
    asking GitHub cannot go stale, and an ambiguous answer stops the operation
    rather than picking one.
    """
    match = matching_pr(root, repo, branch, base)
    return match["number"] if match else None


def pr_history(root, repo, branch, base, *, include_body=False):
    """Namespace cleanup and full head listings need proof beyond a bounded CLI result."""
    owner, name = repo.split("/")
    query = """query($owner:String!,$name:String!,$base:String!,$head:String,$body:Boolean!,$endCursor:String) {
      repository(owner:$owner,name:$name) {
        pullRequests(first:100,after:$endCursor,baseRefName:$base,headRefName:$head,states:[OPEN,MERGED]) {
          nodes { number state headRefName headRefOid url @include(if:$body) body @include(if:$body) }
          pageInfo { hasNextPage endCursor }
        }
      }
    }"""
    head_filter = ("-f", "head=" + branch) if branch else ()
    pages = gh(root, "api", "graphql", "--paginate", "--slurp", "-f", "query=" + query,
               "-f", "owner=" + owner, "-f", "name=" + name, "-f", "base=" + base,
               "-F", "body=true" if include_body else "body=false", *head_filter, json_output=True)
    if not pages:
        raise AgentBoxError("GitHub returned no PR history pages")
    rows = []
    for index, page in enumerate(pages):
        if page.get("errors"):
            raise AgentBoxError("GitHub could not read the complete PR history")
        connection = page["data"]["repository"]["pullRequests"]
        if connection["pageInfo"]["hasNextPage"] != (index + 1 < len(pages)):
            raise AgentBoxError("GitHub returned incomplete PR history")
        rows.extend(connection["nodes"])
    return rows


def matching_pr(root, repo, branch, base, *, include_body=False):
    fields = "number,state,headRefOid,url,body" if include_body else "number,state,headRefOid"
    limit = 100
    rows = gh(root, "pr", "list", "--repo", repo, "--head", branch, "--base", base,
              "--state", "all", "--limit", str(limit), "--json", fields, json_output=True)
    if len(rows) >= limit:
        rows = pr_history(root, repo, branch, base, include_body=include_body)
    for state in ("OPEN", "MERGED"):
        matches = [row for row in rows if row["state"] == state]
        if state == "MERGED" and len(matches) > 1 and (head := gw.local_branch_head(root, branch, required=False)):
            # A reused branch keeps its history. Only the merge of this head can complete it;
            # without one the latest merge explains what landed.
            matches = ([row for row in matches if row["headRefOid"] == head]
                       or [max(matches, key=lambda row: row["number"])])
        if len(matches) > 1:
            raise AgentBoxError(f"Several pull requests match {branch}; select the intended PR explicitly")
        if matches:
            return matches[0]
    return None


def view(root, repo, reference):
    return gh(root, "pr", "view", reference, "--repo", repo, "--json",
              "number,url,state,isDraft,headRefName,headRefOid,baseRefName,mergeStateStatus,mergeable,reviewDecision,statusCheckRollup,mergeCommit,mergedAt", json_output=True)


def merged_task_head(root, task):
    """Recover the merged source even if the task branch was released."""
    branch = gw.task_branch(root, task)
    base = gw.default_base(root)
    if not branch:
        return _merged_head(root, gw.push_destination(root), None, base, prefix=gw.branch_prefix(task.id))
    repo = gw.github_origin(root)
    number = find_pr(root, repo, branch, base)
    if number is not None:
        return merged_identity(view(root, repo, number), branch, base)
    return None


def threads(root, repo, number):
    owner, name = repo.split("/")
    query = """query($owner:String!,$name:String!,$number:Int!,$endCursor:String) {
      repository(owner:$owner,name:$name) { pullRequest(number:$number) {
        reviewThreads(first:100,after:$endCursor) { nodes { id isResolved isOutdated path line
          comments(first:100) { nodes { id body url author { login } commit { oid } } pageInfo { hasNextPage } }
        } pageInfo { hasNextPage endCursor } }
      } }
    }"""
    pages = gh(root, "api", "graphql", "--paginate", "--slurp", "-f", "query=" + query,
               "-f", "owner=" + owner, "-f", "name=" + name, "-F", f"number={number}", json_output=True)
    result = []
    for page in pages:
        if page.get("errors"):
            raise AgentBoxError("GitHub could not read complete PR review threads")
        for thread in page["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
            if thread["comments"]["pageInfo"]["hasNextPage"]:
                raise AgentBoxError("A review thread exceeds 100 comments; inspect it explicitly before landing")
            result.append(thread)
    return result


def blockers(pr, review_threads):
    """Whether GitHub itself is ready to merge; acceptance of the head is separate."""
    reasons = []
    if pr["state"] != "OPEN" or pr["isDraft"]:
        reasons.append("PR must be open and ready for review")
    if pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] not in ("CLEAN", "HAS_HOOKS"):
        reasons.append("GitHub merge readiness is not confirmed")
    if pr.get("reviewDecision") in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        reasons.append("GitHub review requirements are not satisfied")
    for check in pr.get("statusCheckRollup") or []:
        if check.get("__typename") == "StatusContext":
            passed = check.get("state") == "SUCCESS"
        else:
            passed = check.get("status") == "COMPLETED" and check.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED")
        if not passed:
            reasons.append("CI pending or failed: " + (check.get("name") or check.get("context") or "unknown check"))
    if any(not thread["isResolved"] for thread in review_threads):
        reasons.append("Unresolved review threads remain")
    return reasons


def acceptance_blockers(root, config, tasks, pr, saved, base, *, approved, integrated=False):
    """Why this head is not accepted yet; a confirmed merge is not acceptance of what it merged.

    The review policy decides here exactly as it does in local landing: a cloud
    verdict read back from the pull request is recorded like any other verdict,
    so a human approval on GitHub is the only acceptance that is special to this
    mode.
    """
    from .workflow import diff_stats, review_blockers

    review = config.workflow.review
    reasons = []
    # GitHub approval names a head but has no evidence of the reviewed fork.
    if review.final_review and review.policy != "off":
        approved = False
    if not github_approval_matches(pr, saved, approved):
        span = None
        head, fork = saved.get("head"), saved.get("base_head")
        if head and fork and (review.final_review and review.policy != "off" or pr["state"] == "MERGED"):
            span = f"{fork}..{head}"
            integrated = fork == head
        files, lines = diff_stats(root, base, review, span=span)
        reasons = review_blockers(review, tasks, files, lines, saved, integrated=integrated)
        if reasons and approved:
            reasons.append("Merged GitHub approval needs a matching pre-merge scope snapshot; "
                           "otherwise accept this head again before completing it")
    if saved.get("validation", {}).get("exit") != 0:
        reasons.append("Local validation for the current scope is missing")
    return reasons


def human_approval(root, repo, pr):
    """An approval GitHub attributes to a person and to exactly this head.

    The reviews REST endpoint is read instead of the pull request's own
    `latestReviews`, which carries neither fact: its `commit.oid` is empty for
    every review, and its author login does not say whether the account is an
    app. A bot's approval is not acceptance here, or the cloud reviewer could
    accept the work it was asked to judge by pressing a button instead of
    answering. A later review by the same person supersedes an earlier one.
    """
    from .github_review import paginate

    verdicts = {}
    for review in paginate(root, repo, f"pulls/{pr['number']}/reviews?per_page=100"):
        user = review.get("user") or {}
        if user.get("type") == "Bot" or review.get("commit_id") != pr["headRefOid"]:
            continue
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            verdicts[user.get("login")] = review["state"]
    return "APPROVED" in verdicts.values()


def approval_scope(pr, fingerprint):
    return {"scope": fingerprint, "head": pr["headRefOid"], "url": pr["url"],
            "branch": pr["headRefName"], "base": pr["baseRefName"]}


def github_approval_matches(pr, saved, approved):
    if not approved:
        return False
    # A merged PR needs the scope captured when the approval was observed.
    return pr["state"] != "MERGED" or bool(saved.get("scope")) and (
        saved.get("github_approval") == approval_scope(pr, saved["scope"]))


def pr_fork(root, repo, pr):
    """The destination history of a merged PR comes from its merge result."""
    target = pr["baseRefName"]
    if pr["state"] == "MERGED":
        target = gh(root, "api", f"repos/{repo}/git/commits/{pr['mergeCommit']['oid']}",
                    "--jq", ".parents[0].sha")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", target or ""):
            raise AgentBoxError("GitHub did not report the destination parent of the merge result")
    fork = gh(root, "api", f"repos/{repo}/compare/{quote(target, safe='')}...{pr['headRefOid']}?per_page=1",
              "--jq", ".merge_base_commit.sha")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fork or ""):
        raise AgentBoxError("GitHub did not report the pull request's merge base")
    return fork


def fork_mismatch(pr):
    scope = "merged PR" if pr["state"] == "MERGED" else "current PR"
    return (f"GitHub's {scope} merge base differs from the locally validated scope. "
            "Align the local base with GitHub, then validate and review the current scope as required.")


def staged_fork_blockers(root, repo, pr, review, saved):
    fork = saved.get("base_head")
    if review.final_review and review.policy != "off" and fork and pr_fork(root, repo, pr) != fork:
        return [fork_mismatch(pr)]
    return []


def completed_pr_fork(root, info, head, *, required=True, saved=None):
    try:
        repo = gw.github_origin(root)
    except AgentBoxError:
        if required:
            raise
        # Local acceptance is available even outside a GitHub repository.
        return None
    number = find_pr(root, repo, info["branch"], info["base"])
    if number:
        pr = view(root, repo, number)
        if pr["state"] == "MERGED" and pr["headRefOid"] == head:
            merged_identity(pr, info["branch"], info["base"], head)
            fork = pr_fork(root, repo, pr)
            approved = bool(saved and saved.get("base_head") == fork and saved.get("github_approval")
                            and github_approval_matches(pr, saved, human_approval(root, repo, pr)))
            return fork, approved
    return None


def merged_review_evidence(root, task, review, current, repo, pr, *, retry=False):
    from .workflow import evidence, read_evidence, scope_fingerprint

    staged = review.final_review and review.policy != "off"
    if not staged and (not retry or current.get("validation", {}).get("exit") == 0):
        return current, []
    previous = read_evidence(root, task)
    head = pr["headRefOid"]
    if not staged and (previous.get("head") != head or previous.get("base_head") == head
                       or current["scope"] == previous.get("scope")):
        return current, []
    fork = pr_fork(root, repo, pr)
    fingerprint = scope_fingerprint(head, fork)
    saved = evidence(root, task, fingerprint, previous=previous)
    reasons = ([fork_mismatch(pr)] if previous.get("head") == head and previous.get("scope") != fingerprint
               and previous.get("validation", {}).get("exit") == 0 else [])
    return {**saved, "head": head, "base_head": fork}, reasons


def operate(args, root, config, adapter, task, *, reserved_base=None, before_cleanup=None):
    """Consume the fresh task while workflow.landing owns the acceptance locks."""
    from .workflow import evidence, resolve, scope, tree

    parent, info, _, _ = resolve(root, adapter, task)
    if reserved_base is not None and info["base"] != reserved_base:
        raise AgentBoxError("The integration target changed; inspect origin and retry")
    tasks, saved = [], {}
    if args.command == "pr":
        tasks = tree(adapter, task)
        saved = evidence(root, task, scope(root, info["base"]), info["base"])
    return _operate(args, root, config, adapter, task, parent, info, saved, tasks, before_cleanup=before_cleanup)


def _landing_tasks(root, adapter, task_id, info, *, states=("In review",)):
    from .workflow import tree

    # Tracker responses are snapshots: traversing an old root misses changed
    # completion state and newly attached children even if descendants are reread.
    task = adapter.get(task_id)
    tasks = tree(adapter, task)
    reasons = completion_reasons(task, tasks, str(adapter.identity()["id"]), states=states)
    reasons += blocking_reasons(task, adapter.get, known=tasks)
    if task.parent or gw.current_branch(root) != info["branch"]:
        raise AgentBoxError("Current parent branch identity differs from the landing request")
    return task, tasks, reasons


def _current_head(root, pr):
    if pr["headRefOid"] != gw.head_sha(root):
        raise AgentBoxError("Local and remote parent heads differ; the current work is not merged")


#: GitHub's closing keywords: in a PR into the default branch they link an issue, which
#: moves its card back to In progress. Automatic closure on merge can preempt
#: workflow land verifying the merge and recording Done.
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s+"
                     r"(?P<issue>[\w.-]+/[\w.-]+#\d+|#\d+|https?://\S+/issues/\d+)", re.IGNORECASE)


def prepare_body(adapter, body):
    """Only GitHub Projects needs to prevent a PR from closing tracker issues."""
    from .tracker.github import GitHubAdapter
    if not isinstance(adapter, GitHubAdapter):
        return None, []

    changes = []

    def reference(match):
        replacement = "Refs " + match["issue"]
        changes.append({"from": match[0], "to": replacement})
        return replacement

    return CLOSING.sub(reference, body() if callable(body) else body or ""), changes


def _operate(args, root, config, adapter, task, parent, info, saved, tasks, *, before_cleanup=None):
    from .workflow import (review_changes, evidence, final_review_status, integrated_parent,
                           review_route, save_evidence, scope)
    from .workflow_state import managed_storage_key
    if not (config.credentials.github.token or config.credentials.github.config):
        raise AgentBoxError("Enable the GitHub integration in agent-box config before workflow GitHub actions")
    if task.id != parent.id:
        raise AgentBoxError("Create and land one PR for the parent task")
    review = config.workflow.review
    staged = review.final_review and review.policy != "off"
    if gw.current_branch(root) != info["branch"]:
        raise AgentBoxError(f"{gw.task_branch_hint(root, info['branch'])} before PR operations")
    repo = gw.github_origin(root)
    if args.command == "pr":
        existing = matching_pr(root, repo, info["branch"], info["base"], include_body=True)
        if existing and existing["state"] == "MERGED":
            pr = view(root, repo, existing["number"])
            merged_identity(pr, info["branch"], info["base"])
            if pr["headRefOid"] == gw.head_sha(root):
                return {**pr, "next_step": f"Already merged. Reconcile with agent-box workflow land {task.id} merge"}
            # A reused branch: the old merge does not hold this head, which needs its own PR.
            existing = None
        if task.state != "In review" or saved.get("validation", {}).get("exit") != 0:
            raise AgentBoxError("Finish parent acceptance and validation before opening a PR")
        if any(child.state != "Done" for child in tasks if child.id != task.id):
            raise AgentBoxError("All subtasks must be integrated before opening the parent PR")
        # A reused PR keeps its own body, so that is the body a merge would act on.
        if existing:
            _, refused = prepare_body(adapter, existing.get("body"))
            if refused:
                edit = shlex.join(["gh", "pr", "edit", str(existing["number"]), "--repo", repo, "--body-file", "-"])
                fixes = ", ".join(f"{item['from']} → {item['to']}" for item in refused)
                raise AgentBoxError(f"PR {existing['url']} would close issues on merge ({fixes}). "
                                    f"Pipe the complete corrected body to {edit}")
        else:
            body, changes = prepare_body(adapter, lambda: Path(args.body_file).read_bytes().decode("utf-8"))
        accepted_head = saved.get("head")
        if accepted_head and (gw.current_branch(root) != info["branch"] or gw.head_sha(root) != accepted_head):
            raise AgentBoxError("Parent checkout changed during PR lookup; inspect it again")
        if managed_storage_key(root) is not None:
            if not accepted_head:
                raise AgentBoxError("Validation does not name the accepted head; validate again before opening a PR")
            gw.push_parent(root, info["branch"], info["base"], accepted_head=accepted_head)
        else:
            gw.push_parent(root, info["branch"], info["base"])
        if accepted_head and (gw.current_branch(root) != info["branch"] or gw.head_sha(root) != accepted_head):
            raise AgentBoxError("Parent checkout changed during publication; inspect it again")
        if not existing:
            command = ["pr", "create", "--repo", repo, "--base", info["base"], "--head", info["branch"],
                       "--title", args.title, "--body-file", "-" if body is not None else str(Path(args.body_file).resolve())]
            if args.draft:
                command.append("--draft")
            gh(root, *command, stdin=body)
        result = view(root, repo, info["branch"])
        if not existing and changes:
            result["body_rewrites"] = changes
        return result
    number = find_pr(root, repo, info["branch"], info["base"])
    if not number:
        raise AgentBoxError(f"GitHub has no pull request for {info['branch']} into {info['base']}; run ab-pr")
    pr = view(root, repo, number)
    if pr["headRefName"] != info["branch"] or pr["baseRefName"] != info["base"]:
        raise AgentBoxError("PR branch identity differs from the tracked parent")
    if pr["state"] == "MERGED":
        if pr["state"] != "MERGED" or not pr.get("mergedAt") or not pr.get("mergeCommit"):
            raise AgentBoxError("GitHub has not confirmed an actual merge")
        # A reused branch keeps matching an old merged PR by head and base, so
        # completion asks what was merged, not merely that something once was.
        # Squash and rebase merges rewrite the commit, leaving head equality as
        # the only honest test that this branch is what landed.
        if pr["headRefOid"] != gw.head_sha(root):
            raise AgentBoxError(
                f"PR #{pr['number']} merged {pr['headRefOid'][:12]}, but {info['branch']} is now at "
                f"{(gw.head_sha(root) or '')[:12]}; the current work is not merged")
        # This checkout is not the only one that can push the task branch, and it
        # may not have fetched since another machine did, so origin is asked live
        # rather than through a remote-tracking ref that predates the push. A
        # branch origin no longer has is the normal case, not a problem: GitHub
        # deletes the head branch on merge when the repository asks it to, and a
        # repeated merge exists precisely for the run that failed after that merge.
        # Being unable to read origin at all still refuses, because then nothing
        # rules out a branch that moved on.
        remote_head = gw.remote_branch_head(root, info["branch"])
        if remote_head is not None and remote_head != pr["headRefOid"]:
            raise AgentBoxError(
                f"origin/{info['branch']} is at {remote_head[:12]}, not the merged "
                f"{pr['headRefOid'][:12]}; another checkout advanced the branch, so reconcile them first")
        merged_identity(pr, info["branch"], info["base"])
        task, tasks, reasons = _landing_tasks(root, adapter, task.id, info, states=("In review", "Done"))
        saved, changes = {}, {}
        if task.state != "Done":
            # A merged PR proves integration, not acceptance of the merged head.
            saved = evidence(root, task, scope(root, info["base"]), info["base"])
            saved, fork_reasons = merged_review_evidence(root, task, config.workflow.review, saved, repo, pr,
                                                          retry=True)
            changes = review_changes(root, config, task, tasks, saved)
            approved = not staged and human_approval(root, repo, pr)
            reasons += acceptance_blockers(
                root, config, tasks, pr, {**saved, **changes},
                info["base"], approved=approved,
                integrated=integrated_parent(root, task, parent, info["base"]))
            reasons += fork_reasons
        _current_head(root, pr)
        if args.action == "inspect":
            final = final_review_status(config.workflow.review, {**saved, **changes})
            # Inspection reports what is left; completing what GitHub merged, and
            # releasing the branches it used, is the work of `land PARENT merge`.
            return {"pr": pr, "threads": [], "comments": [], "blockers": reasons, "state": task.state,
                    "merge": pr["mergeCommit"],
                    "review": {"verdict": saved.get("review", {}).get("verdict"),
                               "delta": changes.get("delta_review"), "carried": changes.get("carried"),
                               "route": review_route(config, task, parent, final, merged_recovery=staged)},
                    "max_rounds": config.workflow.review.max_rounds,
                    "wait_seconds": config.workflow.review.wait_seconds}
        gw.require_clean(root)
        if reasons:
            raise AgentBoxError("Cannot complete merged task: " + "; ".join(reasons))
        if task.state != "Done":
            adapter.set_state(task, "Done")
        return after_done({"task": task.id, "state": "Done", "integrated_head": pr["headRefOid"],
                           "merge": pr["mergeCommit"], "url": pr["url"]},
                          root, config, task, adapter, branch=info["branch"], base=info["base"],
                          expected_head=pr["headRefOid"], before_cleanup=before_cleanup)
    feedback = threads(root, repo, pr["number"])
    if args.action == "inspect":
        comments = gh(root, "api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr['number']}/comments", json_output=True)
    # Acceptance belongs after network feedback, immediately before the action.
    task, tasks, reasons = _landing_tasks(root, adapter, task.id, info)
    saved = evidence(root, task, scope(root, info["base"]), info["base"])
    _current_head(root, pr)
    changes = review_changes(root, config, task, tasks, saved)
    approved = not staged and human_approval(root, repo, pr)
    reasons += blockers(pr, feedback) + acceptance_blockers(
        root, config, tasks, pr, {**saved, **changes}, info["base"], approved=approved,
        integrated=integrated_parent(root, task, parent, info["base"]))
    final = final_review_status(config.workflow.review, {**saved, **changes})
    reasons += staged_fork_blockers(root, repo, pr, config.workflow.review, saved)
    if args.action == "inspect":
        return {"pr": pr, "threads": feedback, "comments": [c for page in comments for c in page],
                "blockers": reasons,
                "review": {"verdict": saved.get("review", {}).get("verdict"),
                           "delta": changes.get("delta_review"), "carried": changes.get("carried"),
                           "route": review_route(config, task, parent, final)},
                "max_rounds": config.workflow.review.max_rounds,
                "wait_seconds": config.workflow.review.wait_seconds}
    if reasons:
        raise AgentBoxError("Cannot merge: " + "; ".join(reasons))
    if approved:
        saved["github_approval"] = approval_scope(pr, saved["scope"])
        save_evidence(root, task, saved)
    # GitHub pins only the PR head. Recheck the destination fork after it merges.
    gh(root, "pr", "merge", pr["number"], "--repo", repo, "--" + (args.method or "squash"),
       "--match-head-commit", pr["headRefOid"])
    merged = view(root, repo, pr["number"])
    if merged["state"] != "MERGED":
        return {"state": merged["state"], "next": "Wait for GitHub merge queue; do not mark the task Done"}
    merged_identity(merged, info["branch"], info["base"], pr["headRefOid"])
    # GitHub can merge the accepted head while local work or tracker acceptance
    # advances during the request. That successful merge cannot finish new work.
    task, tasks, reasons = _landing_tasks(root, adapter, task.id, info)
    current = evidence(root, task, scope(root, info["base"]), info["base"])
    current, fork_reasons = merged_review_evidence(root, task, config.workflow.review, current, repo, merged)
    _current_head(root, merged)
    if current["scope"] != saved["scope"]:
        reasons.append("Code changed during merge; validate and review the current head")
    reasons += blockers(pr, feedback) + acceptance_blockers(
        root, config, tasks, merged,
        {**current, **review_changes(root, config, task, tasks, current)},
        info["base"], approved=approved,
        integrated=integrated_parent(root, task, parent, info["base"]))
    reasons += fork_reasons
    if reasons:
        raise AgentBoxError("Cannot complete merged task: " + "; ".join(reasons))
    adapter.set_state(task, "Done")
    return after_done({"task": task.id, "state": "Done", "integrated_head": merged["headRefOid"],
                       "url": merged["url"], "merge": merged["mergeCommit"]},
                      root, config, task, adapter, branch=info["branch"], base=info["base"],
                      expected_head=merged["headRefOid"], before_cleanup=before_cleanup)
