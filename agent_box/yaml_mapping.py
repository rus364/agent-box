"""Read selected single-line scalars from a YAML block mapping without guessing ambiguous keys."""
from dataclasses import dataclass
import json
import re


_PAIR = re.compile(
    r"""^ *(?:("(?:[^"\\]|\\.)*"|'(?:[^']|'')*')[ \t]*:[ \t]*(.*)|([^\s][^\n]*?):(?:[ \t]+(.*))?)$"""
)


@dataclass
class Field:
    key: str
    value: str
    start: int
    end: int
    indent: int


class UnsupportedMapping(ValueError):
    """Expose a location only. Parser input and exceptions may include credentials."""

    def __init__(self, line: int):
        self.line = line
        super().__init__(f"Unsupported YAML mapping at line {line + 1}")


def single_inline_field(parent: Field, key: str) -> Field:
    """Recognize one flow entry without folding a duplicate or a second field into its value."""
    name = re.escape(key)
    match = re.fullmatch(
        rf"""\s*\{{\s*(?:{name}\s*:\s+|(?:"{name}"|'{name}')\s*:\s*)"""
        r"""("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[A-Za-z0-9_./+=-]+)\s*,?\s*\}\s*(?:#.*)?""", parent.value)
    if not match or parent.end != parent.start + 1:
        raise UnsupportedMapping(parent.start)
    return Field(key, match[1], parent.start, parent.end, parent.indent)


def _scalar(text: str, line: int) -> str:
    text = text.strip()
    if text.startswith('"'):
        try:
            value, end = json.JSONDecoder().raw_decode(text)
        except ValueError:
            raise UnsupportedMapping(line) from None
        if not isinstance(value, str) or text[end:].strip()[:1] not in ("", "#"):
            raise UnsupportedMapping(line)
        return value
    if text.startswith("'"):
        match = re.fullmatch(r"'((?:[^']|'')*)'[ \t]*(?:#.*)?", text)
        if not match:
            raise UnsupportedMapping(line)
        return match[1].replace("''", "'")
    text = re.split(r"\s#", text, maxsplit=1)[0].rstrip()
    if text.startswith("#"):
        return ""
    if text[:1] in tuple("|>&*!{[?%@`") or re.search(r":\s|[\x00-\x1f]", text):
        raise UnsupportedMapping(line)
    return text


def flow_keys(text: str) -> set[str]:
    """Collect outer flow keys only. A quoted comma or nested mapping cannot start an entry."""
    tokens = re.finditer(r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|\#[^\n]*|[{}\[\],:]|[^\s{}\[\],:]+""", text)
    stack, names = [], set()
    key = None
    for token in tokens:
        value = token[0]
        if value.startswith("#"):
            continue
        if value in ("{", "["):
            stack.append("}" if value == "{" else "]")
            if len(stack) == 1:
                key = ""
        elif value in ("}", "]"):
            if not stack or stack.pop() != value:
                raise ValueError
            if not stack:
                return names
        elif len(stack) == 1:
            if value == ",":
                key = ""
            elif value == ":" and key:
                names.add(_scalar(key, 0))
                key = None
            elif key == "":
                key = value
            else:
                key = None
    raise ValueError


def fields(lines: list[str], start: int, end: int, indent: int) -> list[Field]:
    """Index one block mapping; opaque unselected values keep their original lines.

    Reject ambiguous keys and merges. Nested mappings need no interpretation
    until the caller selects the field.
    """
    fields, keys = [], set()
    for index in range(start, end):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        column = len(line) - len(line.lstrip())
        if "\t" in line[:column] or column < indent:
            raise UnsupportedMapping(index)
        # The dash can supply the indentation for a sequence value.
        if column > indent or re.match(r"-(?:[ \t]|$)", line[column:]):
            if not fields:
                raise UnsupportedMapping(index)
            continue
        pair = _PAIR.fullmatch(line)
        if not pair:
            raise UnsupportedMapping(index)
        quoted_key, quoted_value, plain_key, plain_value = pair.groups()
        key = _scalar(quoted_key or plain_key, index)
        if not key or key == "<<" or key in keys or "\ufeff" in key:
            raise UnsupportedMapping(index)
        keys.add(key)
        if fields:
            fields[-1].end = index
        fields.append(Field(key, quoted_value or plain_value or "", index, end, indent))
    return fields


def scalar_value(lines: list[str], field: Field) -> str:
    if any(line.strip() and not line.lstrip().startswith("#")
           for line in lines[field.start + 1:field.end]):
        raise UnsupportedMapping(field.start)
    return _scalar(field.value, field.start)
