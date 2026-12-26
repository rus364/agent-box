"""Owned native-agent definitions; provider CLIs remain the portable fallback."""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from . import paths
from .atomicio import json_bytes, read_shared_file, retire_shared_file, write_shared_text
from .config import TIERED_ROLES, TIERS
from .delegation import profile_instructions
from .errors import AgentBoxError, FILE_RACE_DELAYS, ProfileRefreshError, SharedFileConflict, retried
from .external_config import has_toml_spelling, toml_string
from .speed import configuration_error, native_limitation


PROFILE_SUFFIXES = {"codex": ".toml", "claude": ".md"}
RECOVERY_DIRECTORY = re.compile(r"\.agent-box-(?:edit|retire)-[a-z0-9_]{8}")
PROJECT_REVIEWER_TIER = "project"


def _codex_field(value):
    """One profile field as TOML text.

    Strings need the project's TOML escaper: a model ID is not restricted to
    TOML's safe characters, and ``json.dumps`` writes a non-BMP one as a
    surrogate pair, which TOML rejects.
    """
    return toml_string(value) if isinstance(value, str) else json.dumps(value)


def profile_name(role, tier=None):
    return f"ab-{role}" + (f"-{tier}" if tier is not None else "")


PROJECT_REVIEWER_PROFILE = profile_name("reviewer", PROJECT_REVIEWER_TIER)
UNPINNED_TIER = "unpinned"
UNPINNED_DELEGATE_PROFILES = {role: profile_name(role, UNPINNED_TIER) for role in ("worker", "scout")}


POSITION = re.compile(rb", candidate [0-9]+ of [0-9]+(?=\. )")


def describe(provider, role, tier, spec, position=None):
    """What the agent list shows: the pinned candidate and when spawning it is right.

    Every provider gets a profile of the same name, and a session lists only its
    own, so a bare "configured reviewer" read as the route even when it was a
    later, fallback candidate and the route was managed.
    """
    where = f", candidate {position[0]} of {position[1]}" if position else ""
    label = (f"agent-box {role}" + (f" tier {tier}" if tier is not None else "")
             + f" on {provider} {spec['model']}{where}. ")
    if provider == "mcode":
        return label + "Use only the exact foreground task_call returned by agent-box workflow delegate."
    if role == "scout":
        return label + "Spawn only with the generated message when agent-box workflow delegate returns this profile."
    return (label + "Spawn only when agent-box workflow inspect lists it "
            f"under native.{provider} for this role or a workflow launch returns it; otherwise run the route's managed command")


def body(provider, role, tier, spec, position=None):
    name = profile_name(role, tier)
    if spec is not None:
        description = describe(provider, role, tier, spec, position)
    elif role == "reviewer":
        description = ("Independent Codex reviewer. Spawn only when agent-box workflow review names this profile; "
                       "apply spawn_options when supplied.")
    else:
        description = (f"Agent-box Codex {role}. Spawn only when agent-box workflow delegate names this profile. "
                       "Pass both spawn_options explicitly.")
    instructions = profile_instructions(role)
    if provider == "codex":
        fields = {"name": name, "description": description}
        if role == "reviewer":
            fields["features.memories"] = False
        if spec is not None:
            fields["model"] = spec["model"]
            if spec["effort"] != "default":
                fields["model_reasoning_effort"] = spec["effort"]
        fields.update(sandbox_mode="workspace-write" if role == "worker" else "read-only",
                      developer_instructions=instructions)
        suffix = ""
        if role == "sync":
            fields.pop("sandbox_mode")
            fields["default_permissions"] = "agent_box_sync"
            # A native agent inherits the session's TMPDIR, often unset, so bash's
            # heredoc spill falls back to /tmp; the workspace stays read-only even
            # when it lives under /tmp, because the more specific entry wins.
            suffix = ('\n[permissions.agent_box_sync]\nextends = ":read-only"\n'
                      '[permissions.agent_box_sync.network]\nenabled = true\n'
                      '[permissions.agent_box_sync.filesystem]\n":tmpdir" = "write"\n":slash_tmp" = "write"\n'
                      '[permissions.agent_box_sync.filesystem.":workspace_roots"]\n"." = "read"\n')
        return "\n".join(f"{key} = {_codex_field(value)}" for key, value in fields.items()) + "\n" + suffix
    if provider == "mcode":
        # Native task resolves a source/model key. The exec-only #thinking
        # spelling can silently launch the parent model on MiniMax Code 0.8.
        model = spec["model"].partition("#")[0]
        return (f"---\nname: {name}\ndescription: {json.dumps(description)}\n"
                f"model: {json.dumps(model)}\neffort: {spec['effort']}\n"
                "tools: [read, glob, grep]\nmcpServers: []\nskills: []\n"
                "features:\n  delegation: false\n  webSearch: false\n  mavis: false\n"
                f"---\n{instructions}\n")
    tools = "Read, Grep, Glob, Bash, Edit, Write" if role == "worker" else "Read, Grep, Glob"
    effort = "" if spec["effort"] == "default" else f"effort: {json.dumps(spec['effort'])}\n"
    return (f"---\nname: {name}\ndescription: {json.dumps(description)}\n"
            f"model: {json.dumps(spec['model'])}\n{effort}tools: {tools}\n---\n{instructions}\n")


