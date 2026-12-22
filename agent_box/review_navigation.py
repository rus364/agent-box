"""Build round-local review pages from the exact Git evidence."""
from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from heapq import merge
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import BinaryIO

from .errors import AgentBoxError

NAV_PAGE_MAX_BYTES = 8192
NAV_PAGE_MAX_LINES = 150
NAV_LINE_MAX_BYTES = 1000
NAV_DIR = "nav"
NAV_ENTRY = "index-000001.txt"
NAV_CHECKSUMS = "checksums.sha256"
NAV_HEADER_PREFIX = b"agent-box review-nav "
NAV_PAGE_PATTERN = re.compile(r"^(?:index-[0-9]{6,}|sections-[0-9]{6,}|patch-[0-9]{6,}|f[0-9]{4,}-[ph][0-9]{6,})\.txt$")
NAV_PATCH_PAGE_PATTERN = re.compile(r"^(?:patch-[0-9]{6,}|f[0-9]{4,}-p[0-9]{6,})\.txt$")
NAV_INDEX_PAGE_PATTERN = re.compile(r"^index-[0-9]{6,}\.txt$")

_INLINE_HUNKS_PER_FILE = 8
_CHUNK_BYTES = 65536
# Allow for the scope reader's three-digit physical line number and tab.
_READER_PREFIX = 4
_ROW_BYTES = NAV_LINE_MAX_BYTES - _READER_PREFIX
_CONTROL = re.compile(rb"[\x00-\x08\x0b-\x1f\x7f]")
_ESCAPE = re.compile(rb"\\(?:\\|x[0-9a-fA-F]{2})?")
_SECTION = re.compile(rb"^(diff --git |Submodule )", re.MULTILINE)
_PATCH_PREFIX_OVERLAP = len(b"diff --git ") - 1
_HUNK_PREFIX = b"@@ -"
_HUNK_START = re.compile(rb"^" + _HUNK_PREFIX, re.MULTILINE)
PATCH_METADATA_PREFIXES = (b"Binary files ", b"old mode ", b"new mode ", b"new file mode ",
                           b"deleted file mode ", b"rename from ", b"rename to ", b"copy from ", b"copy to ")
_PATCH_STATE = re.compile(rb"state: hunk=([01]) text=([01]) cont=([01])")
# Git hunk positions fit within 64 bits. Keep seek hints bounded even when a
# malformed header imitates a location.
_HUNK = re.compile(rb"^@@ -[0-9]{1,20}(?:,[0-9]{1,20})? \+([0-9]{1,20}(?:,[0-9]{1,20})?) @@")
_ROW = re.compile(rb"([1-9][0-9]*)(?::(0|[1-9][0-9]*)(\+)?)?\t")
_SLICED_ROW = re.compile(rb"[1-9][0-9]*\t" + _ROW.pattern)
_INVENTORY_ROW = re.compile(b"F" + _ROW.pattern)
_CONTENT = b"--- CONTENT ---"
_END = b"--- END PAGE"
_NO_LF = b"trailing_newline: no"
_LIMITS = {"max_page_bytes": NAV_PAGE_MAX_BYTES, "max_page_lines": NAV_PAGE_MAX_LINES,
           "max_line_bytes": NAV_LINE_MAX_BYTES}
_CHECKSUM_NAME_OFFSET = 64 + 2
_CHECKSUM_ROW_BYTES = _CHECKSUM_NAME_OFFSET + 255 + 1
_CHECKSUM_RECORD = re.compile(rb"([0-9a-f]{64})  ([a-z0-9.-]+)\n")


def unescape_bytes(data: bytes) -> bytes:
    """Undo display escaping and reject a partially delivered escape."""
    def unescape(token):
        value = token[0]
        if value == b"\\\\":
            return b"\\"
        if len(value) == 4:
            return bytes((int(value[2:], 16),))
        raise AgentBoxError("Incomplete review navigation escape")

    return _ESCAPE.sub(unescape, data)


def _escape_controls(match):
    return b"\\x%02x" % match[0][0]


class _Encoding:
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")()

    def feed(self, chunk, *, final=False):
        if self.decoder is not None:
            try:
                if _CONTROL.search(chunk):
                    self.decoder = None
                else:
                    self.decoder.decode(chunk, final=final)
            except UnicodeDecodeError:
                self.decoder = None

    def label(self):
        self.feed(b"", final=True)
        return "escaped-utf-8" if self.decoder is None else "utf-8"


@dataclass(frozen=True)
class _Patch:
    sha256: str
    size: int
    trailing_newline: bool
    encoding: str
    indexed: bool
    has_text_hunks: bool


def _scan_patch(source, files):
    digest = hashlib.sha256()
    encoding = _Encoding()
    size = sections = 0
    indexed = bool(files)
    has_text_hunks = False
    overlap = b""
    at_line_start = True
    # A header prefix may straddle blocks, but its preceding byte determines
    # whether it is a real LF-delimited header.
    for chunk in iter(lambda: source.read(_CHUNK_BYTES), b""):
        digest.update(chunk)
        encoding.feed(chunk)
        data = overlap + chunk
        if not has_text_hunks:
            has_text_hunks = any(match.end() > len(overlap) and (match.start() > 0 or at_line_start)
                                 for match in _HUNK_START.finditer(data))
        if indexed:
            for match in _SECTION.finditer(data):
                if match.end() <= len(overlap) or (match.start() == 0 and not at_line_start):
                    continue
                if match[1] == b"Submodule " or (not sections and size - len(overlap) + match.start() != 0):
                    indexed = False
                    break
                sections += 1
                if sections > files:
                    indexed = False
                    break
        size += len(chunk)
        if len(data) > _PATCH_PREFIX_OVERLAP:
            at_line_start = data[-_PATCH_PREFIX_OVERLAP - 1] == 10
        overlap = data[-_PATCH_PREFIX_OVERLAP:]
    return _Patch(digest.hexdigest(), size, not size or overlap.endswith(b"\n"), encoding.label(),
                  indexed and sections == files, has_text_hunks)


