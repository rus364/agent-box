"""Local fast-forward landing with Git and tracker state as the authorities."""
from __future__ import annotations

import shlex
import subprocess

from . import git_workflow as gw
from .branch_cleanup import after_done
from .errors import AgentBoxError
from .tracker.core import blocking_reasons, completion_reasons
from .workflow_state import lock, managed_storage_key


def _constraints(adapter, task):
    from .workflow import tree

    tasks = tree(adapter, task)
    reasons = completion_reasons(task, tasks, str(adapter.identity()["id"]), states=("In review",))
    reasons += blocking_reasons(task, adapter.get, known=tasks)
    return reasons, tasks


def _publish(root, task, base, task_head, reviewed_fork, url, *, task_branch=None, expected_base=None, unchanged=False):
    if url is None:
        return {"status": "disabled", "pushed": False}
    try:
        return {"status": "published", **gw.push_local_base(
            root, base, task_head, reviewed_fork=reviewed_fork, expected_url=url,
            task_branch=task_branch, expected_base_head=expected_base)}
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        progress = "Local base was left unchanged" if unchanged else "Local merge succeeded"
        raise AgentBoxError(
            f"{progress}, but base publication failed: {exc}. "
            f"Task remains In review; preserve its branch and run workflow land {task.id} merge "
            "again after resolving the publication failure") from None


def _catch_up_hint(occupant, base, head, task):
    return (f"Once the checkout is clean and still on {base}, run git -C {shlex.quote(str(occupant))} "
            f"merge --ff-only --no-overwrite-ignore {head}, "
            f"then agent-box workflow land {shlex.quote(str(task.id))} cleanup.")


def operate(args, root, config, adapter, task, *, before_cleanup=None):
    """Consume the fresh task while workflow.landing owns the acceptance locks."""
    if args.command == "pr":
        raise AgentBoxError("Pull requests are unavailable in local merge mode")
    method = getattr(args, "method", None)
    if method not in (None, "merge"):
        raise AgentBoxError("Local landing only fast-forwards. Omit --method or pass --method merge")
    with gw.offline_reads(args.action == "inspect"):
        result = _operate(args, root, config, adapter, task, before_cleanup=before_cleanup)
    if method == "merge":
        result.setdefault("warnings", []).append("Local mode always fast-forwards, including with --method merge")
    return result


