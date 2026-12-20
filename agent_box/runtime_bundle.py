"""Immutable package copies keep live bind mounts intact across tool reinstalls."""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sys
import subprocess
import tempfile
import time

RETENTION_MARKER = ".retention-v1"


def system_bootstrap(*programs: Path) -> bool:
    """Persisted commands can still enter Python after their authorization has expired."""
    try:
        paths = [path.resolve() for path in programs]
        checked = {entry for path in paths for entry in (path, *path.parents)}
        for entry in checked:
            info = entry.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                return False
    except (OSError, RuntimeError):
        return False
    return True


def current_python():
    return (Path(getattr(sys, "_base_executable", sys.executable)), Path(sys.base_prefix), Path(sys.base_exec_prefix))


def recovery_python():
    """A uv-managed interpreter can run the launch but cannot bootstrap a saved command."""
    env = Path("/usr/bin/env")
    current = current_python()
    if system_bootstrap(env, *current):
        return current
    try:
        python = Path("/usr/bin/python3").resolve(strict=True)
        prefix = Path("/usr")
        if python.parent != prefix / "bin" or not system_bootstrap(env, python, prefix):
            return None
        # Check the isolated interpreter and the exact prefixes that will be
        # reserved against writable mounts before publishing a Core command.
        probe = ("import sys; sys.exit(not (sys.version_info >= (3, 11) and "
                 "sys.base_prefix == sys.base_exec_prefix == '/usr'))")
        result = subprocess.run([str(python), "-I", "-S", "-c", probe], env={}, cwd="/",
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=3)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return None if result.returncode else (python, prefix, prefix)


def _live_references(proc: Path = Path("/proc")):
    """Fail closed if either rootless containers or this user's processes cannot be inventoried."""
    try:
        listing = subprocess.run(["podman", "ps", "--all", "--quiet"],
                                 text=True, capture_output=True, timeout=5, check=True)
        ids = listing.stdout.split()
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", ident) for ident in ids):
            return None
        references = []
        if ids:
            result = subprocess.run(["podman", "inspect", *ids],
                                    text=True, capture_output=True, timeout=5, check=True)
            references += [mount["Source"] for box in json.loads(result.stdout)
                           for mount in box.get("Mounts", []) if isinstance(mount.get("Source"), str)]
        for process in proc.iterdir():
            if not process.name.isdecimal():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                arguments = (process / "cmdline").read_bytes().decode(errors="surrogateescape").split("\0")
                if "agent_box.browser" in arguments and "serve" in arguments:
                    # Old brokers chdir after importing; /proc cannot identify their bundle.
                    return None
                references += arguments
                for index, argument in enumerate(arguments[:-1]):
                    if argument != "--mcp-config":
                        continue
                    # Claude can defer browser startup; its live argv names the config, not the runner.
                    try:
                        path = Path(arguments[index + 1])
                        if path.stat().st_size > 65536:
                            return None
                        servers = json.loads(path.read_text()).get("mcpServers", {})
                        for name, server in servers.items():
                            if name.startswith("agent_box_"):
                                if not isinstance(server.get("args"), list):
                                    return None
                                values = [server["command"], *server["args"]]
                                if not all(isinstance(value, str) for value in values):
                                    return None
                                references += values
                    except (OSError, ValueError, TypeError, AttributeError, KeyError):
                        return None
            except (FileNotFoundError, ProcessLookupError):
                pass
        return references
    except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        return None


def _retire_bundles(parent: Path, current: Path) -> None:
    cutoff = time.time() - 7 * 86400
    candidates = []
    for root in (parent / "launcher", parent / "browser-launcher"):
        if not root.is_dir() or root.is_symlink():
            continue
        bundles = sorted((path for path in root.iterdir() if not path.is_symlink() and path.is_dir()
                          and re.fullmatch(r"[a-f0-9]{64}", path.name)
                          and not (path / RETENTION_MARKER).is_symlink()
                          and (path / RETENTION_MARKER).is_file()
                          and (path / RETENTION_MARKER).read_bytes() == b"1\n"),
                         key=lambda path: path.stat().st_mtime, reverse=True)
        for path in bundles[2:]:
            if path != current and path.stat().st_mtime < cutoff:
                candidates.append(path)
        # New staging writers hold .bundles.lock. Older unleased staging is deliberately left alone.
        for path in root.glob(".prepare-locked-*"):
            if (re.fullmatch(r"\.prepare-locked-[a-z0-9_]{8}", path.name)
                    and not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff):
                shutil.rmtree(path)
    if candidates:
        references = _live_references()
        if references is not None:
            for path in candidates:
                if not any(str(path) in ref for ref in references):
                    shutil.rmtree(path)


def _files(package: Path):
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if "__pycache__" not in relative.parts and path.is_file() and path.suffix not in {".pyc", ".pyo"}:
            yield relative, path.read_bytes()


def _digest(files) -> str:
    digest = hashlib.sha256()
    for relative, content in files:
        digest.update(str(relative).encode() + b"\0")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _inventory(package: Path):
    """One ordered file set for an installed package and its bundle, release version included."""
    files = {relative: content for relative, content in _files(package) if relative != Path(VERSION_FILE)}
    if version := package_version(package):
        files[Path(VERSION_FILE)] = version.encode() + b"\n"
    return sorted(files.items())


def identity(package: Path) -> str:
    return _digest(_inventory(package))


VERSION_FILE = "_version.txt"


def package_version(package: Path) -> str | None:
    """A bundle carries its own release version; metadata of another installation must not name it."""
    from importlib import metadata
    try:
        return (package / VERSION_FILE).read_text().strip() or None
    except OSError:
        pass
    try:
        return metadata.version("agent-box-tool")
    except metadata.PackageNotFoundError:
        return None


def prepare(package: Path, root: Path, *, managed: bool = False) -> Path:
    """Publish a complete copy atomically; never replace a live directory inode."""
    files = _inventory(package)
    destination = root / _digest(files)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root.parent / ".bundles.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not destination.is_dir():
            with tempfile.TemporaryDirectory(prefix=".prepare-locked-", dir=root) as temporary:
                stage = Path(temporary)
                for relative, content in files:
                    target = stage / "agent_box" / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                    target.chmod(0o755 if relative == Path("container-launcher") else 0o644)
                # Only this protocol locks preparation and refreshes reused copies.
                # Old launchers may be between prepare() and mount without any visible reference.
                (stage / RETENTION_MARKER).write_bytes(b"1\n")
                try:
                    os.rename(stage, destination)
                except OSError:
                    # Pre-lock runtimes may still publish this same digest.
                    if not destination.is_dir():
                        raise
        # Protect a concurrent launch between preparation and process/container startup.
        os.utime(destination, None)
        if managed:
            try:
                _retire_bundles(root.parent, destination)
            except OSError:
                pass
    finally:
        os.close(fd)
    return destination / "agent_box"