def content_for(provider, role, tier, spec, models):
    position = (models.index(spec) + 1, len(models)) if spec is not None else None
    return body(provider, role, tier, spec, position)


def profile_lists(config):
    """``(role, tier, candidates)`` for each profile: every role's own list, and each nonempty tier list.

    A tier whose list is empty runs the role's own list, so its profile would
    only duplicate the role's; the route then names the role's profile.
    """
    workflow = config.workflow
    lists = [(role, None, workflow.role(role).models) for role in ("scout", *TIERED_ROLES)]
    for role in TIERED_ROLES:
        tiers = workflow.role(role).tiers
        lists += [(role, tier, tiers[str(tier)]) for tier in TIERS
                  if isinstance(tiers, dict) and tiers.get(str(tier))]
    return lists


def profile_candidate(models, provider, role):
    """A managed-only opener must not occupy a later native pick's profile."""
    from . import mcode
    first = None
    for spec in models if isinstance(models, list) else ():
        if spec["provider"] != provider or spec.get("api_provider"):
            continue
        if provider != "mcode" and first is None:
            # Keep standalone default-effort profiles and apply diagnostics
            # when no candidate can be dispatched natively by workflow.
            first = spec
        if configuration_error(provider, spec) or spec.get("speed", "inherit") != "inherit":
            continue
        if (provider == "mcode" or role in ("reviewer", "sync")) and spec["effort"] == "default":
            continue
        if provider == "mcode" and mcode.model_error(spec["model"], spec["effort"]):
            continue
        return spec
    return first or {"provider": provider, "model": "", "effort": "medium", "speed": "inherit", "api_provider": ""}


def ownership_digests(raw):
    """One committed hash, or the old/new pair prepared before replacing content."""
    if not raw:
        return []
    try:
        values = raw.decode("ascii").splitlines()
    except UnicodeError:
        return []
    return values if 1 <= len(values) <= 2 and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in values) else []


def installed_profile_matches(home, provider, role, tier, spec, models):
    """A preserved or stale profile may pin a different model or role contract."""
    home = Path(home)
    directory = home / "agents"
    if provider == "mcode":
        if directory.is_symlink():
            return False
        directory = directory / profile_name(role, tier)
        path = directory / "agent.md"
    else:
        path = directory / (profile_name(role, tier) + PROFILE_SUFFIXES[provider])
    # Claude requires frontmatter at the start, so ownership uses a sidecar.
    marker = path.with_name(path.name + ".agent-box")
    try:
        if home.is_symlink() or directory.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        digests = ownership_digests(read_shared_file(marker, preserve_special=True)[0])
        if not digests:
            return False
        current, _ = read_shared_file(path, preserve_special=True)
        expected = content_for(provider, role, tier, spec, models).encode()
    except (OSError, UnicodeError, SharedFileConflict):
        return False
    # A session keeps the list it started with, while the file follows later edits. The candidate's place in
    # the list only informs the reader; the pinned model and the role contract decide what the profile runs.
    return (POSITION.sub(b"", current, count=1) == POSITION.sub(b"", expected, count=1)
            and hashlib.sha256(current).hexdigest() in digests)


def _report_survivors(path, marker, messages):
    # A live name can be recreated independently of the file we retired.
    # Never open an unclaimed replacement, including links and special files.
    for entry in (path, marker):
        try:
            entry.lstat()
        except FileNotFoundError:
            continue
        messages.append(f"Preserved user-owned or edited agent profile: {entry}")


