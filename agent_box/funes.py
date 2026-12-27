"""Local cross-project search. Only the host imports transcripts or provisions tools."""
from __future__ import annotations

import argparse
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
from pathlib import Path

from . import paths
from .atomicio import atomic_write_file, atomic_write_json, atomic_write_text, read_json, read_owned_path
from .errors import AgentBoxError, FunesRefreshError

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
_RESTART = "Save your sessions, run agent-box stop and relaunch to change Funes access."
_NESTED = ("Nested boxes have no Funes mounts. Run agent-box funes status in the outer workspace "
           "or on the host. Use agent-box --host in the outer workspace to keep its mounts.")
_MODEL_READY = "hf/hub/.agent-box-model-ready"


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


def _active(reader):
    try:
        return Path(read_owned_path(reader / "active").decode("utf-8"))
    except FileNotFoundError:
        return None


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
    if not isinstance(names, list) or not all(isinstance(name, str) and "\0" not in name
                                             and Path(name).is_absolute() for name in names):
        raise AgentBoxError("cannot verify protected standalone Funes homes")
    return set(map(Path, names))


def _protect_state_home(root, home):
    # Only collisions need a record. The active marker goes away on opt-out
    # and the user's next shell may have a different FUNES_HOME.
    roots = (paths.STATE_ROOT, paths.CONFIG_ROOT, paths.HOST_PRIVATE_STATE_ROOT, paths.HOST_LOCK_ROOT)
    if not home.is_absolute() or not _overlaps_store(home, roots):
        return False
    if os.path.lexists(home):
        known = _preserved(root)
        protected = known | {home, home.resolve()}
        if protected != known:
            atomic_write_json(root / "standalone.json", sorted(map(str, protected)), 0o600)
    return True


def protect_uninstall(roots):
    """Check before even the credential cleanup, which runs without --purge too."""
    root = paths.funes_root()
    reader = root / "read"
    if reader.is_symlink():
        raise AgentBoxError(f"Cannot verify standalone Funes homes through {reader}")
    try:
        homes = _preserved(root) | {paths.DEFAULT_FUNES_HOME, paths.FUNES_HOME}
        active = _active(reader)
        if active and active != root / "local":
            homes.add(active)
        for home in homes:
            if home.is_absolute() and _overlaps_store(home, roots) and os.path.lexists(home):
                raise AgentBoxError(f"Cannot remove a standalone Funes home at {home}. "
                                    "Move it outside agent-box state and configuration, then retry uninstall.")
    except (OSError, ValueError) as exc:
        raise AgentBoxError(f"Cannot verify standalone Funes homes in {root}. Check the files and retry uninstall.") from exc


def _select(root, previous, report):
    home = paths.FUNES_HOME
    if os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        # Even a host session can inherit a per-project environment override.
        home = previous or paths.DEFAULT_FUNES_HOME
    elif home.is_absolute() and _overlaps_store(home, (root,)):
        raise AgentBoxError(f"move FUNES_HOME outside the managed Funes directory {root}")
    if home != root / "local":
        profiles = (paths.CODEX_HOME, paths.CLAUDE_HOME, paths.CONTAINER_AGY_ROOT, paths.FREEHAND_HOME)
        if _protect_state_home(root, home):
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
    if previous and previous != root / "local":
        _protect_state_home(root, previous)
    (root / "read/active").unlink(missing_ok=True)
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
        previous = _active(reader)
        if not enabled:
            if previous or (root / "refresh.lock").exists():
                _revoke(root, previous)
            if previous:
                return [f"Funes refresh disabled. Existing memory retained. {_RESTART}"]
            return []
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        report = []
        home = _select(root, previous, report)
        changed = home != previous or not (root / "refresh.lock").exists()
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
            atomic_write_text(reader / "active", str(home), 0o600)
        return [*report, f"Funes local memory in {home}. Refresh runs on ordinary agent launches. {_RESTART}"]
    except FunesRefreshError:
        raise
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        raise FunesRefreshError(f"Funes setup failed ({exc}). {_RETRY}") from exc


def _home(reader):
    try:
        home = None if reader.is_symlink() else _active(reader)
        if (home and _local(home) and (home / "memory").is_dir()
                and (reader / "funes").is_file() and not (reader / "funes").is_symlink()):
            return home
    except (OSError, ValueError, RuntimeError):
        pass
    raise AgentBoxError(f"Funes is unavailable or its local memory changed. {_RETRY}")


def mounts():
    """Never share the agent registry, Hub credentials, converter inputs or writable host tools."""
    try:
        reader = paths.funes_root() / "read"
        home = _home(reader)
    except AgentBoxError:
        return {}
    return {paths.CONTAINER_FUNES: (reader, True),
            paths.CONTAINER_FUNES_HOME / "memory": (home / "memory", True)}


