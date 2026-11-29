"""Locate file changes in a saved Git patch without making the reviewer scan it."""
from __future__ import annotations

import codecs
import re
from collections.abc import Iterator
from itertools import chain, islice
from typing import BinaryIO

from .text_delivery import PAGE_BYTES, chunks

_MIN_PATCH_BYTES = 4 * PAGE_BYTES
_MAX_INDEX_BYTES = 16 * PAGE_BYTES
_MAX_HUNKS_PER_PATH = 32
_TEXT_CHUNK_BYTES = 65536
_LINE_FRAGMENT_BYTES = PAGE_BYTES // 4
_TEXT_CONTROL = re.compile(rb"[\x00-\x08\x0b-\x1f\x7f]")
_LONG_LINE = re.compile(rb"^[^\n]{%d}" % (PAGE_BYTES + 1), re.MULTILINE)
_FILE = re.compile(rb"^diff --git ", re.MULTILINE)
_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _patch_chunks(patch: bytes):
    return (patch[start:start + _TEXT_CHUNK_BYTES] for start in range(0, len(patch), _TEXT_CHUNK_BYTES))


def escaped_patch(patch: bytes) -> Iterator[bytes] | None:
    """Keep LF offsets when a text reader cannot show the original patch bytes."""
    if not _TEXT_CONTROL.search(patch):
        try:
            for _ in codecs.iterdecode(_patch_chunks(patch), "utf-8"):
                pass
            return None
        except UnicodeDecodeError:
            pass

    # Escape literal backslashes before the decoder introduces its own escapes.
    escaped = (_TEXT_CONTROL.sub(lambda match: b"\\x%02x" % ord(match[0]), chunk.replace(b"\\", b"\\\\"))
               for chunk in _patch_chunks(patch))
    return (chunk.encode("utf-8") for chunk in codecs.iterdecode(escaped, "utf-8", errors="backslashreplace"))


def _line_fragments(text: bytes) -> Iterator[bytes]:
    source = memoryview(text)
    number = 1
    previous = 0
    for match in _LONG_LINE.finditer(text):
        start = match.start()
        number += text.count(b"\n", previous, start)
        end = text.find(b"\n", match.end())
        if end < 0:
            end = len(text)
        for offset, fragment in chunks(source[start:end], _LINE_FRAGMENT_BYTES):
            yield b"%d:%d\t" % (number, offset) + fragment + b"\n"
        previous = start


def _optional_fragments(fragments: Iterator[bytes]) -> Iterator[bytes] | None:
    first = next(fragments, None)
    return chain((first,), fragments) if first is not None else None


def fragment_lines(text: bytes) -> Iterator[bytes] | None:
    """Deliver only overlong lines, with no complete line or output copy."""
    return _optional_fragments(_line_fragments(text))


def _stream_line(stream: BinaryIO, first: bytes) -> Iterator[bytes]:
    part = first
    while part and not part.endswith(b"\n"):
        yield part
        part = stream.readline(_TEXT_CHUNK_BYTES)
    yield part.removesuffix(b"\n")


def _stream_line_fragments(stream: BinaryIO) -> Iterator[bytes]:
    number = 0
    while first := stream.readline(PAGE_BYTES + 1):
        number += 1
        if len(first) - first.endswith(b"\n") <= PAGE_BYTES:
            continue
        offset = 0
        for text in codecs.iterdecode(_stream_line(stream, first), "utf-8"):
            data = text.encode("utf-8")
            for start, fragment in chunks(data, _LINE_FRAGMENT_BYTES):
                yield b"%d:%d\t" % (number, offset + start) + fragment + b"\n"
            offset += len(data)


def fragment_stream(stream: BinaryIO) -> Iterator[bytes] | None:
    """Locate long lines in a rendered patch while keeping its buffer on disk."""
    return _optional_fragments(_stream_line_fragments(stream))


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
        entry = row + b"\tpatch=%d-%d" % (first_line, last_line)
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
