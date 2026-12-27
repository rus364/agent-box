"""Private stdio MCP server for a single managed workflow role. Runs under python -I -S."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading


@contextlib.contextmanager
def worker_runtime(root):
    """Keep the editable package stable through any follow-up summary scout."""
    script = Path(__file__).resolve()
    if not script.parent.is_relative_to(Path(root).resolve()):
        yield
        return
    # The worker runs exclusively. Keep lazy imports, scoped tools and
    # quota subprocesses on one package until the report is delivered.
    import agent_box
    from . import runtime_bundle
    from .provider_runner import private_api_temp
    with private_api_temp({}, root) as directory:
        package = runtime_bundle.prepare(script.parent, Path(directory) / "runtime")
        original = agent_box.__path__
        agent_box.__path__ = [str(package)]
        try:
            yield
        finally:
            agent_box.__path__ = original


@contextlib.contextmanager
def work_socket(private, *, listen=False):
    """The CLI starts stdio servers with fresh descriptors, sometimes more than once."""
    from agent_box.workflow_state import open_directory
    with socket.socket(socket.AF_UNIX) as channel:
        # Keep long private paths within the Unix socket name limit.
        with open_directory(private) as directory:
            address = f"/proc/self/fd/{directory}/work.sock"
            if listen:
                channel.bind(address)
                channel.listen()
                channel.setblocking(False)
            else:
                channel.settimeout(5)
                channel.connect(address)
        yield channel


@contextlib.contextmanager
def work_locks(config):
    """A late server cannot reacquire a released workflow reservation."""
    count = config.get("work_locks", 0)
    if not count:
        yield ()
        return
    with contextlib.ExitStack() as held:
        with work_socket(Path(config["failed"]).parent) as channel:
            _, descriptors, flags, _ = socket.recv_fds(channel, 1, count)
            for fd in descriptors:
                held.callback(os.close, fd)
            if len(descriptors) != count or flags & socket.MSG_CTRUNC:
                raise OSError("Missing workflow lock")
        yield tuple(descriptors)


def names(role):
    return {"mcp__scope__" + item["name"] for item in tools(role)}


EDIT_HELP = ("edit_file(entry, old, new) is preferred for small changes. Replace one exact, unique, "
             "non-empty old fragment with new in an existing UTF-8 file.")


def role_prompt(role, root, prompt, assignment=None):
    if role == "reviewer" and "required_reads" in (assignment or {}):
        # The sealed handoff already includes managed reader instructions.
        return prompt
    if role == "worker":
        # Shell-only workers see tool names before they request the schemas.
        prompt = EDIT_HELP + "\n" + prompt
    if role == "sync":
        from .plan_sync import tool_prompt
        prompt = tool_prompt(prompt)
    return (f"Project root: {root}. Use only these scope tools: "
            + ", ".join(sorted(names(role))) + ". Paths are relative to the project.\n" + prompt)


def git_environment():
    return dict(PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")


def _checkout_roots(project, environment):
    from .git_workflow import worktree_inventory
    from .paths import folded_path
    main, worktrees = worktree_inventory(project, environ=environment)
    # The first record of a bare repository is its metadata directory.
    roots = iter(worktrees)
    if main is None:
        next(roots, None)
    return set(map(folded_path, roots))


def mounted_worktrees(binds, workspace):
    """Use the launch directory when a wider workspace or parent bind subsumes the checkout."""
    from .paths import folded_path
    if workspace is None:
        projects = {source for source, _ in binds.values() if source}
    else:
        projects = (p for p in (workspace.cwd, *workspace.cwd.parents) if p.is_relative_to(workspace.host_root))
    for project in projects:
        marker = project / ".git"
        if marker.is_file() or (marker / "worktrees").is_dir():
            roots = _checkout_roots(project, git_environment())
            if folded_path(project) in roots:
                yield project, roots


def git_path(private, environment):
    """Expose only the coordinator's Git to probes, scoped history and the tracker CLI."""
    from .paths import coordinator_path
    from .errors import AgentBoxError
    binary = shutil.which("git", path=coordinator_path(environment))
    system = shutil.which("git", path=os.defpath)
    if not binary or binary == system or system and os.path.samefile(binary, system):
        return os.defpath
    # The tracker's own repository probes also invoke Git by name. Adding
    # the installation directory would expose unrelated executable overrides.
    directory = Path(tempfile.mkdtemp(dir=private, prefix="git-bin-")).absolute()
    if os.pathsep in str(directory):
        raise AgentBoxError("Cannot represent the private Git directory on PATH")
    (directory / "git").symlink_to(binary)
    return str(directory) + os.pathsep + os.defpath


def private_profile_paths(original, config):
    """Use the launcher's account selection without reading credentials or starting a CLI."""
    from . import mcode_account
    from .errors import AgentBoxError
    from .paths import cli_private_paths, private_mcode_paths
    yield from private_mcode_paths()
    yield from cli_private_paths(original)
    account = original
    try:
        if config is not None:
            account = mcode_account.configured_environment(config)
        profile = mcode_account.profile_directory(account)
    except AgentBoxError:
        # An unavailable MiniMax account need not block an unrelated CLI.
        # Still cover explicit home overrides, even without a mounted profile.
        profile = None
        if config is not None:
            account = {**original, **config.box.env.overlay().set}
    yield from cli_private_paths(account, profile)


def private_locations(original, config, root):
    """Use the same private names for live tools, deleted paths and review inputs."""
    from .external_launch import BASELINE_ENV
    from .errors import AgentBoxError, FunesScopeError
    from .funes import standalone_paths
    from .paths import launcher_private_paths, private_path_overrides
    from .runtime import inside_box
    paths = set(launcher_private_paths(original))
    if config is not None:
        paths.update(private_path_overrides(config, original))
    paths.update(private_profile_paths(original, config))
    # A box cannot recheck the host's private registry.
    if getattr(getattr(config, "_project_base", config), "_funes_unverified", False):
        raise FunesScopeError()
    if not inside_box():
        try:
            paths.update(standalone_paths(config))
        except (AgentBoxError, OSError):
            raise FunesScopeError() from None
    if baseline := os.environ.get(BASELINE_ENV):
        paths.add(Path(baseline))
    # A deleted file can have no current target. Keep both spellings.
    # realpath also tolerates inactive profile link cycles on Python 3.11.
    paths.update(Path(root) / path for path in tuple(paths) if not path.is_absolute())
    return {Path(name) for path in paths for name in (os.path.abspath(path), os.path.realpath(path))}


def request_target(root, entry, *, read_paths=None):
    # Select the grant, snapshot and delivery receipt from the same lexical path.
    # Never resolve a link on the agent's behalf.
    if not isinstance(entry, (str, Path)) or not entry or "\0" in str(entry):
        raise RequestHint("Not found")
    # POSIX keeps a leading "//" distinct; Linux resolves it like "/".
    path = Path("/" + str(entry).lstrip("/")) if str(entry).startswith("//") else Path(entry)
    target = Path(os.path.normpath(root / path))
    # An absolute traversal may classify a refused read, but it must never
    # select a granted file, earn a page receipt or authorize a write.
    if ".." in target.parts or (path.is_absolute() and ".." in path.parts and (
            read_paths is None or any(target.is_relative_to(base) for base in (root, *read_paths)))):
        raise ScopeRejection("path_outside_scope", path="protected path")
    return target


def hidden_worktree_path(relative):
    from agent_box.paths import MANAGED_WORKTREES, folded_path

    return folded_path(relative).is_relative_to(MANAGED_WORKTREES)


OTHER_WORKTREE_HINT = "Not found. Only the assigned checkout is visible here. Use paths relative to its root."


def sibling_worktree_path(root, target):
    from agent_box.paths import MANAGED_WORKTREES

    return any(parent.parts[-len(MANAGED_WORKTREES.parts):] == MANAGED_WORKTREES.parts
               and target.is_relative_to(parent) for parent in root.parents)


def nested_git_paths(root, search, excluded):
    """An alternate object store can be a sibling of its only referring checkout."""
    from .repo_binding import NoWorktree, alternate_object_dirs, git_dir
    env = git_environment() | {"PATH": search}
    seen = set()
    # Inspect names once per assignment, never on each paged read. Skip
    # profiles, workflow data and Git internals, including relocated ones.
    for base, dirs, files in os.walk(root):
        directory = Path(base)
        checkout = ".git" in dirs or ".git" in files
        dirs[:] = [d for d in dirs if d != ".git" and os.path.join(base, d) not in excluded
                   and not hidden_worktree_path((directory / d).relative_to(root))]
        if directory == root:
            continue
        dotgit = directory / ".git"
        if "HEAD" in files and "objects" in dirs and "refs" in dirs:
            common = directory
            dirs.clear()
        elif not checkout:
            continue
        elif dotgit.is_dir() and not os.path.lexists(dotgit / "commondir"):
            common = dotgit.resolve()
        elif dotgit.is_file() or dotgit.is_dir():
            # Never apply the outer worktree's Git environment to a submodule.
            selected = env | {"GIT_DIR": str(dotgit)}
            try:
                local = git_dir(directory, environ=selected).resolve()
            except NoWorktree:
                # A stale nested pointer has no store. Errors inspecting a
                # live repository or the assignment itself remain fatal.
                continue
            yield local
            common = git_dir(directory, common=True, environ=selected).resolve()
        else:
            continue
        if common in seen:
            continue
        seen.add(common)
        yield common
        objects = common / "objects"
        if objects.is_symlink():
            yield objects.resolve()
        if os.path.lexists(objects / "info/alternates"):
            yield from alternate_object_dirs(directory, env | {"GIT_DIR": str(common)})