def _chunks(data, start=0, end=None):
    if end is None:
        end = len(data)
    for offset in range(start, end, _CHUNK_BYTES):
        yield data[offset:min(offset + _CHUNK_BYTES, end)]


def _inventory_rows(data):
    if data:
        end = len(data) - data.endswith(b"\n")
        start = 0
        while (newline := data.find(b"\n", start, end)) != -1:
            yield _chunks(data, start, newline)
            start = newline + 1
        yield _chunks(data, start, end)


def _display(parts, encoding):
    if encoding == "utf-8":
        # Decode incrementally so cuts between input chunks never bisect UTF-8.
        decoded = codecs.iterdecode(parts, "utf-8")
    else:
        escaped = (_CONTROL.sub(_escape_controls, part.replace(b"\\", b"\\\\")) for part in parts)
        decoded = codecs.iterdecode(escaped, "utf-8", errors="backslashreplace")
    for part in decoded:
        yield part.encode("utf-8")


def display_patch_slice(text):
    """A patch read directly, without navigation pages, must still show its non-UTF-8 bytes."""
    raw = text.encode("utf-8", "surrogateescape")
    encoding = _Encoding()
    encoding.feed(raw)
    label = encoding.label()
    if label == "utf-8":
        return text
    return f"encoding: {label}\n" + b"".join(_display([raw], label)).decode("utf-8")


def _safe_cut(data, start, end, escaped):
    while data[end] & 0xc0 == 0x80:
        end -= 1
    if escaped:
        for token in _ESCAPE.finditer(data, start, end + 3):
            if token.start() < end < token.end():
                return token.start()
    return end


def _format_row(label, parts, encoding):
    """Keep fragment offsets in displayed UTF-8 bytes for either encoding."""
    carry = b""
    offset = 0
    prefix = label + b"\t"
    for part in _display(parts, encoding):
        data = carry + part
        start = 0
        while len(data) - start > _ROW_BYTES - len(prefix) - 1:
            more = label + b":%d+\t" % offset
            end = _safe_cut(data, start, start + _ROW_BYTES - len(more) - 1, encoding == "escaped-utf-8")
            if end <= start:
                raise AgentBoxError("Review navigation position is too large")
            yield more + data[start:end] + b"\n"
            offset += end - start
            prefix = label + b":%d\t" % offset
            start = end
        carry = data[start:]
    yield prefix + carry + b"\n"


def nav_page_fits(data: bytes, *, prefix_bytes: int = 0) -> bool:
    """Check the full display budget, including a final line without an LF."""
    if len(data) > NAV_PAGE_MAX_BYTES:
        return False
    lines = data.splitlines(keepends=True)
    return (len(lines) <= NAV_PAGE_MAX_LINES
            and len(data) + len(lines) * prefix_bytes <= NAV_PAGE_MAX_BYTES
            and all(len(line) + prefix_bytes <= NAV_LINE_MAX_BYTES for line in lines))


def _end_page(total_lines):
    return _END + b" (lines 1..%d) ---" % total_lines


def _assert_page(data):
    if (not data.startswith(NAV_HEADER_PREFIX) or not data.endswith(b"\n")
            or not nav_page_fits(data, prefix_bytes=_READER_PREFIX)):
        raise AgentBoxError("Invalid review navigation page bounds")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AgentBoxError("Invalid review navigation page encoding") from exc


class _Pages:
    """Keep the current page pending until its exact continuation is known."""

    def __init__(self, emit, template, header, ending, *, largest_line=0, has_text_hunks=None):
        self.emit = emit
        self.template = template
        self.header = header
        self.ending = ending
        self.largest_line = largest_line
        self.has_text_hunks = has_text_hunks
        self.first_in_hunk = self.first_continues_detail = False
        self.number = 1
        self.body = bytearray()
        self.line_count = 0
        self.first = self.last = 0
        self._set_budget()

    def _name(self, number):
        return self.template.format(number)

    def _header(self, first, last):
        position = f" (lines {first}..{last})" if self.largest_line else ""
        header = self.header
        if self.has_text_hunks is not None:
            header += b"state: hunk=%d text=%d cont=%d\n" % (
                self.first_in_hunk, self.has_text_hunks, self.first_continues_detail)
        return header + f"page: {self.number}{position}\n".encode() + _CONTENT + b"\n"

    def _next(self):
        return f"Next: {self._name(self.number + 1)}\n".encode()

    def _set_budget(self):
        header = self._header(self.largest_line, self.largest_line)
        footers = (self._next(), self.ending)
        metadata = len(header) + len(_end_page(NAV_PAGE_MAX_LINES)) + 1 + max(map(len, footers))
        metadata_lines = header.count(b"\n") + 1 + max(footer.count(b"\n") for footer in footers)
        self.byte_budget = NAV_PAGE_MAX_BYTES - metadata - NAV_PAGE_MAX_LINES * _READER_PREFIX
        self.line_budget = NAV_PAGE_MAX_LINES - metadata_lines

    def _write(self, footer):
        header = self._header(self.first, self.last)
        total_lines = header.count(b"\n") + self.line_count + 1 + footer.count(b"\n")
        data = header + self.body + _end_page(total_lines) + b"\n" + footer
        self.emit(self._name(self.number), data)

    def add(self, row, line=0, *, in_hunk=False, continues_detail=False):
        if len(self.body) + len(row) > self.byte_budget or self.line_count == self.line_budget:
            self._write(self._next())
            self.number += 1
            self.body.clear()
            self.line_count = 0
            self._set_budget()
        if not self.line_count:
            self.first = line
            self.first_in_hunk = in_hunk
            self.first_continues_detail = continues_detail
        self.last = line
        self.body.extend(row)
        self.line_count += 1

    def finish(self):
        self._write(self.ending)


