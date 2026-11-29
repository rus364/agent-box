"""Locate file changes in a saved Git patch without making the reviewer scan it."""
from __future__ import annotations

import re

from .text_delivery import PAGE_BYTES

_MIN_PATCH_BYTES = 4 * PAGE_BYTES
_MAX_INDEX_BYTES = 16 * PAGE_BYTES
_MAX_HUNKS_PER_PATH = 32
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def index_paths(paths: str, patch: str) -> str | None:
    """Build a bounded index of Git's name-status rows and saved patch locations."""
    if (not paths or len(patch.encode("utf-8")) <= _MIN_PATCH_BYTES
            or len(paths.encode("utf-8")) >= _MAX_INDEX_BYTES):
        return None

    # Git quotes actual newlines in names, but may leave Unicode separators
    # intact. Line numbers must match a reader of the patch's LF delimiters.
    rows = paths.split("\n")
    lines = patch.split("\n")
    starts = [number for number, line in enumerate(lines) if line.startswith("diff --git ")]
    if len(starts) != len(rows):
        return None

    indexed = []
    for row, start, end in zip(rows, starts, [*starts[1:], len(lines)]):
        hunks = []
        for number, line in enumerate(lines[start:end], start + 1):
            if match := _HUNK.match(line):
                head_start, count = match.groups()
                hunks.append(f"{number}:{head_start}+{count or '1'}")
        entry = f"{row}\tpatch={start + 1}-{end}"
        if hunks:
            entry += "\thunks=" + ",".join(hunks[:_MAX_HUNKS_PER_PATH])
        if len(hunks) > _MAX_HUNKS_PER_PATH:
            entry += f"\t{len(hunks) - _MAX_HUNKS_PER_PATH} more hunks in patch"
        indexed.append(entry)
    index = "\n".join(indexed)
    return index if len(index.encode("utf-8")) <= _MAX_INDEX_BYTES else None
