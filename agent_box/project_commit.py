"""Commit owned project output without staging the user's checkout."""

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from . import git_workflow as gw
from .atomicio import read_shared_file, write_shared_text
from .errors import AgentBoxError

GUIDANCE_MESSAGE = "docs: sync agent-box workflow instructions"
SETUP_MESSAGE = "chore: bind the project to agent-box"
INDEX_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "core.splitIndex=false")


class ProjectCommitDeferred(AgentBoxError):
    """A Git precondition prevented the commit before any checkout or ref update."""


def tree_entry(root, head, name):
    entry = gw.git(root, "ls-tree", "-z", head, "--", name)
    if not entry:
        return None
    mode, kind, oid = entry.split("\t", 1)[0].split()
    if kind != "blob" or mode not in ("100644", "100755"):
        raise AgentBoxError(f"Refusing to replace non-regular Git entry {name}")
    return mode, oid


def tree_content(root, entry):
    return gw.git(root, "cat-file", "blob", entry[1], raw=True) if entry else b""


def ignored(root, name):
    result = gw._run(["git", "check-ignore", "-q", "--", name], cwd=root)
    if result.returncode not in (0, 1):
        raise AgentBoxError(f"Cannot determine whether Git ignores {name}")
    return result.returncode == 0


def snapshot(path):
    try:
        return read_shared_file(path)
    except ValueError as exc:
        raise AgentBoxError(f"Refusing to replace {path}: {exc}") from None


def _check_snapshot(path, before):
    data, info = snapshot(path)
    original, expected = before
    if data != original or (info is not None and (
            expected is None or not os.path.samestat(info, expected) or info.st_ctime_ns != expected.st_ctime_ns)):
        raise AgentBoxError(f"{path} changed during the project update; retry")


def _build_commit(root, head, content, modes, message):
    """Build the new tree from the parent alone, using a disposable index."""
    entries = {}
    with tempfile.TemporaryDirectory(prefix="agent-box-commit-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"))
        gw.git(root, *INDEX_OPTIONS, "read-tree", head, environ=env)
        for name, data in content.items():
            mode = modes[name]
            oid = gw.git(root, "hash-object", "-w", "--stdin", raw=True, input=data).decode().strip()
            entries[name] = mode, oid
            gw.git(root, *INDEX_OPTIONS, "update-index", "--add", "--cacheinfo", mode, oid, name, environ=env)
        tree = gw.git(root, *INDEX_OPTIONS, "write-tree", environ=env)
    if tree == gw.git(root, "rev-parse", f"{head}^{{tree}}"):
        return head, entries
    commit = gw.git(root, "-c", "user.useConfigOnly=true", "commit-tree", tree, "-p", head,
                    "--no-gpg-sign", "-m", message)
    return commit, entries


def guidance_start(root, source, *, warnings):
    """Keep branch creation independent of the optional guidance commit."""
    from .repo_binding import guidance_update

    name = "AGENTS.md"
    head = source
    try:
        head = gw.git(root, "rev-parse", source)
        if entry := tree_entry(root, head, name):
            original = tree_content(root, entry).decode()
            updated, _ = guidance_update(root, head, original, root / name)
            if updated != original:
                candidate, _ = _build_commit(root, head, {name: updated.encode()}, {name: entry[0]}, GUIDANCE_MESSAGE)
                return candidate
    except (AgentBoxError, OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"Workflow guidance refresh deferred: {exc}.")
    return head


def _check_checkout(root, branch, head):
    attached = gw.git(root, "symbolic-ref", "--no-recurse", "HEAD")
    if attached != f"refs/heads/{branch}" or gw.head_sha(root) != head:
        raise AgentBoxError("Git branch or HEAD changed during the project update; retry")
    if operation := gw.worktree_operation(root):
        raise ProjectCommitDeferred(str(gw.busy_worktree(root, operation)))


