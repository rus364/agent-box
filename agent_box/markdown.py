"""Line-local Markdown boundaries shared by reports, tracker claims and notifications."""
import re


# Only exempt an unambiguous inline link from reference and severity checks.
# An incomplete destination can leave the caption as a shortcut reference.
INLINE_TARGET = re.compile(r"""
    \]\([ \t]*
    (?:
        (?: <(?:\\.|[^<>\\\r\n])*> | (?!<)(?:\\\S|[^\\()\s]|\((?:\\\S|[^\\()\s])*\))+ )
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


def code_spans(line):
    """Pair equal backtick runs without rescanning the suffix for unmatched openers."""
    if "`" not in line:
        return
    last = {len(run[0]): run.start() for run in re.finditer(r"`+", line)}
    runs = re.finditer(r"`+", line)
    for opener in runs:
        width = len(opener[0])
        if last[width] == opener.start() or escaped(line, opener.start()):
            continue
        # Inside a code span backslashes are literal, including before the closer.
        for closer in runs:
            if len(closer[0]) == width:
                yield opener.start(), closer.end()
                break
