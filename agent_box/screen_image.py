"""Render the visible tmux grid without a display server or installed fonts."""
from __future__ import annotations

from base64 import b64decode
from functools import cache, lru_cache
from itertools import product
import re
import struct
from typing import NamedTuple
import unicodedata
import zlib

from .screen_font import DATA, HEIGHT, WIDTH


# Remove whole control strings before splitting lines. Link targets and other
# terminal metadata must stay out of images and text captures.
_CONTROL_STRING = re.compile(r"(?:\x1b[P\]X^_]|[\x90\x98\x9d-\x9f]).*?(?:\x07|\x1b\\|\x9c|\Z)", re.DOTALL)
_ESCAPE = re.compile(r"(?:\x1b\[|\x9b)(?:([0-9;:]*)m|[0-?]*[ -/]*[@-~]?)|\x1b[ -/]*[0-~]?")

# The first sixteen slots are terminal theme colors. The cube and gray ramp
# have fixed xterm indices, including a separate black at index 16.
_PALETTE = (
    tuple(bytes.fromhex(rgb) for rgb in (
        "000000", "cd3131", "0dbc79", "e5e510", "2472c8", "bc3fbc", "11a8cd", "e5e5e5",
        "666666", "f14c4c", "23d18b", "f5f543", "3b8eea", "d670d6", "29b8db", "ffffff",
    ))
    + tuple(bytes(rgb) for rgb in product((0, 95, 135, 175, 215, 255), repeat=3))
    + tuple(bytes([gray]) * 3 for gray in range(8, 239, 10))
)


class _Style(NamedTuple):
    fg: bytes = _PALETTE[7]
    bg: bytes = bytes.fromhex("17191e")
    bold: bool = False
    dim: bool = False
    underline: bool = False
    reverse: bool = False
    # Concealed text (SGR 8) keeps its cells but must never reach Telegram.
    hidden: bool = False


_DEFAULT = _Style()


def _decode(raw):
    # Composing a decomposed é or й reaches the font's precomposed glyph; marks take no cell either way.
    return unicodedata.normalize("NFC", _CONTROL_STRING.sub("", raw.decode("utf-8", errors="replace")))


def styled_lines(raw, limit=-1):
    """Yield each line's printable characters with the style tmux applied to them."""
    style = _DEFAULT
    for line in _decode(raw).split("\n", limit):
        cells = []
        # tmux can carry attributes across line breaks.
        for index, part in enumerate(_ESCAPE.split(line)):
            if index % 2:
                if part is not None:
                    style = _sgr(style, part)
                continue
            cells.extend((char, style) for char in part if unicodedata.category(char) not in {"Cc", "Cf"})
        yield cells


def visible_text(raw: bytes) -> str:
    # Image capture keeps trailing blanks for their background; text does not need them.
    return "\n".join("".join(" " if style.hidden else char for char, style in cells
                             if not unicodedata.category(char).startswith("C")).rstrip()
                     for cells in styled_lines(raw))


def _extended_color(parts):
    mode = next(parts, None)
    if mode not in ("2", "5"):
        return None
    values = [next(parts, "") for _ in range(3 if mode == "2" else 1)]
    if not all(len(value) <= 3 and value.isdecimal() and int(value) <= 255 for value in values):
        return None
    return bytes(map(int, values)) if mode == "2" else _PALETTE[int(values[0])]


