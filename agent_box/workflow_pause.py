"""Preserve unfinished work without inventing a second task lifecycle."""
from __future__ import annotations

import subprocess

from . import git_workflow as gw
from .branch_cleanup import _remote_refs
from .errors import AgentBoxError
from .tracker.core import blocking_reasons, root_task
from .repo_binding import git_dir
from .workflow_state import managed_storage_key, work_lock_holder


def owned_tasks(adapter, task):
    parent = root_task(task, adapter.get)
    tasks = [parent] if task.id == parent.id else [parent, task]
    user = str(adapter.identity()["id"])
    for item in tasks:
        if item.state not in ("Backlog", "Ready", "In progress", "In review") or item.assignees != [user]:
            raise AgentBoxError(f"Task {item.id} must be open and assigned only to the current user")
    return tasks


def checkpoint_refs(root, url, task_id):
    try:
        return _remote_refs(root, url, gw.branch_prefix(task_id))
    except (AgentBoxError, OSError, subprocess.TimeoutExpired):
        raise AgentBoxError("Cannot verify origin checkpoint refs") from None


def snapshot(root, tasks, *, local_mode=False, local_only=False, advisory=False):
    """A stale tracking ref can diagnose ambiguity, but cannot resurrect lost work."""
    recorded = gw.tracking_base(root, allow_missing=True) if local_mode else None
    try:
        url = gw.push_destination(root)
    except (AgentBoxError, OSError, subprocess.TimeoutExpired):
        if not (local_only or advisory):
            raise AgentBoxError("Cannot verify origin's push destination") from None
        url = None
    branches, warnings, live_base = [], [], None
    can_publish = True
    for task in tasks:
        known = gw.task_branch(root, task)
        local = gw.task_branches(root, task.id)
        try:
            if not url:
                raise AgentBoxError("No verified origin destination")
            remote, symbols, default, _ = checkpoint_refs(root, url, task.id)
        except AgentBoxError:
            if not ((local_only or advisory) and local):
                raise
            remote, symbols = {}, set()
            default = live_base or recorded or gw.tracking_base(root)
            can_publish = False
            warnings.append(f"Task {task.id}: origin could not be verified; only the local copy is preserved")
        if live_base is not None and live_base != default:
            raise AgentBoxError("Origin's default branch changed during inspection; retry")
        live_base = default
        names = set(local) | set(remote) | ({known} if known else set())
        if len(names) != 1:
            raise AgentBoxError(f"Task {task.id} has missing or ambiguous branches; recover existing work before resuming")
        name = names.pop()
        ref = f"refs/heads/{name}"
        if name in (recorded, live_base) or ref in symbols:
            raise AgentBoxError(f"Preserving unsafe base or symbolic task branch {name}")
        local_head = None
        if local:
            if gw._run(["git", "symbolic-ref", "-q", ref], cwd=root).returncode != 1:
                raise AgentBoxError(f"Preserving symbolic or unreadable task branch {name}")
            local_head = gw.local_branch_head(root, name)
        remote_head = remote.get(name)
        if not local_head and not remote_head:
            raise AgentBoxError(f"Only a stale tracking ref remains for {name}; recover existing work")
        if local_head and remote_head and not gw.checkpoint_can_update(root, name, local_head, remote_head):
            message = f"Origin/{name} is ahead, diverged or not fetched; reconcile before continuing"
            if not advisory:
                raise AgentBoxError(message)
            can_publish = False
            warnings.append(message)
        branches.append({"task": task.id, "branch": name, "head": local_head or remote_head,
                         "local": bool(local_head), "remote_head": remote_head})
    return url if can_publish else None, recorded or live_base, live_base, branches, warnings


def verify_local(root, branches):
    for item in branches:
        if not item["local"] or gw.local_branch_head(root, item["branch"]) != item["head"]:
            raise AgentBoxError(f"Task branch {item['branch']} moved or disappeared; work was not discarded")


def verify_remote(root, url, base, branches):
    for item in branches:
        heads, symbols, default, _ = checkpoint_refs(root, url, item["task"])
        if default != base or symbols or heads != {item["branch"]: item["head"]}:
            raise AgentBoxError("Origin checkpoint could not be verified; inspect remote refs before retrying")


