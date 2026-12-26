"""Optional task-tree cleanup with live integration proof for every ref it deletes."""
from __future__ import annotations

import copy
import os
import shlex
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import git_workflow as gw
from .config import ScoutConfig
from .errors import AgentBoxError
from .git_workflow import remote_task_refs
from .repo_binding import BINDING_FILE, common_git_dir
from .workflow_state import BusyWorkflowLock, lock, managed_checkout_key, task_lock


# Common generated paths can be recreated by the tools that produced them.
# Only tool caches and installed dependencies are known to be regenerable. General
# output directories (build/, dist/, target/) can hold a one-off capture, so their
# contents keep the worktree and are listed for the agent instead, unless the project
# declares them regenerable in workflow.cleanup_ignored_paths.
_DISPOSABLE_IGNORED_PATHS = (
    "__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", ".tox/", ".nox/",
    "node_modules/", ".venv/", "venv/", "*.egg-info/", ".coverage",
)


def _local_refs(root, prefix):
    rows = gw.git(root, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)",
                  f"refs/heads/{prefix}*", f"refs/remotes/origin/{prefix}*")
    local, names = {}, set()
    for row in rows.splitlines():
        ref, oid, symbolic = (row.split("\t") + [""])[:3]
        if ref.startswith("refs/heads/"):
            name = ref.removeprefix("refs/heads/")
            local[name] = (oid, symbolic)
        else:
            name = ref.removeprefix("refs/remotes/origin/")
        names.add(name)
    return local, names


def _inaccessible_file_origin(root, url):
    try:
        if url.startswith("file://"):
            url = unquote(urlsplit(url).path)
        elif ":" in url.partition("/")[0]:
            # A colon before the first slash can name a transport or an SSH host.
            return False
        # Git must also search an origin directory; a box can lack the host's groups.
        path = Path(root) / url
        return not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0))
    except PermissionError:
        # An ancestor the box cannot traverse hides the origin just the same.
        return True
    except ValueError:
        # A malformed URL is still a Git error, even inside a box.
        return False


def _unoccupied(root, branch, base):
    ref = f"refs/heads/{branch}"
    if branch == base:
        raise AgentBoxError("Preserving the base/default branch")
    main, worktrees = gw.worktree_inventory(root)
    if gw.current_branch(root) == branch:
        holder = next((path for path, name in worktrees.items()
                       if name == base and path.resolve() != Path(root).resolve()), None)
        if holder is not None or main is not None and Path(root).resolve() != main:
            # Switching to a base another checkout holds fails; only leaving the branch helps.
            raise AgentBoxError("Preserving branch used by a worktree; switch that checkout to another branch "
                                "before retrying cleanup")
        raise AgentBoxError(f"Preserving the current branch; switch to {base} and retry cleanup")
    occupant, operation = gw.branch_occupant(root, branch, main, worktrees)
    if operation:
        raise gw.busy_worktree(occupant, operation)
    if occupant is not None:
        raise AgentBoxError("Preserving branch used by a worktree; release it before retrying cleanup")
    for path in worktrees:
        ident = gw.worktree_location_task(main, path)
        if ident is not None and branch.startswith(gw.branch_prefix(ident)):
            raise AgentBoxError("Preserving branch used by a worktree; release it before retrying cleanup")
    result = gw._run(["git", "symbolic-ref", "-q", ref], cwd=root)
    if result.returncode != 1:
        raise AgentBoxError("Preserving symbolic ref or unreadable branch")


def merged_identity(pr, branch, base, expected=None):
    if (pr.get("state") != "MERGED" or not pr.get("mergedAt")
            or not (pr.get("mergeCommit") or {}).get("oid")
            or pr.get("headRefName") != branch or pr.get("baseRefName") != base
            or not pr.get("headRefOid")
            or expected is not None and pr["headRefOid"] != expected):
        raise AgentBoxError("Exact merged PR head/base and merge identity are not confirmed")
    return pr["headRefOid"]