def _sgr(style, params):
    parts = iter(params.split(";"))
    for part in parts:
        number, colon, sub = part.partition(":")
        if len(number) > 3:
            continue
        code = int(number or 0)
        if code == 0:
            style = _DEFAULT
        elif code == 1:
            style = style._replace(bold=True)
        elif code == 2:
            style = style._replace(dim=True)
        elif code == 22:
            style = style._replace(bold=False, dim=False)
        elif code in (4, 24):
            style = style._replace(underline=code == 4 and sub != "0")
        elif code in (7, 27):
            style = style._replace(reverse=code == 7)
        elif code in (8, 28):
            style = style._replace(hidden=code == 8)
        elif code in (39, 49):
            style = style._replace(fg=_DEFAULT.fg) if code == 39 else style._replace(bg=_DEFAULT.bg)
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style = style._replace(fg=_PALETTE[code % 10 + (8 if code >= 90 else 0)])
        elif 40 <= code <= 47 or 100 <= code <= 107:
            style = style._replace(bg=_PALETTE[code % 10 + (8 if code >= 100 else 0)])
        elif code in (38, 48, 58):
            # Consume underline colors too. Their components aren't SGR flags.
            color = _extended_color(iter(sub.replace("::", ":").split(":")) if colon else parts)
            if color is not None and code != 58:
                style = style._replace(fg=color) if code == 38 else style._replace(bg=color)
    return style


def _rows(raw, cols, rows):
    lines = styled_lines(raw, rows)
    for _ in range(rows):
        cells = []
        for char, style in next(lines, ()):
            if len(cells) == cols:
                break
            if unicodedata.category(char) in {"Mn", "Mc", "Me"}:
                continue
            cells.append((" " if style.hidden else char, style))
            if len(cells) < cols and unicodedata.east_asian_width(char) in ("W", "F"):
                cells.append((" ", style))
        cells.extend([(" ", _DEFAULT)] * (cols - len(cells)))
        yield cells


@cache
def _font():
    records = struct.iter_unpack(f">3s{HEIGHT}H", zlib.decompress(b64decode(DATA)))
    return {chr(int.from_bytes(point, "big")): tuple(rows) for point, *rows in records}


_FALLBACK = (0, 0, 0x0FE) + (0x082,) * (HEIGHT - 6) + (0x0FE, 0, 0)
# Claude Code and Codex draw these outside the font's ranges; a close shape reads better than a box.
_ALIASES = {"\u276f": "\u203a", "\u23fa": "\u25cf", "\u2b24": "\u25cf", "\u23f5": "\u25b6",
            "\u23f8": "\u2016", "\u23f9": "\u25a0", "\u26a0": "\u25b3"}


@cache
def _mask(bits):
    # Map the 512 possible scanlines to indices into a pair of RGB triples.
    return b"".join(b"\3\4\5" if bits & (1 << x) else b"\0\1\2" for x in reversed(range(WIDTH)))


def _tile(char, style):
    fg, bg = style.fg, style.bg
    if style.dim:
        fg = bytes((f + b) // 2 for f, b in zip(fg, bg))
    if style.reverse:
        fg, bg = bg, fg
    colors = (bg + fg).ljust(256, b"\0")
    lines = []
    glyph = _font().get(char) or _font().get(_ALIASES.get(char, ""), _FALLBACK)
    for y, bits in enumerate(glyph):
        if style.bold:
            bits |= bits >> 1
        if style.underline and y == HEIGHT - 2:
            bits = (1 << WIDTH) - 1
        lines.append(_mask(bits).translate(colors))
    return lines


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def render(raw: bytes, cols: int, rows: int) -> bytes:
    """Stream one terminal row at a time to bound memory even on large panes."""
    if cols <= 0 or rows <= 0:
        raise ValueError("Empty pane")
    header = struct.pack(">IIBBBBB", WIDTH * cols, HEIGHT * rows, 8, 2, 0, 0, 0)
    # Keep colored tiles local to this request and bound the cost of truecolor.
    tile = lru_cache(maxsize=2048)(_tile)
    encoder = zlib.compressobj(level=3)
    pixels = bytearray()
    for row in _rows(raw, cols, rows):
        tiles = [tile(char, style) for char, style in row]
        scanlines = b"".join(b"\0" + b"".join(line) for line in zip(*tiles))
        pixels.extend(encoder.compress(scanlines))
    pixels.extend(encoder.flush())
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header)
            + _chunk(b"IDAT", bytes(pixels)) + _chunk(b"IEND", b""))
