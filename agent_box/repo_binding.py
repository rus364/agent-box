"""Portable repository identity and conservative, marker-scoped setup."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .atomicio import atomic_write_text, json_bytes
from .errors import AgentBoxError
from .workflow_behavior import COORDINATOR_LANGUAGE

BINDING_FILE = ".agent-box.json"
_GIT_PATHS = ContextVar("command_git_paths", default=None)


def server_identity(url):
    if not isinstance(url, str):
        raise AgentBoxError("Tracker URL must be a string")
    try:
        parts = urlsplit(url.strip().rstrip("/"))
    except ValueError:
        raise AgentBoxError("Invalid tracker server URL") from None
    try:
        parts.port
    except ValueError:
        raise AgentBoxError("Tracker URL has an invalid port") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise AgentBoxError("Tracker URL must be an HTTP(S) server URL without credentials, query, or fragment")
    return parts._replace(netloc=parts.netloc.lower()).geturl().rstrip("/")


@dataclass
class Binding:
    """Which tracker project this repository belongs to, and nothing else.

    Board view IDs, lifecycle column IDs and the base branch are facts owned by
    Vikunja and Git; reading them live cannot go stale, while a cached copy can
    silently move a card to a deleted column or a push to a renamed branch.
    `server` stays because a project ID means nothing without the instance it
    belongs to, and Vikunja exposes no stable instance identity of its own.
    """
    provider: str
    server: str
    project: str
    recursive: bool = False

    def validate(self):
        from .config import TRACKER_PROVIDERS
        if any(not isinstance(getattr(self, name), str) for name in ("provider", "server", "project")):
            raise AgentBoxError("Repository provider, server and project must be strings")
        if not isinstance(self.recursive, bool):
            raise AgentBoxError("Repository recursive must be boolean")
        if self.provider not in TRACKER_PROVIDERS:
            raise AgentBoxError(f"Unknown tracker provider: {self.provider}")
        server_identity(self.server)
        if not self.project:
            raise AgentBoxError("Repository binding needs a project ID")

    def require_task_projects(self, adapter, tasks):
        """A provider may read canonical IDs beyond the project this repository delegates from."""
        projects = {task.project for task in tasks} - {self.project}
        if projects and projects.difference(adapter.subtree(self.project, self.recursive)):
            raise AgentBoxError("Workflow task is outside the repository binding")

    @classmethod
    def load(cls, root: Path):
        from .project_config import load
        data = load(root / BINDING_FILE).get("tracker", {})
        try:
            provider = data["provider"]
            result = cls(provider, data["connections"][provider]["url"],
                         data["project"], data.get("recursive", False))
            result.validate()
            return result
        except (KeyError, TypeError):
            raise AgentBoxError(f"Incomplete repository binding: {root / BINDING_FILE}; run ab-setup") from None

    @classmethod
    def session(cls, root: Path, *, launch=None, config=None):
        """The binding this session works in: the file, then --tracker/--project.

        Setup and adoption keep reading :meth:`load`, because they compare and
        write the file itself. Returns None for an unbound repository.
        """
        from .launch_options import session_overrides
        from .project_config import effective_path, load
        if launch is None:
            launch = session_overrides()
        path = effective_path(root)
        data = load(path).get("tracker", {})
        if not launch.keys() & {"tracker", "project"}:
            return cls.load(path.parent) if "project" in data else None
        from .config import effective_config
        provider = data.get("provider") or (config or effective_config()).tracker.provider
        server = launch.get("tracker") or data.get("connections", {}).get(provider, {}).get("url")
        project = launch.get("project") or data.get("project")
        if not server or not project:
            raise AgentBoxError("This repository has no tracker binding; a session binds one only with both --tracker and --project")
        result = cls(provider, server, project, data.get("recursive", False))
        result.validate()
        return result


def binding_document(root, binding, *, data=None):
    from .project_config import effective_path, load
    from .migrations import PROJECT_CONFIG
    # The first file of a managed worktree hides the inherited one, so it starts as its copy.
    if data is None:
        data = load(effective_path(root))
    tracker = data.setdefault("tracker", {})
    tracker.update(provider=binding.provider, project=binding.project, recursive=binding.recursive)
    tracker.setdefault("connections", {}).setdefault(binding.provider, {})["url"] = binding.server
    return {"version": PROJECT_CONFIG.version, **data}


class NoWorktree(AgentBoxError):
    """Git found no checkout for a worktree-only operation."""


@contextmanager
def one_command():
    """Share stable Git paths through dispatch and output, including nested calls.

    A later command may find a different repository at the same path.
    """
    if _GIT_PATHS.get() is not None:
        yield
        return
    token = _GIT_PATHS.set({})
    try:
        yield
    finally:
        _GIT_PATHS.reset(token)


def repository_root(cwd: Path | None = None, *, fallback=False, environ=None, require_inside=False):
    directory = Path.cwd() if cwd is None else Path(cwd)
    # Explicit paths verify worktrees live. Fallback affects only failures, which we never remember.
    known = _GIT_PATHS.get() if cwd is None and environ is None else None
    key = ("root", directory, require_inside)
    if known is not None and key in known:
        return known[key]
    env = dict(os.environ if environ is None else environ, LC_ALL="C")
    try:
        result = subprocess.run(["git", "rev-parse", "--is-inside-work-tree", "--show-toplevel"], cwd=cwd,
                                capture_output=True, timeout=15,
                                env=env)
    except FileNotFoundError:
        if fallback and directory.is_dir():
            return directory
        raise AgentBoxError(f"Cannot discover Git repository in {directory}: Git or directory is unavailable") from None
    except subprocess.TimeoutExpired:
        raise AgentBoxError(f"Git repository discovery timed out in {directory}") from None
    except OSError:
        raise AgentBoxError(f"Cannot discover Git repository in {directory}: Git could not run") from None
    if result.returncode:
        if os.fsdecode(result.stderr).startswith("fatal: not a git repository (or any"):
            if fallback:
                return directory
            raise NoWorktree("Run this command inside a Git repository")
        # Git can discover a bare parent yet have no worktree top-level to show.
        try:
            probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd,
                                   capture_output=True, timeout=15, env=env)
        except (OSError, subprocess.TimeoutExpired):
            raise AgentBoxError(f"Git repository discovery failed in {directory} (exit {result.returncode})") from None
        if probe.returncode == 0 and os.fsdecode(probe.stdout).strip() == "false":
            if fallback:
                return directory
            raise NoWorktree("Run this command inside a Git worktree")
        raise AgentBoxError(f"Git repository discovery failed in {directory} (exit {result.returncode})")
    inside, _, top = os.fsdecode(result.stdout).removesuffix("\n").partition("\n")
    if top:
        root = Path(top).resolve()
        if not require_inside or (inside == "true" and directory.resolve().is_relative_to(root)):
            if known is not None:
                known[key] = root
            return root
    if fallback:
        return directory
    raise NoWorktree("Run this command inside a Git worktree")


def command_root():
    """The checkout Git commands act on here, or None; a command takes its binding and settings from this one.

    A launch uses :func:`launch_root` instead: its box belongs to the directory.
    """
    try:
        return repository_root()
    except AgentBoxError:
        return None


def direct_git_environment():
    """Git must answer for the directory it is asked about, not for one an inherited variable names.

    A project can set a PATH without Git; its settings must stay findable.
    """
    return {**{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            "PATH": os.pathsep.join(filter(None, (os.environ.get("PATH"), os.defpath)))}


def launch_root(directory):
    """The project a launch directory belongs to; its box and its owner's grants must both use this answer.

    An inherited GIT_DIR, or a checkout whose metadata names another worktree,
    would otherwise pair one project's grants with another one's box.
    """
    environment = direct_git_environment()
    root = repository_root(directory, fallback=True, require_inside=True, environ=environment)
    # A nested checkout's metadata can name its parent as the worktree; it is still a project of its own.
    start = Path(directory).resolve()
    for path in (start, *start.parents):
        if path == root:
            break
        marker = path / ".git"
        # Git passes over the remains of an interrupted init, and so must the project choice.
        if marker.is_file() or os.path.lexists(marker / "HEAD") and \
                git_dir(path, environ=environment).resolve() == marker.resolve():
            return path
    return root


def git_dir(cwd: Path | None = None, *, common=False, environ=None) -> Path:
    """Resolve per-worktree or shared Git metadata, including linked worktrees."""
    directory = Path.cwd() if cwd is None else Path(cwd)
    flag = "--git-common-dir" if common else "--git-dir"
    try:
        result = subprocess.run(["git", "rev-parse", "--path-format=absolute", flag], cwd=cwd,
                                capture_output=True, timeout=15,
                                env=dict(os.environ if environ is None else environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired):
        raise AgentBoxError(f"Cannot discover the Git directory in {directory}: Git could not run") from None
    if result.returncode:
        if result.stderr.startswith((b"fatal: gitfile does not point to a valid repository:",
                                     b"fatal: invalid gitfile format:", b"fatal: no path in gitfile:")):
            raise NoWorktree("Run this command inside a Git repository")
        raise AgentBoxError("Run this command inside a Git repository")
    return Path(os.fsdecode(result.stdout).removesuffix("\n"))


def common_git_dir(root, *, environ=None):
    """Locks and records share a Git directory even as branches and heads move."""
    known = _GIT_PATHS.get() if environ is None else None
    if known is None:
        return git_dir(root, common=True, environ=environ)
    key = ("common", os.path.abspath(root))
    if key not in known:
        known[key] = git_dir(root, common=True)
    return known[key]


def alternate_object_dirs(root, environ):
    """Ask Git to expand quoted search paths and recursive objects/info/alternates files."""
    import codecs
    try:
        result = subprocess.run(["git", "-c", "core.quotePath=true", "count-objects", "-v"],
                                cwd=root, capture_output=True, timeout=15, check=True,
                                env=dict(environ, LC_ALL="C"))
        if result.stderr:
            raise ValueError
        paths = []
        for line in result.stdout.split(b"\n"):
            if line.startswith(b"alternate: "):
                raw = line.removeprefix(b"alternate: ")
                if raw.startswith(b'"'):
                    raw = codecs.escape_decode(raw[1:-1])[0]
                paths.append((Path(root) / os.fsdecode(raw)).resolve())
        return paths
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        raise AgentBoxError("Cannot verify Git alternate object directories before granting project access") from None


def block_text(body, name):
    digest = hashlib.sha256(body.encode()).hexdigest()
    return f"<!-- BEGIN AGENT-BOX {name} sha256={digest} -->\n{body}<!-- END AGENT-BOX {name} -->\n"


def split_instruction_bom(source: str):
    """The UTF-8 signature must precede even a newly inserted block and survive removal."""
    bom = "\ufeff" if source.startswith("\ufeff") else ""
    return bom, source[len(bom):]


def verified_block(original: str, name: str, path: Path):
    """Replacement and removal both require a single intact, standalone block."""
    tag = re.escape(name)
    markers = re.findall(r"<!--\s*(?:BEGIN|END)\s+AGENT-BOX\s+" + tag, original, re.I)
    if not markers:
        return None
    pattern = (rf"^<!-- BEGIN AGENT-BOX {tag} sha256=([a-f0-9]{{64}}) -->\n"
               rf"(.*?)^<!-- END AGENT-BOX {tag} -->(?:\n|\Z)")
    match = re.search(pattern, original, re.S | re.M) if len(markers) == 2 else None
    if match is None:
        raise AgentBoxError(f"Malformed or duplicate managed block in {path}; repair it explicitly")
    if hashlib.sha256(match[2].encode()).hexdigest() != match[1]:
        first = original[:match.start()].count("\n") + 1
        last = original[:match.end()].count("\n") + 1
        raise AgentBoxError(f"User-edited block in {path}:{first}-{last}; preserved")
    return match


def update_block(original: str, body: str, name: str, path: Path):
    bom, text = split_instruction_bom(original)
    match = verified_block(text, name, path)
    return bom + _replace_block(text, match, block_text(body, name))


def _replace_block(text, match, replacement):
    if match is None:
        return replacement + "\n" + text
    return text[:match.start()] + replacement + text[match.end():]


AGENT_RULES = f"""Read the tracked task before work; .agent-box.json binds this repository to its tracker project.
Coordinators: before engineering recommendations, planning, implementation or opening a review round, read `agent-box workflow behavior --role coordinator` and follow its instructions and startup guidance notice. Delegates follow their own role's behavior supplied in the assignment; never load coordinator behavior.
Use agent-box tracker for task state, progress and dependencies; read related history when context is missing.
Use ab-interview, ab-plan, ab-work, ab-sync, ab-review, ab-pr, and ab-land as needed. ab-setup maintains this binding and ab-adopt brings an existing project in line with the workflow; ab-normalize processes unmarked tasks in a bound project.
The coordinator owns branches, commits, lifecycle, dependencies, and GitHub actions. Follow `workflow inspect` for worker and scout routes. Run one implementation worker at a time in each checkout; workers in separate checkouts may run at the same time. Scouts may run in parallel. On `self` (empty list or delegation off), the coordinator does the work in its own session, or delegates it by the task's `execution.worker.parallel` route, if it has one, while implementing another task.
With `workflow.worktrees` off, run tasks one at a time. With it on, work in parallel by default: within the work the user requested, start each unblocked task with `workflow begin ID --worktree` until `configuration.parallel_tasks` from `workflow inspect` are in progress, not counting tasks that wait for their own subtasks, and start the next when one finishes. While a task waits for validation, review or a worker, continue or start another. The limit is advice; exceed it when the user asks. Use the checkout from `workflow inspect` for direct edits and Git commands. Workflow validation, review, delegation, plan sync, finish, PR and landing find the task's checkout. If a moved parent blocks finish, run validate again: it merges a conflict-free parent in the managed worktree. Otherwise merge it there via ab-work step 2 first. Review only when `workflow inspect` requires it. Preserve dirty or diverged target checkouts.
A worker changes project files and answers; scouts and a fresh reviewer only read. The sync agent reads the repository and updates tracker descriptions and comments through agent-box tracker. It never changes project files, Git or lifecycle. The coordinator verifies answers and findings and commits what it accepts.
Tracker comments are a human journal. Branch, base branch, and pull request come from Git and GitHub; lifecycle comes from the tracker's own fields, never from comment text.
{COORDINATOR_LANGUAGE}Literal project labels may stay quoted in the project language. Write tracker text in the `language` from `agent-box tracker status`. When null, use the user's language for new tasks and preserve existing tasks' language. Write code comments, docstrings, documentation, commits, PRs and review replies in `configuration.engineering_language` from `agent-box workflow inspect`. Report conflicts with repository language requirements before editing and preserve user-owned instructions.
Complete subtasks only after validation and integration into the parent branch; complete parents only after merge into the base branch.
"""


def guidance_update(root, head, original, path):
    """A previously committed installed marker means an automatic update would roll guidance back."""
    from . import git_workflow as gw

    bom, text = split_instruction_bom(original)
    match = verified_block(text, "workflow", path)
    block = block_text(AGENT_RULES, "workflow")
    marker = block.split("\n", 1)[0]
    if match and match[0].split("\n", 1)[0] != marker:
        try:
            seen = gw.git(root, "log", "--full-history", "--no-patch", "--no-show-signature", "--no-textconv",
                          "--format=%H", "-1", f"-S{marker}", head, "--", path.name)
        except AgentBoxError as exc:
            raise AgentBoxError(f"Cannot read {path.name} history: {exc}") from exc
        if seen:
            raise AgentBoxError("The project has newer workflow guidance. Update agent-box on this machine")
    return bom + _replace_block(text, match, block), match is None


def refresh_guidance(root: Path, *, auto_push):
    """Compare with committed guidance so worktree-only refreshes can be recovered."""
    from . import git_workflow as gw
    from . import project_commit as owned

    name = "AGENTS.md"
    path = root / name
    branch = gw.current_branch(root)
    head = gw.head_sha(root)
    if not head:
        raise AgentBoxError("Workflow guidance requires a committed Git HEAD")
    entry = owned.tree_entry(root, head, name)
    if not entry:
        return None
    original = owned.tree_content(root, entry).decode()
    updated, restored = guidance_update(root, head, original, path)
    current = None
    if original == updated:
        current = {"status": "current", "path": str(path)}
        if branch is None or branch.startswith("ab/"):
            return current
        try:
            before = owned.snapshot(path)
            if before[0] is None or before[0] == original.encode():
                return current
            bom, text = split_instruction_bom(before[0].decode())
            match = verified_block(text, "workflow", path)
        except (AgentBoxError, OSError, UnicodeError):
            return current
        block = block_text(AGENT_RULES, "workflow")
        # An interrupted refresh leaves the index at HEAD. Staged edits are the user's.
        if (match and match[0] == block or os.environ.get("GIT_INDEX_FILE")
                or gw.git(root, "diff", "--cached", "--name-only", "--", name)):
            return current
        repaired = bom + _replace_block(text, match, block)
    if operation := gw.worktree_operation(root):
        if current:
            return current
        raise gw.busy_worktree(root, operation)
    if branch is None:
        raise AgentBoxError("HEAD is detached; check out the local base checkout to refresh guidance")
    if branch.startswith("ab/"):
        raise AgentBoxError(f"{branch} is a task branch; switch to the local base checkout to refresh guidance")
    origin = gw.has_origin(root)
    base = gw.tracking_base(root, allow_missing=True)
    if base is None and origin:
        base = gw.local_base(root)
    if base is None:
        branches = gw.git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/").splitlines()
        if [name for name in branches if not name.startswith("ab/")] == [branch]:
            base = branch
    if branch != base:
        if current:
            return current
        raise AgentBoxError(f"Check out the local base ({base or 'ambiguous without origin'}) to refresh guidance")
    if current:
        notices = []
        try:
            owned._check_checkout(root, branch, head)
            owned.write_shared_text(path, repaired, *before, recoveries=notices)
        except (AgentBoxError, OSError) as exc:
            raise AgentBoxError(f"Checkout guidance reconciliation deferred: {exc}") from exc
        return {"status": "reconciled", "path": str(path), "message": " ".join([
            "agent-box reconciled the checkout's workflow guidance with HEAD.", *notices])}
    before = owned.snapshot(path)
    if before[0] is None:
        raise AgentBoxError(f"{path} is missing from the checkout; restore it before retrying")
    working = update_block(before[0].decode(), AGENT_RULES, "workflow", path).encode()
    report = owned.commit_project_files(root, branch, head, {name: updated.encode()}, {name: (before, working)},
                                       owned.GUIDANCE_MESSAGE, publish=auto_push and origin)
    destination = " and published it to origin" if report["published"] else " locally"
    message = f"agent-box committed workflow guidance from the installed package ({report['commit'][:12]}){destination}."
    return {"status": "restored" if restored else "updated", "path": str(path), **report,
            "message": " ".join([message, *report["notices"]])}


def setup_content(root: Path, binding: Binding):
    from .config import effective_config
    from .project_config import validate
    binding.validate()
    document = binding_document(root, binding)
    # Adoption checks this plan before renaming either project.
    validate(document, root / BINDING_FILE, baseline=effective_config(include_project=False))
    content = {
        root / BINDING_FILE: json.dumps(document, indent=2, ensure_ascii=False) + "\n",
    }
    for name, body, tag in (("AGENTS.md", AGENT_RULES, "workflow"),
                            ("CLAUDE.md", "@AGENTS.md\n", "instructions")):
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise AgentBoxError(f"Refusing to replace {path}")
        if name == "CLAUDE.md" and not path.exists():
            continue
        original = path.read_bytes().decode() if path.exists() else ""
        if name == "CLAUDE.md" and "@AGENTS.md" in original and "BEGIN AGENT-BOX instructions" not in original:
            continue
        content[path] = update_block(original, body, tag, path)
    for path in content:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise AgentBoxError(f"Refusing to replace {path}")
    return content


def write_binding(root: Path, binding: Binding):
    """Tracker-only setup and the last step of cutover change just the binding."""
    binding.validate()
    path = root / BINDING_FILE
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise AgentBoxError(f"Refusing to replace {path}")
    from .project_config import save
    save(path, binding_document(root, binding))


def write_setup(root: Path, binding: Binding, *, instructions_only=False):
    from . import project_commit as owned

    names = ("AGENTS.md", "CLAUDE.md") if instructions_only else (BINDING_FILE, "AGENTS.md", "CLAUDE.md")
    originals = {root / name: owned.snapshot(root / name) for name in names}
    content = setup_content(root, binding)
    if instructions_only:
        content.pop(root / BINDING_FILE)
    written = []
    try:
        for path, text in content.items():
            original, info = originals[path]
            data = json_bytes(json.loads(text)) if path.name == BINDING_FILE else text.encode()
            owned._check_snapshot(path, originals[path])
            if original == data:
                continue
            if path.name == BINDING_FILE:
                from .project_config import save
                save(path, json.loads(text))
            else:
                atomic_write_text(path, text, info.st_mode & 0o777 if info else 0o644)
            written.append((path, data))
    except (AgentBoxError, OSError):
        for path, ours in reversed(written):
            original, info = originals[path]
            if owned.snapshot(path)[0] != ours:
                continue  # An editor saved after setup wrote the file.
            if original is None:
                path.unlink()
            else:
                atomic_write_text(path, original.decode(), info.st_mode & 0o777)
        raise
    return [str(p) for p in content]


def commit_setup(root: Path, binding: Binding, *, workflow_enabled):
    """Apply explicit local setup while keeping unstaged instruction text and overrides out of Git."""
    from . import git_workflow as gw
    from . import project_commit as owned
    from .config import effective_config
    from .migrations import PROJECT_CONFIG
    from .project_config import validate

    branch, head = gw.current_branch(root), gw.head_sha(root)
    if not head:
        raise owned.ProjectCommitDeferred("Local setup has no committed HEAD")
    names = (BINDING_FILE, "AGENTS.md", "CLAUDE.md") if workflow_enabled else (BINDING_FILE,)
    originals = {name: owned.snapshot(root / name) for name in names}
    if workflow_enabled:
        plan = setup_content(root, binding)
    else:
        binding.validate()
        plan = {root / BINDING_FILE: json_bytes(binding_document(root, binding)).decode()}
    baseline = effective_config(include_project=False)
    content, worktree = {}, {}
    for path, text in plan.items():
        name = path.name
        entry = owned.tree_entry(root, head, name)
        committed = owned.tree_content(root, entry)
        if name == BINDING_FILE:
            document = json.loads(text)
            validate(document, path, baseline=baseline)
            # An untracked configuration is explicitly included by setup. For a tracked
            # one, apply only the binding change to the committed project settings.
            base = binding_document(root, binding, data=PROJECT_CONFIG.prepare(json.loads(committed))) if entry else document
            validate(base, path, baseline=baseline)
            desired, working = json_bytes(base), json_bytes(document)
        else:
            body, tag = (AGENT_RULES, "workflow") if name == "AGENTS.md" else ("@AGENTS.md\n", "instructions")
            desired = update_block(committed.decode(), body, tag, path).encode()
            working = text.encode()
        if desired != committed or working != originals[name][0]:
            content[name] = desired
            worktree[name] = originals[name], working
    if not branch:
        raise owned.ProjectCommitDeferred("HEAD is detached")
    if branch.startswith("ab/"):
        raise owned.ProjectCommitDeferred(f"{branch} is a task branch")
    report = (owned.commit_project_files(root, branch, head, content, worktree, owned.SETUP_MESSAGE)
              if content else {"commit": None, "published": False, "notices": []})
    return [str(path) for path in plan], report
