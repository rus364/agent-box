"""Local cross-project search. Only the host imports transcripts or provisions tools."""
from __future__ import annotations

import argparse
import errno
import fcntl
import fnmatch
import hashlib
import http.client
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
from contextlib import ExitStack
from pathlib import Path

from . import paths
from .atomicio import atomic_write_file, atomic_write_json, atomic_write_text, read_json, read_owned_path
from .errors import AgentBoxError, FunesRefreshError
from .mounts import verify_mounted_object

SKILL_NAME = "ab-memory"
_RELEASE = "https://huggingface.co/buckets/huggingface/funes/resolve/v1.15.0/"
_BINARIES = {
    "x86_64": "91aacf9a52361dc79cb28c82084f49e29431b16fbdf0b2f0ca61842b0d5eb80e",
    "aarch64": "388286f0c42cec5b1eb7595ad90dca5e4551afc218d204755e42b83d85d7d2d8",
}
_UPSTREAM = ("https://raw.githubusercontent.com/huggingface/funes-integrations/"
             "30837b3d4d7d2ee95ca379b9681276dc4264588f/")
_CONVERTERS = {
    "codex": ("codex/codex-plugin/plugins/funes/convert",
              "f0fc34a5a54d1ee9f7dba52b609cb44b88780b707f4af7bdc6a63167cd09f40c"),
    "claude": ("claude/claude-plugin/funes/convert",
               "2add42f5da0621ef5a8c3a4e0a9bcabf519a095df795feaacdddd5bba46d3ca3"),
    "agy": ("agy/agy-plugin/convert",
            "590bae2f7a699c03cb76a7006937f4eed427797eb2b2a63f0acc3c3a4a63e116"),
}
_RETRY = "Run agent-box config apply from a host terminal outside agent-box to retry."
_RESTART = "Save your sessions, run agent-box stop on the host and relaunch to change Funes access."
NESTED_BOX = ("Nested boxes have no Funes mounts. Run agent-box funes status in the outer workspace "
              "or on the host. Use agent-box --host in the outer workspace to keep its mounts.")
BOX_MEMORY_UNAVAILABLE = (f"This box lacks the current Funes memory. {_RESTART} "
                          "If it is still unavailable, run agent-box config apply on the host outside agent-box.")
_MODEL_READY = "hf/hub/.agent-box-model-ready"
_CODEX_HISTORY = ("sessions", "archived_sessions")
_CLAUDE_HISTORY = ("projects",)
_HARD_LINKS = "Files with multiple hard links are skipped. Use independent transcript copies."
_STALE_MOUNT = "A profile mount changed. Save your work, run agent-box stop and relaunch."


def _install(path, url, digest):
    if path.is_file() and not path.is_symlink() and os.access(path, os.X_OK):
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                return

    def download(stream):
        checksum = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=60) as response:
            while block := response.read(1024 * 1024):
                checksum.update(block)
                stream.write(block)
        if checksum.hexdigest() != digest:
            raise AgentBoxError(f"checksum mismatch for {path.name}")

    atomic_write_file(path, download, 0o700)


def _local(home):
    # A bound user's own hooks could publish our imports. Funes also renames
    # an older store on first access. Leave both kinds of home untouched.
    if not home.is_absolute() or home.resolve() != home:
        return False
    if any(os.path.lexists(home / name) for name in ("bound", "store")):
        return False
    if any((home / name).is_symlink() for name in ("state.json", "index-coverage.json")):
        return False
    memory = home / "memory"
    if memory.is_symlink():
        return False
    if memory.is_dir():
        return all(not p.is_symlink() and (p.name == "chunks.lance" and p.is_dir()
                                           or p.name == "store.lock" and p.is_file()) for p in memory.iterdir())
    return not memory.exists()


def _memory_id(home):
    # A Linux bind pins the directory even if the host path is replaced.
    info = (home / "memory").lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(home / "memory")
    return [info.st_dev, info.st_ino]


def _matches_memory(reader, home):
    try:
        return json.loads(read_owned_path(reader / "active")) == _memory_id(home)
    except (OSError, ValueError):
        return False


