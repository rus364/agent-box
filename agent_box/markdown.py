"""Markdown boundaries shared by reports, tracker claims and notifications."""
import re


def _destination(depth):
    # Each alternative consumes a distinct first character. Bound nesting
    # without backtracking over alternative ways to group a URL.
    atom = r"\\\S|[^\\()\s]"
    items = atom
    for _ in range(depth):
        items = atom + r"|\((?:" + items + r")*\)"
    return r"(?:" + items + r")+"


# Only exempt an unambiguous inline link from reference and severity checks.
# An incomplete destination can leave the caption as a shortcut reference.
INLINE_TARGET = re.compile(r"""
    \]\([ \t]*
    (?:
        (?: <(?:\\.|[^<>\\\r\n])*> | (?!<)""" + _destination(32) + r""" )
        (?:[ \t]+(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|\((?:\\.|[^()\\\r\n])*\)))?
        [ \t]*
    )?\)
""", re.X)


# CommonMark opening tags allow quoted values containing greater-than signs.
OPEN_TAG_END = r"""(?:\s+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?>"""
BLOCK_TAG_NAME = (
    r"(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|"
    r"dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|hr|"
    r"html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|pre|script|"
    r"search|section|style|summary|table|tbody|td|textarea|tfoot|th|thead|title|tr|track|ul)")


def escaped(line, index):
    start = index
    while start and line[start - 1] == "\\":
        start -= 1
    return (index - start) % 2 == 1


def fence_marker(text):
    match = re.match(r"(`{3,}|~{3,})", text)
    if match and (match[1][0] == "~" or "`" not in text[match.end():]):
        return match[1]


def thematic_break(text):
    return re.fullmatch(r"([-*_])(?: *\1){2,}", text.rstrip(" \r\n"))


LIST_MARKER = re.compile(r"(?:[-+*]|(?P<number>[0-9]{1,9})[.)])(?P<space> +|(?=\r?\n?$))")
_LITERAL = re.compile(r"`+|<!--|<!\[cdata\[|<\?|<(pre|code|blockquote|script|style|textarea)(?=[\s>]|$)")
_NON_BREAK = re.compile(r"[\v\f\x1c-\x1e\x85\u2028\u2029]")
_END = {"<!--": "-->", "<![cdata[": "]]>", "<?": "?>"}


def standalone_controls(text, *patterns, sync=False):
    """Reject ambiguous report controls instead of promoting examples to decisions.

    Count every attempted marker separately in the caller. This scan only
    checks its context, including delimiters that redaction might remove.
    """
    # splitlines also splits on characters that Markdown treats as text.
    if _NON_BREAK.search(text):
        return False
    fence = end = None
    columns = [0]
    paragraph = empty_item = False
    quoted = ambiguous = False
    indented = padded = False
    ticks = 0
    for line in text.splitlines():
        expanded = line.removeprefix("\ufeff").expandtabs(4)
        body = expanded.lstrip(" ")
        indent = len(expanded) - len(body)
        if empty_item and not body:
            columns.pop()
        empty_item = False
        continuing, paragraph = paragraph, False
        if not body:
            quoted = False
            ticks = 0
            continue
        # A dedent ends a list's fenced block implicitly. The same line
        # can open another fence in the parent, even with identical marks.
        if indent < columns[-1]:
            while indent < columns[-1]:
                columns.pop()
            fence = end = None
            if not continuing:
                ticks = 0
            continuing = False
        if padded and indent >= 4:
            return False
        padded = False
        if any(pattern.match(line) for pattern in patterns):
            if fence or end or quoted or ambiguous or ticks or body.startswith(">"):
                return False
            if indent >= 4:
                # A single tab-padded Sync line is allowed. Adjacent
                # indented text, even across blanks, makes it an example.
                if not sync or indented or not line.lstrip(" ").startswith("\t"):
                    return False
                padded = True
        indented = indent >= 4
        if fence:
            if indent < columns[-1] + 4 and body.startswith(fence) and not body.rstrip(" ").strip(fence[0]):
                fence = None
            continue
        if not end:
            if thematic_break(body):
                continue
            offset = 0
            while indent + offset < columns[-1] + 4 and (bullet := LIST_MARKER.match(body, offset)):
                empty = bullet.end() == len(body)
                if continuing and (empty or bullet["number"] and int(bullet["number"]) != 1):
                    # A numbered example other than 1 cannot interrupt a
                    # paragraph. Never infer a decision from its delimiters.
                    ambiguous |= "~~~" in body or "```" in body
                    break
                empty_item, continuing = empty, False
                padding = len(bullet["space"])
                columns.append(indent + bullet.start("space") + (padding if not empty and padding <= 4 else 1))
                offset = bullet.end()
            if indent + offset >= columns[-1] + 4:
                continue
            if body.startswith(">", offset):
                quoted = True
                continue
            fence = fence_marker(body[offset:])
            if fence:
                quoted = False
                ticks = 0
                continue
            paragraph = not empty_item and not re.match(r"#{1,6}(?: |$)", body[offset:])
        # Comments and raw HTML can begin mid-line. Inside literal text
        # only its own closing delimiter counts.
        lower = body.lower()
        pos = 0
        while pos < len(lower):
            if end:
                close = lower.find(end, pos)
                if close < 0:
                    break
                pos = close + len(end)
                end = None
            elif token := _LITERAL.search(lower, pos):
                pos = token.end()
                if token[0].startswith("`"):
                    if not ticks and not escaped(lower, token.start()):
                        ticks = len(token[0])
                    elif ticks == len(token[0]):
                        ticks = 0
                elif not ticks:
                    end = _END.get(token[0], f"</{token[1]}>")
            else:
                break
    return True


def link_targets(text):
    """Destinations and titles can contain literal backticks and angle brackets."""
    # Locate the suffix independently of nested or escaped caption brackets.
    # Flatten soft breaks for this scan only, keeping all offsets unchanged.
    first = text.find("[")
    if first >= 0:
        for match in INLINE_TARGET.finditer(text.replace("\n", " "), first + 1):
            if not escaped(text, match.start()):
                yield match.span()


def code_spans(text):
    """Keep code spans line-local even when a link title wraps across lines."""
    if "`" not in text:
        return
    targets = link_targets(text)
    target = next(targets, None)

    def literal(position):
        nonlocal target
        while target and target[1] <= position:
            target = next(targets, None)
        return target and target[0] <= position

    for line in re.finditer(r"[^\n]+", text):
        for start, end in _line_spans(line[0], line.start(), literal):
            yield line.start() + start, line.start() + end


def _line_spans(line, offset, literal):
    """Pair equal backtick runs without rescanning the suffix for unmatched openers."""
    last = {len(run[0]): run.start() for run in re.finditer(r"`+", line)}
    runs = re.finditer(r"`+", line)
    for opener in runs:
        width = len(opener[0])
        if literal(offset + opener.start()):
            continue
        if last[width] == opener.start() or escaped(line, opener.start()):
            continue
        # Inside a code span backslashes are literal, including before the closer.
        for closer in runs:
            if len(closer[0]) == width:
                yield opener.start(), closer.end()
                break