def _header(kind, scope):
    return NAV_HEADER_PREFIX + kind.encode() + b"\nscope: " + scope + b"\n"


def _patch_name(file, page):
    return f"f{file:04d}-p{page:06d}.txt" if file else f"patch-{page:06d}.txt"


def _patch_lines(source, digest, indexed):
    def line_parts(part):
        while part:
            digest.update(part)
            yield part.removesuffix(b"\n")
            if part.endswith(b"\n"):
                break
            part = source.readline(_CHUNK_BYTES)

    file = 0
    for number, first in enumerate(iter(lambda: source.readline(_CHUNK_BYTES), b""), 1):
        if indexed and first.startswith(b"diff --git "):
            file += 1
        yield file, number, first, line_parts(first)


def _inline_hunks(hunks):
    prefix = b"  hunks="
    row = prefix
    for number, head, name in hunks:
        item = name.encode() + b"@L%d(+%s)" % (number, head)
        addition = item if row == prefix else b", " + item
        if len(row) + len(addition) >= _ROW_BYTES:
            yield row + b"\n"
            prefix = row = b"  hunks+="
            addition = item
        row += addition
    if row != prefix:
        yield row + b"\n"


def _patch_in_hunk(line, in_hunk):
    return not line.startswith(b"diff --git ") and (in_hunk or line.startswith(_HUNK_PREFIX))


def _patch_detail(line, in_hunk, *, include_metadata):
    return ((in_hunk and line.startswith((b"+", b"-")))
            or (include_metadata and line.startswith(PATCH_METADATA_PREFIXES)))


def _patch_files(emit, source, scope, patch, files, sections):
    digest = hashlib.sha256()
    section_count = 0
    for file, lines in groupby(_patch_lines(source, digest, patch.indexed), itemgetter(0)):
        if patch.indexed and not 1 <= file <= files:
            raise AgentBoxError("Review patch changed during navigation build")
        header = _header("patch", scope)
        template = "patch-{:06d}.txt"
        if file:
            template = f"f{file:04d}-p" + "{:06d}.txt"
            header += b"file: %d/%d\n" % (file, files)
        header += b"encoding: " + patch.encoding.encode() + b"\n"
        if file and file < files:
            ending = f"END OF FILE {file}/{files} (next file: {_patch_name(file + 1, 1)})\n".encode()
        else:
            ending = b"END OF PATCH\n"
            if not patch.trailing_newline:
                ending += _NO_LF + b"\n"
        pages = _Pages(emit, template, header, ending, largest_line=patch.size,
                       has_text_hunks=patch.has_text_hunks)
        previews = []
        hunk_count = 0
        hunk_pages = None
        first_line = 0
        in_hunk = False
        for _, number, first, parts in lines:
            if not first_line:
                first_line = number
            in_hunk = _patch_in_hunk(first, in_hunk)
            label = b"%d" % number
            if sections is not None and _SECTION.match(first):
                section_count += 1
                section_label = b"S%d" % section_count
                # Reserve room for both labels so one pass can feed both page streams.
                render_label = max(section_label, label, key=len)
                page = None
                for row in _format_row(render_label, parts, patch.encoding):
                    fragment = row[len(render_label):]
                    pages.add(label + fragment, number, in_hunk=in_hunk)
                    if page is None:
                        page = pages.number
                    sections.add(section_label + fragment)
                sections.add(b"  patch=%s line=%d\n" % (_patch_name(0, page).encode(), number))
                continue
            rendered = _format_row(label, parts, patch.encoding)
            pages.add(next(rendered), number, in_hunk=in_hunk)
            page = pages.number
            detail = _patch_detail(first, in_hunk, include_metadata=True)
            for row in rendered:
                pages.add(row, number, in_hunk=in_hunk, continues_detail=detail)
            match = _HUNK.match(first)
            if sections is not None:
                if match:
                    sections.add(b"H\tL%d +%s -> %s\n" % (number, match[1], _patch_name(0, page).encode()))
                continue
            if not match:
                continue
            hunk_count += 1
            previews.append((number, match[1], _patch_name(file, page)))
            if hunk_count <= _INLINE_HUNKS_PER_FILE:
                continue
            if hunk_pages is None:
                hunk_pages = _Pages(emit, f"f{file:04d}-h" + "{:06d}.txt",
                                    _header("hunks", scope) + b"file: %d/%d\n" % (file, files),
                                    b"END OF HUNK INDEX\n")
            for index, (line, head, name) in enumerate(previews, hunk_count - len(previews) + 1):
                hunk_pages.add(b"H%d\tL%d +%s -> %s\n" % (index, line, head, name.encode()))
            previews.clear()
        pages.finish()
        if hunk_pages:
            hunk_pages.finish()
            hints = [f"  hunks=f{file:04d}-h000001.txt ({hunk_count} hunks)\n".encode()]
        else:
            hints = list(_inline_hunks(previews))
        yield first_line, number, pages.number, hints
    if digest.hexdigest() != patch.sha256:
        raise AgentBoxError("Review patch changed during navigation build")