def _overlaps_store(home, roots):
    """A writable root can also be nested in the index itself."""
    resolved = home.resolve()
    for path in roots:
        source = path.resolve()
        if (home.is_relative_to(path.absolute()) or resolved.is_relative_to(source)
                or source.is_relative_to(resolved / "memory")):
            return True
    return False


def _preserved(root):
    try:
        names = json.loads(read_owned_path(root / "standalone.json"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot verify protected Funes homes in {root / 'standalone.json'}") from exc
    if not isinstance(names, list) or not all(isinstance(name, str) and "\0" not in name
                                             and Path(name).is_absolute() for name in names):
        raise AgentBoxError("cannot verify protected standalone Funes homes")
    return set(map(Path, names))


def _remember_standalone(root, *homes):
    # A later shell can change FUNES_HOME. Retain exclusions for scoped
    # roles and uninstall even after the active marker goes away.
    known = _preserved(root)
    protected = known.union(homes)
    if protected != known:
        atomic_write_json(root / "standalone.json", sorted(map(str, protected)), 0o600)


def standalone_homes(root):
    active = paths.selected_funes_home(root)
    homes = _preserved(root)
    if active and active != root / "local":
        homes.add(active)
    return homes


def standalone_paths(config):
    """A scoped checkout can itself be a home, so exclude its index separately."""
    # The default is omitted from the registry but can appear at a different bind destination.
    homes = {paths.DEFAULT_FUNES_HOME}
    for directory in {paths.funes_root(), paths.funes_root(config)}:
        homes.update(standalone_homes(directory))
    return {path for home in homes for path in (home, home / "memory")}


def protect_uninstall(roots):
    """Check before even the credential cleanup, which runs without --purge too."""
    root = paths.funes_root()
    reader = root / "read"
    if reader.is_symlink():
        raise AgentBoxError(f"Cannot verify standalone Funes homes through {reader}")
    try:
        homes = standalone_homes(root) | {paths.DEFAULT_FUNES_HOME, paths.FUNES_HOME}
        for home in homes:
            if home.is_absolute() and _overlaps_store(home, roots) and os.path.lexists(home):
                raise AgentBoxError(f"Cannot remove a standalone Funes home at {home}. "
                                    "Move it outside agent-box state and configuration, then retry uninstall.")
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot verify standalone Funes homes in {root}. Check the files and retry uninstall.") from exc


def _select(root, previous, report):
    if os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        # Even a host session can inherit a per-project environment override.
        if not previous or not _local(previous):
            raise FunesRefreshError(f"Funes setup deferred. This session cannot select a trusted FUNES_HOME. {_RETRY}")
        return previous
    home = paths.FUNES_HOME
    if home.is_absolute() and _overlaps_store(home, (root,)):
        raise AgentBoxError(f"move FUNES_HOME outside the managed Funes directory {root}")
    profiles = (paths.CODEX_HOME, paths.CLAUDE_HOME, paths.CONTAINER_AGY_ROOT, paths.FREEHAND_HOME)
    roots = (paths.STATE_ROOT, paths.CONFIG_ROOT, paths.HOST_PRIVATE_STATE_ROOT, paths.HOST_LOCK_ROOT)
    if home.is_absolute() and _overlaps_store(home, roots):
        if os.path.lexists(home):
            _remember_standalone(root, home, home.resolve())
        reason = "overlaps agent-box state or configuration that purge can delete"
    elif _overlaps_store(home, profiles) or paths.native_profile_entry(home / "memory"):
        reason = "overlaps an agent profile. Boxes may already have write access through that profile"
    elif not _local(home):
        reason = "is bound, redirected or in an unknown format"
    else:
        return home
    report.append(f"Funes home {home} {reason}. Using separate local memory.")
    home = root / "local"
    if not _local(home):
        raise AgentBoxError("the separate local memory is bound or unsupported")
    return home


def _revoke(root, previous):
    from . import runtime
    # Stop reads and new refreshes even if recording the old home fails.
    (root / "read/active").unlink(missing_ok=True)
    if previous and previous not in (root / "local", paths.DEFAULT_FUNES_HOME):
        _remember_standalone(root, previous)
    (root / "active").unlink(missing_ok=True)
    # Stop admission before checking the writer. A retry must check again
    # even if an earlier attempt already removed the marker.
    try:
        with runtime.transition_lock_at(root / "refresh.lock", timeout=0.25):
            (root / "read" / _MODEL_READY).unlink(missing_ok=True)
    except TimeoutError as exc:
        raise FunesRefreshError("New Funes refreshes are disabled. A refresh is still running. "
                                "Wait for it to finish and retry this operation from a host terminal "
                                "outside agent-box before removing or switching memory.") from exc


def reconcile(enabled):
    """Only host apply changes the selection. Session/project environments cannot redirect it."""
    try:
        root = paths.funes_root()
        reader = root / "read"
        if reader.is_symlink():
            raise AgentBoxError(f"refusing a redirected reader at {reader}")
        previous = paths.selected_funes_home(root)
        if not enabled:
            if previous or (root / "refresh.lock").exists():
                _revoke(root, previous)
            if previous:
                return [f"Funes refresh disabled. Existing memory retained. {_RESTART}"]
            return []
        report = []
        home = _select(root, previous, report)
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        changed = home != previous or not (root / "refresh.lock").exists() or not _matches_memory(reader, home)
        if changed:
            _revoke(root, previous)
        arch = platform.machine()
        if sys.platform != "linux" or arch not in _BINARIES:
            raise AgentBoxError("requires x86_64 or aarch64 Linux")
        if not shutil.which("jq", path=os.defpath):
            raise AgentBoxError("install jq in the host system PATH")
        reader.mkdir(mode=0o700, exist_ok=True)
        _install(reader / "funes", _RELEASE + f"funes-{arch}-linux", _BINARIES[arch])
        for agent, (source, digest) in _CONVERTERS.items():
            _install(root / agent, _UPSTREAM + source, digest)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (home / "memory").mkdir(mode=0o700, exist_ok=True)
        if changed:
            (reader / "status").unlink(missing_ok=True)
            atomic_write_text(root / "active", str(home), 0o600)
            atomic_write_json(reader / "active", _memory_id(home), 0o600)
        return [*report, f"Funes local memory in {home}. Refresh runs on ordinary agent launches. {_RESTART}"]
    except FunesRefreshError:
        raise
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        raise FunesRefreshError(f"Funes setup failed ({exc}). {_RETRY}") from exc


def _home(reader):
    try:
        home = None if reader.is_symlink() else paths.selected_funes_home(reader.parent)
        if (home and _local(home) and _matches_memory(reader, home)
                and (reader / "funes").is_file() and not (reader / "funes").is_symlink()):
            return home
    except (OSError, ValueError, RuntimeError):
        pass
    raise AgentBoxError(f"Funes is unavailable or its local memory changed. {_RETRY}")


def mounts(settings=None):
    """Never share the agent registry, Hub credentials, converter inputs or writable host tools."""
    try:
        reader = paths.funes_root(settings) / "read"
        home = _home(reader)
    except AgentBoxError:
        return {}
    return {paths.CONTAINER_FUNES: (reader, True),
            paths.CONTAINER_FUNES_HOME / "memory": (home / "memory", True)}


def matches_mounts(selected, binds, running):
    """A box can retain another profile's reader or a replaced directory at the same path."""
    actual = {k: v for k, v in binds.items() if k in (paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME / "memory")}
    if actual != selected:
        return False
    if running is not None:
        for target, (source, _) in selected.items():
            verify_mounted_object(running, source, target)
    return True


def profile_paths(cwd, *layers):
    """Only the two account selectors belong in the detached refresh."""
    profiles = {}
    for name, default in (("CODEX_HOME", paths.DEFAULT_CODEX_HOME), ("CLAUDE_CONFIG_DIR", paths.DEFAULT_CLAUDE_HOME)):
        layer = next((layer for layer in reversed(layers) if name in layer), {})
        profiles[name] = cwd / paths.env_path(name, default, layer)
    return profiles


def claude_arguments(args, profiles):
    """Config apply may have linked the skill in a different Claude home."""
    home = profiles["CLAUDE_CONFIG_DIR"]
    if os.environ.get("AGENT_BOX_MANAGED_ROLE") or {"--safe-mode", "--bare", "--disable-slash-commands"}.intersection(args):
        return args
    if home == paths.CLAUDE_HOME and os.path.isfile(home / "skills" / SKILL_NAME / "SKILL.md"):
        return args
    hint = (f'In ordinary sessions only, use {SKILL_NAME} or `agent-box funes recall "project and topic"` '
            'for past decisions, preferences, fixes or where we left off. Verify results and keep secrets private. '
            'Skip memory in assigned roles.')
    # Repeating a text option can replace the user's prior value. Claude
    # accepts the file form alongside a text append without reading it here.
    option = "--append-system-prompt"
    for i in reversed(range(len(args))):
        if args[i] == option:
            if i + 1 < len(args):
                args[i + 1] += "\n\n" + hint
            return args
        if args[i].startswith(option + "="):
            args[i] += "\n\n" + hint
            return args
    return [*args, option, hint]


def _host_profile(profile, folders, binds, check_mount):
    if binds is None:
        return profile
    # Resolve in the box's mount namespace before touching any host path.
    # A child mount can hide an unrelated host transcript tree.
    mount = next((p for p in (profile, *profile.parents) if p in binds), None)
    if mount is None or ".." in profile.parts:
        return None
    source, _ = binds[mount]
    if not source or not source.is_absolute() or ".." in source.parts:
        return None
    check_mount(source, mount)
    for target, (other, _) in binds.items():
        if any(target.is_relative_to(profile / folder) for folder in folders):
            if other != source / target.relative_to(mount):
                return None
            check_mount(other, target)
    return source / profile.relative_to(mount)


def _refresh_environment(profiles, binds, running, report):
    # Give the detached helper only host paths. Its subprocesses get
    # an even smaller environment, independent of the user's shell.
    env = {"PATH": os.defpath, "AGENT_BOX_STATE_DIR": str(paths.STATE_ROOT.absolute()),
           "AGENT_BOX_CONFIG_DIR": str(paths.CONFIG_ROOT.absolute())}
    mounted = {}

    def check_mount(source, target):
        if running is not None:
            # The host can replace the directory again before the detached scan opens it.
            info = verify_mounted_object(running, source, target).stat()
            mounted[str(source)] = [info.st_dev, info.st_ino]

    for key, default, folders in (("CODEX_HOME", paths.CODEX_HOME, _CODEX_HISTORY),
                                  ("CLAUDE_CONFIG_DIR", paths.CLAUDE_HOME, _CLAUDE_HISTORY)):
        profile = (profiles or {}).get(key, default.absolute())
        try:
            host = _host_profile(profile, folders, binds, check_mount)
        except (OSError, ValueError):
            host = None
            report.append(f"Funes skipped {key} history. Cannot verify the running box's profile mount. {_RESTART}")
        else:
            if host is None:
                report.append(f"Funes skipped {key} history. Use a profile under a host bind mount "
                              "without conflicting mounts, or launch with --host.")
        env[key] = str(host) if host else ""
    source, _ = (binds or {}).get(paths.CONTAINER_AGY_ROOT, (None, False))
    if running is not None and source:
        try:
            check_mount(source, paths.CONTAINER_AGY_ROOT)
        except (OSError, ValueError):
            env["AGENT_BOX_FUNES_SKIP_AGY"] = str(source)
            report.append("Funes skipped this workspace's Antigravity history. "
                          f"Cannot verify the running box's profile mount. {_RESTART}")
    if mounted:
        env["AGENT_BOX_FUNES_MOUNTS"] = json.dumps(mounted)
    return env


def launch(enabled, agent, *, binds=None, profiles=None, running=None, settings=None):
    """A busy indexer or a failed optional setup must never prevent ordinary launches."""
    from . import runtime
    if os.environ.get("AGENT_BOX_MANAGED_ROLE"):
        return []
    if runtime.inside_box():
        return [NESTED_BOX] if enabled and binds is not None else []
    report = []
    if binds is not None:
        selected = mounts(settings) if enabled else {}
        try:
            matched = matches_mounts(selected, binds, running)
        except (OSError, ValueError):
            matched = False
        if not matched:
            report.append(_RESTART)
        if enabled and settings is not None:
            # The box cannot tell which host profile selected its mounts.
            # The session snapshot renders from beneath the project overlay.
            base = getattr(settings, "_project_base", settings)
            base._funes_stale = not selected or not matched
    if enabled and agent and not os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        if agent == "freehand" and not os.path.lexists(paths.FREEHAND_HOME / "skills" / SKILL_NAME):
            # A first launch can follow setup on a host with no Freehand profile.
            from . import upgrades
            try:
                with upgrades.apply_lock():
                    report.extend(runtime.apply_config(runtime.load_config(), freehand_memory_only=True))
            except (AgentBoxError, OSError) as exc:
                report.append(f"Could not install the Freehand memory skill ({exc}). {_RETRY}")
        try:
            reader = paths.funes_root() / "read"
            _home(reader)
            env = _refresh_environment(profiles, binds, running, report)
            subprocess.Popen([*runtime.helper(container=False), "_funes-refresh"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, cwd=reader)
        except AgentBoxError as exc:
            report.append(str(exc))
        except OSError as exc:
            report.append(f"Cannot start Funes refresh ({exc}). {_RETRY}")
    return report


def _environment(reader, home):
    # FUNES_HOME alone leaves the agent registry, install ID and Hub cache
    # in the real home. Never inherit tokens, registry or converter overrides.
    return {"HOME": str(reader), "FUNES_HOME": str(home), "HF_HOME": str(reader / "hf"),
            "PATH": os.defpath, "LC_ALL": "C.UTF-8", "FUNES_NO_TELEMETRY": "1",
            "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1", "GIT_CONFIG_NOSYSTEM": "1"}


def _agy_roots(skip):
    from .agy_settings import workspace_states
    yield paths.CONTAINER_AGY_ROOT
    try:
        yield from workspace_states(paths.STATE_ROOT)
    except (AgentBoxError, OSError):
        skip("agy", "Check permissions on the Antigravity workspace state directory on the host.")


def _sources(skip):
    # An explicit empty selector from launch skips an unmapped box profile.
    # Falling back to the host default here would index a different account.
    if os.environ.get("CODEX_HOME") != "":
        for folder in _CODEX_HISTORY:
            yield "codex", paths.CODEX_HOME, (folder,), "rollout-*.jsonl"
    if os.environ.get("CLAUDE_CONFIG_DIR") != "":
        yield "claude", paths.CLAUDE_HOME, (*_CLAUDE_HISTORY, "*"), "*.jsonl"
    for root in _agy_roots(skip):
        if str(root) != os.environ.get("AGENT_BOX_FUNES_SKIP_AGY"):
            yield "agy", root, ("antigravity-cli", "brain", "*", ".system_generated", "logs"), "transcript_full.jsonl"


def _check_mounted(mounted, path, fd):
    if expected := mounted.get(str(path)):
        info = os.fstat(fd)
        if [info.st_dev, info.st_ino] != expected:
            raise OSError(errno.ESTALE, "profile mount changed")


def _walk(root, onerror, mounted):
    # The selected profile itself can be below a writable workspace bind.
    # fwalk protects descendants, but a link in the root path could escape it.
    with ExitStack() as stack:
        parent = None
        current = Path()
        for part in root.absolute().parts:
            parent = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            current /= part
            _check_mounted(mounted, current, parent)
        yield from os.fwalk(".", dir_fd=parent, onerror=onerror)


def _transcripts(skip, mounted):
    for agent, root, folders, filename in _sources(skip):
        def onerror(exc):
            if exc.errno == errno.ESTALE:
                skip(agent, _STALE_MOUNT)
            elif not isinstance(exc, FileNotFoundError):
                skip(agent)

        def inspect(name):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except OSError as exc:
                onerror(exc)
                return None
            if stat.S_ISLNK(info.st_mode):
                skip(agent)
                return None
            return info

        try:
            for directory, dirs, files, parent in _walk(root, onerror, mounted):
                if mounted:
                    _check_mounted(mounted, root / directory, parent)
                depth = len(Path(directory).parts)
                if depth < len(folders):
                    pattern = folders[depth]
                    dirs[:] = [name for name in fnmatch.filter(dirs, pattern) if inspect(name)]
                    # fwalk lists broken directory links among the files.
                    for name in fnmatch.filter(files, pattern):
                        inspect(name)
                    continue
                if agent != "codex":
                    dirs.clear()
                else:
                    dirs[:] = [name for name in dirs if inspect(name)]
                for name in fnmatch.filter(files, filename):
                    info = inspect(name)
                    if info and stat.S_ISREG(info.st_mode):
                        if info.st_nlink != 1:
                            skip(agent, _HARD_LINKS)
                            continue
                        yield agent, root / directory / name, parent, info
        except OSError as exc:
            # fwalk raises errors opening the root directly.
            onerror(exc)


def _dataset_id(dataset):
    try:
        info = dataset.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(dataset)
    # A restore can reuse the inode. Record directory changes after indexing.
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def _index_changes(root, reader, home, directory, lock):
    env = _environment(reader, home)
    dataset = home / "memory/chunks.lance"
    receipt = root / ("indexed-" + hashlib.sha256(os.fsencode(home)).hexdigest() + ".json")
    existing = _dataset_id(dataset)
    saved = read_json(receipt) if existing and receipt.exists() else {}
    same_dataset = existing is not None and saved.get("dataset") == existing
    previous = saved["transcripts"] if same_dataset else {}
    pending = {}
    changes = directory / "changes"
    changes.mkdir()
    failed, hints = set(), set()

    def skip(agent, hint=None):
        failed.add(agent)
        hints.add(hint or "Check directory and file access and jq. Symbolic links are skipped. "
                  "Use real profile and transcript directories.")

    mounted = json.loads(os.environ.get("AGENT_BOX_FUNES_MOUNTS", "{}"))
    for agent, path, parent, info in _transcripts(skip, mounted):
        key = hashlib.sha256(os.fsencode(path)).hexdigest()
        stamp = [info.st_ino, info.st_size, info.st_mtime_ns]
        if previous.get(key) == stamp:
            continue
        if _home(reader) != home:
            return
        # Keep the original basename for Claude's session ID, and pass
        # only the already verified regular file to the shell converter.
        raw = directory / path.name
        # A failed converter can leave a partial file. Only commit complete
        # outputs to the directory Funes scans, even when a neighbor succeeds.
        output = directory / (key + ".funes.jsonl")
        args = [str(root / agent)]
        if agent == "agy":
            args.extend(["--session-id", path.parents[2].name])
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                _check_mounted(mounted, path, fd)
                opened = os.fstat(fd)
                if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                    skip(agent, _HARD_LINKS if opened.st_nlink > 1 else None)
                    continue
                with raw.open("xb") as copy:
                    shutil.copyfileobj(stream, copy)
            if paths.selected_funes_home(root) != home:
                return
            subprocess.run([*args, raw, output], check=True, env=env, timeout=120)
            output.replace(changes / output.name)
            pending[key] = stamp
        except (OSError, subprocess.SubprocessError) as exc:
            skip(agent, _STALE_MOUNT if isinstance(exc, OSError) and exc.errno == errno.ESTALE else None)
        finally:
            raw.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
    if _home(reader) != home:
        return
    current = _dataset_id(dataset)
    if current != existing:
        raise AgentBoxError("Funes dataset changed during refresh.")
    if pending:
        model = [] if existing else ["--multilingual"]
        # Keep the writer lock even if the detached Python helper exits
        # while the Funes child is still writing the index or model cache.
        subprocess.run([reader / "funes", "index", *model, "--no-thinking", "--yes", changes],
                       env=env, check=True, pass_fds=(lock,))
        if _home(reader) != home:
            return
        current = _dataset_id(dataset)
        if existing and (not current or current[:2] != existing[:2]):
            raise AgentBoxError("Funes dataset changed during indexing.")
    ready = reader / _MODEL_READY
    if current and (not same_dataset or not ready.is_file()):
        # Only creating a new index guarantees embedding work. Existing
        # stores can deduplicate every turn, even on the first import.
        if existing or not ready.parent.is_dir():
            subprocess.run([reader / "funes", "recall", "--memory", "local", "--candidates", "1", "-k", "1", "memory"],
                           env=env, check=True, pass_fds=(lock,))
            if paths.selected_funes_home(root) != home:
                return
        ready.touch(mode=0o600)
    if current and (pending or not same_dataset):
        atomic_write_json(receipt, {"dataset": current, "transcripts": previous | pending}, 0o600)
    if failed:
        raise AgentBoxError(f"Could not read or convert some {', '.join(sorted(failed))} transcripts. "
                            + " ".join(sorted(hints)))
    if not current:
        return "No indexed turns. Start a Claude Code, Codex or Antigravity conversation and launch an agent again."
    return f"Refresh complete. {len(pending)} changed transcripts."


def refresh():
    from . import config, runtime
    if (runtime.inside_box() or os.environ.get("AGENT_BOX_RUNTIME_CONFIG") or os.environ.get("AGENT_BOX_MANAGED_ROLE")
            or not config.load_config().agents.funes):
        return
    root = paths.funes_root()
    reader = root / "read"
    try:
        lock = (root / "refresh.lock").open("r")
    except FileNotFoundError:
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            home = _home(reader)
        except (BlockingIOError, AgentBoxError):
            return
        status = reader / "status"
        atomic_write_text(status, "Refreshing local memory.", 0o600)
        try:
            with tempfile.TemporaryDirectory(dir=root) as directory:
                message = _index_changes(root, reader, home, Path(directory), lock.fileno())
        except AgentBoxError as exc:
            message = f"{exc} The next ordinary launch retries."
        except (OSError, ValueError, subprocess.SubprocessError):
            message = ("Refresh failed. Check disk space, index access and the initial model download. "
                       "The next ordinary launch retries.")
        if message and paths.selected_funes_home(root) == home:
            atomic_write_text(status, message, 0o600)


def parser():
    command = argparse.ArgumentParser(prog="agent-box funes", description="Read the local cross-project memory.")
    subs = command.add_subparsers(dest="verb", required=True)
    recall = subs.add_parser("recall", help="Search past turns and show their session IDs")
    recall.add_argument("query", nargs="+")
    get = subs.add_parser("get", help="Read a range of turns from one session")
    get.add_argument("session")
    get.add_argument("--from", dest="start", type=int, metavar="N")
    get.add_argument("--to", dest="end", type=int, metavar="N")
    subs.add_parser("sessions", help="List recent sessions")
    subs.add_parser("status", help="Show local setup and the last background refresh")
    return command


def main(argv):
    from . import config, runtime
    args = parser().parse_args(argv)
    if os.environ.get("AGENT_BOX_MANAGED_ROLE"):
        raise AgentBoxError("Shared Funes memory is unavailable to managed roles.")
    settings = config.effective_config(include_project=False)
    if not settings.agents.funes:
        raise AgentBoxError("Funes is off. Enable Agents > General > Shared memory (Funes) on the host.")
    if runtime.inside_box():
        if getattr(settings, "_funes_nested", False):
            raise AgentBoxError(NESTED_BOX)
        reader, home = paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME
        if getattr(settings, "_funes_stale", False) or not _matches_memory(reader, home):
            raise AgentBoxError(BOX_MEMORY_UNAVAILABLE)
    else:
        reader = paths.funes_root(settings) / "read"
        home = _home(reader)
    if args.verb == "status":
        print(f"Local Funes memory in {home}.")
        status = reader / "status"
        try:
            print(status.read_text(encoding="utf-8") if status.exists() else "Launch an agent to refresh the index.")
        except OSError as exc:
            raise AgentBoxError(f"Cannot read Funes refresh status ({exc}). Check reader permissions. {_RETRY}") from exc
        return 0
    if not (home / "memory/chunks.lance").is_dir():
        raise AgentBoxError("No local index yet. Check agent-box funes status after the next agent launch.")
    command = [reader / "funes", args.verb, "--memory", "local"]
    if args.verb == "recall":
        # Equal pool and result sizes avoid a separate reranker download in a read-only box.
        command.extend(["--candidates", "8", "-k", "8", "--", *args.query])
    elif args.verb == "get":
        if args.start is not None:
            command.extend(["--from", str(args.start)])
        if args.end is not None:
            command.extend(["--to", str(args.end)])
        command.extend(["--", args.session])
    try:
        return subprocess.run(command, env=_environment(reader, home), cwd=reader).returncode
    except OSError as exc:
        raise AgentBoxError(f"Cannot run the Funes reader ({exc}). Check execute permissions and noexec mounts. {_RETRY}") from exc
