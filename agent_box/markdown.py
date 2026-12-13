"""Line-local Markdown boundaries shared by review reports and notifications."""
import re


# CommonMark opening tags allow quoted values containing greater-than signs.
OPEN_TAG_END = r"""(?:\s+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?>"""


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
