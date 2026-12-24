"""Workspace root resolution.

agent-box does not require projects to live under a fixed host directory
(previously ``~/code``), and does not remap the project into a neutral
in-container path either (previously a fixed ``/workspace``). Instead the
resolved host project root is bind-mounted at the *same absolute path*
inside the container, and the container's working directory mirrors the
host's current working directory exactly. This keeps paths shown to the
agent, in its logs/history, in hooks, and in shell commands identical to
what the user sees on the host.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from .errors import AgentBoxError
from .paths import expand_user
from .repo_binding import repository_root


@dataclass(frozen=True)
class Workspace:
    host_root: Path
    cwd: Path  # absolute; always host_root or a descendant of it

    @property
    def container_root(self) -> Path:
        return self.host_root

    @property
    def container_cwd(self) -> Path:
        return self.cwd


def resolve_workspace(cwd: Path | None = None, override: str = "") -> Workspace:
    """Resolve the host workspace root for the current invocation.

    Resolution order:
      1. An explicit override (``--workspace``) is used verbatim, provided
         ``cwd`` is inside it.
      2. The current git worktree/repository top-level directory.
      3. The current working directory itself.

    The container's working directory is set to the same absolute path as
    the host's current directory (not remapped), so a container started from
    a subdirectory of a git worktree keeps that subdirectory as its cwd.
    """
    pwd = (cwd or Path.cwd()).resolve()

    if override:
        # Passwd-anchored ~ expansion (see paths.expand_user): $HOME must not
        # be able to move the workspace root out from under this check.
        root = expand_user(override).resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"--workspace does not exist: {root}")
        if pwd != root and root not in pwd.parents:
            raise ValueError(
                f"current directory {pwd} is not inside the configured workspace root {root}"
            )
        return Workspace(root, pwd)

    try:
        root = repository_root(pwd, require_inside=True)
    except AgentBoxError:
        root = pwd
    return Workspace(root, pwd)


def linked_common_directory(workspace: Workspace) -> Path | None:
    """The shared Git directory outside the linked worktree a launch starts in, or None.

    A ``.git`` file is project content and can name any directory, so only an
    administrative entry that points back to this checkout counts. The files are
    read directly: inherited ``GIT_*`` variables must not choose what a box
    mounts. Anything else is left for Git inside the box to report.
    """
    # --workspace can name a wider tree than the checkout.
    inside = [path for path in (workspace.cwd, *workspace.cwd.parents) if path.is_relative_to(workspace.host_root)]
    # Git passes over a .git directory that is no repository, as an interrupted init leaves it.
    root = next((path for path in inside if os.path.lexists(path / ".git") and (
        not (path / ".git").is_dir()
        or all((path / ".git" / name).exists() for name in ("HEAD", "objects", "refs")))), workspace.host_root)
    marker = root / ".git"
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        pointer = os.fsdecode(marker.read_bytes()).rstrip("\r\n")
        if not pointer.startswith("gitdir: "):
            return None
        entry = (root / pointer.removeprefix("gitdir: ")).resolve(strict=True)
        common = entry.parent.parent
        # Git follows commondir, so mounting any other directory would not help it.
        shared = os.fsdecode((entry / "commondir").read_bytes()).rstrip("\r\n")
        backlink = os.fsdecode((entry / "gitdir").read_bytes()).rstrip("\r\n")
        if (entry.parent.name == "worktrees" and (entry / shared).resolve() == common
                and (entry / backlink).resolve() == marker.resolve()):
            return common
    except (OSError, RuntimeError, ValueError):
        pass
    return None
