"""Git guards shared by task branches, parent pushes, and PR completion."""

import os
import re
import select
import shlex
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from .atomicio import atomic_write_file
from .errors import AgentBoxError
from .paths import MANAGED_WORKTREES
from .repo_binding import git_dir, repository_root

REMOTE_QUERY_TIMEOUT = 15
_PUSH_CONFIG_OVERRIDES = {"push.followTags": "false", "push.recurseSubmodules": "no"}
# Object IDs must name the same trees and parents across validation, review
# and integration. Disabling replace refs alone still honors info/grafts.
ORIGINAL_OBJECTS = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": ""}
PROJECT_REFS = ("--branches", "--remotes", "--tags", "HEAD")
_OFFLINE_READS = ContextVar("offline_git_reads", default=False)
# The empty protocol list also blocks lazy fetch on Git versions that ignore GIT_NO_LAZY_FETCH.
_OFFLINE_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
_MISSING_OBJECT = re.compile(
    r"^(?:error|fatal): (?:unable to read(?: (?:tree|object))?|could not (?:read|fetch)|"
    r"bad (?:tree )?object|failed to read object|missing (?:blob|tree|commit|object)|"
    r"not a valid (?:commit|object) name) ([0-9a-f]{64}|[0-9a-f]{40})\b",
    re.IGNORECASE | re.MULTILINE,
)
# Eligibility, summary and patch describe the same parent tree, including
# gitlinks but never the contents of another repository.
COMMITTED_DIFF = ("-c", "core.quotePath=true", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                  "--submodule=short", "--ignore-submodules=none", "--find-renames")


def _push_config_args() -> list[str]:
    return [arg for key, value in _PUSH_CONFIG_OVERRIDES.items() for arg in ('-c', f'{key}={value}')]

_URL_PUSH_DECOY = "agent-box-url-push"


def _url_push_config_args(root, url) -> list[str]:
    """Keep Git from writing remote-tracking refs on a push to a frozen URL.

    Since 2.56 Git updates, through symrefs, the tracking refs of the one
    configured remote whose push URL equals the URL, but leaves them alone when
    several remotes match. A command-line remote with the same URL makes the
    match ambiguous on every version, so the guarded local writes stay the only
    ones. Pushing by remote name instead would reapply its push configuration.
    """
    if _URL_PUSH_DECOY in git(root, "remote").splitlines():
        raise AgentBoxError(f"Remote {_URL_PUSH_DECOY} is reserved for agent-box URL pushes")
    return [*_push_config_args(), "-c", f"remote.{_URL_PUSH_DECOY}.url={url}"]

class MissingGitObject(AgentBoxError):
    def __init__(self, object_id):
        super().__init__(
            f"Git inspection data is unavailable offline because object {object_id} is missing. "
            f"Materialize it with git cat-file -t {object_id} while online, or use a complete clone, then inspect again."
        )


@contextmanager
def offline_reads(enabled=True):
    """Keep Git's read policy local to inspection without changing tracker or provider subprocesses."""
    token = _OFFLINE_READS.set(enabled or _OFFLINE_READS.get())
    try:
        yield
    finally:
        _OFFLINE_READS.reset(token)


def _run(args: list[str], cwd: Path | str | None=None, timeout: float=10, *,
         text: bool=True, stdout=subprocess.PIPE, offline=False, input=None,
         environ=None) -> subprocess.CompletedProcess:
    env = {**(os.environ if environ is None else environ), **ORIGINAL_OBJECTS, "GIT_TERMINAL_PROMPT": "0"}
    offline = offline or _OFFLINE_READS.get()
    if offline:
        env.update(_OFFLINE_ENV)
        # Only git config honors this redirect. Inspection must see the config status uses.
        env.pop("GIT_CONFIG", None)
    result = subprocess.run(args, cwd=str(cwd) if cwd else None, stdout=stdout, stderr=subprocess.PIPE,
                            text=text, timeout=timeout, check=False, env=env, input=input)
    if offline and result.returncode:
        error = result.stderr if text else os.fsdecode(result.stderr)
        if match := _MISSING_OBJECT.search(error):
            raise MissingGitObject(match[1])
    return result

def current_branch(cwd: Path) -> str | None:
    result = _run(['git', 'symbolic-ref', '--short', '-q', 'HEAD'], cwd=cwd)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise AgentBoxError(f"Cannot read current Git branch: {result.stderr.strip()[:1000]}")
    branch = result.stdout.strip()
    return branch or None

def head_sha(cwd: Path) -> str | None:
    result = _run(['git', 'rev-parse', 'HEAD'], cwd=cwd)
    return result.stdout.strip() if result.returncode == 0 else None

class RemoteState:

    def __init__(self, default_branch: str | None, default_branch_sha: str | None, branch_sha: str | None, branch_exists: bool):
        self.default_branch = default_branch
        self.default_branch_sha = default_branch_sha
        self.branch_sha = branch_sha
        self.branch_exists = branch_exists
        self.branch_symbolic = False

def effective_push_url(cwd: Path) -> str | None:
    """Where a push to origin actually lands, which is not `remote.origin.url`.

    `url.<base>.insteadOf` and `pushInsteadOf` rewrite that value, and every
    decision the workflow derives from origin - the default branch, the live
    state of a task branch, the GitHub repository - has to follow the rewrite the
    push itself would follow. `git remote get-url --push` applies it; reading the
    configuration key does not. Several push URLs mean no single destination, so
    the answer is nothing rather than the first one.
    """
    result = _run(['git', 'remote', 'get-url', '--push', '--all', 'origin'], cwd=cwd)
    if result.returncode != 0:
        return None
    urls = [line for line in result.stdout.splitlines() if line.strip()]
    return urls[0] if len(urls) == 1 else None

def push_destination(root):
    url = effective_push_url(root)
    if not url:
        raise AgentBoxError("origin must have exactly one effective push URL")
    if url.startswith("-") or any(ord(char) < 32 for char in url) or url in git(root, "remote").splitlines():
        raise AgentBoxError("Cannot freeze origin destination: unsafe URL or remote alias")
    # Passing an already rewritten URL to Git applies insteadOf once more.
    # Refuse chained rewrites rather than read one repository and mutate another.
    resolved = _remote_git(root, "ls-remote", "--get-url", url, url=url, timeout=REMOTE_QUERY_TIMEOUT,
                           failure="Cannot resolve origin's push destination")
    if resolved.strip() != url:
        raise AgentBoxError("Cannot freeze origin destination: chained URL rewrites")
    rules = _run(["git", "config", "--null", "--get-regexp",
                     r"^url\..*\.pushinsteadof$"], cwd=root)
    if rules.returncode not in (0, 1):
        raise AgentBoxError("Cannot read origin URL rewrite configuration")
    for rule in rules.stdout.split("\0"):
        if not rule:
            continue
        key, prefix = rule.split("\n", 1)
        replacement = key[len("url."):-len(".pushinsteadof")]
        if url.startswith(prefix) and replacement + url[len(prefix):] != url:
            raise AgentBoxError("Cannot freeze origin destination: chained push URL rewrites")
    return url


def _remote_git(root, *args, url, timeout, failure=None):
    """Return transport output or a short diagnostic safe to report in workflow results."""
    try:
        result = _run(["git", *args], cwd=root, timeout=timeout, text=False)
    except subprocess.TimeoutExpired:
        if failure:
            raise AgentBoxError(f"{failure}: Git timed out after {timeout}s") from None
        return None
    except OSError as exc:
        if failure:
            raise AgentBoxError(f"{failure}: Git could not start ({type(exc).__name__})") from None
        raise
    if result.returncode == 0:
        return os.fsdecode(result.stdout)
    if failure is None:
        return None
    # Push reports per-ref rejection reasons on stdout with --porcelain.
    rejected = [line.rsplit("\t", 1)[-1] for line in os.fsdecode(result.stdout).splitlines() if line.startswith("!\t")]
    detail = " ".join([*rejected, os.fsdecode(result.stderr)])
    if ("://" not in url and "@" in url) or any(char.isspace() for char in url):
        detail = detail.replace(url, "<origin URL>")
    # Server and proxy messages can contain URLs other than the configured destination.
    detail = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", "<URL>", detail)
    reason = " ".join(detail.split())[:240] or f"Git exited with status {result.returncode}"
    raise AgentBoxError(f"{failure}: {reason}")


def _query_origin(cwd: Path, branch: str, remote_url: str, *, failure=None) -> RemoteState | None:
    branch_ref = f'refs/heads/{branch}'
    output = _remote_git(cwd, 'ls-remote', '--symref', remote_url, 'HEAD', branch_ref,
                         url=remote_url, timeout=REMOTE_QUERY_TIMEOUT, failure=failure)
    if output is None:
        return None
    default_branch: str | None = None
    default_branch_sha: str | None = None
    branch_sha: str | None = None
    branch_exists = False
    branch_symbolic = False
    for line in output.splitlines():
        if line.startswith('ref:'):
            rest = line[len('ref:'):].strip()
            ref, _, target = rest.rpartition('\t')
            if target == branch_ref:
                branch_symbolic = True
            if target == 'HEAD' and ref.startswith('refs/heads/'):
                default_branch = ref[len('refs/heads/'):]
            continue
        sha, _, ref = line.partition('\t')
        if ref == 'HEAD' and sha:
            default_branch_sha = sha
        if ref == branch_ref and sha:
            branch_sha = sha
            branch_exists = True
    if default_branch is None:
        return None
    state = RemoteState(default_branch, default_branch_sha, branch_sha, branch_exists)
    state.branch_symbolic = branch_symbolic
    return state