def commit_project_files(root, branch, head, content, worktree, message, *, publish=False):
    """Publish the commit before advancing the checked-out ref, then reconcile its files and index."""
    root = root.resolve()
    target = f"refs/heads/{branch}"
    gw.git(root, "check-ref-format", target)
    if os.environ.get("GIT_INDEX_FILE"):
        raise ProjectCommitDeferred("An alternate GIT_INDEX_FILE is active; retry with the checkout's index")
    _check_checkout(root, branch, head)
    index = Path(gw.git(root, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    lock = index.with_name("index.lock")
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        raise ProjectCommitDeferred("Git index is locked; retry when the other Git operation finishes") from None
    except OSError as exc:
        raise ProjectCommitDeferred(f"Cannot lock the Git index: {exc}") from exc
    installed = published = False
    head_updated = False
    candidate = None
    try:
        with os.fdopen(fd, "wb") as locked, tempfile.TemporaryDirectory(dir=index.parent) as directory:
            modes = {}
            for name in content:
                entry = tree_entry(root, head, name)
                expected = f"H {entry[0]} {entry[1]} 0\t{name}\0" if entry else ""
                staged = gw.git(root, *INDEX_OPTIONS, "ls-files", "-v", "--stage", "-z", "--", name)
                if staged != expected:
                    raise ProjectCommitDeferred(f"Staged changes or special index flags on {name}; "
                                                "retry with its HEAD entry restored")
                if not entry and ignored(root, name):
                    raise ProjectCommitDeferred(f"Git ignores {name}; cannot commit the setup files")
                info = worktree[name][0][1]
                modes[name] = entry[0] if entry else "100755" if info and info.st_mode & stat.S_IXUSR else "100644"
            try:
                candidate, entries = _build_commit(root, head, content, modes, message)
            except (AgentBoxError, OSError) as exc:
                raise ProjectCommitDeferred(str(exc)) from exc
            prepared = Path(directory) / "index"
            if index.exists():
                shutil.copyfile(index, prepared)
                os.fchmod(locked.fileno(), stat.S_IMODE(index.stat().st_mode))
            env = dict(os.environ, GIT_INDEX_FILE=str(prepared))
            for name, (mode, oid) in entries.items():
                gw.git(root, *INDEX_OPTIONS, "update-index", "--add", "--cacheinfo", mode, oid, name, environ=env)
            locked.write(prepared.read_bytes())
            locked.flush()
            os.fsync(locked.fileno())

            # Catch an unwritable checkout before publishing or moving a ref.
            if any(before[0] != data for before, data in worktree.values()):
                with tempfile.TemporaryDirectory(prefix=".agent-box-project-", dir=root):
                    pass

            def verify_checkout():
                _check_checkout(root, branch, head)
                for name, (before, _) in worktree.items():
                    _check_snapshot(root / name, before)

            def before_commit():
                nonlocal published
                verify_checkout()
                if not publish:
                    return
                url = gw.push_destination(root)
                tracking = gw._tracking_snapshot(root, branch, url)
                if gw._live_local_base(root, branch, url) != head:
                    raise AgentBoxError("Origin's live base differs from the local base; reconcile them before retrying")
                verify_checkout()
                if gw.push_destination(root) != url:
                    raise AgentBoxError("Origin destination changed during the project update; retry")
                gw._remote_git(root, *gw._url_push_config_args(root, url), "-c", "core.hooksPath=/dev/null",
                               "push", "--porcelain", "--no-verify", "--no-signed", "--no-force", "--no-mirror",
                               f"--force-with-lease={target}:{head}", "--", url, f"{candidate}:{target}",
                               url=url, timeout=gw.REMOTE_QUERY_TIMEOUT, failure="Cannot publish the project commit")
                confirmed = gw._query_origin(root, branch, url)
                if (confirmed is None or confirmed.default_branch != branch or confirmed.branch_symbolic
                        or confirmed.branch_sha != candidate or confirmed.default_branch_sha != candidate):
                    raise AgentBoxError(f"Origin did not confirm project commit {candidate}; fetch origin before retrying")
                published = True
                verify_checkout()
                report["url"], report["tracking"] = url, tracking

            report = {}
            if candidate != head:
                gw._update_direct_ref(root, target, candidate, head, reflog=f"agent-box: {message}",
                                      checkout=root, before_commit=before_commit, hooks=False)
                head_updated = True
            else:
                verify_checkout()
            notices = []
            try:
                _check_checkout(root, branch, candidate)
                for name, (before, data) in worktree.items():
                    path = root / name
                    original, info = before
                    _check_snapshot(path, before)
                    if original != data:
                        mode = stat.S_IMODE(info.st_mode) if info else 0o644
                        write_shared_text(path, data.decode(), original, info, mode, recoveries=notices)
            finally:
                if head_updated:
                    _check_checkout(root, branch, candidate)
                    os.replace(lock, index)
                    installed = True
            if published:
                tracking = gw._sync_tracking(root, branch, report["url"], candidate, report["tracking"], hooks=False)
                if tracking["status"] != "updated":
                    notices.append(tracking["reason"])
            return {"commit": candidate if head_updated else None, "published": published, "notices": notices}
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        if head_updated:
            raise AgentBoxError(f"Project commit {candidate} is local, but checkout reconciliation failed: {exc}. "
                                "Compare the affected files and index with HEAD before retrying") from exc
        if published:
            raise AgentBoxError(f"Origin confirmed project commit {candidate}, but the local update stopped: {exc}. "
                                "Fetch origin and reconcile the checkout before retrying") from exc
        if isinstance(exc, subprocess.TimeoutExpired):
            raise AgentBoxError("Git timed out during the project update") from None
        raise
    finally:
        if not installed:
            lock.unlink(missing_ok=True)