def _merged_head(root, url, branch, base, *, prefix=None):
    from . import github_workflow as github
    repo = gw.github_repository(url)
    rows = github.pr_history(root, repo, branch, base)
    relevant = [row for row in rows if (row["headRefName"] == branch if branch
                                       else row["headRefName"].startswith(prefix))]
    if (len(relevant) > 1 and all(row["state"] == "MERGED" for row in relevant)
            and len({row["headRefName"] for row in relevant}) == 1):
        # A reused branch keeps its history; its surviving tip names the merge that landed it.
        # Without a local copy ask origin: its tracking ref can be missing or stale.
        name = relevant[0]["headRefName"]
        head = gw.local_branch_head(root, name, required=False) or gw.remote_branch_head(root, name)
        relevant = [row for row in relevant if head and row.get("headRefOid") == head]
    if len(relevant) != 1 or relevant[0]["state"] != "MERGED":
        raise AgentBoxError("Merged PR is missing or ambiguous; preserving the branch")
    return merged_identity(github.view(root, repo, relevant[0]["number"]),
                           branch or relevant[0]["headRefName"], base)


def _integrated_head(root, head, base, merged_head=None, *, exact=True):
    """A deletable branch is in the base: exactly what landed, or history that head contains.

    A squash or rebase merge rewrites the commit, so in GitHub mode only the
    merged PR head names what landed; the parent branch has to be it, and a
    subtask branch has to be inside it.
    """
    if merged_head is None:
        if not gw._is_ancestor(root, head, gw.local_branch_head(root, base)):
            raise AgentBoxError(f"Task head is not integrated into the local base {base}. "
                                "Reconcile the local base before retrying cleanup")
    elif head != merged_head and (exact or not gw._is_ancestor(root, head, merged_head)):
        raise AgentBoxError("Branch head is not part of the exact merged PR head")


def _merged_parent(root, config, task, branch, base, expected_head):
    """The parent head GitHub actually merged; local mode proves inclusion from the base itself."""
    if config.workflow.merge_mode != "github":
        return None
    if expected_head is not None:
        return expected_head
    if not (config.credentials.github.token or config.credentials.github.config):
        raise AgentBoxError("Enable GitHub integration before GitHub-mode cleanup")
    return _merged_head(root, gw.push_destination(root), branch, base or gw.default_base(root),
                        prefix=gw.branch_prefix(task.id))