def remote_task_refs(root, url, prefix, *, failure="Cannot read live origin refs"):
    """Read the live default and all names in the task namespace together."""
    rows = _remote_git(root, "ls-remote", "--symref", url, "HEAD", f"refs/heads/{prefix}*",
                       url=url, timeout=REMOTE_QUERY_TIMEOUT, failure=failure)
    refs, symbols, default, base_head = {}, set(), None, None
    # Unicode line separators can appear in ref names. Git delimits records with LF.
    for row in rows.split("\n"):
        if not row:
            continue
        value, _, ref = row.partition("\t")
        if not value or not ref or "\t" in ref:
            raise AgentBoxError(f"{failure}: malformed ref record")
        if value.startswith("ref: "):
            if ref == "HEAD":
                if value.startswith("ref: refs/heads/"):
                    default = value.removeprefix("ref: refs/heads/")
            else:
                symbols.add(ref)
        elif ref == "HEAD":
            base_head = value
        elif ref.startswith(f"refs/heads/{prefix}"):
            refs[ref.removeprefix("refs/heads/")] = value
    if not default or not base_head:
        raise AgentBoxError("Cannot establish origin's live default branch and published head")
    return refs, symbols, default, base_head


def _worktree_clean(cwd: Path) -> bool:
    try:
        return not worktree_changes(cwd)
    except AgentBoxError:
        return False

def _has_commit(cwd: Path, commit: str) -> bool:
    return _run(['git', 'cat-file', '-e', f'{commit}^{{commit}}'], cwd=cwd).returncode == 0

def _ancestry(cwd, *args):
    result = _run(["git", "merge-base", *args], cwd=cwd)
    if _OFFLINE_READS.get() and result.returncode not in (0, 1):
        raise AgentBoxError(f"Cannot inspect Git ancestry: {result.stderr.strip()[:1000]}")
    return result


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    return _ancestry(cwd, "--is-ancestor", ancestor, descendant).returncode == 0


def _merge_base(cwd: Path, a: str, b: str) -> str | None:
    result = _ancestry(cwd, a, b)
    return result.stdout.strip() if result.returncode == 0 else None


def _external_attributes(root):
    """Ask Git about its effective attribute paths, including its system-attribute switch."""
    variables = ["GIT_ATTR_GLOBAL"]
    no_system = os.environ.get("GIT_ATTR_NOSYSTEM", "false")
    if git(root, "-c", f"agentbox.noSystemAttributes={no_system}", "config", "--bool",
           "--get", "agentbox.noSystemAttributes") != "true":
        variables.append("GIT_ATTR_SYSTEM")
    for variable in variables:
        result = _run(["git", "var", variable], cwd=root, text=False)
        path = result.stdout.removesuffix(b"\n")
        if result.returncode or not os.path.isabs(path):
            return True
        attributes = Path(os.fsdecode(path))
        try:
            attributes.stat()
        except FileNotFoundError:
            continue
        return True
    return False


@contextmanager
def _merge_tree(root, head, base_head):
    """Keep Git's synthesized trees private and avoid executing custom drivers."""
    # The scratch repository cannot reproduce merge options or attributes
    # outside the committed trees. In particular, rename detection can turn
    # a modify/delete conflict into a clean merge.
    settings = _run(["git", "config", "--name-only", "--get-regexp",
                     r"^(merge\.(renames|renamelimit|directoryrenames|renormalize|default|.*\.(driver|recursive))"
                     r"|diff\.(renames|renamelimit)|branch\..*\.mergeoptions)$"], cwd=root)
    if settings.returncode != 1 or any(os.environ.get(key) for key in ("GIT_ATTR_SOURCE", "GIT_CONFIG")):
        raise AgentBoxError("Cannot safely reproduce Git merge settings or attributes")
    attributes = git(root, "rev-parse", "--path-format=absolute", "--git-path", "info/attributes")
    if Path(attributes).exists() or _external_attributes(root):
        raise AgentBoxError("Cannot safely reproduce Git merge settings or attributes")
    objects = git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    # Git accepts C-quoted alternate paths, including ones with a colon.
    alternate = '"' + objects.replace("\\", "\\\\").replace('"', '\\"') + '"'
    fmt = git(root, "rev-parse", "--show-object-format")
    if fmt not in {"sha1", "sha256"}:
        raise AgentBoxError("Cannot safely reproduce Git merge settings or attributes")
    # A bare scratch repository also prevents a newly configured driver
    # from running between the config check and the preview.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({**ORIGINAL_OBJECTS, **_OFFLINE_ENV}, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_SYSTEM=os.devnull, GIT_ATTR_NOSYSTEM="1")
    with tempfile.TemporaryDirectory(prefix="agent-box-merge-preview-") as scratch:
        initialized = subprocess.run(
            ["git", "init", "--bare", f"--object-format={fmt}", "--template="],
            cwd=scratch, env=env, timeout=5, capture_output=True,
        )
        if initialized.returncode:
            raise AgentBoxError("Cannot safely reproduce Git merge settings or attributes")
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = alternate
        env["GIT_DIR"] = scratch
        result = _run(["git", "-c", f"core.attributesFile={os.devnull}", "merge-tree",
                       "--write-tree", "-z", head, base_head], cwd=scratch, environ=env, text=False)
        yield result, env


@contextmanager
def review_comparison(root, reviewed, fork, head, base):
    """Keep synthetic objects available only while computing the follow-up diff."""
    if not all(isinstance(oid, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)
               for oid in (reviewed, fork, head, base)):
        raise AgentBoxError("Missing review commit identities")
    if reviewed == fork or head == base or not _is_ancestor(root, fork, reviewed):
        raise AgentBoxError("No comparable task history")
    if base == fork:
        if not _is_ancestor(root, reviewed, head):
            raise AgentBoxError("Head no longer descends from the reviewed commit")
        yield reviewed, None, set(), head == reviewed
        return
    if not _is_ancestor(root, fork, base) or not _is_ancestor(root, base, head):
        raise AgentBoxError("Base moved backwards or history is incomparable")
    if _is_ancestor(root, reviewed, base):
        raise AgentBoxError("The base already contains the reviewed work")
    with _merge_tree(root, reviewed, base) as (result, env):
        if result.returncode == 1:
            raise AgentBoxError("Mechanical merge has conflicts")
        tree = result.stdout.partition(b"\0")[0]
        if result.returncode or not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", tree):
            raise AgentBoxError("git merge-tree --write-tree unavailable or failed")
        overlap = set(changed_paths(root, fork, reviewed)).intersection(changed_paths(root, fork, base))
        baseline = tree.decode("ascii")
        yield baseline, env, overlap, git(root, "rev-parse", head + "^{tree}") == baseline


def _integration_preview(root, head, base_head):
    with _merge_tree(root, head, base_head) as (result, _):
        return _preview_status(result)


def _preview_status(result):
    tree, _, tail = result.stdout.partition(b"\0")
    if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        return {"status": "unavailable"}
    if result.returncode == 0:
        return {"status": "clean"}
    if result.returncode == 1:
        paths = {}
        for entry in tail.split(b"\0"):
            if not entry:
                break
            metadata, _, path = entry.partition(b"\t")
            # Submodule ancestry unavailable in the scratch repository can change the result.
            if not path or metadata.startswith(b"160000 "):
                return {"status": "unavailable"}
            paths[path] = None
        if paths:
            return {"status": "conflicts", "paths": [ascii(os.fsdecode(path))[:160] for path in list(paths)[:10]],
                    "additional_paths": max(0, len(paths) - 10)}
    return {"status": "unavailable"}


def merge_base(root, change):
    """Merge the exact previewed base commit into the exact previewed task head."""
    if current_branch(root) != change["branch"] or head_sha(root) != change["head"]:
        raise AgentBoxError("The task branch moved while its base was checked; retry the command")
    # Git honors --no-overwrite-ignore only for fast-forwards; a real merge replaces ignored files silently.
    check_switch_files(root, change["base_head"], change["base"])
    message = f"Merge branch '{change['base']}' into {change['branch']}"
    try:
        git(root, "merge", "--no-ff", "--no-autostash", "-m", message, change["base_head"], timeout=300)
    except AgentBoxError as exc:
        # A rejecting hook leaves the staged merge behind; the caller required a clean checkout, so nothing else is lost.
        if (git_dir(root) / "MERGE_HEAD").exists():
            git(root, "merge", "--abort")
        raise AgentBoxError(f"Could not merge {change['base']} into {change['branch']}; the branch is unchanged. {exc}") from None
    return {"base": change["base"], "base_head": change["base_head"], "head": head_sha(root)}