def reconcile_file(path, content, messages, *, temporary=False, check=False):
    """All providers share two-phase ownership, including MiniMax's nested profile."""
    marker = path.with_name(path.name + ".agent-box")
    saved, stamp = read_shared_file(marker, preserve_special=True)
    digests = ownership_digests(saved)
    if temporary and content is None and not digests:
        _report_survivors(path, marker, messages)
        return
    original, info = read_shared_file(path, preserve_special=True)
    current = hashlib.sha256(original).hexdigest() if original is not None else None
    # A marker without its file is an interrupted creation/removal.
    intact = bool(digests) and (current in digests or info is None)
    if (info is not None or stamp is not None) and not intact:
        messages.append(f"Preserved user-owned or edited agent profile: {path}")
        return
    if check:
        if intact:
            messages.append(f"MiniMax: idle ab-scout cleanup pending at {path}. "
                            "Close editors and retry agent-box config apply.")
        return
    # An unattended temporary role must be removable without leaving a backup.
    recoveries = None if temporary else messages
    if content is None:
        if intact:
            if info is not None:
                retire_shared_file(path, original, info, recoveries=recoveries)
            retire_shared_file(marker, saved, stamp, recoveries=recoveries)
            _report_survivors(path, marker, messages)
        return
    if not has_toml_spelling(content):
        # Any configured field can carry a lone surrogate, which
        # no UTF-8 write can encode: report the profile as
        # uninstalled instead of raising out of the write. Checking
        # the composed text keeps this from being a field list.
        messages.append(f"{path.name}: the profile would carry text no UTF-8 file can hold; "
                        "native profile not installed")
        return
    digest = hashlib.sha256(content.encode()).hexdigest()
    # Prepare ownership first: interruption at either later write
    # leaves both the old and the new complete file recognizable.
    prepared = (current + "\n" if current and current != digest else "") + digest + "\n"
    write_shared_text(marker, prepared, saved, stamp, 0o644, temporary=temporary, recoveries=recoveries)
    saved, stamp = read_shared_file(marker, preserve_special=True)
    if saved != prepared.encode():
        raise SharedFileConflict(f"{marker} changed during apply; retry")
    write_shared_text(path, content, original, info, 0o644, temporary=temporary, recoveries=recoveries)
    write_shared_text(marker, digest + "\n", saved, stamp, 0o644, temporary=temporary, recoveries=recoveries)


def mcode_scout(models):
    spec = profile_candidate(models, "mcode", "scout")
    return spec if spec["model"] else None


def _open_scout(home, stack, *, create, notices):
    from .workflow_state import open_directory

    nested = []
    directory = location = home
    for name in ("agents", profile_name("scout")):
        location = location / name
        if create:
            with contextlib.suppress(FileExistsError):
                os.mkdir(directory / name, 0o700)
        try:
            fd = stack.enter_context(open_directory(directory / name))
        except FileNotFoundError:
            if create:
                raise
            return []
        except OSError as exc:
            # Never follow a foreign link to look for ownership.
            if (create or exc.errno not in (errno.ENOTDIR, errno.ELOOP)
                    or stat.S_ISDIR((directory / name).lstat().st_mode)):
                raise
            notices.append(f"MiniMax: preserved user-owned entry at {location}. Native scout unavailable.")
            return []
        nested.append((location, fd))
        directory = Path(f"/proc/self/fd/{fd}")
    return nested


def _still_named(directories):
    try:
        return all(os.path.samestat(os.fstat(fd), path.lstat()) for path, fd in directories)
    except OSError:
        return False


class ScoutDirectory:
    """Keep one close-on-exec descriptor until the observer takes over retirement."""

    def __init__(self, lifetime):
        self.lifetime = lifetime
        self.fd = None

    def retain(self, fd):
        # A later launch in the same account may no longer see this
        # directory. Keep its users counted across dup and observer exec.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.fd = os.dup(fd)
        self.lifetime.callback(os.close, self.fd)

    def join(self, folder):
        # An overlapping launch can become the last observer of a role
        # published by a sibling, even when it did not request a scout.
        with contextlib.ExitStack() as stack, contextlib.suppress(OSError):
            nested = _open_scout(Path(f"/proc/self/fd/{folder}"), stack, create=False, notices=[])
            if nested:
                fd = nested[-1][1]
                os.stat("agent.md.agent-box", dir_fd=fd, follow_symlinks=False)
                self.retain(fd)

    def detached(self, folder):
        # Even a provider whose observer died still has the account lock.
        # Only retire early when its current profile cannot be affected.
        return self.fd is not None and _scout_detached(Path(f"/proc/self/fd/{folder}"), self.fd)


