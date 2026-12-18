"""The status line agent-box renders for Claude Code and Antigravity CLI.

``agent-box usage`` answers "how much of my subscription is left"; this module
answers the different question Claude Code's ``statusLine`` actually asks,
which is "what should the bottom line of the terminal say". That is the usage
numbers *plus* the things a shell prompt would normally show -- working
directory, git branch, clock -- because ``statusLine`` accepts exactly one
command and something has to compose them.

Keeping that composition here, rather than in a hand-written wrapper script,
is what makes it version-controlled, testable, and identical on the host and
inside the container, where ``agent-box`` is mounted onto PATH.

Both CLIs pipe a JSON payload in on stdin and print what comes back.
Nothing here reaches the model's context: a status line is an ordinary shell
command whose output only ever goes to the terminal.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from . import usage as usage_module
from .paths import HOST_HOME

#: Bold hues for the prompt half of the line. They stay distinct from the
#: muted 256-colour usage segments so the two halves read as different kinds
#: of information rather than one long list.
ARROW_COLOR = "1;32"
DIRECTORY_COLOR = "1;36"
GIT_COLOR = "1;34"
BRANCH_COLOR = "1;33"
ACCENT_COLOR = "22;33"

ARROW = "➜"
DIRTY_MARKER = "✗"
# Detached HEAD and a dirty worktree can take several Git calls on one redraw.
GIT_TIMEOUT = 1.0
GIT_BUDGET = 1.5


def git_output(cwd: Path, *args: str, deadline: float | None = None) -> str:
    """One bounded read-only git query. Returns "" for any kind of failure."""
    timeout = GIT_TIMEOUT if deadline is None else min(GIT_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        return ""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "--no-optional-locks", *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def git_branch(cwd: Path, *, deadline: float | None = None) -> str:
    """The checked-out branch, or the short commit when HEAD is detached."""
    if git_output(cwd, "rev-parse", "--is-inside-work-tree", deadline=deadline) != "true":
        return ""
    return git_output(cwd, "symbolic-ref", "--short", "HEAD", deadline=deadline) or git_output(
        cwd, "rev-parse", "--short", "HEAD", deadline=deadline)


def worktree_dirty(cwd: Path, *, deadline: float | None = None) -> bool:
    return bool(git_output(cwd, "status", "--porcelain", deadline=deadline))


def worktree_diff(cwd: Path, *, deadline: float | None = None) -> str:
    """Uncommitted tracked lines against HEAD, as ``+added/−removed``.

    This is the repository's state, deliberately not Claude Code's session
    counter: that one keeps growing across commits and misses edits made
    through the shell. ``--numstat`` rather than ``--shortstat``, whose
    summary git translates for the caller's locale. Untracked files, binary
    rows (``-``) and changes without lines are left to the dirty marker.
    No HEAD, no line changes or any git failure give "".
    """
    added = removed = 0
    for row in git_output(cwd, "diff", "--numstat", "HEAD", deadline=deadline).splitlines():
        counts = row.split("\t", 2)[:2]
        if len(counts) == 2 and all(count.isdigit() for count in counts):
            added += int(counts[0])
            removed += int(counts[1])
    return usage_module.format_line_counts(added, removed) if added or removed else ""


def format_directory(cwd: Path) -> str:
    """The trailing path component, with the home directory shown as "~"."""
    if cwd == HOST_HOME:
        return "~"
    return cwd.name or str(cwd)


def format_prompt(cwd: Path, *, now: str, virtual_env: str = "") -> str:
    """The shell-prompt half of the line: clock, venv, directory, git."""
    color = usage_module.colorize
    parts = [color(ARROW, ARROW_COLOR), f"[{now}]"]
    if virtual_env:
        parts.append(color(f"({Path(virtual_env).name})", ACCENT_COLOR))
    parts.append(color(format_directory(cwd), DIRECTORY_COLOR))
    deadline = time.monotonic() + GIT_BUDGET
    branch = git_branch(cwd, deadline=deadline)
    if branch:
        segment = (
            f"{color('git:(', GIT_COLOR)}{color(branch, BRANCH_COLOR)}"
            f"{color(')', GIT_COLOR)}"
        )
        if worktree_dirty(cwd, deadline=deadline):
            segment += f" {color(DIRTY_MARKER, ACCENT_COLOR)}"
            diff = worktree_diff(cwd, deadline=deadline)
            if diff:
                segment += f" {color(diff, ACCENT_COLOR)}"
        parts.append(segment)
    return " ".join(parts)


def payload_cwd(obj: dict) -> Path:
    """Read the working directory reported by the running agent."""
    workspace = obj.get("workspace")
    candidates = [
        workspace.get("current_dir") if isinstance(workspace, dict) else None,
        obj.get("cwd"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return Path(candidate)
    return Path.cwd()


def render(payload: str, *, now: str | None = None) -> str:
    """Build the complete status line from one agent payload."""
    obj = usage_module.parse_payload(payload)
    cwd = payload_cwd(obj)
    return usage_module.join_segments(
        format_prompt(
            cwd,
            now=time.strftime("%H:%M") if now is None else now,
            virtual_env=os.environ.get("VIRTUAL_ENV", ""),
        ),
        usage_module.colorize(
            usage_module.format_context_window(obj), usage_module.CONTEXT_COLOR),
        *usage_module.usage_segments(obj),
    )