def base_change(root, branch, base, head, base_head, task_id, *, advisory=False, worktree=None, fetched_base=False,
                command=None):
    """Use the branch's actual integration target, with no fetch or ref updates."""
    if not head or not base_head or _is_ancestor(root, base_head, head):
        return None
    change = {"branch": branch, "base": base, "head": head, "base_head": base_head}
    base_label = f"Fetched origin/{base}" if fetched_base else f"Base {base}"
    if _is_ancestor(root, head, base_head):
        position = f"at {base_head[:12]}" if fetched_base else f"advanced to {base_head[:12]} and"
        return {**change, "status": "advanced",
                "message": f"{base_label} {position} already contains {branch} at {head[:12]}."}
    try:
        preview = _integration_preview(root, head, base_head)
    except (AgentBoxError, OSError, subprocess.SubprocessError):
        preview = {"status": "unavailable"}
    status = preview["status"]
    if status == "conflicts":
        detail = "Conflicting paths: " + ", ".join(preview["paths"])
        if preview["additional_paths"]:
            detail += f" and {preview['additional_paths']} more"
    elif status == "clean":
        detail = "The integration preview is clean"
    else:
        detail = "No safe integration preview is available"
    message = f"{base_label} at {base_head[:12]} and {branch} at {head[:12]} have diverged. {detail}. "
    recheck = f"agent-box workflow inspect {task_id}, then validate and follow the reported review requirement."
    if advisory:
        message += "Check the pull request's mergeability and branch protection. If you integrate the base, run " + recheck
    elif fetched_base:
        message += "Check live origin and reconcile the local base before reviewing the parent. Run " + recheck
    elif status == "clean":
        validate = f"agent-box workflow validate {task_id} -- {shlex.join(command) if command else 'COMMAND ARGS'}"
        message += (f"Run {validate}. It merges {base} first. " if worktree is not None else
                    f"From a clean {branch}, merge {base}, then run {validate}. ")
        message += f"Then follow the review requirement from agent-box workflow inspect {task_id}"
        message += " and retry."
    elif worktree is not None:
        message += (f"Merge {base} in the task worktree at {worktree} and handle conflicts via ab-work step 2. Run "
                    + recheck + " Then retry.")
    else:
        message += f"From a clean {branch}, merge {base} and handle conflicts via ab-work step 2. Run " + recheck
    return {**change, "status": "diverged", "preview": preview, "message": message}


def git(root, *args, timeout=30, raw=False, stdout=subprocess.PIPE, environ=None, input=None):
    try:
        options = {} if environ is None else {"environ": environ}
        result = _run(["git", *map(str, args)], cwd=root, timeout=timeout, text=not raw, stdout=stdout,
                      input=input, **options)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentBoxError(f"Git operation failed: {type(exc).__name__}") from None
    if result.returncode:
        error = result.stderr.decode(errors="replace") if raw else result.stderr
        raise AgentBoxError(f"git {args[0]} failed: {error.strip()[:1000]}")
    return result.stdout if raw or result.stdout is None else result.stdout.strip()


def changed_paths(root, *revisions, environ=None):
    """Policy checks need both sides of renames and the actual filename bytes."""
    names = git(root, *COMMITTED_DIFF, "--no-renames", "--name-only", "-z", *revisions, "--",
                raw=True, environ=environ)
    return [os.fsdecode(name) for name in names.split(b"\0") if name]


def private_specs(root, protected, home, read, *heads):
    """Use the same literal names and profile patterns for exclusions and historical object lookup."""
    from .paths import folded_path, native_profile_entry, private_entry
    private = set()
    for entry in protected:
        path = Path(entry)
        if path.is_relative_to(root) and path != root:
            relative = path.relative_to(root)
            if ".git" not in relative.parts:
                private.add(folded_path(path))
                # A Unicode name can fold entirely to ASCII (straße -> strasse).
                # Git can match the ASCII spelling only if we supply it.
                yield "icase,literal", str(folded_path(relative))
    profile_home = folded_path(home) if home.is_relative_to(root) else None
    if not private and profile_home is None:
        return
    # Git's icase uses byte folding. Check the remaining Unicode names
    # with the same normalization as live reads, without reading contents.
    pattern = ":(top,glob)**/*[!\x01-\x7f]*"
    patterns = [pattern, pattern + "/**"]
    if profile_home is not None:
        # log finds deleted named profiles, but rev-list --objects can
        # skip their contents for a wildcard in a directory component.
        # Hand both operations the actual directory names.
        relative = (home / ".minimax").relative_to(root)
        prefix = re.sub(r"([\\*?\[])", r"\\\1", folded_path(relative).as_posix())
        patterns.extend(":(top,icase,glob)" + prefix + suffix for suffix in ("/**", "-*/**"))
    names = read("log", "--format=", "--no-show-signature", "--name-only", "-z", "--no-renames",
                 "--no-ext-diff", "--no-textconv", "--submodule=short",
                 "--ignore-submodules=none", "--full-history", "--root", "--diff-merges=first-parent",
                 *heads, *PROJECT_REFS, "--", *patterns)
    profiles = set()
    for raw in set(names.split(b"\0")) - {b""}:
        name = os.fsdecode(raw)
        if profile_home is not None and native_profile_entry(folded_path(root / name), profile_home):
            depth = len(home.relative_to(root).parts) + 1
            profiles.add(str(Path(*Path(name).parts[:depth])))
        elif private_entry(root / name, private, None):
            yield "literal", name
    for profile in sorted(profiles):
        yield "literal", profile


def private_blobs(read, head, specs):
    if not specs:
        return set()
    # A login can be copied across unrelated branches. Include the recorded
    # head even if the ref moved, but never scan private administrative refs.
    paths = [f":(top,{kind}){name}" for kind, name in specs]
    return set(read("rev-list", "--objects", "--no-object-names", "--full-history", "--filter-provided-objects",
                    "--filter=object:type=blob", head, *PROJECT_REFS, "--", *paths).splitlines())


def patch_entries(read, head, *, span=None):
    """Inspect both ends before a pathspec can turn a rename into an ordinary addition or deletion."""
    diff = (*COMMITTED_DIFF, *span) if span else (
        "diff-tree", "--root", "--no-commit-id", "-r", "--diff-merges=first-parent",
        "--ignore-submodules=none", "--no-ext-diff", "--no-textconv", "--find-renames", head)
    raw = read(*diff, "--raw", "--no-abbrev", "-z", "--")
    fields = iter(raw.split(b"\0"))
    for header in fields:
        if not header:
            break
        _, _, old, new, status = header.split()
        names = [next(fields)]
        if status.startswith((b"R", b"C")):
            names.append(next(fields))
        yield old, new, tuple(map(os.fsdecode, names))


def private_patch_paths(read, head, blobs, *, span=None):
    if not blobs:
        return
    for old, new, names in patch_entries(read, head, span=span):
        if old in blobs or new in blobs:
            yield from names


def _worktree_read(root, config, *args, input=None):
    result = _run(["git", "--no-optional-locks", "-c", "core.quotePath=false", *config, *args],
                  cwd=root, text=False, input=input)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "backslashreplace").strip()[:1000]
        raise AgentBoxError(f"Cannot inspect working tree: {detail}")
    return result.stdout


def _offline_worktree_changes(root, prefix=Path(), *, untracked="all"):
    # Keep status from entering submodules on its own. Each initialized worktree
    # needs overrides derived from the filter configuration it actually uses.
    config = ["-c", "core.fsmonitor=false"]
    if prefix.parts:
        config += ["--git-dir=.git", "--work-tree=."]
    filters = _run(["git", *config, "config", "--null", "--name-only", "--get-regexp",
                    r"^filter\..*\.(clean|process)$"], cwd=root, text=False)
    if filters.returncode not in (0, 1):
        raise AgentBoxError("Cannot read Git filter configuration for offline inspection")
    sections = sorted({os.fsdecode(key).rsplit(".", 1)[0] for key in filters.stdout.split(b"\0") if key})
    for section in sections:
        # Git splits -c at the first equals sign, including one inside a subsection name.
        if "=" in section:
            raise AgentBoxError("Working tree cleanliness is unavailable offline for this Git filter configuration.")
        for setting in ("clean=", "process=", "required=false"):
            config += ["-c", f"{section}.{setting}"]
    if sections:
        # A raw comparison cannot establish cleanliness for a smudged file.
        # diff-files also names stat changes that status could otherwise hide.
        modified = _worktree_read(root, config, "diff-files", "--name-only", "-z", "--diff-filter=M",
                                  "--ignore-submodules=all", "--no-ext-diff", "--no-textconv")
        if modified:
            drivers = {os.fsencode(section.removeprefix("filter.")) for section in sections}
            attrs = _worktree_read(root, config, "check-attr", "-z", "--stdin", "filter", input=modified)
            fields = attrs.split(b"\0")
            for path, driver in zip(fields[::3], fields[2::3]):
                if driver in drivers:
                    filename = str(prefix / os.fsdecode(path))
                    raise AgentBoxError(f"Working tree cleanliness is unavailable offline for {filename[:200]!r}. "
                                        "A configured Git clean or process filter is needed to compare the file.")

    output = _worktree_read(root, config, "status", "--porcelain=v1", f"--untracked-files={untracked}",
                            "--ignore-submodules=dirty")
    changes = output.decode("utf-8", "backslashreplace").removesuffix("\n").split("\n") if output else []
    # The parent status still checks for changed gitlink commits. Inspect the
    # indexed submodule worktrees explicitly for tracked and untracked changes.
    index = _worktree_read(root, config, "ls-files", "--stage", "-z")
    for entry in index.split(b"\0"):
        if not entry.startswith(b"160000 "):
            continue
        header, _, name = entry.partition(b"\t")
        if not header.endswith(b" 0"):
            continue
        relative = Path(os.fsdecode(name))
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise AgentBoxError("Cannot inspect working tree: invalid indexed submodule path")
        child = root / relative
        if child.is_dir() and child.resolve() == child and (child / ".git").exists():
            if _offline_worktree_changes(child, prefix / relative, untracked=untracked):
                # A v1 status reports dirt anywhere inside a submodule at its gitlink.
                reported = str(relative) if relative.as_posix().isprintable() else repr(str(relative))
                changes.append(f" M {reported}")
    return changes