def _scout_detached(home, fd):
    with contextlib.ExitStack() as stack, contextlib.suppress(OSError):
        nested = _open_scout(home, stack, create=False, notices=[])
        return not nested or not os.path.samestat(os.fstat(fd), os.fstat(nested[-1][1]))
    return False


def _scout_recovery(home, messages, location=None):
    """A detached observer has no terminal. Leave only a hint for manual inspection."""
    from .workflow_state import open_directory

    notes = home / paths.MCODE_SCOUT_RECOVERY
    try:
        if location is not None:
            with contextlib.suppress(FileExistsError):
                notes.mkdir(mode=0o700)
        with open_directory(notes) as folder:
            if location is not None:
                info = os.fstat(folder)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    messages.append(f"MiniMax: expected a private recovery directory at {notes}")
                    return
                name = hashlib.sha256(os.fsencode(location)).hexdigest() + ".json"
                with contextlib.suppress(FileExistsError):
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(json_bytes(str(location)))
            if os.listdir(folder):
                messages.append(f"MiniMax: inspect preserved scout recovery notes in {notes}")
    except FileNotFoundError:
        if location is not None:
            messages.append(f"MiniMax: missing recovery directory for {location}")
    except OSError as exc:
        messages.append(f"MiniMax: cannot access scout recovery notes in {notes}: {exc}")


def _recovery_names(folder):
    with os.scandir(folder) as entries:
        for entry in entries:
            if RECOVERY_DIRECTORY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                yield entry.name


def warn_preserved_edits(folder, directory):
    """Detached observers have no terminal. Surface their recovery directories at the next launch."""
    from .runtime import warn
    try:
        for name in _recovery_names(folder):
            warn(f"Inspect preserved profile edits in {directory / name}")
    except OSError as exc:
        warn(f"Could not check for preserved edits in {directory} ({exc.strerror})")


def sync_mcode(home, models, *, check=False, preserved=None, active_scout=None):
    """Pin both nested directories. Writers hold the account lock."""
    spec = None if check else mcode_scout(models)
    content = content_for("mcode", "scout", None, spec, models) if spec else None
    messages = []
    _scout_recovery(home, messages)
    with contextlib.ExitStack() as stack:
        if content is not None or active_scout is None or active_scout.fd is None:
            nested = _open_scout(home, stack, create=content is not None, notices=messages)
            if not nested:
                if preserved is not None:
                    preserved.extend(messages)
                    return []
                return messages
            location, fd = nested[-1]
            if content is not None and active_scout is not None:
                active_scout.retain(fd)
        else:
            # The last observer of this directory may outlive its name.
            fd = active_scout.fd
            location = Path(os.readlink(f"/proc/self/fd/{fd}"))
        directory = Path(f"/proc/self/fd/{fd}")
        previous = len(messages)
        for name in _recovery_names(fd):
            messages.append(f"MiniMax: inspect preserved scout files in {directory}/{name}")
        path = directory / "agent.md"
        try:
            from .mcode_bridge import profile_idle
            if not check or profile_idle(home):
                try:
                    _settle_file(path, content, messages, messages.append, temporary=True, check=check)
                finally:
                    # A failed write can already have published the prepared
                    # marker. Retire through the pinned path before closing it.
                    if content is not None and not _still_named(nested):
                        location = Path(os.readlink(directory))
                        messages.append(f"MiniMax: scout directory moved to {location}. Retry with a stable directory.")
                        _settle_file(path, None, messages, messages.append, temporary=True)
        except (AgentBoxError, OSError) as exc:
            messages.append(f"MiniMax: cannot reconcile ab-scout: {exc}")
        else:
            if preserved is not None and not check and not content:
                preserved.extend(line.replace(str(directory), str(location)) for line in messages)
                return []
        # A successful ownership check can still leave an edit. A detached
        # observer has no caller to receive either kind of diagnostic.
        if not check and len(messages) > previous and _scout_detached(home, fd) and os.listdir(fd):
            location = Path(os.readlink(directory))
            _scout_recovery(home, messages, location)
        return [line.replace(str(directory), str(location)) for line in messages]