def project_scope(root, original, config, search, *, roots=None, history=False, pages_only=False):
    """Share exclusions between scoped file tools and instruction imports."""
    from .paths import folded_path, private_workflow_roots, worktree_names
    from .workflow_state import WORKFLOW_STATE
    git = {}
    protected = []
    project = Path(root).resolve()
    folded = folded_path(project)
    checkouts = set()

    def project_name(location):
        # Keep the actual base spelling for grant checks and Git pathspecs.
        if not location.is_relative_to(project) and folded_path(location).is_relative_to(folded):
            return project.joinpath(*location.parts[len(project.parts):])
        return location

    def family_names(locations):
        return worktree_names(locations, project, checkouts)

    selected = {k: os.environ[k] for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR") if os.environ.get(k)}
    stores = {k: os.environ[k] for k in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES") if os.environ.get(k)}
    probe = git_environment() | selected | stores
    explicit_history = history and (selected or stores)
    if not pages_only:
        probe["PATH"] = search
        dotgit = Path(root) / ".git"
        if os.path.lexists(dotgit) or selected or explicit_history:
            from .repo_binding import alternate_object_dirs, git_dir
            # The usual layout needs no subprocess. Git resolves pointer
            # files, linked worktrees and explicit directory selections.
            if not selected and dotgit.is_dir() and not os.path.lexists(dotgit / "commondir"):
                local = common = dotgit.resolve()
            else:
                local = git_dir(root, environ=probe).resolve()
                common = git_dir(root, common=True, environ=probe).resolve()
            if os.path.lexists(common / "worktrees"):
                checkouts = _checkout_roots(root, probe)
            protected = [str(local)]
            if common != local:
                protected.append(str(common))
            objects = Path(root) / (os.environ.get("GIT_OBJECT_DIRECTORY") or common / "objects")
            if objects.is_symlink():
                protected.append(str(objects.resolve()))
            if os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES") or os.path.lexists(objects / "info/alternates"):
                protected.extend(map(str, alternate_object_dirs(root, probe)))
        # Git allows both to live outside either metadata directory.
        for key in ("GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
            if value := os.environ.get(key):
                path = Path(root) / value
                protected.append(str(path.resolve()))
                if key == "GIT_INDEX_FILE":
                    protected.append(str(path.resolve()) + ".lock")
    # Workflow inputs can be stored inside the checkout. Only the current
    # assignment's explicit page grant crosses that boundary.
    workflow_roots = private_workflow_roots(original) | {WORKFLOW_STATE}
    workflow_roots.update(Path(os.path.realpath(path)) for path in tuple(workflow_roots))
    if project in workflow_roots and not pages_only:
        from .errors import AgentBoxError
        raise AgentBoxError("Workflow storage cannot be the checkout root. Select a separate workflow directory.")
    # Names outside the grants still classify refusals. Keep them out of
    # live identity checks and Git pathspecs, especially for page-only scouts.
    outside = set()
    # Keep workflow names distinct even outside the checkout. A missing
    # page may be a typo, but a private name in the same directory is not.
    workflow_paths = {str(project_name(path)) for path in family_names(workflow_roots)}
    # Protect the resolved paths even when the project refers to the
    # launcher directory through a different spelling. Never hide a whole
    # checkout just because it doubles as the configuration directory.
    locations = private_locations(original, config, root)
    if checkouts:
        locations.update(map(Path, protected))
    for location in sorted(map(project_name, family_names(locations))):
        if roots is not None and not any(base in location.parents for base in roots):
            outside.add(str(location))
        elif str(location) not in protected:
            protected.append(str(location))
    if not pages_only:
        excluded = set(protected) | workflow_paths
        for path in family_names(nested_git_paths(project, probe["PATH"], excluded)):
            if roots is not None and not path.is_relative_to(project):
                outside.add(str(path))
            elif str(path) not in excluded:
                protected.append(str(path))
                excluded.add(str(path))
    if explicit_history:
        from .repo_binding import repository_root
        from .errors import AgentBoxError
        # Resolve the coordinator's selection before the role changes cwd.
        # Never forward arbitrary Git configuration or a different checkout.
        if repository_root(root, environ=probe) != Path(root).resolve():
            raise AgentBoxError("Selected Git worktree does not match the role assignment")
        # Git decodes quoted alternate lists relative to the assigned root.
        git = dict(stores, GIT_DIR=str(local), GIT_WORK_TREE=str(Path(root).resolve()), GIT_COMMON_DIR=str(common))
    if history:
        git["PATH"] = probe["PATH"]
    return protected, sorted(workflow_paths), git, sorted(outside)


def server(route, role, private, root, read_paths, *, config=None, protected_paths=()):
    from . import runtime
    from .atomicio import atomic_write_json
    from .external_launch import builtin_environment, tracker_transport
    from .paths import MCODE_PROFILES_HOME, anchor_ca_paths, anchored_launch_paths
    # The CLI can reapply endpoint settings before it starts this server.
    # Capture the tracker's own settings before crossing that boundary.
    original = builtin_environment(os.environ)
    environment = {}
    if role == "sync":
        keys = {"HOME", "LANG", "LC_ALL", "LC_CTYPE"}
        environment = {k: v for k, v in original.items() if k in keys or tracker_transport(k)}
        environment = anchor_ca_paths(environment) | anchored_launch_paths(original)
    pages_only = role == "scout" and route.get("assignment", {}).get("pages_only")
    project = Path(root).resolve()
    paths = [Path(p).resolve() for p in read_paths]
    roots = {project, *paths}
    protected, workflow_paths, git, outside = project_scope(
        root, original, config, None if pages_only else git_path(private, original),
        roots=roots, history=role in ("sync", "reviewer"), pages_only=pages_only)
    protected.extend(str(path) for path in protected_paths if path.is_relative_to(project))
    failed = private / "tool-failed"
    own = Path(private).resolve()
    scope = private / "scope.json"
    local_workflow = [p for p in workflow_paths if Path(p).is_relative_to(project)]
    data = dict(role=role, root=str(project), paths=list(map(str, paths)),
                launcher=runtime.helper(), failed=str(failed), environment=environment, git=git,
                freehand=route.get("provider") == "freehand",
                protected=protected + local_workflow, evidence_protected=protected,
                workflow_paths=workflow_paths,
                # Launch credentials and settings live in the run's private directory.
                outside_protected=[*outside, *(() if any(base.is_relative_to(own) for base in roots) else (str(own),))],
                profiles=str(MCODE_PROFILES_HOME), work_locks=route.get("work_locks", 0),
                assignment=route.get("assignment", {}))
    if role == "worker" and route.get("timeout_notice"):
        data["timeout_notice"] = route["timeout_notice"]
    atomic_write_json(scope, data, 0o600)
    import agent_box
    script = Path(agent_box.__path__[0]) / "role_tools.py"
    if script.parent.is_relative_to(Path(root).resolve()):
        # Editable installs can run from the very tree a worker edits, and read-only
        # roles now run beside workers. Freeze the server and its lazy imports.
        from . import runtime_bundle
        script = runtime_bundle.prepare(script.parent, private / "runtime") / script.name
    server = dict(type="stdio", command=sys.executable,
                  args=["-B", "-I", "-S", "-X", "utf8", str(script), str(scope)])
    return server, failed


def uses_scope(route, role, assignment=None):
    from .routing import SCOPED_PROVIDERS
    assignment = route.get("assignment", assignment)
    if role == "worker":
        return bool((assignment or {}).get("writes") or route["provider"] == "freehand")
    return (route["provider"] in SCOPED_PROVIDERS or role == "sync"
            or role == "reviewer" and "required_reads" in (assignment or {})
            or role == "scout" and (assignment or {}).get("pages_only") is True)


HISTORY_HELP = ("Use HEAD for the recorded commit, a full lowercase hex commit ID or a unique prefix "
                "of at least four digits in the allowed history. Omitted range ends default to HEAD.")
PAGE_MAX_LINES = 2000
PAGE_RANGE_HELP = f"Use start >= 1, limit 1..{PAGE_MAX_LINES}, and offset >= 0."
# History searches on large boards can take several minutes; allow 10 minutes per
# tracker call and give managed CLIs a small margin so our own diagnostic wins.
TRACKER_CALL_TIMEOUT_SECONDS = 600
CLIENT_TOOL_TIMEOUT_SECONDS = TRACKER_CALL_TIMEOUT_SECONDS + 30
# The gate keeps Freehand 0.2.0's default 120-second MCP timeout. Answer
# before it expires or the missing receipt will invalidate the report.
FREEHAND_TRACKER_CALL_TIMEOUT_SECONDS = 110


def read_only_call(name, arguments=None):
    return (name in ("inspect_path", "history")
            or name == "tracker" and isinstance(arguments, dict)
            and arguments.get("action") in ("get", "comments", "search"))


def tools(role):
    def tool(name, description, required, **fields):
        read_only = read_only_call(name)
        return dict(name=name, description=description,
                    annotations=dict(readOnlyHint=read_only, destructiveHint=not read_only, openWorldHint=name == "tracker"),
                    inputSchema=dict(
            type="object", required=required, additionalProperties=False,
            properties={k: {"type": v} if isinstance(v, str) else v for k, v in fields.items()}))
    # MiniMax classifies a field named "path" as a native write even for
    # read-only MCP tools. The server resolves each entry under its own grants.
    result = [tool("inspect_path", "List a directory or read numbered UTF-8 lines. Use . for the project root and relative paths for "
                   "source, ignoring the CLI working directory. For evidence pages pass only the supplied absolute entry. "
                   "Start at line 1. Resume with start and character offset. " + PAGE_RANGE_HELP,
                   ["entry"], entry="string", start=dict(type="integer", minimum=1),
                   limit=dict(type="integer", minimum=1, maximum=PAGE_MAX_LINES),
                   offset=dict(type="integer", minimum=0))]
    if role == "worker":
        result.append(tool("edit_file", EDIT_HELP, ["entry", "old", "new"],
                           entry="string", old=dict(type="string", minLength=1), new="string"))
        result.append(tool("save_file", "Create or replace a project text file. Preserve line endings. Parent directories may be new. "
                           "Empty text cannot replace a non-empty file.",
                           ["entry", "text"], entry="string", text="string", executable="boolean"))
        result.append(tool("remove_file", "Remove a regular project file.", ["entry"], entry="string"))
        result.append(tool("move_file", "Move a regular project file to a new path.",
                           ["entry", "destination"], entry="string", destination="string"))
    if role in ("reviewer", "sync"):
        source = " Or read a recorded file or directory with project-relative entry and optional paging fields only." if role == "reviewer" else ""
        result.append(tool("history", "List commits with no arguments. Pass base and/or head for a range or commit for one patch. "
                           + HISTORY_HELP + " Skip commits with skip. Page with start (line 1), limit and character offset." + source,
                           [], base="string", head="string", commit="string", skip="integer", start="integer",
                           limit="integer", offset="integer", **({"entry": "string"} if source else {})))
    if role == "sync":
        result.append(tool("tracker", "Use get, comments, search (task = query), comment (text), or update (text and revision). "
                           "Use get with #number, title or URL. For ambiguity set retry_for to the original reference. "
                           "Write by ID. Unless unchanged=true, get the returned ID with canonical_id=true, verify text, then comment.",
                           ["action", "task"], action="string", task="string", text="string", revision="string",
                           include_done="boolean", comments="boolean", canonical_id="boolean", retry_for="string"))
    return result


DIAGNOSTIC_MESSAGES = {
    "prior_denial_blocked_write": "A tracker write has no confirmed result. Stop and report Sync: ERROR.",
    "tracker_outside_scope": "Tracker write is outside the assigned scope",
    "tracker_read_outside_scope": "Tracker read is outside the assigned scope",
    "pending_read_blocked_write": "Tracker writes are blocked until failed tracker reads are resolved",
    "empty_text": "Tracker text must be non-empty",
    "missing_tracker_read": "Read the source task before writing to the tracker",
    "pending_journal": "Verify and journal the previous update before updating the same task again",
    "unverified_update": "Verify the updated task with canonical_id=true before writing its journal comment",
    "missing_revision": "Tracker update requires a revision",
    "tracker_write_refused": "Tracker refused a write before dispatch",
    "tracker_description_conflict": "The update reply and reread did not confirm the submitted description",
    "tracker_read_failed": "Tracker read failed. Retry the same read before proceeding.",
    "tracker_search_failed": "Tracker search failed. Retry this search once, then continue and list it under unresolved issues.",
    "source_encoding": "Cannot read source as UTF-8",
    "source_permission": "Cannot establish source access (permission denied)",
    "unreadable_navigation": "Review navigation evidence is missing, changed, or invalid",
    "path_outside_scope": "File operation is outside the assigned scope",
    "tool_outside_scope": "Operation is outside the role",
    "tool_error": "Operation failed or outside scope",
}
FILE_DIAGNOSTIC_TOOLS = ("inspect_path", "edit_file", "save_file", "remove_file", "move_file")
DIAGNOSTIC_TOOLS = (*FILE_DIAGNOSTIC_TOOLS, "history", "tracker")
TRACKER_ACTIONS = ("update", "comment", "get", "comments", "search")
DIAGNOSTIC_FILE = "tool-diagnostics.jsonl"
DIAGNOSTIC_COUNT = 50
DIAGNOSTIC_BYTES = DIAGNOSTIC_COUNT * 512
TASK_ID = re.compile(r"(?:[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+#|[a-zA-Z][a-zA-Z0-9_]*-)?[0-9]+")
DISPLAY_COMMENT_ID = re.compile(r"[\x21-\x7e]{1,256}")


class RequestHint(ValueError):
    """A correctable request. Only safe guidance and already granted names may cross this boundary."""


class TrackerCheck(RequestHint):
    def __init__(self, code):
        super().__init__(DIAGNOSTIC_MESSAGES[code])


OUTSIDE_CHECKOUT = "outside the checkout"


def read_scope_hint(tool, code, path, arguments=None):
    return (code == "path_outside_scope" and path in (OUTSIDE_CHECKOUT, "protected path")
            and read_only_call(tool, arguments))


class ScopeRejection(ValueError):
    def __init__(self, code: str, *, path: str | None = None):
        self.code, self.message, self.path = code, DIAGNOSTIC_MESSAGES[code], path
        super().__init__(self.message)


def reject_private_path(target, protected, home):
    from agent_box.paths import folded_path, private_entry

    if (".agent-box.json" in folded_path(target).parts
            or private_entry(target, set(map(folded_path, protected)), home)):
        raise ScopeRejection("path_outside_scope", path="protected path")


def outside_path(root, target, protected, home):
    # POSIX keeps a leading "//" distinct; Linux resolves it like "/".
    target = Path("/" + str(target).lstrip("/")) if str(target).startswith("//") else target
    reject_private_path(target, protected, home)
    if sibling_worktree_path(root, target):
        return OTHER_WORKTREE_HINT
    raise ScopeRejection("path_outside_scope", path=OUTSIDE_CHECKOUT)


def workflow_read_hint(target, paths, workflow_paths, config, *, evidence):
    """An omitted round directory is recoverable only for a proven missing entry."""
    grants = [str(path) for path in paths if path.is_relative_to(target.parent)]
    if not grants or not any(target.parent.is_relative_to(root) for root in workflow_paths):
        return
    hint = "Not found. Use the supplied path under " + " or ".join(map(json.dumps, grants)) + "."
    if evidence:
        # Granted reading keeps its own exclusions and checks the leaf without following links.
        return hint
    private = (*config["evidence_protected"], *config.get("outside_protected", ()))
    reject_private_path(target, private, Path(config["profiles"]))

    # A substituted parent must not turn this check into a probe elsewhere.
    # A dangling leaf is an existing entry and keeps the usual protection.
    # O_PATH only needs search permission, like the granted reads themselves.
    with contextlib.ExitStack() as stack:
        parent = None
        for part in target.parent.parts:
            parent = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        try:
            os.lstat(target.name, dir_fd=parent)
        except FileNotFoundError as exc:
            raise RequestHint(hint) from exc
    raise ScopeRejection("path_outside_scope", path="protected path")


def _safe_task(task):
    return isinstance(task, str) and len(task) <= 128 and TASK_ID.fullmatch(task)


@contextlib.contextmanager
def open_private_file(path, *, append=False):
    """Open an owned regular receipt or capture without following links."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if append else os.O_RDONLY
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        with os.fdopen(fd, "a+b" if append else "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise PermissionError
            yield stream
    finally:
        os.close(directory)


def _safe_diagnostic_path(value):
    if not isinstance(value, str) or len(value) > 160 or not value.isprintable() or len(value.encode("utf-8")) > 160:
        return False
    path = Path(value)
    return (bool(path.parts) and not path.is_absolute() and path.as_posix() == value
            and "\\" not in value and not re.match(r"^[A-Za-z]:", value)
            and {"..", ".git", ".agent-box.json"}.isdisjoint(value.casefold().split("/")))


def diagnostic_fields(data):
    if not isinstance(data, dict):
        return None
    tool, code, message, action = (data.get(key) for key in ("tool", "code", "message", "action"))
    if not isinstance(code, str) or DIAGNOSTIC_MESSAGES.get(code) != message or message is None:
        return None
    record = dict(tool=tool if tool in DIAGNOSTIC_TOOLS else "unknown", code=code, message=message)
    if record["tool"] == "tracker" and action in TRACKER_ACTIONS:
        record["action"] = action
    if code == "path_outside_scope":
        path = data.get("path")
        if (record["tool"] in FILE_DIAGNOSTIC_TOOLS and _safe_diagnostic_path(path)
                or record["tool"] == "history" and path in (OUTSIDE_CHECKOUT, "protected path")):
            record["path"] = path
    return record


def _record_diagnostic(failed: Path, *, tool: str, code: str, message: str, action: str | None = None,
                       path: str | None = None):
    if record := diagnostic_fields(dict(tool=tool, code=code, message=message, action=action, path=path)):
        with contextlib.suppress(OSError), open_private_file(failed.with_name(DIAGNOSTIC_FILE), append=True) as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.seek(0)
            contents = stream.read(DIAGNOSTIC_BYTES)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            if len(contents) + len(line) <= DIAGNOSTIC_BYTES and contents.count(b"\n") < DIAGNOSTIC_COUNT:
                stream.write(line)


def read_diagnostics(private_dir: Path, *, limit: int = 20) -> list[dict]:
    """Read bounded metadata from complete records, including while a writer is active."""
    with contextlib.suppress(OSError), open_private_file(private_dir / DIAGNOSTIC_FILE) as stream:
        records = []
        for line in stream.read(DIAGNOSTIC_BYTES).splitlines():
            try:
                data = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if record := diagnostic_fields(data):
                records.append(record)
        return records[-min(limit, DIAGNOSTIC_COUNT):] if limit > 0 else []
    return []


def commit_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise ValueError("Invalid recorded commit")
    return value


def git_reader(root, git):
    from agent_box.git_workflow import ORIGINAL_OBJECTS
    # Ambient Git settings could redirect a query or run an external helper.
    env = git_environment() | {"GIT_DIR": ".git", "GIT_WORK_TREE": "."} | (git or {}) | ORIGINAL_OBJECTS
    prefix = ["git", "--no-pager", "-c", "core.fsmonitor=false"]

    def read(*arguments, selection=None, prefix_match=None):
        command = [*prefix, *arguments]
        if selection is None and prefix_match is None:
            return subprocess.check_output(command, cwd=root, env=env, stderr=subprocess.DEVNULL, timeout=20)
        with subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              encoding="utf-8", env=env) as process:
            # The deadline covers both a blocked pipe read and waiting for Git to exit.
            timer = threading.Timer(20, process.kill)
            timer.start()
            try:
                process.stdout.reconfigure(newline="")
                if prefix_match is not None:
                    # Rev-parse also searches unreachable objects and private refs.
                    # Stream the authorized graph to bound memory on large repositories.
                    text = None
                    for line in process.stdout:
                        if line.startswith(prefix_match):
                            if text is not None:
                                raise RequestHint(HISTORY_HELP)
                            text = commit_id(line.strip())
                    more = False
                else:
                    text, more, _ = _read_slice(process.stdout, *selection)
                if more and process.poll() is None:
                    return text
                if process.wait():
                    raise subprocess.CalledProcessError(process.returncode, command)
                return text
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()

    return read


def tree_entries(raw):
    for row in raw.split(b"\0"):
        if row:
            metadata, name = row.split(b"\t", 1)
            mode, kind, object_id = metadata.split()
            yield os.fsdecode(name), mode, kind, object_id


def recorded_path(root, path, args, read, head, protected, home, *, allow_directory=False, check_only=False):
    """Use the same private-object exclusions for a snapshot read and history entry."""
    from agent_box import git_workflow as gw
    from agent_box.paths import folded_path, native_profile_entry, private_entry

    head = commit_id(head)
    folded = set(map(folded_path, protected))
    profile_home = folded_path(home) if home.is_relative_to(root) else None

    def hidden(relative):
        # Test a child name too so a retired profile root stays hidden with its contents.
        target = root / relative
        return (".agent-box.json" in folded_path(relative).parts or private_entry(target, folded, profile_home)
                or profile_home is not None and native_profile_entry(folded_path(target / "_"), profile_home))

    if hidden(path):
        raise ScopeRejection("path_outside_scope", path="protected path")
    if hidden_worktree_path(path):
        return OTHER_WORKTREE_HINT
    tree = head
    if path.parts:
        entries = read("--literal-pathspecs", "ls-tree", "-z", "--full-tree", head, "--", str(path))
        if not entries:
            return "Not found"
        _, _, kind, object_id = next(tree_entries(entries))
        tree = object_id.decode("ascii")
    else:
        kind, object_id = b"tree", None
    specs = list(gw.private_specs(root, protected, home, read, head))
    private = gw.private_blobs(read, head, specs)
    if kind == b"blob" and object_id in private:
        raise ScopeRejection("path_outside_scope", path="protected path")
    if check_only:
        return
    if kind == b"blob":
        # A committed symlink's blob is its target text. Reading it never follows the link.
        return read("cat-file", "blob", tree, selection=_page_selection(args))
    if kind != b"tree" or not allow_directory:
        raise RequestHint("Not found")
    names = sorted(name for name, _, _, oid in tree_entries(read("ls-tree", "-z", tree))
                   if not hidden_worktree_path(path / name) and not hidden(path / name) and oid not in private)
    return page((name + "\n" for name in names), args)


def history(root, args, git=None, *, review_head=None, sync_head=None, protected=(), profiles=None,
            outside_protected=()):
    from agent_box import git_workflow as gw
    from agent_box.paths import MANAGED_WORKTREES, MCODE_PROFILES_HOME
    home = Path(profiles) if profiles is not None else MCODE_PROFILES_HOME

    skip = args.get("skip", 0)
    read = git_reader(root, git)
    pinned = review_head if review_head is not None else sync_head
    if pinned is not None:
        pinned = commit_id(pinned)
    if "entry" in args:
        if not review_head:
            raise ScopeRejection("tool_outside_scope")
        target = request_target(root, args["entry"], read_paths=())
        if not target.is_relative_to(root):
            return outside_path(root, target, (*protected, *outside_protected), home)
        if Path(args["entry"]).is_absolute():
            # A forbidden selector can name a copy of a login under an ordinary
            # filename. Check the pinned object without fetching its contents.
            recorded_path(root, target.relative_to(root), args, read, review_head, protected, home, check_only=True)
            raise ScopeRejection("path_outside_scope", path=OUTSIDE_CHECKOUT)
        if args.keys() - {"entry", "start", "limit", "offset"}:
            raise RequestHint("Use entry with optional start, limit and offset only.")
        return recorded_path(root, target.relative_to(root), args, read, review_head, protected, home,
                             allow_directory=True)

    if type(skip) is not int or skip < 0:
        raise RequestHint("Use a nonnegative integer for skip.")
    if args.keys() - {"commit", "base", "head", "skip", "start", "limit", "offset"}:
        raise RequestHint(HISTORY_HELP)
    if "commit" in args and args.keys() & {"base", "head"}:
        raise RequestHint("Use commit or a range. " + HISTORY_HELP)
    # Administrative refs and the shared object store cannot authorize a
    # commit. Resolve abbreviations and check both ends against the same refs.
    allowed = (*gw.PROJECT_REFS, pinned) if pinned else gw.PROJECT_REFS

    def resolve(value):
        if value == "HEAD" and pinned:
            return pinned
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{4,64}", value):
            raise RequestHint(HISTORY_HELP)
        width = len(pinned) if pinned else len(commit_id(read("rev-parse", "--verify", "HEAD").decode().strip()))
        if len(value) > width:
            raise RequestHint(HISTORY_HELP)
        if len(value) == width:
            return value
        match = read("rev-list", *allowed, "--", prefix_match=value)
        if match is None:
            raise RequestHint(HISTORY_HELP)
        return match

    requested = []
    if "commit" in args:
        requested = [resolve(args["commit"])]
        options = ["-1", "-p", "--root", "--diff-merges=first-parent", *requested]
    else:
        options = ["--name-only", "-100", f"--skip={skip}"]
        if "base" in args or "head" in args:
            requested = [resolve(args.get(key, "HEAD")) for key in ("base", "head")]
            options.append("..".join(requested))
        elif pinned:
            requested = [pinned]
            options.append(pinned)

    if requested and read("rev-list", "-1", *requested, "--not", *allowed, "--"):
        raise ScopeRejection("tool_outside_scope")
    selection = _page_selection(args)
    specs = list(gw.private_specs(root, protected, home, read, *requested))
    specs.append(("icase,literal", MANAGED_WORKTREES.as_posix()))
    if "commit" in args:
        blobs = gw.private_blobs(read, requested[0], specs)
        specs.extend(("literal", name) for name in gw.private_patch_paths(read, requested[0], blobs))
    exclusions = [f":(top,exclude,{kind}){name}" for kind, name in specs]
    return read("log", "--no-ext-diff", "--no-textconv", "--no-show-signature", "--no-color", "--submodule=short",
                "--ignore-submodules=none", "--format=%H %s",
                *(["--no-renames", "--full-history", "--sparse"] if exclusions else []), *options, "--", *exclusions,
                selection=selection)


def sync_environment(assignment):
    # Shell and MCP launches must agree on UTF-8, including tracker argv.
    env = {"AGENT_BOX_SYNC_PARENT": assignment["parent"], "AGENT_BOX_SYNC_SOURCE": assignment.get("source") or "",
           "LC_ALL": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
    if "scope" in assignment:
        env["AGENT_BOX_SYNC_SCOPE"] = assignment["scope"]
    return env


def tracker_write_key(arguments):
    """Match an exact CLI destination without retaining write text or revisions."""
    if not isinstance(arguments, dict):
        return None
    action, task = arguments.get("action"), arguments.get("task")
    if action not in ("update", "comment") or not isinstance(task, str) or not task:
        return None
    return hashlib.sha256(json.dumps([action, task]).encode()).hexdigest()


def tracker_attempts(private):
    """Only complete receipts can distinguish a refusal from a lost reply."""
    keys = set()
    with contextlib.suppress(OSError), open_private_file(private / "tracker-attempted") as stream:
        while line := stream.readline(66):
            if not re.fullmatch(rb"[0-9a-f]{64}\n", line):
                return None
            keys.add(line[:-1].decode("ascii"))
        return keys or None
    return None


def tracker(root, config, args, work_fds=()):
    from agent_box.atomicio import atomic_write_json
    from agent_box.tracker.core import DESCRIPTION_CHANGED_HINT, TrackerError, confirmed_comment

    failed = Path(config["failed"])
    source = config["assignment"].get("source")

    def obligation(task_id):
        return failed.with_name("journal-" + hashlib.sha256(task_id.encode()).hexdigest())

    def reread(task_id):
        return failed.with_name("reread-" + hashlib.sha256(task_id.encode()).hexdigest())

    action, task = args.get("action"), args.get("task")
    if action == "get" and isinstance(task, str) and not args.get("canonical_id"):
        # A successful retry with the same reference must clear its failed read.
        task = task.strip()
    if not isinstance(action, str) or not action:
        raise RequestHint("Specify a tracker action and task.")
    if action not in TRACKER_ACTIONS:
        raise ScopeRejection("tool_outside_scope")
    if (not isinstance(task, str) or "\0" in task or action != "search" and not task
            or action in ("update", "comment", "comments") and task.startswith("-")):
        raise RequestHint("Specify a valid task reference or search query.")

    data = args.get("text") if action in ("comment", "update") else ""
    env = dict(config["environment"])
    env["PATH"] = os.defpath
    env.update(config.get("git", {}))
    env["AGENT_BOX_SYNC_EXECUTOR"] = "1"
    env.update(sync_environment(config["assignment"]))
    if action in ("comment", "update"):
        if failed.with_name("tracker-pending").exists():
            raise ScopeRejection("prior_denial_blocked_write")
        if any(failed.parent.glob("pending-read-*")):
            raise TrackerCheck("pending_read_blocked_write")
        if not isinstance(data, str) or not data.strip():
            raise TrackerCheck("empty_text")
        if source and not failed.with_name("tracker-read").exists():
            raise TrackerCheck("missing_tracker_read")
        journal = obligation(task)
        if action == "update":
            if journal.exists():
                raise TrackerCheck("pending_journal")
            revision = args.get("revision")
            if not isinstance(revision, str) or not revision.strip() or "\0" in revision:
                raise TrackerCheck("missing_revision")
        if source:
            # Only the tracker can tell whether a different spelling names a pending update.
            # An update left by an earlier run may be journaled once, after this run has read the task.
            journals = {}
            for ident in config["assignment"].get("unjournaled", ()) if action == "comment" else ():
                with contextlib.suppress(OSError, ValueError):
                    journals[ident] = _read_receipt(reread(ident))
            for path in failed.parent.glob("journal-*"):
                receipt = _read_receipt(path)
                journals[receipt["task"]] = receipt["digest"] if receipt["verified"] else None
            if action == "comment" and not any(journals.values()):
                raise TrackerCheck("unverified_update")
            env["AGENT_BOX_SYNC_JOURNALS"] = json.dumps(journals)

    def diagnostic(code):
        _record_diagnostic(failed, tool="tracker", action=action,
                           code=code, message=DIAGNOSTIC_MESSAGES[code])

    cmd = [*config["launcher"], "tracker", action]
    if action == "get":
        if args.get("canonical_id"):
            cmd.append("--canonical-id")
        plain = [*cmd, "--no-comments", "--", task]
        cmd = [*cmd, "--comments", "--", task] if args.get("comments") else plain
    elif action == "search":
        if args.get("include_done"):
            cmd.append("--include-done")
        cmd.extend(["--", task])
    else:
        cmd.append(task)
        if action == "comment":
            cmd.extend(["--file", "-"])
        elif action == "update":
            # One token, so an option-like revision cannot be parsed as another flag.
            cmd.extend([f"--revision={args['revision']}", "--description-file", "-"])
    if action in ("comment", "update"):
        # A lost reply cannot prove a mutation did not reach the tracker.
        # Preserve the original target across a lost reply or a second
        # tool call. Never retain description, comment or error text.
        with failed.with_name("tracker-pending").open("x") as marker:
            json.dump({"action": action, "task": task}, marker)
        attempted = failed.with_name("tracker-attempted")
        first_attempt = not attempted.exists()
        attempted.touch()
    pending = None
    if action in ("get", "comments", "search"):
        key = hashlib.sha256(json.dumps(cmd).encode()).hexdigest()
        prefix = "pending-search-" if action == "search" else "pending-read-"
        pending = Path(config["failed"]).with_name(prefix + key)
    try:
        result = subprocess.run(cmd, cwd=root, env=env, input=data, encoding="utf-8", capture_output=True,
                                timeout=(FREEHAND_TRACKER_CALL_TIMEOUT_SECONDS if config.get("freehand")
                                         else TRACKER_CALL_TIMEOUT_SECONDS),
                                pass_fds=work_fds if action in ("comment", "update") else ())
        if result.returncode:
            if isinstance(result.stderr, str):
                try:
                    detail = json.loads(result.stderr)
                except ValueError:
                    detail = None
                bad_reference = isinstance(detail, dict) and detail.get("invalid_reference") is True
                if action in ("get", "comments") and isinstance(detail, dict):
                    if detail.get("outside_sync_scope") is True:
                        diagnostic("tracker_read_outside_scope")
                        return DIAGNOSTIC_MESSAGES["tracker_read_outside_scope"]
                    if bad_reference:
                        return "Use get with a task reference, then retry with its exact ID."
                    if detail.get("category") == "not-found":
                        return "Not found"
                # Only a proved pre-dispatch refusal can be retried in this turn.
                if (action in ("comment", "update") and isinstance(detail, dict)
                        and detail.get("write_dispatched") is False):
                    missing = detail.get("category") == "not-found"
                    if source and not (missing or bad_reference or detail.get("outside_sync_scope")):
                        journal = obligation(detail.get("canonical_id", task.strip()))
                        failed.with_name("pending-read-refused-" + journal.name).touch()
                    # A refused first request has no effects. A later
                    # refusal cannot retract an earlier dispatched write.
                    if first_attempt:
                        attempted.unlink()
                    failed.with_name("tracker-pending").unlink()
                    if detail.get("outside_sync_scope"):
                        raise ScopeRejection("tracker_outside_scope")
                    if bad_reference:
                        return "Use the exact task ID returned by get."
                    if missing:
                        return "Not found"
                    diagnostic("tracker_write_refused")
                    if source:
                        target = (f"task {detail['canonical_id']} with canonical_id=true" if "canonical_id" in detail
                                  else "the same reference with get (omit canonical_id)")
                        return (f"Tracker refused {action} before dispatch. Reread {target} "
                                "before correcting the write or report Sync: ERROR.")
                    return DIAGNOSTIC_MESSAGES["tracker_write_refused"]
                if action == "get" and isinstance(detail, dict) and (choices := detail.get("ambiguous_ids")):
                    # The tracker has already checked read scope for each ID.
                    # Never pass through stderr or choose between candidates here.
                    if not isinstance(choices, list) or not all(isinstance(i, str) and i.strip() for i in choices):
                        raise ValueError
                    comments = bool(args.get("comments"))
                    atomic_write_json(pending, [choices, comments, task], 0o600)
                    required = " Include comments=true." if comments else ""
                    return (f"Ambiguous task. Retry get with a verified task URL or one of "
                            f"{json.dumps(choices)} with canonical_id=true. Set retry_for to the original reference.{required}")
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        if pending is None:
            raise
        # MiniMax permanently fails a turn on an MCP tool error. Return a
        # diagnostic as data; failed get/comments still require retry, while a
        # failed search becomes a warning if it remains unresolved.
        pending.touch()
        code = "tracker_search_failed" if action == "search" else "tracker_read_failed"
        diagnostic(code)
        return DIAGNOSTIC_MESSAGES[code]
    if pending is not None:
        def clear_transient(path):
            # Nonempty records require an explicit choice even if a title
            # or visible number becomes unique on a subsequent read.
            if path.exists() and not path.stat().st_size:
                path.unlink()

        clear_transient(pending)
        if action == "get":
            if source:
                found = json.loads(result.stdout)
                canonical = str(found["id"])
                retry_for = args.get("retry_for")
                if isinstance(retry_for, str) and (args.get("canonical_id") or task.startswith(("https://", "http://"))):
                    for retry in failed.parent.glob("pending-read-*"):
                        if record := retry.read_text():
                            choices, comments, reference = json.loads(record)
                            if (reference == retry_for.strip() and canonical in choices
                                    and (not comments or args.get("comments"))):
                                retry.unlink()
                # A refusal before resolution is keyed by the spelling used for the write.
                for reference in {task, canonical}:
                    clear_transient(failed.with_name("pending-read-refused-" + obligation(reference).name))
                journal = obligation(canonical)
                if journal.exists():
                    update = json.loads(journal.read_text())
                    # A later edit can race even the first get. Keep a conflict only
                    # if neither the update reply nor a reread ever showed our text.
                    conflict = failed.with_name("pending-read-conflict-" + journal.name)
                    changed = hashlib.sha256(found["description"].encode()).hexdigest() != update["digest"]
                    if changed and not (update["verified"] or update["reply_matched"]):
                        conflict.touch()
                    if conflict.exists():
                        diagnostic("tracker_description_conflict")
                        return f"Could not confirm the update to task {canonical}. Stop and report Sync: ERROR."
                    if changed:
                        result.stdout = json.dumps({**found, "hint": DESCRIPTION_CHANGED_HINT}, ensure_ascii=False)
                    if not update["verified"]:
                        atomic_write_json(journal, {**update, "verified": True}, 0o600)
                        failed.with_name("tracker-verified").touch()
                elif (canonical in config["assignment"].get("unjournaled", ())
                      and not (reread(canonical).exists() and _read_receipt(reread(canonical)) is None)):
                    atomic_write_json(reread(canonical), hashlib.sha256(found["description"].encode()).hexdigest(), 0o600)
                if canonical == source:
                    failed.with_name("tracker-read").touch()
            if args.get("comments"):
                key = hashlib.sha256(json.dumps(plain).encode()).hexdigest()
                clear_transient(pending.with_name("pending-read-" + key))
    else:
        if source and action == "update":
            saved = json.loads(result.stdout)
            canonical = str(saved["id"])
            if saved.get("unchanged") is True:
                # A no-op owns no journal and cannot erase an earlier write attempt.
                if first_attempt:
                    attempted.unlink()
                failed.with_name("tracker-pending").unlink()
                return result.stdout
            # Retain the target until the journal is confirmed, even if
            # the CLI stops before it can report the affected tasks.
            digest = hashlib.sha256(data.encode()).hexdigest()
            atomic_write_json(obligation(canonical), {"task": canonical, "digest": digest, "verified": False,
                                                      "reply_matched": saved.get("description") == data}, 0o600)
        elif action == "comment":
            try:
                saved = confirmed_comment(json.loads(result.stdout))
                comment = str(saved["id"])
                task = saved.get("canonical_id", task)
            except TrackerError:
                raise ValueError from None
            # The provider can time out after any confirmed write. Preserve
            # each receipt even if this task is edited again in the same run.
            key = hashlib.sha256(json.dumps([task, comment]).encode()).hexdigest()
            # Bound the receipt even when the tracker returns a large opaque ID.
            # The marker's spaces keep it distinct from IDs eligible for display.
            receipt_id = comment if DISPLAY_COMMENT_ID.fullmatch(comment) else "(opaque comment ID)"
            atomic_write_json(failed.with_name("confirmed-" + key), {"task": task, "comment": receipt_id}, 0o600)
            if obligation(task).exists():
                obligation(task).unlink()
            else:
                failed.with_name("tracker-verified").touch()
            if reread(task).exists():
                atomic_write_json(reread(task), None, 0o600)
        # The journal is retired after the comment lands. Keep both operation keys
        # until the launcher can compare the provider's failed calls.
        with open_private_file(attempted, append=True) as stream:
            stream.write((tracker_write_key(args) + "\n").encode("ascii"))
        failed.with_name("tracker-pending").unlink(missing_ok=True)
    return result.stdout


def _read_receipt(path):
    with open_private_file(path) as stream:
        return json.loads(stream.read(4096))


def outstanding_updates(private, clean):
    """Expose only redacted task identities and progress, never the content hash."""
    updates = []
    for path in private.glob("journal-*"):
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RecursionError):
            record = _read_receipt(path)
            if not _safe_task(record["task"]):
                continue
            stage = "verified" if record["verified"] else "updated"
            if (private / ("pending-read-conflict-" + path.name)).exists():
                stage = "conflict"
            updates.append({"task": clean(record["task"]), "stage": stage})
    return sorted(updates, key=lambda update: update["task"])


def sync_evidence(private, clean):
    from agent_box.tracker.core import TrackerError, confirmed_comment

    evidence = {}
    if updates := outstanding_updates(private, clean):
        evidence["outstanding_updates"] = updates
    confirmed = []
    for path in sorted(private.glob("confirmed-*")):
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RecursionError, TrackerError):
            record = _read_receipt(path)
            comment = record["comment"]
            if _safe_task(record["task"]) and isinstance(comment, str):
                confirmed_comment({"id": comment})
                display = clean(comment) if DISPLAY_COMMENT_ID.fullmatch(comment) else "(opaque)"
                confirmed.append({"task": clean(record["task"]), "comment": display})
    if confirmed:
        evidence["confirmed_updates"] = confirmed
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RecursionError):
        pending = _read_receipt(private / "tracker-pending")
        if pending["action"] in ("update", "comment") and _safe_task(pending["task"]):
            evidence["unconfirmed_write"] = {"action": pending["action"], "task": clean(pending["task"])}
    return evidence


@contextlib.contextmanager
def write_parent(parent, name):
    """Roll back newly created parents inside out while their parent fds are still pinned."""
    try:
        os.mkdir(name, dir_fd=parent)
    except FileExistsError:
        yield
        return
    created = os.stat(name, dir_fd=parent, follow_symlinks=False)
    try:
        yield
    except BaseException:
        # A concurrent replacement or a new child belongs to its writer.
        # rmdir refuses nonempty directories and never traverses their contents.
        with contextlib.suppress(OSError):
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if os.path.samestat(created, current):
                os.rmdir(name, dir_fd=parent)
        raise


def git_metadata(fd):
    """Recognize nested Git directories on traversal without scanning the entire project."""
    def present(entry):
        try:
            os.stat(entry, dir_fd=fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    return present("HEAD") and (present("commondir") or present("objects") and present("refs"))


def check_location(fd, expected, *, changed=ValueError):
    # A pinned directory survives a rename out of the assigned tree.
    # Reopening by name could instead follow a substituted ancestor.
    if os.readlink(f"/proc/self/fd/{fd}") != os.path.abspath(expected):
        raise changed


@contextlib.contextmanager
def at_location(fd, expected, *, changed=ValueError):
    """A rename racing the operation prevents success without masking an earlier failure."""
    check_location(fd, expected, changed=changed)
    yield
    check_location(fd, expected, changed=changed)


def file_snapshot(path, expected, *, renamed=False, for_edit=False):
    """A rename changes ctime, and an editor may restore both size and mtime."""
    from agent_box.atomicio import _access_identity, _shared_attributes
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not os.path.samestat(opened, expected) or _access_identity(opened) != _access_identity(expected)
                or opened.st_mtime_ns != expected.st_mtime_ns or opened.st_size != expected.st_size
                or not renamed and opened.st_ctime_ns != expected.st_ctime_ns):
            raise ValueError
        # Derive the edit from the same bytes we verify after the exchange.
        # As for inspect_path, another hard link could name a private file.
        if for_edit and opened.st_nlink != 1:
            raise ValueError
        contents = stream.read() if for_edit else None
        hasher = hashlib.sha256(contents) if for_edit else hashlib.file_digest(stream, "sha256")
        attributes = _shared_attributes(stream.fileno())
        after = os.lstat(path)
        if not os.path.samestat(opened, after) or opened.st_ctime_ns != after.st_ctime_ns:
            raise ValueError
        return (hasher.digest(), attributes), contents


def same_revision(path, expected, revision):
    try:
        current, _ = file_snapshot(path, expected, renamed=True)
        return current == revision
    except (OSError, ValueError):
        return False


def checked_rename(source, destination, original, parents, *, replaced=None, retire=False, claim=False,
                   displaced=None, candidate=None):
    """Keep both files recoverable until the pinned parents and entries are verified."""
    from agent_box.atomicio import _rename_shared_file

    def check_parents():
        for fd, expected in parents:
            check_location(fd, expected)

    def matches(path, info, revision=None):
        if revision is not None:
            return same_revision(path, info, revision)
        return os.path.samestat(os.lstat(path), info)

    exchange = replaced is not None
    if not matches(source, original) or exchange and not matches(destination, replaced):
        raise ValueError
    check_parents()
    _rename_shared_file(source, destination, exchange=exchange)
    try:
        check_parents()
        if not matches(destination, original, candidate) or exchange and not matches(source, replaced):
            raise ValueError
        if retire or exchange:
            old = destination if retire else source
            if not same_revision(old, original if retire else replaced, displaced):
                raise ValueError
            check_parents()
            os.unlink(old)
    except (OSError, ValueError):
        # A concurrent save displaced to our private staging name belongs
        # back at the live name, provided our staged file is still there.
        # Moves and removals restore only into a vacant name.
        if retire or claim or matches(destination, original, candidate):
            _rename_shared_file(destination, source, exchange=exchange)
        raise


def move_file(source, destination, original, parents):
    from agent_box.atomicio import _rename_shared_file
    # A different inode at a public destination could be an editor's save
    # on either side of the move. Verify the source under a private name
    # before publishing it, so rollback never takes a destination edit.
    staged = source.with_name(".agent-box-move-" + secrets.token_hex(16))
    checked_rename(source, staged, original, parents, claim=True)
    try:
        checked_rename(staged, destination, original, parents)
    except (ValueError, OSError):
        if os.path.lexists(staged):
            _rename_shared_file(staged, source, exchange=False)
        raise


class SourcePermissionError(PermissionError):
    """A read within the assigned paths could not establish access to the source."""


@contextlib.contextmanager
def source_access():
    try:
        yield
    except PermissionError as exc:
        raise SourcePermissionError from exc


class NavigationEvidenceError(Exception):
    pass


class InvalidPageRange(RequestHint):
    def __init__(self):
        super().__init__("Invalid read range. " + PAGE_RANGE_HELP + " Retry the read with a valid range.")


@contextlib.contextmanager
def navigation_access():
    try:
        yield
    except (OSError, UnicodeDecodeError) as exc:
        raise NavigationEvidenceError from exc


def edited_text(contents, old, new):
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ScopeRejection("source_encoding") from exc
    start = text.find(old)
    if start < 0:
        raise RequestHint("Old fragment not found. Reread the file and match it exactly.")
    # Overlapping matches are ambiguous too.
    if text.find(old, start + 1) >= 0:
        raise RequestHint("Old fragment matches more than once. Add surrounding context.")
    return text[:start] + new + text[start + len(old):]


OVERLAP_PATCH = "base-overlap.diff"
PATCH_VIEWS = ("full.diff", "delta.diff", OVERLAP_PATCH)


def patch_receipt_path(private, entry):
    return private / ("read-base-overlap" if entry == OVERLAP_PATCH else "read-patch")


def file_tool(root, paths, name, args, writes=(), protected=(), profiles=None, *,
              with_source=False, patch_receipt=None, nav_binding=None, nav_cache=None, pinned_head=None, git=None,
              outside_protected=(), missing_hint=None):
    """Evidence reads also report whether the selected file slice delivered source content."""
    from agent_box.paths import MCODE_PROFILES_HOME, folded_path, private_entry, private_identities
    from agent_box.review_navigation import (
        NAV_CHECKSUMS, NAV_DIR, NAV_HEADER_PREFIX, NAV_INDEX_PAGE_PATTERN, NAV_PAGE_MAX_BYTES, NAV_PAGE_PATTERN,
        NAV_PATCH_PAGE_PATTERN, nav_inventory_delivered, nav_page_fits, nav_page_listed,
        display_patch_slice, nav_patch_delivered, verify_nav_page_digest,
    )
    write = name != "inspect_path"
    target = request_target(root, args.get("path"), read_paths=None if write else paths)
    home = Path(profiles) if profiles is not None else MCODE_PROFILES_HOME
    base = next((base for base in (root, *paths) if target.is_relative_to(base)), None)
    if base is None:
        hint = outside_path(root, target, (*protected, *outside_protected), home)
        return (hint, False) if with_source else hint
    if base == root and hidden_worktree_path(target.relative_to(root)):
        # A sibling's ordinary file gets the hint; its private metadata still denies.
        if private_entry(target, set(map(folded_path, protected)), home if home.is_relative_to(root) else None):
            raise ScopeRejection("path_outside_scope", path="protected path")
        return (OTHER_WORKTREE_HINT, False) if with_source else OTHER_WORKTREE_HINT
    relative = target.relative_to(base)
    if pinned_head is not None and not write and base == root:
        return recorded_path(root, relative, args, git_reader(root, git), pinned_head, protected, home,
                             allow_directory=True)
    parts = relative.parts
    if (write and (not parts or ".agent-box.json" in parts)
            or private_entry(target, set(map(folded_path, protected)), home if home.is_relative_to(root) else None)):
        raise ScopeRejection("path_outside_scope", path="protected path")
    leaf = parts[-1] if parts else "."
    in_nav = not write and base in paths and parts[:1] == (NAV_DIR,)
    if in_nav and (len(parts) != 2 or len(leaf) > 64 or not NAV_PAGE_PATTERN.fullmatch(leaf)):
        if NAV_CHECKSUMS in parts:
            raise ScopeRejection("path_outside_scope", path="protected path")
        raise RequestHint("Invalid navigation page selector. Use exact filenames linked from nav/index-000001.txt.")
    if write and (base != root or not any(
            root / p in target.parents if p == "." or p.endswith("/") else target == root / p for p in writes)):
        refused = OUTSIDE_CHECKOUT if base != root else relative.as_posix()
        raise ScopeRejection("path_outside_scope", path=refused if _safe_diagnostic_path(refused) else "invalid path")
    if name == "save_file" and (not isinstance(args.get("text"), str) or type(args.get("executable", False)) is not bool):
        raise RequestHint("Use text and an optional boolean executable.")
    if name == "edit_file" and (not isinstance(args.get("old"), str) or not args["old"]
                                or not isinstance(args.get("new"), str)):
        raise RequestHint("Supply a non-empty old string and a new string.")
    if name == "move_file" and not args.get("destination"):
        raise RequestHint("Supply a destination.")
    # The same entry can have another spelling on a case-insensitive mount.
    # Compare identities before descending into a directory or changing a leaf.
    excluded = private_identities(protected)

    def check_entry(info):
        if (info.st_dev, info.st_ino) in excluded:
            raise ValueError

    def patch_delivery(directory, selected):
        raw = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(raw, "rb") as stream:
            info = os.fstat(raw)
            check_entry(info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            return _patch_delivered(stream, selected)

    create = name in ("save_file", "destination")
    # Keep the directory open across replacement. Never follow a project link
    # or truncate an inode that could have another name outside the checkout.
    with contextlib.ExitStack() as stack:
        if not write:
            # Traversal and any second read of the original patch need the
            # same missing-evidence response as the final source file.
            stack.enter_context(navigation_access() if in_nav else source_access())
        fd = base_fd = None
        parent = base
        for part in [str(base), *parts[:-1]]:
            if create and fd is not None:
                check_location(fd, parent)
                stack.enter_context(write_parent(fd, part))
            if fd is not None:
                parent /= part
            try:
                fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError as exc:
                if fd is None or create or in_nav:
                    raise
                raise RequestHint("Not found") from exc
            except NotADirectoryError as exc:
                # O_NOFOLLOW can also return ENOTDIR for a symlink.
                if fd is None or write or in_nav:
                    raise
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                check_entry(info)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    raise RequestHint("Not found") from exc
                raise
            stack.callback(os.close, fd)
            if base_fd is None:
                base_fd = fd
            check_entry(os.fstat(fd))
            if git_metadata(fd):
                raise ValueError
            excluded.update(private_identities((".git", ".agent-box.json") if write else (".git",), dir_fd=fd))
        try:
            info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            check_entry(info)
        except FileNotFoundError as exc:
            if in_nav:
                listed = nav_page_listed(base_fd, fd, leaf, binding=nav_binding, cache=nav_cache)
                if listed is not False:
                    raise NavigationEvidenceError from exc
            if not create:
                raise RequestHint(missing_hint or "Not found") from exc
            info = None
        if in_nav and (not stat.S_ISREG(info.st_mode) or info.st_size > NAV_PAGE_MAX_BYTES):
            raise NavigationEvidenceError
        if info and not stat.S_ISREG(info.st_mode):
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError
            if write:
                raise RequestHint("Not found")
        entry = Path(f"/proc/self/fd/{fd}") / leaf
        parents = [(fd, parent)]
        if name == "remove_file":
            retired = entry.with_name(".agent-box-retire-" + secrets.token_hex(16))
            displaced, _ = file_snapshot(entry, info)
            checked_rename(entry, retired, info, parents, retire=True, displaced=displaced)
            return "Removed"
        if name == "move_file":
            hint = file_tool(root, paths, "destination", dict(path=args["destination"], source=(fd, parent, entry, info)),
                             writes, protected, profiles, outside_protected=outside_protected)
            return hint or "Moved"
        if name == "destination":
            if info is not None:
                raise RequestHint("Move requires an unused destination.")
            source, old, original, opened = args["source"]
            move_file(original, entry, opened, [(source, old), *parents])
            return
        if write:
            from agent_box.atomicio import _shared_attributes, preserve_access
            displaced, contents = file_snapshot(entry, info, for_edit=name == "edit_file") if info else (None, None)
            if info and (info.st_mode & (stat.S_ISUID | stat.S_ISGID) or "security.capability" in displaced[1]):
                raise ValueError
            if name == "edit_file":
                text = edited_text(contents, args["old"], args["new"])
            else:
                text = args["text"]
                if not text and info and info.st_size:
                    raise RequestHint("Cannot clear a non-empty file. Use edit_file for changes or remove_file for removal.")
            tmp, temp = tempfile.mkstemp(prefix=".agent-box-edit-", dir=f"/proc/self/fd/{fd}")
            staged = os.fstat(tmp)
            candidate = None
            try:
                with os.fdopen(tmp, "w", encoding="utf-8", newline="") as out:
                    out.write(text)
                    out.flush()
                    if info:
                        preserve_access(tmp, info, displaced[1])
                    if name == "save_file" and "executable" in args:
                        mode = info.st_mode & 0o777 if info else 0o600
                        mode = mode | stat.S_IXUSR if args["executable"] else mode & ~0o111
                        os.fchmod(tmp, mode)
                    staged = os.fstat(tmp)
                    candidate = (hashlib.sha256(text.encode()).digest(), _shared_attributes(tmp))
                checked_rename(temp, entry, staged, parents, replaced=info, displaced=displaced, candidate=candidate)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    if (os.path.samestat(staged, os.lstat(temp))
                            and (candidate is None or same_revision(temp, staged, candidate))):
                        os.unlink(temp)
            return "Saved"
        changed = NavigationEvidenceError if in_nav else ValueError
        stack.enter_context(at_location(fd, parent, changed=changed))
        # Reject aliases before interpreting an access denial as missing evidence.
        regular = stat.S_ISREG(info.st_mode)
        if regular and info.st_nlink != 1:
            raise changed
        src = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        stack.callback(os.close, src)
        stack.enter_context(at_location(src, target, changed=changed))
        opened = os.fstat(src)
        if not os.path.samestat(info, opened):
            raise changed
        # The other names of a hard-linked file can belong to an excluded
        # profile or another checkout. The directory grant cannot prove otherwise.
        if regular and opened.st_nlink != 1:
            raise changed
        if in_nav:
            raw = os.read(src, NAV_PAGE_MAX_BYTES + 1)
            if (len(raw) != info.st_size or not raw.startswith(NAV_HEADER_PREFIX)
                    or not raw.endswith(b"\n") or not nav_page_fits(raw)
                    or not verify_nav_page_digest(base_fd, fd, leaf, raw, binding=nav_binding, cache=nav_cache)
                    or os.fstat(src).st_ctime_ns != info.st_ctime_ns):
                raise NavigationEvidenceError
            # Use the same LF-delimited physical lines for numbering and recovery.
            page_text = raw.decode("utf-8")
            lines = io.StringIO(page_text)
            recovery = bool(args.keys() & {"start", "limit", "offset"})
            if recovery:
                try:
                    text, _, source = _read_page(lines, args)
                except InvalidPageRange as exc:
                    raise RequestHint(
                        f"Invalid navigation slice arguments: start >= 1, 1 <= limit <= {PAGE_MAX_LINES}, offset >= 0"
                    ) from exc
                if text == "":
                    text = "End of navigation page. Retry with an earlier start or offset."
                    source = False
            else:
                text = "".join(f"{i}\t{line}" for i, line in enumerate(lines, 1))
                source = True
            if not nav_page_fits(text.encode("utf-8")):
                raise NavigationEvidenceError
            if not with_source:
                return text
            if NAV_PATCH_PAGE_PATTERN.fullmatch(leaf):
                if not source or patch_receipt is not None and patch_receipt.exists():
                    return text, False
                return text, nav_patch_delivered(page_text, text, start=args.get("start", 1),
                                                 offset=args.get("offset", 0))
            if NAV_INDEX_PAGE_PATTERN.fullmatch(leaf):
                rows = text
                if recovery and args.get("offset") and text.startswith(f"{args.get('start', 1)}\t"):
                    # A partial physical line can expose text that looks like a row label.
                    rows = text.partition("\n")[2]
                return text, source and nav_inventory_delivered(rows)
            return text, False

        patch = with_source and leaf in PATCH_VIEWS
        if stat.S_ISDIR(info.st_mode):
            if git_metadata(src):
                raise ValueError
            hidden = {Path(p).name for p in protected if Path(p).parent == target}
            hidden.add(".git")
            lines = (entry + "\n" for entry in sorted(os.listdir(src))
                     if entry not in hidden and (base != root or not hidden_worktree_path(relative / entry)))
        else:
            if re.fullmatch(r"page-[0-9]{6}\.txt", leaf) and not args.keys() & {"start", "limit", "offset"}:
                # Required pages must fit one call even for a page of blank lines.
                from agent_box.text_delivery import METADATA_BYTES, PAGE_BYTES
                bound = PAGE_BYTES + METADATA_BYTES
                if info.st_size <= bound:
                    raw = os.read(src, bound + 1)
                    if raw.startswith(b"agent-box text ") and len(raw) == info.st_size:
                        text = raw.decode("utf-8")
                        return (text, True) if with_source else text
                    os.lseek(src, 0, os.SEEK_SET)
            # Git numbers lines by LF, including when a line contains a lone CR.
            newline = "\n" if patch else ""
            errors = "surrogateescape" if patch else "strict"
            lines = stack.enter_context(os.fdopen(src, encoding="utf-8", errors=errors, newline=newline, closefd=False))
        if not with_source:
            return page(lines, args)
        selected = set() if patch else None
        text, _, source = _read_page(lines, args, selected=selected)
        if patch:
            text = display_patch_slice(text)
        if patch and source:
            if patch_receipt is not None and patch_receipt.exists():
                return text, False
            source = patch_delivery(fd, selected)
        return text, source and regular


def page(lines, args):
    return _read_page(lines, args)[0]


def _patch_delivered(stream, selected):
    """Match delivered line numbers against the original Git patch, never its display markup."""
    metadata = (b"Binary files ", b"old mode ", b"new mode ", b"new file mode ", b"deleted file mode ",
                b"rename from ", b"rename to ", b"copy from ", b"copy to ")
    in_hunk = text = detail = False
    last = max(selected)
    number = 0
    while line := stream.readline(65536):
        number += 1
        if line.startswith(b"diff --git "):
            in_hunk = False
        elif line.startswith(b"@@ -"):
            in_hunk = text = True
        elif number in selected:
            if in_hunk and line.startswith((b"+", b"-")):
                return True
            if line.startswith(metadata):
                detail = True
        # A metadata read qualifies only if no file has a text hunk.
        if number >= last and (text or not detail):
            return False
        while line and not line.endswith(b"\n"):
            line = stream.readline(65536)
    return detail and not text


def _page_selection(args):
    start, count = args.get("start", 1), args.get("limit", 200)
    offset = args.get("offset", 0)
    if (type(offset) is not int or offset < 0 or type(start) is not int or start < 1
            or type(count) is not int or not 1 <= count <= PAGE_MAX_LINES):
        raise InvalidPageRange
    return start, count, offset


def _read_page(lines, args, *, selected=None):
    return _read_slice(lines, *_page_selection(args), selected=selected)


def _read_slice(lines, start, count, offset, *, selected=None):
    result = []
    size = 0
    source = False
    def chunks():
        if not hasattr(lines, "readline"):
            yield from enumerate(lines, 1)
            return
        # A single source line can be much larger than the role's memory.
        # Beyond the requested range one character proves there is another page.
        number = 1
        pending_cr = False
        while True:
            limit = 1 if number >= start + count else 65537 - size
            chunk = lines.readline(limit)
            if not chunk:
                return
            if pending_cr and chunk != "\n":
                number += 1
            yield number, chunk
            # A bounded readline can split CRLF. Wait for the next chunk
            # before treating a trailing CR at the boundary as a lone CR.
            pending_cr = selected is None and len(chunk) == limit and chunk.endswith("\r")
            if not pending_cr and chunk.endswith("\n" if selected is not None else ("\r", "\n")):
                number += 1

    previous = None
    cursor = 0
    for i, line in chunks():
        if i < start:
            continue
        if i > start and offset > cursor and previous is None:
            # An unread tail still needs early Git process shutdown.
            return "", True, False
        if i >= start + count or size == 65536 and i != previous:
            result.append(f"[more at line {i}]")
            return "".join(result), True, source
        skip = max(0, offset - cursor) if i == start else 0
        if i == start and skip >= len(line):
            cursor += len(line)
            continue
        if i != previous:
            result.append(f"{i}\t")
            previous = i
            if i != start:
                cursor = 0
        shown = line[skip:skip + 65536 - size]
        if shown.strip():
            source = True
            if selected is not None:
                selected.add(i)
        cursor += len(line)
        result.append(shown)
        if skip + len(shown) < len(line):
            result.append(f"\n[more at line {i}, offset {cursor - len(line) + skip + len(shown)}]")
            return "".join(result), True, source
        size += len(shown)
    return "".join(result), False, source


def delivery_lock(private, *, timeout=None):
    """Keep a flushed reply and its receipt together across managed shutdown."""
    from agent_box.runtime import host_coordination_lock
    return host_coordination_lock(private / "delivery.lock", timeout=timeout)


def record_delivery(private, reading, entry, text):
    """Only complete pages from this attempt can advance the ordered reading."""
    from agent_box.review_navigation import NAV_DIR, NAV_INDEX_PAGE_PATTERN, NAV_PATCH_PAGE_PATTERN
    if match := re.fullmatch(r"page-([0-9]{6})\.txt", entry):
        index = int(match[1])
        if (1 <= index <= len(reading["pages"])
                and (index == 1 or (private / f"read-page-{index - 1}").exists())
                and hashlib.sha256(text.encode()).hexdigest() == reading["pages"][index - 1]):
            (private / f"read-page-{index}").touch()
    elif entry == ("delta-paths.txt" if reading.get("focused") else "changed-paths.txt") or (
            entry.startswith(f"{NAV_DIR}/") and NAV_INDEX_PAGE_PATTERN.fullmatch(entry.removeprefix(f"{NAV_DIR}/"))):
        (private / "read-inventory").touch()
    elif entry in (OVERLAP_PATCH, "delta.diff" if reading.get("focused") else "full.diff") or (
            entry.startswith(f"{NAV_DIR}/") and NAV_PATCH_PAGE_PATTERN.fullmatch(entry.removeprefix(f"{NAV_DIR}/"))):
        patch_receipt_path(private, entry).touch()


def reading_delivered(private, reading):
    if not reading.get("pages") or not (private / f"read-page-{len(reading['pages'])}").exists():
        return False
    if reading.get("base_overlap") and not patch_receipt_path(private, OVERLAP_PATCH).exists():
        return False
    return not reading["changes"] or all((private / name).exists() for name in ("read-inventory", "read-patch"))


def file_write_key(root, name, arguments):
    """Keep destinations comparable across provider events without recording paths or file contents."""
    fields = ("entry", "destination") if name == "move_file" else ("entry",)
    if not isinstance(arguments, dict):
        return None
    try:
        paths = [str(request_target(root, arguments.get(key))) for key in fields]
    except (RequestHint, ScopeRejection):
        return None
    return hashlib.sha256(json.dumps(paths).encode()).hexdigest()


@contextlib.contextmanager
def worker_write(failed, root, name, arguments):
    """Distinguish a client refusal from a lost reply, even across server restarts."""
    pending = failed.with_name("file-pending-" + secrets.token_hex(16))
    pending.touch(exist_ok=False)
    try:
        yield
    except (RequestHint, ScopeRejection):
        pending.unlink()
        raise
    else:
        key = file_write_key(root, name, arguments)
        pending.replace(failed.with_name(f"file-attempted-{name}-{key}"))


def worker_attempts(private):
    """After shutdown, pending or damaged receipts leave the worker's effects uncertain."""
    attempts = {}
    with os.scandir(private) as entries:
        for entry in entries:
            if entry.name.startswith("file-pending-"):
                return None
            if entry.name.startswith("file-attempted"):
                tool, _, key = entry.name.removeprefix("file-attempted-").partition("-")
                if (tool not in FILE_DIAGNOSTIC_TOOLS or read_only_call(tool)
                        or not re.fullmatch("[a-f0-9]{64}", key) or not entry.is_file(follow_symlinks=False)):
                    return None
                attempts.setdefault(tool, set()).add(key)
    return attempts


def call_digest(name, arguments):
    return hashlib.sha256(json.dumps([name, arguments], sort_keys=True).encode()).hexdigest()


def serve(config, work_fds=()):
    """Request mistakes and unmet prerequisites are hints. A confirmed
    refusal to read an unassigned path or tracker task delivers no data.
    Record it as a hint without granting evidence or clearing a failure.
    Protected paths stay hidden. Unauthorized tools or commits, unresolved
    tracker reads, out-of-scope or uncertain writes, untrusted evidence and
    unexpected Git or I/O errors fail closed.
    Unreadable review evidence permits only an INCONCLUSIVE verdict.
    """
    from agent_box.review_navigation import NAV_DIR
    role = config["role"]
    root = Path(config["root"])
    catalog = tools(role)
    assignment = config["assignment"]
    workflow_paths = tuple(map(Path, config.get("workflow_paths", ())))
    outside_protected = (*config.get("outside_protected", ()), *workflow_paths)
    pin_key = {"reviewer": "review_head", "sync": "pinned_head"}.get(role)
    pinned_head = assignment.get(pin_key) if pin_key else None
    reading = assignment.get("required_reads")
    nav_binding = None
    if reading is not None and reading.keys() >= {"nav_checksums_sha256", "nav_scope"}:
        nav_binding = (reading["nav_checksums_sha256"], reading["nav_scope"])
    nav_cache = {}
    # Decode complete JSON frames from bytes, independently of stdio's locale.
    for line in getattr(sys.stdin, "buffer", sys.stdin):
        delivered = None
        evidence_read = False
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        params = request.get("params", {})
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            result = dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                          serverInfo=dict(name="agent-box", version="1"))
        elif method == "tools/list":
            result = {"tools": catalog}
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            failed = Path(config["failed"])
            name, args = None, {}

            def refuse(code, *, path=None):
                message = DIAGNOSTIC_MESSAGES[code]
                result = {"content": [{"type": "text", "text": message}]}
                if not read_scope_hint(name, code, path, args):
                    failed.touch()
                    result["isError"] = True
                fields = args if isinstance(args, dict) else {}
                _record_diagnostic(failed, tool=name, code=code, message=message,
                                   action=fields.get("action"), path=path)
                return result

            try:
                # A later API rejection cannot erase evidence of an earlier tool call.
                failed.with_name("tool-called").touch()
                name, args = params["name"], params.get("arguments", {})
                if name not in [tool["name"] for tool in catalog]:
                    raise ScopeRejection("tool_outside_scope")
                if not isinstance(args, dict):
                    raise RequestHint("Pass tool arguments as an object.")
                if name == "tracker":
                    text = tracker(root, config, args, work_fds)
                elif name == "history":
                    text = history(root, args, config.get("git"), protected=config["protected"],
                                   profiles=config.get("profiles"), outside_protected=outside_protected,
                                   review_head=pinned_head if role == "reviewer" else None,
                                   sync_head=pinned_head if role == "sync" else None)
                else:
                    paths = list(map(Path, config["paths"]))
                    target = request_target(root, args.get("entry"), read_paths=paths if name == "inspect_path" else None)
                    evidence = name == "inspect_path" and any(target.is_relative_to(p) for p in paths)
                    missing_hint = None
                    if name == "inspect_path" and paths:
                        missing_hint = workflow_read_hint(target, paths, workflow_paths, config, evidence=evidence)
                    protected = config["evidence_protected"] if evidence else config["protected"]
                    # A summary scout has only the page directory as its
                    # root. A reviewer receives it alongside the checkout.
                    track = (name == "inspect_path" and reading is not None and (
                        role == "reviewer" and evidence and target.parent in (paths[0], paths[0] / NAV_DIR)
                        or role == "scout" and config["assignment"].get("pages_only") and target.parent == root))
                    evidence_read = evidence or track
                    private = Path(config["failed"]).parent
                    with worker_write(failed, root, name, args) if name != "inspect_path" else contextlib.nullcontext():
                        output = file_tool(root, paths, name, dict(args, path=args["entry"]),
                                           config["assignment"].get("writes", ()), protected, config.get("profiles"),
                                           outside_protected=outside_protected, missing_hint=missing_hint,
                                           with_source=track, patch_receipt=patch_receipt_path(private, target.name),
                                           nav_binding=nav_binding, nav_cache=nav_cache,
                                           pinned_head=None if evidence else pinned_head, git=config.get("git"))
                        if name != "inspect_path" and output == OTHER_WORKTREE_HINT:
                            raise RequestHint(OTHER_WORKTREE_HINT)
                    text, source = output if track else (output, False)
                    if source:
                        entry_name = target.relative_to(paths[0]).as_posix() if role == "reviewer" and evidence else target.name
                        delivered = (private, reading, entry_name, text)
                if name in ("inspect_path", "history") and text == "" and (args.get("start", 1) != 1 or args.get("offset")):
                    raise RequestHint("Not found")
                result = {"content": [{"type": "text", "text": text}]}
            except ScopeRejection as exc:
                result = refuse(exc.code, path=exc.path)
            except (NavigationEvidenceError, UnicodeDecodeError, SourcePermissionError) as exc:
                if isinstance(exc, NavigationEvidenceError):
                    code = "unreadable_navigation"
                else:
                    code = "source_encoding" if isinstance(exc, UnicodeDecodeError) else "source_permission"
                if role == "reviewer":
                    # A tool error ends the MiniMax turn, so the reviewer gets a hint.
                    # Only damaged round evidence limits the verdict. Images and other
                    # unreadable project files do not invalidate the rest of the review.
                    if code == "unreadable_navigation":
                        failed.with_name("damaged-evidence").touch()
                        advice = "Explain the limitation and report INCONCLUSIVE."
                    else:
                        advice = "Name the file and this limitation in Coverage, then judge the rest of the change."
                    message = f"{DIAGNOSTIC_MESSAGES[code]}. {advice}"
                    result = {"content": [{"type": "text", "text": message}]}
                else:
                    result = refuse(code)
            except RequestHint as exc:
                result = {"content": [{"type": "text", "text": str(exc)}]}
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
                result = refuse("tool_error")
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
            print(json.dumps(reply), flush=True)
            continue
        notice = None
        if role == "worker" and method == "tools/call" and config.get("timeout_notice"):
            with contextlib.suppress(Exception):
                from agent_box.timeout_notice import claim_notice
                notice = claim_notice(config["timeout_notice"])
            if notice:
                current_text = result["content"][0]["text"]
                result["content"][0]["text"] = f"{current_text}\n\n{notice}" if current_text else notice
        frame = json.dumps({**reply, "result": result})
        with delivery_lock(delivered[0]) if delivered else contextlib.nullcontext():
            print(frame, flush=True)
            if delivered:
                record_delivery(*delivered)
            if config.get("freehand") and method == "tools/call":
                # The aggregate read marker can already exist even when the CLI truncates this reply.
                # Empty replies also need evidence to distinguish them from lost output.
                text = result["content"][0]["text"]
                receipt = [call_digest(name, args), text if evidence_read or not text.strip() else None]
                with open_private_file(failed.with_name("freehand-replies"), append=True) as stream:
                    stream.write(json.dumps(receipt).encode() + b"\n")


if __name__ == "__main__":
    # Under -I the installed package root must be explicit, never the caller's cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    config = json.loads(Path(sys.argv[1]).read_text())
    # Codex puts stdio servers in their own groups. Rejoin the CLI before
    # accepting requests. Freehand's subreaper covers even new sessions.
    if not config.get("freehand") and os.getpgrp() == os.getpid():
        os.setpgid(0, os.getsid(0))
    with work_locks(config) as work_fds:
        serve(config, work_fds)