def _cleanup_branch(root, config, task, *, retry, branch=None, base=None, expected_head=None,
                    merged=None, exact=True, preserve_reason=None, allow_published_parent=False):
    """Return independent outcomes, including failures, after a successful Done write.

    Each candidate proves its own integration, even a tracking ref whose
    remote branch vanished before this attempt.
    """
    enabled = {"local": config.workflow.cleanup_local_branches,
               "remote": config.workflow.cleanup_remote_branches}
    result = {kind: {"status": "pending" if value else "disabled"}
              for kind, value in enabled.items()}
    if not any(enabled.values()):
        return result
    try:
        prefix = gw.branch_prefix(task.id)
        local, names = _local_refs(root, prefix)
        if branch:
            names.add(branch)
        tracking = {}
        remote, symbols, url, published, remote_base = {}, set(), None, None, None
        if enabled["remote"]:
            try:
                url = gw.push_destination(root)
                if preserve_reason is None and len(names) == 1:
                    candidate, = names
                    snapshot = gw._tracking_snapshot(root, candidate, url, existing_only=True)
                    if snapshot.get("ref") == f"refs/remotes/origin/{candidate}":
                        tracking = snapshot
                remote, symbols, remote_base, published = remote_task_refs(root, url, prefix)
                names.update(remote)
            except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
                if url and getattr(config, "_session_container", False) and _inaccessible_file_origin(root, url):
                    result["remote"] = {"status": "skipped",
                                        "reason": "Origin path is inaccessible in this box. "
                                                  f"Retry on the host with agent-box workflow {retry}"}
                else:
                    result["remote"] = {"status": "error", "reason": str(exc)}
        if preserve_reason is not None:
            for kind, refs in (("local", local), ("remote", remote)):
                if result[kind]["status"] != "pending":
                    continue
                candidates = [{"branch": name, "head": refs[name][0] if kind == "local" else refs[name]}
                              for name in sorted(refs)]
                if not candidates:
                    result[kind] = {"status": "absent"}
                elif len(candidates) == 1:
                    result[kind] = {"status": "preserved", "reason": preserve_reason, **candidates[0]}
                else:
                    result[kind] = {"status": "error", "reason": "Ambiguous task namespace; " + preserve_reason,
                                    "candidates": candidates}
            return result
        if len(names) > 1:
            raise AgentBoxError("Ambiguous task namespace; preserving all candidates: " + ", ".join(sorted(names)))
        branch = next(iter(names), None)
        for kind, refs in (("local", local), ("remote", remote)):
            if result[kind]["status"] == "pending" and branch not in refs:
                result[kind] = {"status": "absent"}
        stale_tracking = result["remote"]["status"] == "absent" and "old" in tracking
        if not stale_tracking and not any(result[k]["status"] == "pending" for k in enabled):
            return result
        if not branch.startswith(prefix):
            raise AgentBoxError("Branch is outside the task namespace")
        result["branch"] = branch
        local_mode = config.workflow.merge_mode == "local"
        recorded = gw.tracking_base(root, allow_missing=True) if local_mode else None
        default = recorded or remote_base or gw.default_base(root)
        base = base or default
        if branch in (base, default, remote_base):
            raise AgentBoxError("Preserving the base/default branch")
        _unoccupied(root, branch, base)
        merged_head = merged() if merged is not None else None
        # Local deletion removes the reflog that identifies a superseded backup after a rebase.
        own_tracking = ("old" in tracking and branch in local and tracking["old"] != local[branch][0]
                        and gw.branch_had_tip(root, branch, tracking["old"]))
        for kind in enabled:
            tracking_only = kind == "remote" and stale_tracking
            if not tracking_only and result[kind]["status"] != "pending":
                continue
            try:
                ref = f"refs/heads/{branch}"
                if kind == "local":
                    head = local[branch][0]
                else:
                    head = tracking["old"] if tracking_only else remote[branch]
                if (kind == "local" and local[branch][1]) or (kind == "remote" and ref in symbols):
                    raise AgentBoxError("Preserving symbolic ref")
                if expected_head is not None and head != expected_head:
                    raise AgentBoxError("Branch head moved since merge; preserving new work")
                _integrated_head(root, head, base, merged_head, exact=exact)
                if kind == "remote" and (local_mode or allow_published_parent):
                    if local_mode and remote_base != default:
                        raise AgentBoxError(f"Live origin defaults to {remote_base}; local landing targets {default}. "
                                            "Verify the default before retrying remote cleanup")
                    if not gw._is_ancestor(root, head, published):
                        if not allow_published_parent or base == default:
                            raise AgentBoxError("Task head is not proven in the live published origin base; publish the base or fetch missing objects, then retry")
                        parent = gw._query_origin(root, base, url, failure="Cannot inspect the live published parent")
                        if (parent is None or parent.default_branch != remote_base or parent.branch_symbolic
                                or not parent.branch_sha or not gw._is_ancestor(root, head, parent.branch_sha)):
                            raise AgentBoxError("Task head is not proven in the live published parent or origin base; "
                                                "publish the integration target or fetch missing objects, then retry")
                _unoccupied(root, branch, base)
                if kind == "local":
                    gw.git(root, "update-ref", "--no-deref", "-d", ref, head)
                elif not tracking_only:
                    gw.git(root, *gw._url_push_config_args(root, url), "push", "--no-mirror", "--no-follow-tags",
                           "--recurse-submodules=no", f"--force-with-lease={ref}:{head}",
                           url, f":{ref}", timeout=120)
            except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
                if not tracking_only:
                    result[kind] = {"status": "error", "reason": str(exc)}
                continue
            if not tracking_only:
                result[kind] = {"status": "deleted", "head": head}
            if kind == "remote" and "old" in tracking:
                # Backups are pushed by URL, so a fetch between them leaves the ref at an earlier tip.
                if own_tracking or gw._is_ancestor(root, tracking["old"], head):
                    result[kind]["tracking"] = gw._sync_tracking(root, branch, url, None, tracking)
                else:
                    result[kind]["tracking"] = {"status": "preserved", "ref": tracking["ref"], "reason":
                                                "Cannot prove that its commits belong to the deleted branch"}
    except Exception as exc:
        # Cleanup cannot undo a successful merge and tracker write, even if an
        # unexpected transport response prevents us from constructing proof.
        for kind in enabled:
            if result[kind]["status"] == "pending":
                result[kind] = {"status": "error", "reason": str(exc)}
    return result