def _write_navigation(emit, source, scope, patch, paths_bytes, files):
    header = _header("index", scope) + b"indexed: " + (b"yes\n" if patch.indexed else b"no\n")
    if not patch.size:
        if source.read(1):
            raise AgentBoxError("Review patch changed during navigation build")
        index = _Pages(emit, "index-{:06d}.txt", header, b"END OF INDEX\n")
        index.add(b"No changes in " + scope + b"\n")
        index.finish()
        return

    inventory = _Encoding()
    for chunk in _chunks(paths_bytes):
        inventory.feed(chunk)
    encoding = inventory.label()
    header += b"inventory_encoding: " + encoding.encode() + b"\n"
    sections = None
    if not patch.indexed:
        section_header = _header("sections", scope) + b"encoding: " + patch.encoding.encode() + b"\n"
        sections = _Pages(emit, "sections-{:06d}.txt", section_header, b"END OF SECTION INDEX\n")
    patches = _patch_files(emit, source, scope, patch, files, sections)
    if patch.indexed:
        header += b"patch: f0001-p000001.txt\n"
    else:
        _, last, pages, _ = next(patches)
        header += b"patch: patch-000001.txt (pages=%d, lines=1..%d)\n" % (pages, last)
        next(patches, None)  # Finish the second-pass digest check.
        if sections.line_count:
            sections.finish()
            header += b"sections: sections-000001.txt\n"

    index = _Pages(emit, "index-{:06d}.txt", header, b"END OF INDEX\n")
    rows = _inventory_rows(paths_bytes)
    for file, row in enumerate(rows, 1):
        for rendered in _format_row(b"F%d" % file, row, encoding):
            index.add(rendered)
        if patch.indexed:
            section = next(patches, None)
            if section is None:
                raise AgentBoxError("Review patch changed during navigation build")
            first, last, pages, hints = section
            index.add(b"  patch=%s pages=%d lines=%d-%d\n" % (_patch_name(file, 1).encode(), pages, first, last))
            for hint in hints:
                index.add(hint)
    if next(patches, None) is not None:
        raise AgentBoxError("Review patch changed during navigation build")
    index.finish()


def _checksum_bucket(name):
    # Numeric emission stays lexicographic within a fixed width. Separate
    # widths handle rollovers such as f9999 to f10000 without sorting pages in memory.
    family, page = name[:-4].split("-", 1)
    if family.startswith("f"):
        return page[0], len(family), len(page)
    return family, len(page)


