"""Line-local Markdown boundaries shared by reports, tracker claims and notifications."""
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