def _require_idle_worktree(path):
    cwd = Path.cwd()
    if cwd.is_relative_to(path):
        raise AgentBoxError("Leave the task checkout before retrying")

    # Best effort: agent-box's own work, scout and review locks already cover the host and
    # every box. Processes outside a box's PID namespace, and those whose cwd is unreadable
    # (non-dumpable desktop daemons, other users), are skipped: failing closed on them would
    # keep every worktree, and the checkout is clean and integrated, so removal loses no
    # committed work.
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            cwd = Path(os.readlink(entry / "cwd"))
        except OSError:
            continue
        if cwd.is_relative_to(path):
            raise AgentBoxError(f"Process {entry.name} is using the checkout; leave it or stop that session")


def current_cleanup_settings(config, main):
    """Take the cleanup settings from the main checkout's project configuration.

    ``config`` comes from the task checkout, whose branch can predate a change to
    these settings. A stale copy would keep declared output, or delete branches the
    project has since chosen to keep. Merge mode stays with the task because the
    integration proof depends on it. Without a project file in the main checkout,
    as in a bare family, the task's own settings are the only ones there are.
    """
    from .agy import mount_entries
    from .workflow import effective_config

    if main is None:
        return config
    path = main / BINDING_FILE
    if not (path.exists() or path.is_symlink()):
        # A box opened on a linked checkout can mount main's .git alone, which hides even an
        # untracked configuration. Elsewhere a tracked file may only be missing from disk.
        # os.path.ismount misses a bind mount within one filesystem.
        mounted = any(mount == main / ".git" for mount, _ in mount_entries(Path("/proc/self/mountinfo")))
        if mounted or gw.git(main, "ls-files", "--", BINDING_FILE):
            raise AgentBoxError(f"Cannot confirm the project configuration {path}: it is not visible here. "
                                "Retry on the host if this is a workspace box, or restore the file")
        return config
    current = effective_config(project_root=main)
    if errors := current.workflow.validate(current.agents.external_apis):
        raise AgentBoxError("; ".join(errors))
    result = copy.copy(config)
    result.workflow = replace(config.workflow, **{name: getattr(current.workflow, name) for name in (
        "cleanup_local_branches", "cleanup_remote_branches", "cleanup_ignored_paths")})
    return result


def _disposable_ignored_path(root, main, relative):
    path = root / relative
    directories = relative.parts if path.is_dir() and not path.is_symlink() else relative.parts[:-1]
    for pattern in _DISPOSABLE_IGNORED_PATHS:
        if pattern.endswith("/"):
            if any(fnmatchcase(part, pattern[:-1]) for part in directories):
                return True
        elif fnmatchcase(relative.name, pattern) and path.is_file() and not path.is_symlink():
            return True

    source = main / relative
    # A symlink in the main checkout could point back into the worktree being removed.
    if not all(candidate.is_file() and candidate.resolve() == candidate for candidate in (path, source)):
        return False
    with path.open("rb") as copy, source.open("rb") as original:
        while chunk := copy.read(65536):
            if chunk != original.read(len(chunk)):
                return False
        return not original.read(1)