def build_review_navigation(package_dir: Path, patch_path: Path, paths_bytes: bytes,
                            boundaries: dict) -> tuple[str, dict]:
    """Publish bounded pages only after the second pass matches the original digest."""
    base, head = boundaries["base_commit"], boundaries["head_commit"]
    if any(not isinstance(commit, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", commit)
           for commit in (base, head)):
        raise AgentBoxError("Invalid review navigation commit boundaries")
    scope = f"{base}...{head}".encode()
    files = paths_bytes.count(b"\n") + bool(paths_bytes and not paths_bytes.endswith(b"\n"))
    root = package_dir / NAV_DIR
    with patch_path.open("rb") as source:
        patch = _scan_patch(source, files)
        source.seek(0)
        pending = Path(tempfile.mkdtemp(prefix=".pending-nav-", dir=package_dir))
        page_count = 0
        hashes = hashlib.sha256()
        try:
            pending.chmod(0o700)
            with ExitStack() as staging:
                ledgers = {}

                def emit(name, data):
                    nonlocal page_count
                    _assert_page(data)
                    fd = os.open(pending / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
                    with os.fdopen(fd, "wb") as output:
                        output.write(data)
                        os.fchmod(fd, 0o400)
                    bucket = _checksum_bucket(name)
                    if bucket not in ledgers:
                        ledgers[bucket] = staging.enter_context(tempfile.TemporaryFile(dir=pending))
                    ledgers[bucket].write(f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
                    page_count += 1

                try:
                    _write_navigation(emit, source, scope, patch, paths_bytes, files)
                except UnicodeDecodeError as exc:
                    raise AgentBoxError("Review patch changed during navigation build") from exc
                for ledger in ledgers.values():
                    ledger.seek(0)
                with (pending / NAV_CHECKSUMS).open("wb") as checksums:
                    previous = b""
                    for record in merge(*ledgers.values(), key=lambda row: row[_CHECKSUM_NAME_OFFSET:]):
                        name = record[_CHECKSUM_NAME_OFFSET:]
                        if name <= previous:
                            raise AgentBoxError("Duplicate or out-of-order review navigation page")
                        previous = name
                        checksums.write(record)
                        hashes.update(record)
                    os.fchmod(checksums.fileno(), 0o400)
            if os.path.lexists(root):
                raise AgentBoxError("Review navigation already exists")
            os.rename(pending, root)
        except BaseException:
            shutil.rmtree(pending)
            raise
    return patch.sha256, {
        "root": str(root), "entry": str(root / NAV_ENTRY), "checksums_path": str(root / NAV_CHECKSUMS),
        "checksums_sha256": hashes.hexdigest(), "pages": page_count, "files": files,
        "indexed": patch.indexed, "encoding": patch.encoding, "limits": dict(_LIMITS),
    }


def _open_nav_directory(path, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise AgentBoxError("Invalid review navigation directory permissions")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _open_nav(root):
    fd = _open_nav_directory(root)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_regular(fd, name, *, mode=0o400):
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(file)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (mode is not None and stat.S_IMODE(info.st_mode) != mode)):
            raise AgentBoxError("Invalid review navigation file permissions or type")
        with os.fdopen(file, "rb", closefd=False) as stream:
            yield stream, info.st_size
    finally:
        os.close(file)


def _read_page(fd, name):
    with _open_regular(fd, name) as (stream, size):
        if size > NAV_PAGE_MAX_BYTES:
            raise AgentBoxError("Review navigation page is too large")
        data = stream.read(NAV_PAGE_MAX_BYTES + 1)
    if len(data) != size:
        raise AgentBoxError("Review navigation page changed during read")
    _assert_page(data)
    return data


def _checksum_fields(record):
    if len(record) > _CHECKSUM_ROW_BYTES or not (match := _CHECKSUM_RECORD.fullmatch(record)):
        return None
    name = match[2].decode("ascii")
    return (match[1], name) if NAV_PAGE_PATTERN.fullmatch(name) else None


def _ordered_checksums(stream, size, digest):
    previous = ""
    partial = b""
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, _CHUNK_BYTES))
        if not chunk:
            raise AgentBoxError("Review navigation checksum ledger changed during read")
        remaining -= len(chunk)
        digest.update(chunk)
        data = partial + chunk
        start = 0
        while (end := data.find(b"\n", start)) != -1:
            fields = _checksum_fields(data[start:end + 1])
            if fields is None or fields[1] <= previous:
                raise AgentBoxError("Invalid or unordered review navigation checksum entry")
            expected, previous = fields
            yield expected, previous
            start = end + 1
        partial = data[start:]
        if len(partial) >= _CHECKSUM_ROW_BYTES:
            raise AgentBoxError("Invalid review navigation checksum entry")
    if partial or stream.read(1):
        raise AgentBoxError("Invalid review navigation checksum ledger size")


def _page_position(name):
    family, number = name[:-4].split("-", 1)
    if family.startswith("f"):
        file = int(family[1:])
        if file < 1 or family != f"f{file:04d}":
            raise AgentBoxError("Invalid review navigation page name")
        family += "-" + number[0]
        number = number[1:]
    page = int(number)
    if page < 1 or number != f"{page:06d}":
        raise AgentBoxError("Invalid review navigation page name")
    return family, page


def verify_review_navigation(package_dir: Path, manifest: dict, recorded_directory: Path) -> None:
    """Check the hash-bound page inventory through a pinned directory descriptor."""
    try:
        nav = manifest["navigation"]
        boundaries = manifest["boundaries"]
        expected_scope = f"scope: {boundaries['base_commit']}...{boundaries['head_commit']}".encode()
        root = recorded_directory / NAV_DIR
        if (nav["root"] != str(root) or nav["entry"] != str(root / NAV_ENTRY)
                or nav["checksums_path"] != str(root / NAV_CHECKSUMS)
                or type(nav["pages"]) is not int or nav["pages"] < 1
                or type(nav["files"]) is not int or nav["files"] < 0
                or type(nav["indexed"]) is not bool or nav["encoding"] not in ("utf-8", "escaped-utf-8")
                or nav["limits"] != _LIMITS or not re.fullmatch(r"[0-9a-f]{64}", nav["checksums_sha256"])):
            raise AgentBoxError("Invalid review navigation manifest")
        with _open_nav(package_dir / NAV_DIR) as fd:
            digest = hashlib.sha256()
            family = ""
            count = family_count = largest_page = 0
            has_entry = False
            with _open_regular(fd, NAV_CHECKSUMS) as (checksums, size):
                identity = _file_revision(os.fstat(checksums.fileno()))
                for expected, name in _ordered_checksums(checksums, size, digest):
                    count += 1
                    if count > nav["pages"]:
                        raise AgentBoxError("Invalid review navigation checksum entry")
                    next_family, position = _page_position(name)
                    if next_family != family:
                        if family_count != largest_page:
                            raise AgentBoxError("Non-consecutive review navigation pages")
                        family, family_count, largest_page = next_family, 0, 0
                    # Each prefix is contiguous. Counting unique positive
                    # positions up to the maximum detects gaps across widths.
                    family_count += 1
                    largest_page = max(largest_page, position)
                    has_entry |= name == NAV_ENTRY
                    page = _read_page(fd, name)
                    if hashlib.sha256(page).hexdigest().encode() != expected:
                        raise AgentBoxError("Review navigation page checksum mismatch")
                    _, page_scope, _ = page.split(b"\n", 2)
                    if page_scope != expected_scope:
                        raise AgentBoxError("Review navigation page scope mismatch")
                if not _ledger_unchanged(fd, checksums, identity):
                    raise AgentBoxError("Review navigation checksum ledger changed during verification")
            with os.scandir(fd) as entries:
                disk_count = sum(1 for _ in entries)
            if (family_count != largest_page or count != nav["pages"] or not has_entry
                    or disk_count != count + 1 or digest.hexdigest() != nav["checksums_sha256"]):
                raise AgentBoxError("Review navigation inventory mismatch")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise AgentBoxError("Cannot verify review navigation") from exc


def _lookup_checksum(stream, size, name: str) -> str | None:
    lo, hi = 0, size
    while lo < hi:
        mid = (lo + hi) // 2
        # Starting one byte earlier retains the row when mid is its first byte.
        stream.seek(max(0, mid - 1))
        if mid and not stream.readline(_CHECKSUM_ROW_BYTES + 1).endswith(b"\n"):
            return None
        if stream.tell() >= hi:
            hi = mid
            continue
        fields = _checksum_fields(stream.readline(_CHECKSUM_ROW_BYTES + 1))
        if fields is None:
            return None
        digest, row_name = fields
        if row_name == name:
            return digest.decode("ascii")
        if row_name < name:
            lo = stream.tell()
        else:
            hi = mid
    return None


def _file_revision(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _named_ledger_identity(nav_fd):
    return _file_revision(os.stat(NAV_CHECKSUMS, dir_fd=nav_fd, follow_symlinks=False))


def _ledger_unchanged(nav_fd, stream, identity):
    return (_file_revision(os.fstat(stream.fileno())) == identity
            and _named_ledger_identity(nav_fd) == identity)


def _manifest_nav_binding(base_fd, manifest_sha256=None):
    with _open_regular(base_fd, "manifest.json", mode=None) as (stream, _):
        raw = stream.read()
    if manifest_sha256 is not None and hashlib.sha256(raw).hexdigest() != manifest_sha256:
        raise AgentBoxError("Review evidence manifest changed")
    manifest = json.loads(raw)
    boundaries = manifest["boundaries"]
    return manifest["navigation"]["checksums_sha256"], f"{boundaries['base_commit']}...{boundaries['head_commit']}"


def _nav_cache_key(nav_fd, binding):
    info = os.fstat(nav_fd)
    return info.st_dev, info.st_ino, binding


def authenticate_nav_ledger(base_fd: int, nav_fd: int, *, binding: tuple[str, str] | None = None,
                            cache: dict | None = None) -> tuple[bytes, int] | None:
    """Authenticate the checksum stream once per ledger revision and round binding."""
    try:
        identity = _named_ledger_identity(nav_fd)
        if cache is not None:
            key = _nav_cache_key(nav_fd, binding)
            cached = cache.get(key)
            if cached is not None and cached[0] == identity:
                return cached[1], cached[2]
        expected_digest, scope = binding if binding is not None else _manifest_nav_binding(base_fd)
        if (not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}\.\.\.[a-zA-Z0-9_-]{1,128}", scope)):
            return None
        expected_scope_line = f"scope: {scope}".encode()
        digest = hashlib.sha256()
        with _open_regular(nav_fd, NAV_CHECKSUMS) as (stream, size):
            if _file_revision(os.fstat(stream.fileno())) != identity:
                return None
            for _ in _ordered_checksums(stream, size, digest):
                pass
            if digest.hexdigest() != expected_digest or not _ledger_unchanged(nav_fd, stream, identity):
                return None
        if cache is not None:
            cache[key] = identity, expected_scope_line, size
        return expected_scope_line, size
    except (AgentBoxError, OSError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _authenticated_checksum(base_fd, nav_fd, name, binding, cache):
    cache = {} if cache is None else cache
    authenticated = authenticate_nav_ledger(base_fd, nav_fd, binding=binding, cache=cache)
    if authenticated is None:
        return None
    expected_scope_line, size = authenticated
    try:
        identity, cached_scope, cached_size = cache[_nav_cache_key(nav_fd, binding)]
        if (cached_scope, cached_size) != authenticated:
            return None
        with _open_regular(nav_fd, NAV_CHECKSUMS) as (stream, _):
            if _file_revision(os.fstat(stream.fileno())) != identity:
                return None
            digest = _lookup_checksum(stream, size, name)
            if _ledger_unchanged(nav_fd, stream, identity):
                return expected_scope_line, digest
    except (AgentBoxError, KeyError, OSError):
        pass
    return None


def nav_page_listed(base_fd: int, nav_fd: int, name: str, *,
                    binding: tuple[str, str] | None = None, cache: dict | None = None) -> bool | None:
    """Distinguish an unlisted selector from missing bound evidence."""
    if not NAV_PAGE_PATTERN.fullmatch(name):
        return False
    checksum = _authenticated_checksum(base_fd, nav_fd, name, binding, cache)
    return None if checksum is None else checksum[1] is not None


def verify_nav_page_digest(base_fd: int, nav_fd: int, name: str, raw: bytes, *,
                           binding: tuple[str, str] | None = None, cache: dict | None = None) -> bool:
    """Verify the bytes of every page against the round's authenticated ledger."""
    if not NAV_PAGE_PATTERN.fullmatch(name):
        return False
    checksum = _authenticated_checksum(base_fd, nav_fd, name, binding, cache)
    if checksum is None:
        return False
    expected_scope_line, expected = checksum
    lines = raw.split(b"\n", 2)
    return (expected is not None and hashlib.sha256(raw).hexdigest() == expected
            and len(lines) == 3 and lines[1] == expected_scope_line)


def verify_nav_ledger_for_cleanup(
    package_dir: Path, nav_dir: Path, *, expected_manifest_sha256: str | None = None,
) -> tuple[int, BinaryIO, int, tuple[int, ...]]:
    """Return the authenticated directory and ledger stream. The caller closes both."""
    if nav_dir != package_dir / NAV_DIR:
        raise AgentBoxError("Review navigation is outside its package")
    try:
        with ExitStack() as opened:
            with _open_nav(package_dir) as base_fd:
                nav_fd = _open_nav_directory(NAV_DIR, dir_fd=base_fd)
                opened.callback(os.close, nav_fd)
                if expected_manifest_sha256 is None:
                    try:
                        with _open_regular(base_fd, "descriptor.json") as (stream, _):
                            descriptor = json.load(stream)
                    except FileNotFoundError:
                        pass
                    else:
                        expected_manifest_sha256 = descriptor["input"]["manifest_sha256"]
                        if not isinstance(expected_manifest_sha256, str):
                            raise AgentBoxError("Invalid review evidence manifest digest")
                if (expected_manifest_sha256 is not None
                        and not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256)):
                    raise AgentBoxError("Invalid review evidence manifest digest")
                binding = _manifest_nav_binding(base_fd, expected_manifest_sha256)
                cache = {}
                ledger = authenticate_nav_ledger(base_fd, nav_fd, binding=binding, cache=cache)
                if ledger is None:
                    raise AgentBoxError("Invalid review navigation checksum ledger")
                authenticated_identity = cache[_nav_cache_key(nav_fd, binding)][0]
                ledger_fd = os.open(NAV_CHECKSUMS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=nav_fd)
                try:
                    ledger_stream = os.fdopen(ledger_fd, "rb")
                except BaseException:
                    os.close(ledger_fd)
                    raise
                opened.callback(ledger_stream.close)
                info = os.fstat(ledger_stream.fileno())
                identity = _file_revision(info)
                # A replacement can have the same length as the authenticated ledger.
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o400
                        or identity != authenticated_identity or identity != _named_ledger_identity(nav_fd)
                        or identity[2] != ledger[1]):
                    raise AgentBoxError("Review navigation checksum ledger changed after authentication")
            opened.pop_all()
            return nav_fd, ledger_stream, ledger[1], identity
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
        raise AgentBoxError("Cannot verify review navigation ledger for cleanup") from exc


def ledger_contains_page(nav_fd: int, ledger_stream: BinaryIO, ledger_size: int,
                         ledger_identity: tuple[int, ...], name: str) -> bool:
    """Check membership against the pinned ledger while scanning cleanup entries."""
    if not NAV_PAGE_PATTERN.fullmatch(name):
        return False
    try:
        return (_ledger_unchanged(nav_fd, ledger_stream, ledger_identity)
                and _lookup_checksum(ledger_stream, ledger_size, name) is not None
                and _ledger_unchanged(nav_fd, ledger_stream, ledger_identity))
    except (AgentBoxError, OSError):
        return False


def ledger_page_matches(nav_fd: int, ledger_stream: BinaryIO, ledger_size: int,
                        ledger_identity: tuple[int, ...], name: str) -> bool:
    """Check that a cleanup target still holds the bytes bound to its name."""
    if not NAV_PAGE_PATTERN.fullmatch(name):
        return False
    try:
        if not _ledger_unchanged(nav_fd, ledger_stream, ledger_identity):
            return False
        expected = _lookup_checksum(ledger_stream, ledger_size, name)
        if expected is None:
            return False
        with _open_regular(nav_fd, name) as (stream, size):
            revision = _file_revision(os.fstat(stream.fileno()))
            if size > NAV_PAGE_MAX_BYTES:
                return False
            data = stream.read(NAV_PAGE_MAX_BYTES + 1)
            return (len(data) == size and hashlib.sha256(data).hexdigest() == expected
                    and _ledger_unchanged(nav_fd, ledger_stream, ledger_identity)
                    and _file_revision(os.stat(name, dir_fd=nav_fd, follow_symlinks=False)) == revision)
    except (AgentBoxError, OSError):
        return False


def nav_inventory_delivered(text: str) -> bool:
    """Recognize inventory rows in a full index page or a numbered whole-line recovery slice."""
    in_content = None
    for line in text.encode("utf-8").split(b"\n"):
        physical, separator, content = line.partition(b"\t")
        numbered = bool(separator and physical.isdigit())
        if numbered:
            line = content
        if line.startswith(NAV_HEADER_PREFIX):
            if line != NAV_HEADER_PREFIX + b"index":
                return False
            in_content = False
        elif line == _CONTENT:
            in_content = True
        elif line.startswith(_END):
            break
        elif (in_content or (in_content is None and numbered)) and (
                _INVENTORY_ROW.match(line) or line.startswith(b"No changes in ")):
            return True
    return False


def nav_patch_line_numbers(text: str) -> set[int]:
    """Read diff line positions from complete pages or numbered scope-reader slices."""
    numbers = set()
    in_content = False
    numbered = False
    for line in text.encode("utf-8").split(b"\n"):
        physical, separator, content = line.partition(b"\t")
        if line.startswith(NAV_HEADER_PREFIX):
            if line != NAV_HEADER_PREFIX + b"patch":
                return set()
        elif separator and physical.isdigit() and content.startswith(NAV_HEADER_PREFIX):
            if content != NAV_HEADER_PREFIX + b"patch":
                return set()
            numbered = True
        elif line == _CONTENT or (physical.isdigit() and content == _CONTENT):
            in_content = True
            numbered = line != _CONTENT
        elif line.startswith(_END) or (physical.isdigit() and content.startswith(_END)):
            break
        elif in_content and not numbered and (match := _ROW.match(line)):
            numbers.add(int(match[1]))
        elif (numbered or not in_content) and (match := _SLICED_ROW.match(line)):
            numbers.add(int(match[1]))
    return numbers


def nav_patch_delivered(page_text: str, delivered_text: str, *, start: int = 1, offset: int = 0) -> bool:
    """Recognize complete changed rows in the authenticated page and its delivered slice."""
    try:
        header, rows, _ = _page_parts(page_text.encode("utf-8"), b"patch")
        state = _PATCH_STATE.fullmatch(header[-2])
    except (AgentBoxError, IndexError, ValueError):
        return False
    if state is None:
        return False
    in_hunk, has_text_hunks, continues_detail = (value == b"1" for value in state.groups())
    # A continued Git metadata line is outside a hunk and only counts in a patch without text hunks.
    detail = continues_detail and (in_hunk or not has_text_hunks)
    full_page = not offset and delivered_text == page_text
    delivered = set(delivered_text.encode("utf-8").split(b"\n"))
    for physical, row in enumerate(rows, len(header) + 3):
        match = _ROW.match(row)
        if not match:
            return False
        if match[2] in (None, b"0"):
            display = row[match.end():]
            in_hunk = _patch_in_hunk(display, in_hunk)
            detail = _patch_detail(display, in_hunk, include_metadata=not has_text_hunks)
        # Only the requested physical line can start at a nonzero offset.
        if offset > 0 and physical == start:
            continue
        if detail and (full_page or b"%d\t%s" % (physical, row) in delivered):
            return True
    return False


def _page_parts(data, kind):
    lines = data[:-1].split(b"\n")
    if lines[0] != NAV_HEADER_PREFIX + kind:
        raise AgentBoxError("Unexpected review navigation page kind")
    start = lines.index(_CONTENT)
    end = next((index for index, line in enumerate(lines) if line.startswith(_END)), -1)
    if start >= end or lines[end] != _end_page(len(lines)) or not lines[1].startswith(b"scope: "):
        raise AgentBoxError("Invalid review navigation page structure")
    return lines[1:start], lines[start + 1:end], lines[end + 1:]


def _patch_link(file, page, files, footer):
    if footer == [b"Next: " + _patch_name(file, page + 1).encode()]:
        return file, page + 1
    if file and file < files:
        ending = f"END OF FILE {file}/{files} (next file: {_patch_name(file + 1, 1)})".encode()
        if footer == [ending]:
            return file + 1, 1
    return None


def reconstruct_patch(nav_dir: Path) -> bytes:
    """Follow the patch chain, checking displayed positions before undoing escaping."""
    try:
        with _open_nav(nav_dir) as fd:
            return _reconstruct(fd)
    except (OSError, IndexError, ValueError) as exc:
        raise AgentBoxError("Cannot reconstruct review navigation patch") from exc


def _reconstruct(fd):
    header, rows, footer = _page_parts(_read_page(fd, NAV_ENTRY), b"index")
    scope = header[0]
    if header[1] == b"indexed: yes" and b"patch: f0001-p000001.txt" in header:
        file = 1
    elif header[1] == b"indexed: no" and any(line.startswith(b"patch: patch-000001.txt ") for line in header):
        file = 0
    elif (header[1] == b"indexed: no" and rows == [b"No changes in " + scope.removeprefix(b"scope: ")]
          and footer == [b"END OF INDEX"]):
        return b""
    else:
        raise AgentBoxError("Invalid review navigation entry")

    raw = bytearray()
    page = line = 1
    offset = files = 0
    encoding = None
    while True:
        header, rows, footer = _page_parts(_read_page(fd, _patch_name(file, page)), b"patch")
        if file and not files:
            match = re.fullmatch(rb"file: 1/([1-9][0-9]*)", header[1])
            if not match:
                raise AgentBoxError("Invalid review navigation file count")
            files = int(match[1])
        location = [scope, b"file: %d/%d" % (file, files)] if file else [scope]
        if encoding is None:
            encoding = header[len(location)]
        if encoding not in (b"encoding: utf-8", b"encoding: escaped-utf-8"):
            raise AgentBoxError("Invalid review navigation encoding")
        first = line
        if not rows:
            raise AgentBoxError("Empty review navigation patch page")
        for row in rows:
            match = _ROW.match(row)
            if (not match or int(match[1]) != line
                    or (match[2] is None and offset) or (match[2] is not None and int(match[2]) != offset)
                    or (match[2] is not None and not offset and not match[3])):
                raise AgentBoxError("Non-consecutive review navigation patch position")
            display = row[match.end():]
            if match[2] is not None and not display:
                raise AgentBoxError("Empty review navigation patch fragment")
            raw.extend(unescape_bytes(display) if encoding == b"encoding: escaped-utf-8" else display)
            if match[3]:
                offset += len(display)
            else:
                offset = 0
                raw.extend(b"\n")
                line += 1
        last = line if offset else line - 1
        state = header[-2]
        if (not _PATCH_STATE.fullmatch(state)
                or header != location + [encoding, state, b"page: %d (lines %d..%d)" % (page, first, last)]):
            raise AgentBoxError("Review navigation patch page range mismatch")
        following = _patch_link(file, page, files, footer)
        if following is not None and (not offset or following[0] == file):
            file, page = following
            continue
        if (offset or file != files or footer not in ([b"END OF PATCH"], [b"END OF PATCH", _NO_LF])):
            raise AgentBoxError("Invalid review navigation patch continuation")
        if footer[-1] == _NO_LF:
            raw.pop()
        return bytes(raw)