def worktree_changes(root, *, include_untracked=True):
    """Report changes without an index refresh on disk."""
    untracked = "all" if include_untracked else "no"
    try:
        if _OFFLINE_READS.get():
            return _offline_worktree_changes(Path(root).resolve(), untracked=untracked)
        submodules = "none" if include_untracked else "untracked"
        output = _worktree_read(root, [], "status", "--porcelain=v1", f"--untracked-files={untracked}",
                                f"--ignore-submodules={submodules}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentBoxError(f"Cannot inspect working tree: {type(exc).__name__}") from None
    # Preserve readable UTF-8 and XY columns even beside opaque path bytes.
    output = output.decode("utf-8", "backslashreplace")
    return output.removesuffix("\n").split("\n") if output else []


def changed_files(root):
    """Exact names of changed and untracked files; the readable report quotes some of them."""
    entries = iter(_worktree_read(root, [], "status", "--porcelain=v1", "-z", "--untracked-files=all",
                                  "--ignore-submodules=none").split(b"\0"))
    names = []
    for entry in entries:
        if entry:
            names.append(os.fsdecode(entry[3:]))
            if set(b"RC") & set(entry[:2]):
                next(entries, None)  # The source of a rename or copy follows as its own field.
    return names


def change_sample(changes):
    sample = "; ".join(line[:197] + "..." if len(line) > 200 else line for line in changes[:10])
    if len(changes) > 10:
        sample += f"; ... {len(changes) - 10} more"
    return sample


def dirty_tree_reason(changes, *, include_untracked=True):
    files = "tracked and untracked files" if include_untracked else "tracked files"
    return (f"This workflow operation requires a clean working tree ({files}). "
            f"Commit intended changes or preserve unrelated work outside the working tree. Changes: {change_sample(changes)}")


def require_clean(root):
    changes = worktree_changes(root)
    if changes:
        raise AgentBoxError(dirty_tree_reason(changes))


def has_origin(cwd: Path) -> bool:
    """Whether this checkout has an origin remote at all.

    Everything the workflow derives from origin refuses when it cannot be read,
    because an unreadable remote may still hold commits. A remote that was never
    configured is the other case: nothing can be fetched from it later, so the
    local refs are the whole truth rather than half of it.
    """
    return _run(['git', 'remote', 'get-url', 'origin'], cwd=cwd).returncode == 0


def task_branches(cwd: Path, task_id) -> list[str]:
    """This checkout's own branches in the task's namespace."""
    return _branch_refs(cwd, f"refs/heads/{branch_prefix(task_id)}*")


def branch_prefix(task_id):
    return "ab/" + re.sub(r"[^a-zA-Z0-9_-]", "-", str(task_id)) + "-"


def branch_name(task):
    slug = re.sub(r"[^a-z0-9]+", "-", task.title.lower()).strip("-")[:55] or "task"
    return branch_prefix(task.id) + slug


def _branch_refs(root, pattern):
    return sorted(set(git(root, "for-each-ref", "--format=%(refname:short)", pattern).split()))


def task_branch(root, task):
    """The task ID owns a branch namespace, so Git alone can name the branch again.

    Recording the branch elsewhere would make a second source of truth that an
    agent with tracker write access could contradict; a title edit must not
    rename a live branch either, so the existing ref wins over the derived name.
    A fresh clone has the work only under `origin/`, and starting a second branch
    from the base there would silently abandon it, so the remote counts as the
    task's branch too. Anything the task could equally mean is refused.
    """
    prefix = branch_prefix(task.id)
    local = _branch_refs(root, f"refs/heads/{prefix}*")
    if len(local) > 1:
        raise AgentBoxError(f"Several local branches claim task {task.id}: {', '.join(local)}")
    remote = [name.removeprefix("origin/") for name in
              _branch_refs(root, f"refs/remotes/origin/{prefix}*")]
    if len(remote) > 1:
        raise AgentBoxError(f"Several origin branches claim task {task.id}: {', '.join(remote)}")
    if local and remote and local[0] != remote[0]:
        raise AgentBoxError(
            f"Task {task.id} has local branch {local[0]} and origin/{remote[0]}; reconcile them first")
    if local:
        return local[0]
    return remote[0] if remote else None


_DEFAULT_BASE: dict[str, str] = {}


def tracking_base(root, *, allow_missing=False):
    """Read the direct recorded default and distinguish an absent ref from an invalid one."""
    ref = "refs/remotes/origin/HEAD"
    prefix = "refs/remotes/origin/"
    result = _run(["git", "symbolic-ref", "--no-recurse", "-q", ref], cwd=root)
    if result.returncode == 0:
        target = result.stdout.rstrip("\n")
        if (target.startswith(prefix) and target != ref
                and _run(["git", "check-ref-format", target], cwd=root).returncode == 0
                and _run(["git", "symbolic-ref", "--no-recurse", "-q", target], cwd=root).returncode != 0):
            return target.removeprefix(prefix)
    elif result.returncode in (1, 128):
        path = git(root, "rev-parse", "--path-format=absolute", "--git-path", ref)
        if (not os.path.lexists(path)
                and _run(["git", "show-ref", "--verify", "--quiet", ref], cwd=root).returncode == 1):
            if allow_missing:
                return None
            raise AgentBoxError("No default branch recorded in refs/remotes/origin/HEAD. "
                                "Verify origin's default and record it with git remote set-head origin BRANCH, then inspect again")
    raise AgentBoxError("Invalid refs/remotes/origin/HEAD. Verify origin's default and repair it with "
                        "git remote set-head origin BRANCH, then inspect again")


def local_base(root):
    """Prefer the recorded landing target even when live origin is reachable."""
    if _OFFLINE_READS.get():
        return tracking_base(root)
    return tracking_base(root, allow_missing=True) or default_base(root)


def default_base(root):
    """Origin's current default branch, asked of the remote before the local copy.

    `refs/remotes/origin/HEAD` is only as fresh as the last fetch, so a project
    that renamed its default branch would keep sending branches and pull requests
    at the old name. The local ref remains the offline answer. Memoized per
    process so one command does not repeat the round trip.
    """
    key = str(Path(root).resolve())
    if key not in _DEFAULT_BASE:
        url = effective_push_url(root)
        state = _query_origin(root, "HEAD", url) if url else None
        _DEFAULT_BASE[key] = state.default_branch if state else tracking_base(root)
    return _DEFAULT_BASE[key]


def branch_refs(root, branch):
    """Every ref that names this branch: the local one, origin's copy, or both.

    A fresh clone has only the remote one, and another checkout can push to the
    same task branch, so neither copy alone speaks for the branch.
    """
    return [candidate for candidate in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
            if _run(["git", "rev-parse", "--verify", "--quiet",
                     f"{candidate}^{{commit}}"], cwd=root).returncode == 0]


def base_ref(root, base, *, required=True):
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base or "") and _has_commit(root, base):
        return base
    refs = branch_refs(root, base)
    if not refs and required:
        raise AgentBoxError(f"Base {base} does not resolve to a commit in this repository")
    return refs[0] if refs else None


def remote_branches(root, *patterns):
    """What origin itself has under these patterns, as {branch: commit}.

    `refs/remotes/*` is only as fresh as the last fetch, so a decision that could
    abandon commits asks the remote rather than this checkout's memory of it.
    """
    url = effective_push_url(root)
    if url is None:
        # Several push URLs, or no origin at all: reading nothing must not read as
        # "origin holds nothing" when the answer decides whether commits are lost.
        raise AgentBoxError("Origin has no single push destination, so its branches cannot be read; "
                           "reconcile remote.origin push URLs before continuing")
    try:
        result = _run(["git", "ls-remote", "--heads", url, *(f"refs/heads/{name}" for name in patterns)],
                      cwd=root, timeout=REMOTE_QUERY_TIMEOUT)
    except subprocess.TimeoutExpired:
        result = None
    if result is None or result.returncode:
        raise AgentBoxError("Cannot read origin's branches " + ", ".join(patterns) + "; reconcile before continuing")
    heads = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/") and sha:
            heads[ref.removeprefix("refs/heads/")] = sha
    return heads