def _require_disposable_ignored_paths(path, main, patterns=()):
    from .workflow import path_matches

    rows = gw.git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", raw=True)
    retained = []
    for row in filter(None, rows.split(b"\0")):
        # Git lists a nested repository as one entry ending in "/". Only a glob ending in "*"
        # covers it, because it then matches every path below as well.
        name = os.fsdecode(row)
        relative = Path(name)
        covering = [pattern for pattern in patterns if not name.endswith("/") or pattern.endswith("*")]
        if (not any(path_matches(name, pattern) for pattern in covering)
                and not _disposable_ignored_path(path, main, relative)):
            retained.append(shlex.quote(str(relative)))
            if len(retained) == 10:
                break
    if retained:
        command = f"git worktree remove --force -- {shlex.quote(str(path))}"
        paths = ", ".join(retained)
        raise AgentBoxError(f"Ignored paths may contain local data: {paths}. "
                            f"Review and save any local files you need, then run {command}. "
                            "If the project always regenerates them, list their globs in "
                            f"workflow.cleanup_ignored_paths; cleanup reads it from the main checkout {shlex.quote(str(main))}")


def _cleanup_worktree(root, config, task, worktrees, *, retry, held_checkout=None,
                      branch=None, base=None, expected_head=None, merged=None, exact=True, preserve_reason=None):
    if not worktrees:
        return None
    prefix = gw.branch_prefix(task.id)
    outcome = {"status": "preserved", "retry": f"cd {shlex.quote(str(root))} && agent-box workflow {retry}"}
    try:
        main, _ = gw.worktree_inventory(root)
        candidates = {path: ref for path, ref in worktrees.items()
                      if (ref or "").startswith(prefix) or gw.worktree_location_task(main, path) == str(task.id)}
        if not candidates:
            return None
        if len(candidates) != 1:
            raise AgentBoxError("Several managed checkouts claim this task. Reconcile their branches and worktrees")
        path, registered = next(iter(candidates.items()))
        outcome.update(path=str(path), branch=registered)
        if preserve_reason:
            raise AgentBoxError(preserve_reason)
        key = managed_checkout_key(path, common_git_dir(root))
        with ExitStack() as reservations:
            if path != held_checkout:
                reservations.enter_context(lock(path, "work", managed_key=key, operation="cleanup", work_task=task.id))
            main, live = gw.worktree_inventory(root)
            if not registered or not registered.startswith(prefix):
                raise AgentBoxError("The checkout is detached or holds another task's branch. "
                                    "Finish any Git operation and restore the task branch before retrying")
            if gw.task_worktree(registered, main, live) != (path, "managed"):
                raise AgentBoxError("Worktree ownership changed; inspect the registered paths")
            if gw.worktree_missing(path):
                command = f"git worktree remove -- {shlex.quote(str(path))}"
                raise AgentBoxError("Registered directory is missing. Reconnect a moved checkout with "
                                    "git worktree repair NEW_PATH. If the directory is gone, verify the branch "
                                    f"and its retained Git index before running {command}")
            gw.verify_task_worktree(root, path, registered)
            local, names = _local_refs(root, prefix)
            names.update(name for name in (branch, registered) if name)
            if names != {registered} or registered not in local:
                raise AgentBoxError("Task branch is missing or ambiguous; reconcile the task refs")
            head, symbolic = local[registered]
            recorded = (gw.tracking_base(root, allow_missing=True) if config.workflow.merge_mode == "local" else None)
            default = recorded or gw.default_base(root)
            target = base or default
            if symbolic or registered in (target, default) or expected_head is not None and head != expected_head:
                raise AgentBoxError("Task branch is symbolic, is the integration target, or moved after integration")
            merged_head = merged() if merged is not None else None
            _integrated_head(root, head, target, merged_head, exact=exact)
            gw.require_clean(path)
            flags = gw.git(path, "ls-files", "-v", "-z", raw=True).split(b"\0")
            if any(row[:1].islower() or row.startswith(b"S ") for row in flags):
                raise AgentBoxError("Review paths marked assume-unchanged or skip-worktree before retrying")
            if operation := gw.worktree_operation(path):
                raise AgentBoxError(f"Checkout has {operation}. Finish it before retrying")
            if gw.local_branch_head(root, registered) != head:
                raise AgentBoxError("Task branch moved during cleanup")
            _integrated_head(root, head, target, merged_head, exact=exact)
            # Managed scouts can use a private cwd and can outlive the launcher that started them.
            try:
                for index in range(ScoutConfig.MAX_LIMIT):
                    reservations.enter_context(lock(path, f"scout-{index}", managed_key=key))
            except BusyWorkflowLock as exc:
                raise AgentBoxError(f"{exc}. Wait for the scout to finish before retrying") from None
            # A managed reviewer also runs from a private cwd and reads this checkout until it answers.
            try:
                reservations.enter_context(lock(path, "review", task=task.id))
            except BusyWorkflowLock as exc:
                raise AgentBoxError(f"{exc}. Wait for the review to finish before retrying") from None
            # Liveness first: removal advice for unknown ignored files must never reach a busy checkout.
            _require_idle_worktree(path)
            _require_disposable_ignored_paths(path, main, config.workflow.cleanup_ignored_paths)
            gw.git(root, "worktree", "remove", "--", path)
        return {"status": "removed", "path": str(path), "branch": registered}
    except Exception as exc:
        # Completion has already changed tracker state. Report a retry even
        # when a filesystem check or Git transport fails unexpectedly.
        return {**outcome, "reason": str(exc)}