def launch(enabled, agent, *, binds=None):
    """A busy indexer or a failed optional setup must never prevent ordinary launches."""
    from . import runtime
    if os.environ.get("AGENT_BOX_MANAGED_ROLE"):
        return []
    if runtime.inside_box():
        return [_NESTED] if enabled and binds is not None else []
    report = []
    if binds is not None:
        actual = {k: v for k, v in binds.items() if k in (paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME / "memory")}
        if actual != (mounts() if enabled else {}):
            report.append(_RESTART)
    if enabled and agent and not os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        if agent == "freehand" and not os.path.lexists(paths.FREEHAND_HOME / "skills/ab-funes"):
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
            # Give the detached helper only host paths. Its subprocesses get
            # an even smaller environment, independent of the user's shell.
            env = {"PATH": os.defpath, "AGENT_BOX_STATE_DIR": str(paths.STATE_ROOT.absolute()),
                   "AGENT_BOX_CONFIG_DIR": str(paths.CONFIG_ROOT.absolute()),
                   "CODEX_HOME": str(paths.CODEX_HOME.absolute()),
                   "CLAUDE_CONFIG_DIR": str(paths.CLAUDE_HOME.absolute())}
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


def _sources():
    from .agy_settings import workspace_states
    yield "codex", paths.CODEX_HOME, ("sessions",), "rollout-*.jsonl"
    yield "codex", paths.CODEX_HOME, ("archived_sessions",), "rollout-*.jsonl"
    yield "claude", paths.CLAUDE_HOME, ("projects", "*"), "*.jsonl"
    for root in (paths.CONTAINER_AGY_ROOT, *workspace_states(paths.STATE_ROOT)):
        yield "agy", root, ("antigravity-cli", "brain", "*", ".system_generated", "logs"), "transcript_full.jsonl"


def _transcripts(failed):
    # Homes in a box are writable. Walk via directory descriptors without
    # following links, including links in the middle of a workspace path.
    for agent, root, folders, filename in _sources():
        def onerror(exc):
            if not isinstance(exc, FileNotFoundError):
                failed.add(agent)

        try:
            if not stat.S_ISDIR(root.lstat().st_mode):
                continue
            for directory, dirs, files, parent in os.fwalk(root, onerror=onerror):
                depth = len(Path(directory).relative_to(root).parts)
                if depth < len(folders):
                    dirs[:] = fnmatch.filter(dirs, folders[depth])
                    continue
                if agent != "codex":
                    dirs.clear()
                for name in fnmatch.filter(files, filename):
                    try:
                        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    except OSError as exc:
                        onerror(exc)
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        yield agent, Path(directory) / name, parent, info
        except OSError as exc:
            # fwalk raises errors opening the root directly.
            onerror(exc)


def _index_changes(root, reader, home, directory, lock):
    env = _environment(reader, home)
    dataset = home / "memory/chunks.lance"
    receipt = root / ("indexed-" + hashlib.sha256(os.fsencode(home)).hexdigest() + ".json")
    existing = dataset.is_dir()
    previous = read_json(receipt) if existing and receipt.exists() else {}
    pending = {}
    changes = directory / "changes"
    changes.mkdir()
    failed = set()
    for agent, path, parent, info in _transcripts(failed):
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
                if not os.path.samestat(info, os.fstat(fd)):
                    continue
                with raw.open("xb") as copy:
                    shutil.copyfileobj(stream, copy)
            if _active(reader) != home:
                return
            subprocess.run([*args, raw, output], check=True, env=env, timeout=120)
            output.replace(changes / output.name)
            pending[key] = stamp
        except (OSError, subprocess.SubprocessError):
            failed.add(agent)
        finally:
            raw.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
    if _home(reader) != home:
        return
    if pending:
        model = [] if dataset.exists() else ["--multilingual"]
        # Keep the writer lock even if the detached Python helper exits
        # while the Funes child is still writing the index or model cache.
        subprocess.run([reader / "funes", "index", *model, "--no-thinking", "--yes", changes],
                       env=env, check=True, pass_fds=(lock,))
        if _home(reader) != home:
            return
    ready = reader / _MODEL_READY
    if dataset.is_dir() and not ready.is_file():
        # Only creating a new index guarantees embedding work. Existing
        # stores can deduplicate every turn, even on the first import.
        if existing or not ready.parent.is_dir():
            subprocess.run([reader / "funes", "recall", "--memory", "local", "--candidates", "1", "-k", "1", "memory"],
                           env=env, check=True, pass_fds=(lock,))
            if _active(reader) != home:
                return
        ready.touch(mode=0o600)
    if dataset.is_dir() and (pending or not receipt.exists()):
        atomic_write_json(receipt, previous | pending, 0o600)
    if failed:
        raise AgentBoxError(f"Could not read or convert some {', '.join(sorted(failed))} transcripts. "
                            "Check directory and file access and jq.")
    if not dataset.is_dir():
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
        if message and _active(reader) == home:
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
            raise AgentBoxError(_NESTED)
        reader, home = paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME
        if not (reader / "active").is_file() or not (home / "memory").is_dir():
            raise AgentBoxError(f"Funes is unavailable in this box. {_RETRY} {_RESTART}")
    else:
        reader = paths.funes_root() / "read"
        home = _home(reader)
    if args.verb == "status":
        print(f"Local Funes memory in {home}.")
        status = reader / "status"
        print(status.read_text(encoding="utf-8") if status.exists() else "Launch an agent to refresh the index.")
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
    return subprocess.run(command, env=_environment(reader, home), cwd=reader).returncode
