"""Locate file changes in a saved Git patch without making the reviewer scan it."""
from __future__ import annotations

import re

from .text_delivery import PAGE_BYTES

_MIN_PATCH_BYTES = 4 * PAGE_BYTES
_MAX_INDEX_BYTES = 16 * PAGE_BYTES
_MAX_HUNKS_PER_PATH = 32
_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def index_paths(paths: bytes, patch: bytes) -> bytes | None:
    """Build a bounded index of Git's name-status rows and saved patch locations."""
    if (not paths or len(patch) <= _MIN_PATCH_BYTES
            or len(paths) >= _MAX_INDEX_BYTES):
        return None

    # Git delimits patch lines with LF. A CR inside source text stays on its
    # original line and cannot become a patch or hunk header.
    rows = paths.removesuffix(b"\n").split(b"\n")
    lines = patch.removesuffix(b"\n").split(b"\n")
    starts = [number for number, line in enumerate(lines) if line.startswith(b"diff --git ")]
    if len(starts) != len(rows):
        return None

    ranges = []
    indexed = []
    for row, start, end in zip(rows, starts, [*starts[1:], len(lines)]):
        hunks = []
        hunk_count = 0
        for number in range(start + 1, end):
            if match := _HUNK.match(lines[number]):
                hunk_count += 1
                if len(hunks) < _MAX_HUNKS_PER_PATH:
                    head_start, count = match.groups()
                    hunks.append(b"%d:%s+%s" % (number + 1, head_start, count or b"1"))
        entry = row + b"\tpatch=%d-%d" % (start + 1, end)
        ranges.append(entry)
        if hunks:
            entry += b"\thunks=" + b",".join(hunks)
        if hunk_count > len(hunks):
            entry += b"\t%d more hunks in patch" % (hunk_count - len(hunks))
        indexed.append(entry)

    for entries in (indexed, ranges):
        index = b"\n".join(entries)
        if len(index) <= _MAX_INDEX_BYTES:
            return index
    return None
