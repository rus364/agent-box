"""Locate file changes in a saved Git patch without making the reviewer scan it."""
from __future__ import annotations

import re
from itertools import islice

from .text_delivery import PAGE_BYTES

_MIN_PATCH_BYTES = 4 * PAGE_BYTES
_MAX_INDEX_BYTES = 16 * PAGE_BYTES
_MAX_HUNKS_PER_PATH = 32
_FILE = re.compile(rb"^diff --git ", re.MULTILINE)
_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _path_label(path: bytes) -> bytes:
    """Keep Git's existing escapes and quote any undecodable path bytes."""
    try:
        path.decode("utf-8")
    except UnicodeDecodeError:
        label = "".join(
            f"\\{ord(char) - 0xDC00:03o}" if "\udc80" <= char <= "\udcff" else char
            for char in path.decode("utf-8", errors="surrogateescape")
        )
        return (label if label.startswith('"') else f'"{label}"').encode("utf-8")
    return path


def index_paths(paths: bytes, patch: bytes) -> bytes | None:
    """Build a bounded index of Git's name-status rows and saved patch locations."""
    if (not paths or len(patch) <= _MIN_PATCH_BYTES
            or len(paths) >= _MAX_INDEX_BYTES):
        return None

    # An inline or log submodule block does not have one patch section per
    # inventory row. Keep its complete patch available through the fallback.
    if patch.startswith(b"Submodule ") or b"\nSubmodule " in patch:
        return None

    # Multiline byte matching uses LF boundaries without allocating a copy of
    # every line in a large patch.
    rows = paths.removesuffix(b"\n").split(b"\n")
    starts = [match.start() for match in islice(_FILE.finditer(patch), len(rows) + 1)]
    if len(starts) != len(rows) or starts[0] != 0:
        return None

    ranges = []
    indexed = []
    first_line = 1
    for row, start, end in zip(rows, starts, [*starts[1:], len(patch)]):
        last_line = first_line + patch.count(b"\n", start, end) - patch.endswith(b"\n", start, end)
        hunks = []
        hunk_count = 0
        previous = start
        line = first_line
        for match in _HUNK.finditer(patch, start, end):
            hunk_count += 1
            if len(hunks) < _MAX_HUNKS_PER_PATH:
                line += patch.count(b"\n", previous, match.start())
                previous = match.start()
                head_start, count = match.groups()
                hunks.append(b"%d:%s+%s" % (line, head_start, count or b"1"))
        label = b"\t".join(_path_label(part) for part in row.split(b"\t"))
        entry = label + b"\tpatch=%d-%d" % (first_line, last_line)
        first_line = last_line + 1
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