def cleanup_context(root, config):
    """Use a stable checkout and current settings for cleanup that can remove the task's checkout."""
    main, inventory = gw.worktree_inventory(root)
    worktrees = {path: branch for path, branch in inventory.items()
                 if gw.is_managed_worktree(main, path, branch) or gw.worktree_location_task(main, path) is not None}
    return (main if root in worktrees else root), worktrees, current_cleanup_settings(config, main)


def cleanup_child(root, config, task, branch, base, *, expected_head=None, held_checkout=None):
    retry = f"finish {shlex.quote(str(task.id))}"
    try:
        root, worktrees, config = cleanup_context(root, config)
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        return {"worktree": {"status": "preserved", "reason": str(exc), "retry": f"agent-box workflow {retry}"}}
    identity = {"branch": branch, "base": base, "expected_head": expected_head}
    reason = "The parent branch is missing; try land cleanup on the Done parent" if base is None else None
    outcome = _cleanup_worktree(root, config, task, worktrees, retry=retry, held_checkout=held_checkout,
                                preserve_reason=reason, **identity)
    result = _cleanup_branch(root, config, task, retry=retry, allow_published_parent=True, **identity)
    if outcome is not None:
        result["worktree"] = outcome
    return result


def cleanup(root, config, task, adapter, *, worktrees=None, held_checkout=None, **identity):
    """Discover only live descendants and isolate optional failures from Done."""
    descendants = []
    discovery_error = None
    branches_enabled = config.workflow.cleanup_local_branches or config.workflow.cleanup_remote_branches
    worktrees = worktrees or {}
    if branches_enabled or worktrees:
        try:
            from .workflow import tree
            tasks = tree(adapter, adapter.get(task.id))
            by_id = {item.id: item for item in tasks}
            for parent in tasks:
                if any(by_id[child].parent != parent.id for child in parent.children):
                    raise AgentBoxError("Inconsistent live task hierarchy; preserving descendant branches")
            descendants = [item for item in tasks if item.id != task.id]
        except Exception as exc:
            discovery_error = str(exc)

    merged_head = None
    resolved = False

    def merged():
        # One live lookup serves every branch, and only if one actually survives.
        nonlocal merged_head, resolved
        if not resolved:
            merged_head = _merged_parent(root, config, task, identity.get("branch"),
                                         identity.get("base"), identity.get("expected_head"))
            resolved = True
        return merged_head

    retry = f"land {shlex.quote(str(task.id))} cleanup"

    def release(item, **options):
        with ExitStack() as reservations:
            if item.id != task.id and item.state == "Done":
                try:
                    reservations.enter_context(task_lock(root, item.id, "land cleanup", holder_task=task.id))
                except (AgentBoxError, OSError) as exc:
                    options["preserve_reason"] = str(exc)
            worktree = _cleanup_worktree(root, config, item, worktrees, retry=retry, held_checkout=held_checkout,
                                         merged=merged, **options)
            outcome = _cleanup_branch(root, config, item, retry=retry, merged=merged, **options)
            if worktree is not None:
                outcome["worktree"] = worktree
            return outcome

    # Each task must still prove its own head, even when a sibling succeeded.
    outcomes = []
    for child in descendants:
        reason = f"Task {child.id} is {child.state}, not Done" if child.state != "Done" else None
        outcome = release(child, base=identity.get("base"), exact=False, preserve_reason=reason)
        if branches_enabled or "worktree" in outcome:
            outcomes.append({"task": child.id, **outcome})
    result = release(task, **identity)
    result.update(scope="parent and descendant task branches", descendants=outcomes)
    if discovery_error is not None:
        result["descendants_error"] = discovery_error
    return result