def guard_removal(directory, name, is_directory, *, provider_home, named_credentials):
    """A late save can survive without either its original directory name or its partner."""
    base = name.removesuffix(".agent-box")
    role = base.startswith("ab-") and base.endswith(tuple(PROFILE_SUFFIXES.values()))
    protected = (is_directory and RECOVERY_DIRECTORY.fullmatch(name)
                 or provider_home and name == "agents" and not is_directory
                 or not named_credentials and (
                     role or base == "agent.md"
                     or is_directory and name == paths.MCODE_SCOUT_RECOVERY
                     or directory.name == "agents" and name == profile_name("scout") and not is_directory))
    if protected:
        raise AgentBoxError(f"Move preserved profile files outside agent-box state before removal: {directory / name}")


def _settle_file(path, content, messages, report, **options):
    """Each attempt rereads ownership, which recognizes an interrupted publication."""
    retried(lambda: reconcile_file(path, content, messages, **options), SharedFileConflict, report,
            delays=FILE_RACE_DELAYS)


def _sync_directory(directory, suffix, profiles, messages, conflicts, retire):
    from .runtime import warn
    from .workflow_state import open_directory

    create = any(profiles.values())
    if create:
        directory.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            home = stack.enter_context(open_directory(directory.parent))
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(directory.name, dir_fd=home)
            folder = stack.enter_context(open_directory(directory.name, home))
        except FileNotFoundError:
            if create:
                raise
            return
        # The host package lock is absent in a workspace. Both writers
        # share this inode and must serialize discovery through final digest.
        try:
            retried(lambda: fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB),
                    BlockingIOError, delays=FILE_RACE_DELAYS)
        except BlockingIOError:
            raise ProfileRefreshError(f"Profile directory busy: {directory}. Retry agent-box config apply.") from None

        def verify_directory():
            if not _still_named(((directory.parent, home), (directory, folder))):
                raise ProfileRefreshError(f"Profile directory changed: {directory}. Retry agent-box config apply.")

        verify_directory()
        for name in sorted(os.listdir(folder)):
            if name.startswith("ab-") and name.endswith(suffix + ".agent-box"):
                profiles.setdefault(name.removesuffix(".agent-box"), None)
        if not retire:
            profiles = {name: content for name, content in profiles.items() if content is not None}
        pinned = Path(f"/proc/self/fd/{folder}")
        report = []
        for name, content in profiles.items():
            try:
                _settle_file(pinned / name, content, report,
                             lambda line: warn(line.replace(str(pinned), str(directory))))
            except (AgentBoxError, OSError) as exc:
                conflicts.append(str(exc).replace(str(pinned), str(directory)))
        messages.extend(line.replace(str(pinned), str(directory)) for line in report)
        verify_directory()


def sync(config, codex_home, claude_home, *, retire=True):
    """Render the configured profiles; without ``retire`` the caller cannot tell which others are unused."""
    messages = []
    conflicts = []
    for provider, home in (("codex", codex_home), ("claude", claude_home)):
        directory = Path(home) / "agents"
        if directory.is_symlink() or Path(home).is_symlink():
            messages.append(f"Preserved user-owned agent directory: {directory}")
            continue
        suffix = PROFILE_SUFFIXES[provider]
        desired = {profile_name(role, tier) + suffix: (role, tier, models)
                   for role, tier, models in profile_lists(config)}
        if provider == "codex":
            # Codex applies profile pins after spawn overrides, so these roles must leave both fields unset.
            desired[PROJECT_REVIEWER_PROFILE + suffix] = ("reviewer", PROJECT_REVIEWER_TIER, None)
            for role, name in UNPINNED_DELEGATE_PROFILES.items():
                desired[name + suffix] = (role, UNPINNED_TIER, None)
        profiles = {}
        for name, (role, tier, models) in desired.items():
            spec = profile_candidate(models, provider, role) if models is not None else None
            enabled = config.workflow.enabled and (spec is None or bool(spec["model"]))
            if enabled and provider == "claude" and role == "sync":
                enabled = False
                messages.append(f"{name}: Claude Plan sync requires managed execution; native profile disabled")
            if enabled and spec is not None:
                limitation = configuration_error(provider, spec) or native_limitation(provider, spec.get("speed", "inherit"))
                if limitation:
                    messages.append(f"{name}: {limitation}; native profile disabled")
                    enabled = False
            profiles[name] = content_for(provider, role, tier, spec, models) if enabled else None
        try:
            _sync_directory(directory, suffix, profiles, messages, conflicts, retire)
        except (AgentBoxError, OSError) as exc:
            conflicts.append(str(exc))
    if conflicts:
        raise ProfileRefreshError("\n".join(messages + conflicts))
    return messages