def pause(root, adapter, task, *, push, reason, resume_when, local_mode=False, advisory=False):
    from .workflow import tree

    if not reason.strip() or not resume_when.strip():
        raise AgentBoxError("Pause requires a non-empty reason and resumption condition")
    gw.require_clean(root)
    tasks = owned_tasks(adapter, task)
    url, base, live_base, branches, warnings = snapshot(
        root, tasks, local_mode=local_mode, local_only=not push, advisory=advisory)
    if not all(item["local"] for item in branches):
        raise AgentBoxError("Pause needs existing local task branches; resume the remote work first")
    current = gw.current_branch(root)
    managed = managed_storage_key(root) is not None
    if current not in {base, *(item["branch"] for item in branches)} or (managed and current != branches[-1]["branch"]):
        raise AgentBoxError(f"{gw.task_branch_hint(root, branches[-1]['branch'])} or pause from the base checkout")
    base_head = None if managed else gw.local_branch_head(root, base)
    main, worktrees = gw.worktree_inventory(root)
    if not managed and current != base and gw.task_worktree(base, main, worktrees)[0] is not None:
        raise AgentBoxError(f"Base {base} is occupied by another worktree; release it before pausing")
    # Pause owns this checkout's lock, but related branches can have independent writers.
    related = {tasks[0].id}
    if len(worktrees) > 1:
        try:
            related.update(item.id for item in tree(adapter, task))
        except AgentBoxError as exc:
            warnings.append(f"Cannot list subtasks to check their workers; inspect other checkouts before resuming. {exc}")
    prefixes = tuple(map(gw.branch_prefix, related))
    for path, branch in worktrees.items():
        if path == root or not (branch or "").startswith(prefixes):
            continue
        common = git_dir(root, common=True) if gw.is_managed_worktree(main, path, branch) else None
        try:
            holder = work_lock_holder(path, common)
        except (AgentBoxError, OSError) as exc:
            warnings.append(f"Cannot check the work lock at {path}. Inspect that checkout before resuming. {exc}")
            continue
        if holder == "unknown" or (holder and holder["operation"] == "delegate worker"):
            warnings.append(f"A worker at {path} may leave uncommitted edits outside this checkpoint. "
                            "Wait for the work lock to clear, then inspect and preserve any changes there.")
    published = False
    try:
        if push and url:
            verify_local(root, branches)
            try:
                gw.push_task_heads(root, url, branches)
                verify_remote(root, url, live_base, branches)
                published = True
            except AgentBoxError as exc:
                if not advisory:
                    raise
                warnings.append(str(exc))
        verify_local(root, branches)
        if [item.id for item in owned_tasks(adapter, adapter.get(task.id))] != [item.id for item in tasks]:
            raise AgentBoxError("Task hierarchy changed during pause; inspect before retrying")
        gw.require_clean(root)
        if not managed:
            # An ignored user file absent from the task branch may be tracked on base.
            gw.git(root, "switch", "--no-overwrite-ignore", base)
        verify_local(root, branches)
        gw.require_clean(root)
        if managed:
            gw.verify_task_worktree(root, root, current)
        elif gw.current_branch(root) != base or gw.local_branch_head(root, base) != base_head:
            raise AgentBoxError("Base changed during pause; inspect the checkout before continuing")
        adapter.comment(task.id, f"Stopped work: {reason.strip()}\n\nResume when: {resume_when.strip()}\n\n"
                        + ("Verified a remote copy of the task work." if published else
                           "Preserved the task work locally only; no remote backup was established.")
                        + (" Kept the managed checkout on the task branch." if managed else
                           " Returned the clean checkout to the base.")
                        + " Lifecycle, assignment and dependencies are unchanged.")
    except Exception as exc:
        raise AgentBoxError(f"Pause did not complete: {exc}. Task refs were not deleted; "
                            f"current branch is {gw.current_branch(root)}. "
                            f"Remote checkpoint {'was verified' if published else 'is not confirmed (a push may have succeeded)'}. "
                            "Reread Git and tracker journal before retrying; no lifecycle change was requested.") from exc
    return {"task": task.id, "state": task.state, "lifecycle_changed": False, "base": base,
            "current_branch": gw.current_branch(root), "branches": branches,
            "preservation": "remote-verified" if published else "local-only", "warnings": warnings,
            "next": f"When the user resumes work, run agent-box workflow resume {task.id}; "
                    "Backlog tasks first need the user's decision to return to Ready"}


def resume(root, adapter, task, *, config=None, reserved_parent=None, worktree=False):
    from .workflow import begin, require_plain_start_checkout

    if not worktree:
        require_plain_start_checkout(root, task, resume=True)
    tasks = owned_tasks(adapter, task)
    if reserved_parent is not None and tasks[0].id != reserved_parent:
        raise AgentBoxError("The task moved to a different parent; inspect the tracker and retry")
    for item in tasks:
        if item.state == "Backlog":
            raise AgentBoxError(f"Ask the user before returning task {item.id} to Ready, then resume")
    blockers = blocking_reasons(task, adapter.get)
    if blockers:
        raise AgentBoxError("; ".join(blockers))
    local_mode = bool(config and config.workflow.merge_mode == "local")
    url, base, live_base, branches, warnings = snapshot(root, tasks, local_mode=local_mode)
    if not worktree and gw.current_branch(root) not in {base, *(item["branch"] for item in branches)}:
        raise AgentBoxError("Switch to the base or this task's branch before resuming")
    if worktree and any(not item["local"] for item in branches):
        parent_branch = branches[0]["branch"] if len(branches) > 1 else None
        gw.plan_task_worktrees(root, [item["branch"] for item in branches], parent_branch=parent_branch)
    for item in branches:
        if not item["local"]:
            # Fetch objects only; no arbitrary fetch mapping may overwrite refs.
            try:
                gw.git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                       url, f"refs/heads/{item['branch']}", timeout=120)
            except (AgentBoxError, OSError, subprocess.TimeoutExpired):
                raise AgentBoxError("Cannot fetch the checkpoint from origin") from None
            heads, symbols, default, _ = checkpoint_refs(root, url, item["task"])
            if default != live_base or symbols or heads != {item["branch"]: item["head"]}:
                raise AgentBoxError("Remote branch moved during recovery; retry from fresh Git state")
            gw.git(root, "branch", item["branch"], item["head"])
            item["local"] = True
    verify_local(root, branches)
    # Existing begin owns claim/resume and provenance. It may not create a new
    # base-derived branch here: both expected refs were resolved and preserved.
    result = begin(root, adapter, adapter.get(task.id), resume=True, existing_only=True, config=config,
                   reserved_parent=reserved_parent, worktree=worktree)
    next_step = (result["worktree"]["continue"] if "worktree" in result else
                 f"Run agent-box workflow inspect {task.id}; revalidate if the accepted scope changed")
    return {**result, "warnings": warnings + result["warnings"], "next": next_step}