def discard_review_streams(result, root, task):
    """Raw review streams serve diagnosis while a task is open; Done ends that.

    Removal cannot undo Done, so a failure is reported beside the result instead of raised.
    """
    from . import review_results, workflow
    try:
        with workflow.lock(root, "review", task=task.id):
            review_results.discard_streams(workflow.WORKFLOW_STATE, root, task.id)
    except (OSError, AgentBoxError) as exc:
        result["review_streams_error"] = f"Raw review streams were not removed: {exc}"
    return result


def _completion_cleanup(root, config, task, adapter, *, held_checkout, retry=False, **identity):
    try:
        root, worktrees, config = cleanup_context(root, config)
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        return {"worktree": {"status": "preserved", "reason": str(exc),
                             "retry": f"agent-box workflow land {shlex.quote(str(task.id))} cleanup"}}
    if (worktrees or config.workflow.cleanup_local_branches or config.workflow.cleanup_remote_branches
            or retry):
        return cleanup(root, config, task, adapter, worktrees=worktrees, held_checkout=held_checkout, **identity)
    return None


def after_done(result, root, config, task, adapter, *, before_cleanup=None, **identity):
    discard_review_streams(result, root, task)
    if before_cleanup is not None:
        before_cleanup(task, result)
    outcome = _completion_cleanup(root, config, task, adapter, held_checkout=root, **identity)
    if outcome is not None:
        result["cleanup"] = outcome
    return result


def retry(root, config, task, adapter, *, held_checkout=None, before_cleanup=None):
    """Retry parent cleanup with the fresh task locked by workflow.landing."""
    if task.parent or task.state != "Done":
        raise AgentBoxError("Cleanup requires a Done parent task; complete the merge with workflow land ID merge")
    result = {"task": task.id, "state": "Done"}
    if before_cleanup is not None:
        before_cleanup(task, result)
    result["cleanup"] = _completion_cleanup(root, config, task, adapter, held_checkout=held_checkout, retry=True)
    return result