def abandoned_work(root, task_id, targets):
    """This task's branches that no target branch contains, and the ones it cannot judge.

    Closing a task without implementation must not quietly abandon commits. This
    checkout cannot answer that alone: another clone may have advanced, or even
    created, the task branch, and may equally have landed it into the base that
    this clone still remembers from its last fetch. Origin is asked about both,
    and a commit it reports that is not here yet is named as such, so the answer
    is a fetch rather than a guess in either direction.
    """
    prefix = branch_prefix(task_id)
    heads = remote_branches(root, f"{prefix}*", *targets)
    unfetched = {name for name, commit in heads.items() if not _has_commit(root, commit)}
    tips = [(name, name) for name in _branch_refs(root, f"refs/heads/{prefix}*")]
    tips += [(ref.removeprefix("origin/"), ref) for ref in _branch_refs(root, f"refs/remotes/origin/{prefix}*")]
    tips += [(name, commit) for name, commit in heads.items() if name.startswith(prefix)]
    contained = [ref for name in targets for ref in branch_refs(root, name)]
    contained += [heads[name] for name in targets if name in heads and name not in unfetched]
    unmerged = {name for name, commit in tips if name not in unfetched
                and not any(_is_ancestor(root, commit, target) for target in contained)}
    return {"unmerged": sorted(unmerged), "unfetched": sorted(unfetched)}


def missing_local_base(base):
    return (f"Local base branch {base} is missing or unreadable. Verify its expected tip, "
            f"create or restore refs/heads/{base} from that commit, then inspect again before reviewing or landing")


def local_branch_head(root, branch, *, required=True):
    """Resolve a local branch exactly; landing must not substitute a remote ref."""
    result = _run(["git", "rev-parse", "--verify", "--quiet",
                   f"refs/heads/{branch}^{{commit}}"], cwd=root)
    if result.returncode and required:
        raise AgentBoxError(f"Local branch {branch} is required for local merge")
    return result.stdout.strip() if result.returncode == 0 else None


def tracking_base_warning(root, base):
    """A fetched tip can warn about publication without determining local acceptance."""
    tracking = f"refs/remotes/origin/{base}"
    try:
        refs = _run(["git", "show-ref", "--verify", "--hash", f"refs/heads/{base}", tracking],
                    cwd=root, offline=True)
        if refs.returncode:
            return None
        local, known = refs.stdout.splitlines()
        ancestry = _run(["git", "merge-base", "--is-ancestor", known, local], cwd=root, offline=True)
    except MissingGitObject as exc:
        return f"Cannot compare last known {tracking}. {exc}"
    except (OSError, subprocess.SubprocessError):
        return None
    if ancestry.returncode == 1:
        return (f"Last known {tracking} at {known[:12]} may be stale. Its tip contains commits outside "
                f"local {base} at {local[:12]}. Check live origin and reconcile the local base before reviewing the parent.")
    return None


def base_commit(root, base):
    """Where this branch left the base; a moving base tip must not restate scope."""
    return git(root, "merge-base", base_ref(root, base), "HEAD")


def remote_branch_head(root, branch):
    """Origin's live copy of a branch; `refs/remotes/*` is only as fresh as a fetch.

    Another checkout can push to the same task branch, so completion has to ask
    the remote itself rather than believe what this clone last saw.
    """
    url = effective_push_url(root)
    state = _query_origin(root, branch, url) if url else None
    if state is None:
        raise AgentBoxError(f"Cannot read origin's copy of {branch}; reconcile before completing the task")
    return state.branch_sha if state.branch_exists else None


def worktree_inventory(root, *, environ=None):
    """The first porcelain record is the main worktree, even from a linked checkout."""
    rows = os.fsdecode(git(root, "worktree", "list", "--porcelain", "-z", raw=True, environ=environ))
    worktrees = {}
    main = None
    for record in filter(None, rows.split("\0\0")):
        first, *fields = record.split("\0")
        key, _, location = first.partition(" ")
        path = Path(location)
        if key != "worktree" or not path.is_absolute():
            raise AgentBoxError("Git returned an invalid worktree path")
        if not worktrees and "bare" not in fields:
            main = path.resolve()
        worktrees[path] = next((field.removeprefix("branch refs/heads/") for field in fields
                               if field.startswith("branch refs/heads/")), None)
    return main, worktrees


def worktree_location_task(main, path):
    """Recognize the task ID in the flat layout created by plan_task_worktrees."""
    if main is None or path.parent != main / MANAGED_WORKTREES:
        return None
    match = re.match(r"(\d+|[a-zA-Z][a-zA-Z0-9_]*-\d+)-", path.name)
    return match[1] if match else None


def is_reserved_worktree(root, main, worktrees):
    """A registered managed path stays reserved even after leaving its task branch."""
    return main is not None and root in worktrees and main / MANAGED_WORKTREES in root.parents


def task_branch_hint(root, branch):
    main, worktrees = worktree_inventory(root)
    if is_reserved_worktree(root, main, worktrees):
        owner = worktree_location_task(main, root)
        if owner is None or not branch.startswith(branch_prefix(owner)):
            return f"Use an ordinary checkout on branch {shlex.quote(branch)}"
    holders = [path for path, checked_out in worktrees.items() if checked_out == branch and path != root]
    if holders:
        # Git refuses to switch to a branch checked out elsewhere; point at that checkout instead.
        return f"Run the command from {shlex.quote(str(holders[0]))}, which has branch {shlex.quote(branch)} checked out"
    return f"Run git switch --no-overwrite-ignore {shlex.quote(branch)}"


def is_managed_worktree(main, path, branch):
    return (main is not None and branch is not None
            and re.fullmatch(r"ab/[a-zA-Z0-9_-]+-.*", branch) is not None
            and main / MANAGED_WORKTREES in path.parents
            and path.resolve() == path
            and ((task := worktree_location_task(main, path)) is None or branch.startswith(branch_prefix(task))))


def task_worktree(branch, main, worktrees):
    paths = [path for path, checked_out in worktrees.items() if checked_out == branch]
    if len(paths) > 1:
        raise AgentBoxError(f"Branch {branch} is checked out in several worktrees: {', '.join(map(str, paths))}")
    if paths:
        path = paths[0]
        return path, "managed" if is_managed_worktree(main, path, branch) else "user-owned"
    return None, None