def _operate(args, root, config, adapter, task, *, before_cleanup=None):
    from .workflow import (acceptance_reasons, configuration_summary, last_validation, managed_checkout_of, review_changes, diff_stats,
                           evidence, integrated_local_evidence, read_evidence,
                           review_reasons, resolve, scope_fingerprint)

    # The reviewed scope binds commits. Two branches may share that fork,
    # so discovery alone cannot authorize updating a newly selected ref.
    parent, info, _, _ = resolve(root, adapter, task, config=config, require_recorded_base=True)
    if task.id != parent.id:
        raise AgentBoxError("Land the parent task after all subtasks are integrated")
    branch, base = info["branch"], info["base"]
    current = gw.current_branch(root)
    gw.require_clean(root)
    managed = managed_storage_key(root) is not None
    if branch == base:
        raise AgentBoxError("Task branch cannot be the base branch")
    base_head = gw.local_branch_head(root, base, required=False)
    if base_head is None:
        raise AgentBoxError(gw.missing_local_base(base))
    task_head = gw.local_branch_head(root, branch)
    review = config.workflow.review
    staged = review.final_review and review.policy != "off"
    # Merging is one idempotent step: an accepted head the base already contains
    # skips it and the run continues with publication, Done and cleanup.
    integrated = gw._is_ancestor(root, task_head, base_head)
    if not integrated and current != branch:
        raise AgentBoxError(f"{gw.task_branch_hint(root, branch)} before local landing")
    if integrated and current not in (branch, base):
        raise AgentBoxError(f"{gw.task_branch_hint(root, branch)} before completing the merged parent")
    # The local tip decides whether the ref can advance. Publication without
    # that update stays bound to the fork that was actually reviewed.
    change = gw.base_change(root, branch, base, task_head, base_head, task.id, worktree=managed_checkout_of(root, branch),
                            command=last_validation(root, task))
    diverged = change is not None and change["status"] == "diverged"
    saved = read_evidence(root, task)
    recorded_fork = saved.get("base_head")
    publish_diverged = (diverged and config.workflow.auto_push and isinstance(recorded_fork, str)
                        and recorded_fork != task_head and gw._is_ancestor(root, recorded_fork, task_head))
    if diverged and not publish_diverged and args.action != "inspect":
        raise AgentBoxError("Cannot merge locally. " + change["message"])
    if integrated:
        fork = None
        if staged:
            saved = integrated_local_evidence(root, task, base, task_head, saved)
    elif publish_diverged:
        fork = recorded_fork
    else:
        # A fast-forward can start only at the exact destination we inspected.
        fork = base_head
        saved = evidence(root, task, scope_fingerprint(task_head, fork), previous=saved)
    reasons, tasks = _constraints(adapter, task)
    try:
        changes = review_changes(root, config, task, tasks, saved, head=task_head, fork=fork)
        reasons += acceptance_reasons(root, review, tasks, {**saved, **changes}, task_head, fork,
                                      task_id=task.id)
        if args.action == "inspect":
            diff_base = fork if publish_diverged else base_head
            files, lines = (diff_stats(root, None, review, span=f"{diff_base}...{task_head}")
                            if gw._merge_base(root, task_head, diff_base) else ([], 0))
            statistics = {"files": len(files), "lines": lines, "reasons": review_reasons(review, tasks, files, lines),
                          "verdict": saved.get("review", {}).get("verdict"), "delta": changes.get("delta_review"),
                          "carried": changes.get("carried")}
    except gw.MissingGitObject as exc:
        if args.action != "inspect":
            raise
        reasons.append(str(exc))
        statistics = {"files": None, "lines": None, "reasons": [str(exc)], "verdict": None, "delta": None}
    if diverged and (reasons or args.action == "inspect"):
        reasons.insert(0, change["message"])
    if args.action == "inspect":
        warning = gw.tracking_base_warning(root, base)
        warnings = [warning] if warning else []
        if publish_diverged:
            warnings.append("Publication alone can still land this head if live origin points to "
                            f"the reviewed fork {fork[:12]} or contains the accepted head {task_head[:12]}.")
        return {"task": task.id, "branch": branch, "base": base,
                "head": task_head, "base_head": base_head,
                "integrated": integrated, "base_change": change, "blockers": reasons,
                "warnings": warnings,
                "configuration": configuration_summary(config, root), "scope": saved.get("scope"),
                "review": statistics, "max_rounds": review.max_rounds}
    if reasons:
        raise AgentBoxError("Cannot merge locally: " + "; ".join(reasons))
    reviewed_fork = saved.get("base_head") if staged or publish_diverged else None
    url = published_head = tracking = None
    if config.workflow.auto_push:
        try:
            url, published_head, tracking = gw.preflight_local_publication(
                root, base, task_head, reviewed_fork=reviewed_fork, integrated=integrated)
        except AgentBoxError as exc:
            if publish_diverged:
                raise AgentBoxError(f"{exc} {change['message']}") from None
            raise
    main, worktrees = gw.worktree_inventory(root)
    if not integrated and (publish_diverged or published_head is not None):
        occupant, _ = gw.task_worktree(base, main, worktrees)
    else:
        occupant, operation = gw.branch_occupant(root, base, main, worktrees)
        if operation and not integrated:
            raise gw.busy_worktree(occupant, operation)
    separate_checkout = current == branch and (root != main or occupant is not None and occupant != root)
    stay_on_task = managed or separate_checkout or publish_diverged
    if (gw.local_branch_head(root, branch) != task_head
            or stay_on_task and gw.current_branch(root) != branch):
        raise AgentBoxError("Task branch moved after acceptance was checked; inspect it again")
    warning = None
    if not integrated and (publish_diverged or published_head is not None):
        location = f" at {occupant}" if occupant is not None else ""
        relation = "has diverged from" if diverged else "is behind"
        warning = (f"Local base {base}{location} {relation} the published head {task_head[:12]}. "
                   + (_catch_up_hint(occupant, base, task_head, task) if occupant is not None and not diverged
                      else "Run git fetch origin first. Reconcile the local base with origin before using it."))
    elif not integrated:
        if occupant is None:
            gw.advance_local_base(root, base, task_head, base_head)
        else:
            gw.require_worktree_access(occupant)
            with lock(occupant, "work", operation="land merge", work_task=task.id):
                dirty = gw.fast_forward_worktree(root, occupant, base, task_head, base_head,
                                                 allow_dirty=url is not None)
            if dirty:
                warning = (f"Local base {base} at {occupant} is behind the published head {task_head[:12]}. {dirty} "
                           + _catch_up_hint(occupant, base, task_head, task))
    if published_head is None and not stay_on_task and current != base:
        # The base may track a path the task branch ignores; keep the user's copy.
        gw.git(root, "switch", "--no-overwrite-ignore", base)
    if (gw.local_branch_head(root, branch) != task_head
            or stay_on_task and gw.current_branch(root) != branch):
        raise AgentBoxError("Task branch moved during local merge; inspect it before completion")
    if gw.local_branch_head(root, base) != (base_head if integrated or warning else task_head):
        raise AgentBoxError("Local base moved during local landing; inspect it before completion")
    if published_head is not None:
        publication = {"status": "published", "pushed": False, "head": published_head,
                       "tracking": gw._sync_tracking(root, base, url, published_head, tracking)}
    else:
        publication = _publish(root, task, base, task_head, reviewed_fork, url,
                               task_branch=branch if stay_on_task else None,
                               expected_base=base_head if integrated or warning else None, unchanged=bool(warning))
    adapter.set_state(task, "Done")
    result = {"task": task.id, "state": "Done", "integrated_head": task_head,
              "merge": {"base": base, "head": task_head}, "publication": publication}
    if warning:
        result["warnings"] = [warning]
    return after_done(result, root, config, task, adapter, before_cleanup=before_cleanup,
                      branch=branch, base=base, expected_head=task_head)