def _linked_worktree_gitdirs(common):
    """Match Git's administrative entries to checkout paths, also when unmounted."""
    try:
        entries = list((common / "worktrees").iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            marker = Path(os.fsdecode((entry / "gitdir").read_bytes()).removesuffix("\n"))
        except FileNotFoundError:
            continue
        marker = (entry / marker).resolve()
        if marker.name == ".git":
            yield marker.parent, entry


def branch_occupant(root, branch, main, worktrees):
    """Find an attached checkout or a detached operation that still owns the branch."""
    attached, _ = task_worktree(branch, main, worktrees)
    detached = {path.resolve() for path, name in worktrees.items() if name is None}
    if detached:
        common = git_dir(root, common=True)
        for path, metadata in [(main, common), *_linked_worktree_gitdirs(common)]:
            if path not in detached:
                continue
            for marker, names, operation in (
                ("rebase-merge/head-name", {f"refs/heads/{branch}"}, "rebase"),
                ("rebase-apply/head-name", {f"refs/heads/{branch}"}, "rebase"),
                ("BISECT_START", {branch, f"refs/heads/{branch}"}, "bisect"),
            ):
                try:
                    value = os.fsdecode((metadata / marker).read_bytes()).removesuffix("\n")
                except FileNotFoundError:
                    continue
                if value in names:
                    return path, operation + " in progress"
    return attached, None


def busy_worktree(path, operation):
    return AgentBoxError(f"Worktree at {path} has {operation}. Finish the Git operation there before retrying")


def plan_task_worktrees(root, branches, *, parent_branch=None):
    """Plan managed checkouts and keep a subtask's parent in its user checkout."""
    main, worktrees = worktree_inventory(root)
    if main is None or not main.is_dir():
        raise AgentBoxError("Managed task worktrees require an accessible main checkout")
    directory = main / MANAGED_WORKTREES
    if directory.resolve() != directory:
        raise AgentBoxError(f"Refusing a linked managed worktree directory: {directory}")
    if any(path.exists() and not path.is_dir() for path in (directory.parent, directory)):
        raise AgentBoxError(f"Managed worktree directory is blocked: {directory}")
    paths = {}
    for branch in branches:
        path, ownership = task_worktree(branch, main, worktrees)
        if ownership == "user-owned":
            if branch == parent_branch:
                continue
            raise AgentBoxError(f"Branch {branch} is occupied by a user-owned worktree at {path}. "
                                "Continue there without --worktree, or preserve its changes and switch "
                                "that checkout to another branch before retrying")
        if path is not None:
            paths[branch] = path
            continue
        target = directory / branch.removeprefix("ab/").replace("/", "-")
        for registered, attached in worktrees.items():
            ident = worktree_location_task(main, registered)
            if (registered == target or ident is not None and branch.startswith(branch_prefix(ident))) and attached != branch:
                raise AgentBoxError(f"Managed worktree path {registered} holds {attached or 'a detached HEAD'}; "
                                    "finish any Git operation and reconcile the checkout before retrying")
        if target not in worktrees and os.path.lexists(target):
            raise AgentBoxError(f"Managed worktree path {target} exists without a registered worktree")
        paths[branch] = target
    return paths


def worktree_missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def recover_missing_worktree(root, path, branch, *, session_container=False):
    """Remove only the verified stale registration while holding its work lock."""
    main, worktrees = worktree_inventory(root)
    if path not in worktrees:
        return
    registered, ownership = task_worktree(branch, main, worktrees)
    if registered != path or ownership != "managed" or not worktree_missing(path):
        raise AgentBoxError(f"Worktree registration changed at {path}; inspect Git before retrying")
    if session_container:
        raise AgentBoxError(f"Managed worktree at {path} may be outside this container's mounts. "
                            "Retry the same command on the host")
    head = local_branch_head(root, branch)
    if _run(["git", "symbolic-ref", "-q", f"refs/heads/{branch}"], cwd=root).returncode != 1:
        raise AgentBoxError(f"Cannot verify the surviving branch {branch} at {path}")
    # Git may suffix the administrative name. Match its back-pointer to the missing checkout.
    metadata = [entry for registered, entry in _linked_worktree_gitdirs(git_dir(root, common=True))
                if registered == path]
    if len(metadata) != 1:
        raise AgentBoxError(f"Cannot verify the retained Git index for {path}; inspect Git before retrying")
    admin, = metadata
    index = admin / "index"
    if not worktree_missing(index):
        # Compare the cached index without rewriting it, including split indexes and staged gitlinks.
        env = dict(os.environ, GIT_DIR=str(admin), GIT_INDEX_FILE=str(index))
        staged = _run(["git", "diff-index", "--cached", "--quiet", "--no-ext-diff",
                       "--ignore-submodules=none", head, "--"], cwd=root, environ=env)
        if staged.returncode == 1:
            old = shlex.quote(str(path))
            raise AgentBoxError(f"Missing worktree at {path} had staged changes. If moved, run "
                                "git worktree repair NEW_PATH. To discard the staged work, run "
                                f"git worktree remove --force -- {old}, then retry with --worktree.")
        if staged.returncode:
            raise AgentBoxError(f"Cannot verify the retained Git index for {path}; inspect Git before retrying")
    if not worktree_missing(path) or local_branch_head(root, branch) != head:
        raise AgentBoxError(f"Worktree or branch changed at {path}; inspect Git before retrying")
    # Git's prune operation is repository-wide. Remove just this missing entry.
    git(root, "worktree", "remove", "--", path)
    if local_branch_head(root, branch) != head:
        raise AgentBoxError(f"Branch {branch} moved during worktree recovery; inspect Git before retrying")


def worktree_operation(root):
    metadata = git_dir(root)
    for marker, operation in (
        ("rebase-merge", "rebase"), ("rebase-apply/applying", "git am"), ("rebase-apply", "rebase"),
        ("BISECT_START", "bisect"), ("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"), ("sequencer", "Git sequencer operation"),
    ):
        if (metadata / marker).exists():
            return operation + " in progress"
    return None


def verify_task_worktree(root, path, branch, *, managed=True):
    from .workflow_state import common_git_dir

    marker = path / ".git"
    valid_marker = marker.is_file() or (not managed and marker.is_dir())
    if (path.resolve() != path or marker.is_symlink() or not valid_marker
            or repository_root(path, require_inside=True) != path or git_dir(path, common=True) != common_git_dir(root)
            or current_branch(path) != branch):
        ownership = "managed " if managed else ""
        raise AgentBoxError(f"Cannot verify {ownership}worktree at {path} for {branch}; inspect Git worktree state")


def _add_task_worktree(root, path, branch, source, *, tracking=False):
    if os.path.lexists(path):
        _, worktrees = worktree_inventory(root)
        if worktrees.get(path) != branch or source is not None:
            raise AgentBoxError(f"Managed worktree path {path} changed while starting; inspect Git and retry")
        verify_task_worktree(root, path, branch)
        return
    # A single local rule hides the worktrees and itself from the main checkout.
    worktrees = path.parent
    if worktrees.resolve() != worktrees:
        raise AgentBoxError(f"Refusing a linked managed worktree directory: {worktrees}")
    local = worktrees.parent
    ignore = local / ".gitignore"
    if not os.path.lexists(ignore):
        main = local.parent
        if git(main, "ls-files", "--", str(ignore.relative_to(main))):
            raise AgentBoxError(f"Preserving the tracked file {ignore}; restore it before creating worktrees")
        if git(main, "ls-files", "--cached", "--others", "--exclude-standard", "--", f"{local.name}/"):
            raise AgentBoxError(f"Cannot install the worktree ignore rule while {local} contains tracked or visible untracked files")
        try:
            atomic_write_file(ignore, lambda stream: stream.write(b"*\n"), 0o644, exclusive=True)
        except FileExistsError:
            pass  # Another task may be setting up the same directory.
    if ignore.is_symlink() or not ignore.is_file() or ignore.read_bytes() not in (b"*\n", b"*"):
        raise AgentBoxError(f"Managed worktrees require a self-ignoring {ignore} containing *")
    worktrees.mkdir(exist_ok=True)
    options = ["-b", branch, *(["--track"] if tracking else [])] if source is not None else []
    git(root, "worktree", "add", *options, "--", path, source if source is not None else branch)
    verify_task_worktree(root, path, branch)


def check_branch_start(root, branch, *, resume, existing_only=False, verified_head=None):
    """Check refs before the claim and switch, preferring a verified live checkpoint."""
    git(root, "check-ref-format", "--branch", branch)
    if verified_head is not None:
        ref = f"refs/heads/{branch}"
        if (_run(["git", "symbolic-ref", "-q", ref], cwd=root).returncode != 1
                or local_branch_head(root, branch, required=False) != verified_head):
            raise AgentBoxError(f"Verified task branch {branch} changed; inspect it before resuming")
        return True, False
    local = _run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], root).returncode == 0
    remote = _run(["git", "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], root).returncode == 0
    if local:
        if not resume:
            raise AgentBoxError(f"Branch {branch} already exists; inspect it and use --resume")
        if remote:
            remote_head = git(root, "rev-parse", f"refs/remotes/origin/{branch}")
            if not checkpoint_can_update(root, branch, local_branch_head(root, branch), remote_head):
                raise AgentBoxError(f"Branch {branch} and origin/{branch} have diverged; reconcile them before continuing")
    elif existing_only:
        raise AgentBoxError(f"Existing task branch {branch} disappeared; recover it before resuming")
    return local, remote


def check_switch_files(root, target, source="the task branch"):
    """Name files, ignored ones included, that taking the target's files would overwrite, before anything changes."""
    def names(*args):
        return [os.fsdecode(name) for name in git(root, *args, raw=True).split(b"\0") if name]

    tracked = set(names("ls-files", "-z"))
    blocked = set()
    for name in names("diff", "--no-renames", "--name-only", "--diff-filter=A", "-z", "HEAD", target):
        for path in (*list(PurePosixPath(name).parents)[-2::-1], PurePosixPath(name)):
            local = root / path
            if not os.path.lexists(local):
                break
            if not local.is_dir() or local.is_symlink():
                if str(path) not in tracked:
                    blocked.add(str(path))
                break
            if str(path) == name:
                # Git keeps every untracked file in a directory that the target replaces with a file.
                blocked.update(names("ls-files", "--others", "-z", "--", f":(literal){name}")[:1])
    if blocked:
        shown = ", ".join(map(ascii, sorted(blocked)[:5])) + (f" and {len(blocked) - 5} more" if len(blocked) > 5 else "")
        raise AgentBoxError(f"Files in this checkout would be overwritten by {source}: {shown}. "
                            "Move them away and retry")


def switch_branch(root, branch, base, *, resume=False, existing_only=False, worktree=None, preserve_checkout=False,
                  verified_head=None, prepare_source=None):
    git(root, "check-ref-format", "--branch", base)
    local, remote = check_branch_start(root, branch, resume=resume, existing_only=existing_only or preserve_checkout,
                                       verified_head=verified_head)
    source = None
    start = not (local or remote)
    if local:
        if preserve_checkout:
            return None
    elif remote:
        source = f"refs/remotes/origin/{branch}"
    else:
        source = base_ref(root, base)
        # A remote's default can supply the commit without becoming the task's upstream.
        if source.startswith("refs/remotes/"):
            source = git(root, "rev-parse", source)
        if prepare_source is not None:
            source = prepare_source(source)
    if worktree is not None:
        _add_task_worktree(root, worktree, branch, source, tracking=remote and not local)
    elif source is None:
        git(root, "switch", "--no-overwrite-ignore", branch)
    else:
        git(root, "switch", "--no-overwrite-ignore", "-c", branch, source)
    if start:
        return {"branch": branch, "from_branch": base, "commit": head_sha(worktree or root)}


def github_origin(root):
    url = effective_push_url(root)
    return github_repository(url)


def github_repository(url):
    """Resolve GitHub identity from the same destination used for transport."""
    if not url:
        raise AgentBoxError("origin must have exactly one effective push URL")
    if url.startswith("git@github.com:"):
        path = url.split(":", 1)[1]
    else:
        parsed = urlsplit(url)
        if parsed.hostname != "github.com" or parsed.scheme not in ("https", "ssh") or parsed.password or parsed.scheme == "https" and parsed.username:
            raise AgentBoxError("Workflow GitHub actions require a github.com origin without embedded credentials")
        path = parsed.path.lstrip("/")
    path = path.removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
        raise AgentBoxError("Cannot resolve owner/repository from origin")
    return path


def push_parent(root, branch, base, *, accepted_head=None):
    """Publish the verified parent tip when the child stays in its checkout."""
    require_clean(root)
    if (accepted_head is None and current_branch(root) != branch) or branch in (base, "main", "master"):
        raise AgentBoxError("Only the current task's parent branch may be pushed")
    github_origin(root)
    url = effective_push_url(root)
    state = _query_origin(root, branch, url)
    if state is None or branch == state.default_branch:
        raise AgentBoxError("Cannot establish a safe non-default push branch")
    head = head_sha(root)
    source, options = "HEAD", ("-u",)
    if accepted_head is not None:
        if local_branch_head(root, branch) != accepted_head:
            raise AgentBoxError("Parent branch moved before publication; inspect the local branch")
        if state.branch_symbolic:
            raise AgentBoxError("Cannot publish to a symbolic origin branch")
        head = source = accepted_head
        options = ()
        if state.branch_sha == head:
            return {"branch": branch, "head": head, "pushed": False}
    if state.branch_exists and state.branch_sha != head and not _is_ancestor(root, state.branch_sha, head):
        raise AgentBoxError("Remote branch diverged; refusing automatic repair")
    git(root, *_push_config_args(), "push", *options, "origin", f"{source}:refs/heads/{branch}", timeout=120)
    return {"branch": branch, "head": head, "pushed": True}


def branch_had_tip(root, branch, head):
    """Only the branch's own reflog can authorize replacing a non-ancestor."""
    return head in git(root, "reflog", "show", "--format=%H", f"refs/heads/{branch}").splitlines()


def checkpoint_can_update(root, branch, head, remote_head):
    """A checkpoint can follow a fast-forward or a rebase of its earlier tip."""
    return (_is_ancestor(root, remote_head, head)
            or not _is_ancestor(root, head, remote_head) and branch_had_tip(root, branch, remote_head))


def push_task_heads(root, url, branches):
    """Send only changed checkpoint refs, each guarded by its live value."""
    leases, refspecs = [], []
    for item in branches:
        head, remote_head = item["head"], item["remote_head"]
        if head != remote_head:
            ref = f"refs/heads/{item['branch']}"
            leases.append(f"--force-with-lease={ref}:{remote_head or ''}")
            refspecs.append(f"{head}:{ref}")
    if refspecs:
        _remote_git(root, *_url_push_config_args(root, url), "push", "--porcelain", "--no-mirror",
                    "--no-follow-tags", "--recurse-submodules=no", *leases, url, *refspecs,
                    url=url, timeout=30, failure="Origin rejected or did not confirm the task branch push")


def publish_task_branch(root, task_id, branch, head):
    """Publish an exact local tip to the frozen origin destination."""
    ref = f"refs/heads/{branch}"
    git(root, "check-ref-format", ref)
    prefix = branch_prefix(task_id)
    if not branch.startswith(prefix):
        raise AgentBoxError("Branch is outside the task namespace")
    if (_run(["git", "symbolic-ref", "-q", ref], cwd=root).returncode != 1
            or local_branch_head(root, branch) != head):
        raise AgentBoxError("Local task branch moved, is symbolic, or is unreadable")
    if branch == tracking_base(root, allow_missing=True):
        raise AgentBoxError("Refusing to back up the recorded default branch")
    url = push_destination(root)
    branches, symbols, default, _ = remote_task_refs(
        root, url, prefix, failure="Cannot inspect the task branch at origin's push destination")
    other_branches = (set(branches) | {name.removeprefix("refs/heads/") for name in symbols}) - {branch}
    if other_branches:
        names = ", ".join(sorted(other_branches))
        raise AgentBoxError(f"Task branch {branch} conflicts with existing branches at origin: {names}")
    if branch == default or ref in symbols:
        raise AgentBoxError("Refusing to back up a default or symbolic branch at origin")
    remote_head = branches.get(branch)
    if remote_head == head:
        return {"status": "up-to-date", "head": head}
    if remote_head and not checkpoint_can_update(root, branch, head, remote_head):
        raise AgentBoxError("Preserving origin branch head: it is ahead of the local tip or its history is unfamiliar")
    push_task_heads(root, url, [{"branch": branch, "head": head, "remote_head": remote_head}])
    verified, symbols, live_default, _ = remote_task_refs(
        root, url, prefix, failure="Cannot verify the task branch at origin after pushing")
    if live_default != default or symbols or verified != {branch: head}:
        raise AgentBoxError("Cannot verify the exact task head at origin after pushing")
    return {"status": "published", "head": head}


def backup_task_branch(root, task_id, branch, head):
    """In-progress publication is advisory and cannot affect task acceptance."""
    try:
        if "origin" not in git(root, "remote").splitlines():
            return {"status": "skipped", "reason": "No origin configured"}
        return publish_task_branch(root, task_id, branch, head)
    except AgentBoxError as exc:
        return {"status": "failed", "reason": str(exc)}
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "failed", "reason": "Could not complete Git task backup"}


def _tracking_target(root, base, url):
    """Only an unambiguous fetch mapping may describe the published repository."""
    fetch = git(root, "remote", "get-url", "--all", "origin").splitlines()
    if fetch != [url] or effective_push_url(root) != url:
        raise AgentBoxError("Fetch and push destinations differ or are ambiguous")
    source = f"refs/heads/{base}"
    specs = git(root, "config", "--get-all", "remote.origin.fetch").splitlines()
    targets = set()
    mappings = []
    for spec in specs:
        negative = spec.startswith("^")
        spec = spec.lstrip("+") if not negative else spec[1:]
        src, sep, dst = spec.partition(":")
        if src.count("*") > 1 or (not negative and (not sep or src.count("*") != dst.count("*"))):
            raise AgentBoxError("Unsupported fetch refspec; tracking update skipped")
        if not negative:
            mappings.append((src, dst))
        pattern = re.escape(src).replace(r"\*", "(.*)")
        match = re.fullmatch(pattern, source)
        if not match:
            continue
        if negative:
            raise AgentBoxError("Published branch is excluded by fetch refspec")
        targets.add(dst.replace("*", match[1]) if "*" in src else dst)
    if len(targets) != 1:
        raise AgentBoxError("Published branch has no unique fetch mapping")
    target = targets.pop()
    for src, dst in mappings:
        match = re.fullmatch(re.escape(dst).replace(r"\*", "(.*)"), target)
        if match and (src.replace("*", match[1]) if "*" in dst else src) != source:
            raise AgentBoxError("Fetch mapping shares the tracking ref with another branch")
    if not target.startswith("refs/remotes/") or target.endswith("/HEAD"):
        raise AgentBoxError("Fetch mapping is not a remote-tracking branch")
    git(root, "check-ref-format", target)
    return target


def _tracking_snapshot(root, base, url, *, existing_only=False):
    """Capture the ref before reading origin so a concurrent fetch can win the update."""
    try:
        target = _tracking_target(root, base, url)
        refs = git(root, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", target)
        for line in refs.splitlines():
            fields = line.split()
            if fields[0] == target:
                if len(fields) != 2:
                    raise AgentBoxError("Remote-tracking ref is symbolic")
                return {"ref": target, "old": fields[1]}
        if existing_only:
            return {"status": "skipped", "reason": "No local remote-tracking ref"}
        return {"ref": target, "old": "0" * len(head_sha(root))}
    except AgentBoxError as exc:
        return {"status": "skipped", "reason": str(exc)}
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "skipped", "reason": "Cannot inspect local remote-tracking ref"}


def _update_direct_ref(root, target, head, old, *, reflog=None, checkout=None, before_commit=None, hooks=True):
    """Inspect symrefs under Git's ref lock: OID CAS alone resolves symbolic refs."""
    log_args = ["--create-reflog", "-m", reflog] if reflog else []
    hook_args = [] if hooks else ["-c", "core.hooksPath=/dev/null"]
    with subprocess.Popen(["git", *hook_args, "update-ref", "--no-deref", "--stdin", *log_args], cwd=root,
                          env={**os.environ, **ORIGINAL_OBJECTS}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as process:
        try:
            change = f"delete {target} {old}" if head is None else f"update {target} {head} {old}"
            process.stdin.write(f"start\n{change}\nprepare\n".encode())
            output = b""
            while not output.endswith(b"prepare: ok\n"):
                if not select.select([process.stdout], [], [], 10)[0]:
                    raise AgentBoxError("Git ref transaction timed out")
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    raise AgentBoxError("Git ref changed or could not be locked")
                output += chunk
            if _run(["git", "symbolic-ref", "-q", target], cwd=root).returncode != 1:
                raise AgentBoxError("Git ref is symbolic or unreadable")
            if target.startswith("refs/heads/"):
                branch = target.removeprefix("refs/heads/")
                occupant, operation = branch_occupant(root, branch, *worktree_inventory(root))
                if operation:
                    raise busy_worktree(occupant, operation)
                if occupant is not None and occupant != checkout:
                    raise AgentBoxError(f"Local base is checked out in another worktree at {occupant}")
                if checkout is not None and occupant != checkout:
                    raise AgentBoxError("Git checkout changed while preparing the ref update")
            if before_commit is not None:
                before_commit()
            process.communicate(b"commit\n", timeout=10)
            if process.returncode:
                raise AgentBoxError("Git ref transaction failed")
        finally:
            if process.poll() is None:
                try:
                    process.communicate(b"abort\n", timeout=10)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


_INTEGRATION_REFLOG = "agent-box: integrate reviewed scope from "


def advance_local_base(root, base, head, old):
    """Advance the reviewed ref while the checkout still contains the task tree."""
    require_clean(root)
    ref = f"refs/heads/{base}"
    git(root, "check-ref-format", ref)
    if not _is_ancestor(root, old, head):
        raise AgentBoxError("Local base is not an ancestor of the reviewed head")
    try:
        _update_direct_ref(root, ref, head, old, reflog=_INTEGRATION_REFLOG + old)
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        raise AgentBoxError(f"Cannot fast-forward {base} from the checked scope: {exc}") from None


def require_worktree_access(path):
    if not os.access(path, os.R_OK | os.X_OK) or not path.is_dir():
        raise AgentBoxError(f"Cannot access target worktree at {path}. "
                            "Retry from the host or a session that can access that checkout")


def fast_forward_worktree(root, path, branch, head, old, *, allow_dirty=False):
    """Fast-forward in place, or report dirtiness to a caller that can publish separately."""
    try:
        if repository_root(path, require_inside=True) != path or git_dir(path, common=True) != git_dir(root, common=True):
            raise AgentBoxError("The registered checkout no longer belongs to this repository")
        if operation := worktree_operation(path):
            raise busy_worktree(path, operation)
        if current_branch(path) != branch or head_sha(path) != old or not _is_ancestor(root, old, head):
            raise AgentBoxError("The checked-out branch changed or cannot fast-forward from the accepted base")
        if _run(["git", "symbolic-ref", "-q", f"refs/heads/{branch}"], cwd=path).returncode != 1:
            raise AgentBoxError("The checked-out branch ref is symbolic or unreadable")
        if changes := worktree_changes(path, include_untracked=False):
            reason = dirty_tree_reason(changes, include_untracked=False)
            if allow_dirty:
                return reason
            raise AgentBoxError(reason)
        # Name the same reviewed fork as the direct-ref path so a Done retry can recover it.
        env = {**os.environ, "GIT_REFLOG_ACTION": _INTEGRATION_REFLOG + old, "LC_ALL": "C"}
        try:
            git(path, "-c", "core.logAllRefUpdates=true", "-c", "submodule.recurse=false",
                "merge", "--ff-only", "--no-autostash", "--no-squash", "--no-overwrite-ignore", "--", head, environ=env)
        except AgentBoxError as exc:
            # Git handles directory/file collisions and reports the paths it would overwrite.
            if allow_dirty and ("untracked working tree files would be" in str(exc)
                                or "would lose untracked files" in str(exc)):
                return str(exc)
            raise
    except (AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
        raise AgentBoxError(f"Cannot fast-forward {branch} in worktree {path}. {exc} "
                            "Preserve any changes there, reconcile the checkout and retry from the task worktree") from None


def verified_local_integration(root, base, head, old):
    """A retry can use the old diff only if its guarded integration still leads to the current base."""
    log = git(root, "reflog", "show", "--format=%H%x09%gs", f"refs/heads/{base}")
    action = _INTEGRATION_REFLOG + old
    for line in log.splitlines():
        oid, _, subject = line.partition("\t")
        if oid == head:
            return subject == action or subject.startswith(action + ": ")
        if not _is_ancestor(root, head, oid):
            break
    return False


def _sync_tracking(root, base, url, head, snapshot, *, hooks=True):
    if "status" in snapshot:
        return snapshot
    try:
        if _tracking_target(root, base, url) != snapshot["ref"]:
            raise AgentBoxError("Fetch mapping changed during the remote operation")
        target = snapshot["ref"]
        _update_direct_ref(root, target, head, snapshot["old"], hooks=hooks)
        if head is None:
            return {"status": "deleted", "ref": target}
        return {"status": "updated", "ref": target, "head": head}
    except (AgentBoxError, OSError, subprocess.TimeoutExpired):
        if head is None:
            return {"status": "failed", "reason": "Local tracking deletion failed or its configuration/ref changed"}
        return {"status": "failed", "reason": "Published successfully; local tracking update failed or its configuration/ref changed"}


def _live_local_base(root, base, url):
    state = _query_origin(root, base, url)
    if state is not None and state.default_branch != base:
        raise AgentBoxError(f"Live origin default branch is {state.default_branch}; local landing targeted {base}. "
                            "Verify origin's default, refresh refs/remotes/origin/HEAD and inspect the landing again.")
    if (state is None or state.branch_symbolic or not state.branch_sha
            or state.default_branch_sha != state.branch_sha):
        raise AgentBoxError("Cannot establish origin's live default/base and published head")
    return state.branch_sha


def _require_local_publication_base(root, base, accepted_head, reviewed_fork, live, tracking):
    tracking_note = ""
    if "old" in tracking and tracking["old"] != live:
        tracking_note = f" Local tracking ref {tracking['ref']} is stale or missing."
    if reviewed_fork is not None and live not in (reviewed_fork, accepted_head):
        raise AgentBoxError(f"Origin's base differs from the reviewed fork (live {live[:12]})."
                            + tracking_note + " Fetch origin and inspect the local and remote base before retrying.")
    if not _is_ancestor(root, live, accepted_head):
        raise AgentBoxError(f"Live origin base {base} at {live[:12]} is unknown or diverged."
                            + tracking_note + " Fetch origin and inspect it before retrying.")


def preflight_local_publication(root, base, accepted_head, *, reviewed_fork=None, integrated=False):
    """Return origin's destination, prior publication proof and the local tracking snapshot."""
    url = push_destination(root)
    tracking = _tracking_snapshot(root, base, url)
    live = _live_local_base(root, base, url)
    published = live if live == accepted_head or _is_ancestor(root, accepted_head, live) else None
    if published is None and not integrated:
        _require_local_publication_base(root, base, accepted_head, reviewed_fork, live, tracking)
    if push_destination(root) != url:
        raise AgentBoxError("Origin destination changed during local preflight; inspect the remote configuration")
    return url, published, tracking


def push_local_base(root, base, accepted_head, *, reviewed_fork=None, expected_url=None,
                    task_branch=None, expected_base_head=None):
    """Publish only the accepted fast-forward result, with no mutable source ref."""
    require_clean(root)
    git(root, "check-ref-format", f"refs/heads/{base}")
    # The task checkout can publish its accepted head while the local base stays in place.
    expected_branch = task_branch or base
    expected_base_head = expected_base_head or accepted_head
    if (current_branch(root) != expected_branch or local_branch_head(root, base) != expected_base_head
            or (task_branch is not None and head_sha(root) != accepted_head)):
        if task_branch is None:
            raise AgentBoxError("Local base must equal the exact accepted head before publication")
        raise AgentBoxError("Task checkout or local base moved before publication of the exact accepted head")
    if _run(["git", "symbolic-ref", "-q", f"refs/heads/{base}"], cwd=root).returncode != 1:
        raise AgentBoxError("Cannot publish a symbolic or unreadable local base ref")
    url = push_destination(root)
    if expected_url is not None and url != expected_url:
        raise AgentBoxError("Origin destination changed before publication; inspect the remote configuration")
    tracking = _tracking_snapshot(root, base, url)
    live = _live_local_base(root, base, url)
    _require_local_publication_base(root, base, accepted_head, reviewed_fork, live, tracking)
    if local_branch_head(root, base) != expected_base_head:
        raise AgentBoxError("Local base moved before publication; inspect the local branch")
    if push_destination(root) != url:
        raise AgentBoxError("Origin destination changed before publication; inspect the remote configuration")
    pushed = live != accepted_head
    if pushed:
        # The ancestry check permits only a fast-forward. The lease binds it to
        # the read of live origin even when local tracking data was stale.
        lease = f"--force-with-lease=refs/heads/{base}:{live}"
        git(root, *_url_push_config_args(root, url), "push", "--no-force", "--no-mirror",
            "--no-follow-tags", "--recurse-submodules=no", lease, "--", url,
            f"{accepted_head}:refs/heads/{base}", timeout=120)
    published = _query_origin(root, base, url)
    if (published is None or published.default_branch != base or published.branch_symbolic
            or published.branch_sha != accepted_head or published.default_branch_sha != accepted_head):
        raise AgentBoxError("Origin does not confirm the exact published default/base head")
    if (current_branch(root) != expected_branch or local_branch_head(root, base) != expected_base_head
            or (task_branch is not None and head_sha(root) != accepted_head)):
        raise AgentBoxError("Origin confirmed the accepted head, but the local base or checkout moved during publication")
    return {"branch": base, "head": accepted_head, "pushed": pushed,
            "tracking": _sync_tracking(root, base, url, accepted_head, tracking)}
