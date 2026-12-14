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
_BLOCK_TAG = re.compile(r"</?" + BLOCK_TAG_NAME + r"(?:\s|/?>|$)", re.I | re.ASCII)
_TAG_LINE = re.compile(
    r"(?:</[a-zA-Z][a-zA-Z0-9-]*\s*>|<[a-zA-Z][a-zA-Z0-9-]*" + OPEN_TAG_END + r")[ \f]*$", re.ASCII)
_HTML_BLOCKS = (
    (re.compile(r"<(?:script|pre|style|textarea)(?:\s|>|$)", re.I | re.ASCII),
     re.compile(r"</(?:script|pre|style|textarea)>", re.I | re.ASCII)),
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<\?"), re.compile(r"\?>")),
    (re.compile(r"<![a-zA-Z]"), re.compile(">")),
    (re.compile(r"<!\[CDATA\["), re.compile(r"\]\]>")),
)
_BLANK = re.compile(r"^ *$")


def list_content_column(marker, empty):
    """An empty item or indented code uses just one column after the marker."""
    padding = len(marker["space"])
    return marker.start("space") + (padding if not empty and padding <= 4 else 1)


def html_end(text, paragraph):
    """Raw blocks use terminators, other HTML blocks run to the next blank line."""
    if text.startswith("<"):
        for start, end in _HTML_BLOCKS:
            if start.match(text):
                return end
        # A complete inline tag alone cannot interrupt a paragraph.
        if _BLOCK_TAG.match(text) or (not paragraph and _TAG_LINE.match(text)):
            return _BLANK


def interrupts(text, *, paragraph=True):
    return (LIST_MARKER.match(text) or fence_marker(text) or thematic_break(text)
            or re.match(r"#{1,6}(?: |$)|>", text) or html_end(text, paragraph))


def table_line(active, header, text):
    """Inside one container, GFM rows need no pipes once the columns match."""
    if not text:
        return False
    if active:
        return not interrupts(text, paragraph=False)
    # A setext underline or list takes precedence over alignment cells.
    if (not header or header.rstrip(" ") == "|" or text[0] not in "|:-"
            or LIST_MARKER.match(text) or re.fullmatch(r"-+ *", text)):
        return False
    cells = text.rstrip(" ").removeprefix("|").removesuffix("|").split("|")
    if not all(re.fullmatch(r" *:?-+:? *", cell) for cell in cells):
        return False
    columns = header.replace("\\|", "x").rstrip(" ").removeprefix("|").removesuffix("|")
    return len(cells) == columns.count("|") + 1


def quoted_block(text, previous=None):
    """Return lazy paragraph prefixes, any fence, and whether new content starts here."""
    pos = 0
    run = None
    prefixes = []
    while text.startswith(">", pos):
        run = None
        pos += 1
        spaces = 0
        while text.startswith(" ", pos + spaces):
            spaces += 1
        if spaces > 4:
            return None, None, False
        base = pos + min(spaces, 1)
        pos += spaces
        width = 0
        new_item = False
        while bullet := LIST_MARKER.match(text, pos):
            # Only the final run of like markers can form a thematic
            # break. Scanning each suffix makes nested lists quadratic.
            if run is None or text[run] != text[pos]:
                run = pos
            if len(bullet["space"]) > 4:
                return None, None, False
            if not width:
                new_item = not bullet["number"] or int(bullet["number"]) == 1
            pos = bullet.end()
            width = pos - base
        prefixes.append(width)
    if run is not None and thematic_break(text[run:]):
        return None, None, False
    text = text[pos:]
    if marker := fence_marker(text):
        return None, (marker, prefixes), False
    if not text or interrupts(text, paragraph=False):
        return None, None, False
    if previous and len(previous) == len(prefixes):
        # A sibling list item can resume numbering at any value. Lazy
        # text keeps the list column even without an explicit marker.
        sibling = width and previous[-1] and spaces - 1 < previous[-1]
        if not (new_item or sibling):
            return previous, None, False
    return prefixes, None, True


_QUOTE = re.compile(r" {0,3}> ?")


def quoted_fence_line(text, fence):
    """Return whether this line belongs to the example and the fence still open after it."""
    delimiter, prefixes = fence
    pos = 0
    for width in prefixes:
        marker = _QUOTE.match(text, pos)
        if not marker:
            return False, None
        pos = marker.end()
        if width and not text.startswith(" " * width, pos):
            return (False, None) if text[pos:].strip() else (True, fence)
        pos += width
    content = text[pos:]
    closing = content.lstrip(" ")
    if (len(content) - len(closing) < 4 and closing.startswith(delimiter)
            and not closing.rstrip(" ").strip(delimiter[0])):
        return True, None
    return True, fence


REFERENCE = re.compile(r"\[((?:\\.|[^\[\]\\]){1,999})\]")
DEFINITION = re.compile(
    r"^(?:[ \t>]|(?:[-+*]|[0-9]{1,9}[.)])[ \t])*" + REFERENCE.pattern +
    r":[ \t]*(?:\n[ \t>]*)?(?:<(?:\\.|[^<>\\\n])*>|(?!<)\S+)"
    r"""(?:(?:[ \t]+|[ \t]*\n[ \t>]*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?[ \t]*$""", re.M)


_LITERAL = re.compile(r"`+|<!--|<!\[cdata\[|<!(?=[a-z])|<\?|</([a-z][a-z0-9-]*)\s*>|<([a-z][a-z0-9-]*)(?=[\s/>]|$)")
_TAG_DELIMITER = re.compile(r"""['">]""")
_ATTRIBUTE = re.compile(r"""([^\s=/>]+)(?:\s*=\s*[^\s>]*)?""")
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_QUOTES = {"blockquote", "q", "pre", "code", "samp", "kbd", "details", "template", "dialog", "noscript",
           "head", "table"}
_PRESENTATION = {"hidden", "inert", "aria-hidden", "style"}
_NON_BREAK = re.compile(r"[\v\f\x1c-\x1e\x85\u2028\u2029]")
_END = {"<!--": "-->", "<![cdata[": "]]>", "<?": "?>", "<!": ">"}
_TICKS = re.compile(r"`+")


def _paragraph_break(body, dedent=False):
    bullet = LIST_MARKER.match(body)
    return (thematic_break(body) or fence_marker(body) or html_end(body, True)
            or re.match(r"#{1,6}(?: |$)|>|(?:=+|-+) *$", body)
            or bullet and (dedent or bullet.end() < len(body)
                           and (not bullet["number"] or int(bullet["number"]) == 1)))


def _tick_block(lines, start, column):
    """Index the last possible closer of each width once per paragraph."""
    last = {}
    stop = start
    while stop < len(lines):
        line = lines[stop].removeprefix("\ufeff").expandtabs(4)
        body = line.lstrip(" ")
        if not body:
            break
        indent = len(line) - len(body)
        if stop > start and indent < column + 4 and _paragraph_break(body, indent < column):
            break
        for run in _TICKS.finditer(body.lower()):
            last[len(run[0])] = (stop, run.start())
        stop += 1
        if stop == start + 1 and re.match(r"#{1,6}(?: |$)", line[max(indent, column):]):
            break
    return stop, last


class _ReportLiterals:
    """Track nested quotations separately from raw text with a single terminator."""

    def __init__(self, lines):
        self.lines = lines
        self.stop = 0
        self.quotes = []
        self.end = None
        self.tag = None
        self.ticks = 0

    def feed(self, line, index, column, *, raw=False):
        # A closing tag in a comment, attribute or code span is literal.
        # Scan each segment once, including attributes split over lines.
        text = line.lower()
        pos = 0
        if self.tag:
            self.attrs.append(" ")
        while pos < len(text):
            if self.end:
                close = text.find(self.end, pos)
                if close < 0:
                    break
                pos = close + len(self.end)
                self.end = None
            elif self.tag:
                token = _TAG_DELIMITER.search(text, pos)
                if not token:
                    self.attrs.append(text[pos:])
                    break
                self.attrs.append(text[pos:token.start()])
                pos = token.end()
                if token[0] == ">":
                    # Do not infer visibility from CSS or attribute values.
                    # Even hidden="false" hides its contents in HTML.
                    styled = any(m[1] in _PRESENTATION for m in _ATTRIBUTE.finditer("".join(self.attrs)))
                    if self.tag in ("script", "style", "textarea", "title", "iframe"):
                        self.end = f"</{self.tag}>"
                    elif self.tag not in _VOID and (styled or self.tag in _QUOTES
                                                    or self.quotes and self.tag == self.quotes[-1]):
                        self.quotes.append(self.tag)
                    self.tag = None
                else:
                    self.attrs.append('""')
                    self.end = token[0]
            elif token := _LITERAL.search(text, pos):
                pos = token.end()
                if token[0].startswith("`"):
                    if raw:
                        continue
                    width = len(token[0])
                    if not self.ticks:
                        # In prose one escape consumes only the first tick.
                        # Inside a code span even a backslash is literal.
                        width -= int(escaped(text, token.start()))
                        if index >= self.stop:
                            self.stop, self.last = _tick_block(self.lines, index, column)
                        if self.last.get(width, (-1, -1)) > (index, token.start()):
                            self.ticks = width
                    elif self.ticks == width:
                        self.ticks = 0
                elif not raw and (self.ticks or escaped(text, token.start())):
                    continue
                elif closing := token[1]:
                    if self.quotes and closing == self.quotes[-1]:
                        self.quotes.pop()
                elif opening := token[2]:
                    self.tag = opening
                    self.attrs = []
                else:
                    self.end = _END[token[0]]
            else:
                break


def _report_links(text, patterns, filtered):
    """A title or image description can contain both a control and literal markup."""
    if "[" not in text:
        return text
    parts = []
    cursor = 0
    for start, stop in link_targets(text, definitions=True, filtered=filtered):
        if stop <= cursor:
            continue
        start = max(start, cursor)
        target = text[start:stop]
        if "\n" in target and any(p.match(line) for line in target.split("\n")[1:] for p in patterns):
            return None
        # A closing HTML tag or backtick in a title cannot change the
        # surrounding block. Keep line boundaries and offsets intact.
        parts.extend((text[cursor:start], target.translate(_LINK_LITERAL)))
        cursor = stop
    return "".join([*parts, text[cursor:]]) if parts else text


_LINK_LITERAL = str.maketrans("<>`", "xxx")


def standalone_controls(text, *patterns, sync=False):
    return report_fences(text, *patterns, sync=sync) is not None


def report_fences(text, *patterns, sync=False):
    """Reject ambiguous report controls instead of promoting examples to decisions.

    Return None on ambiguity. Only paired fences with the same boundaries
    in every interpretation can contain unambiguous diagnostic evidence.
    """
    # splitlines also splits on characters that Markdown treats as text.
    if _NON_BREAK.search(text):
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Renderers may leave an image with a filtered URI as ordinary
    # text. Never let that difference hide an opening or closing tag.
    inline = _report_links(text, patterns, False)
    variants = [(inline, False)]
    if "![" in text and _FILTERED_IMAGE.search(text):
        variants.append((_report_links(text, patterns, True), False))
    # A raw HTML block can also contain Markdown-looking examples. Check
    # the HTML interpretation without losing the example check above.
    if "<" in text:
        variants.append((inline, True))
    common = None
    for rendered, raw in variants:
        fences = set()
        if rendered is None or not _report_controls(text, rendered, patterns, sync, fences, raw=raw):
            return None
        common = fences if common is None else common & fences
    return dict(common)


def _raw_fence_ends(lines, start):
    """Only a paired example inside a raw block can quote an HTML delimiter."""
    last = {}
    for i in range(start + 1, len(lines)):
        body = lines[i].strip(" \t")
        if not body:
            break
        if body.startswith(("```", "~~~")) and not body.strip(body[0]):
            last[body[0]] = i
    return last


def _report_controls(source, text, patterns, sync, fences, *, raw=False):
    fence = quote_fence = None
    lines = text.splitlines()
    original = source.splitlines() if text is not source else lines
    literals = _ReportLiterals(lines)
    columns = [0]
    paragraph = empty_item = False
    quoted = quote_line = False
    raw_html = None
    raw_fences = None
    table = control = False
    header = ""
    indented = padded = False
    for index, line in enumerate(lines):
        expanded = line.removeprefix("\ufeff").expandtabs(4)
        body = expanded.lstrip(" ")
        original_body = (body if original is lines or original[index] == line else
                         original[index].removeprefix("\ufeff").expandtabs(4).lstrip(" "))
        indent = len(expanded) - len(body)
        if empty_item and not body:
            columns.pop()
        empty_item = False
        continuing, paragraph = paragraph, False
        previous_quote, quote_line = quote_line, False
        previous_header, header = header, ""
        previous_control, control = control, any(pattern.match(line) for pattern in patterns)
        if not body:
            quoted = table = False
            if raw_html is _BLANK:
                raw_html = None
                raw_fences = None
                # Literal backticks in raw HTML cannot start a Markdown
                # fence that outlives the surrounding block.
                fence = None
            quote_fence = None
            literals.ticks = 0
            continue
        continuation = indent >= columns[-1] + 4 and (continuing or quoted)
        if quoted and not continuation and interrupts(body, paragraph=False):
            quoted = continuing = False
        # A dedent ends a list's fenced block implicitly. The same line
        # can open another fence in the parent, even with identical marks.
        if indent < columns[-1] and (not continuing or interrupts(body, paragraph=False)):
            while indent < columns[-1]:
                columns.pop()
            fence = quote_fence = None
            if not continuing:
                literals.ticks = 0
            continuing = table = False
        if padded and indent >= 4:
            return False
        padded = False
        literal_block = raw_html is not None and raw_html is not _BLANK
        was_table = table
        table = columns[-1] <= indent < columns[-1] + 4 and table_line(table, previous_header, original_body)
        if table and not was_table and previous_control:
            # The delimiter retroactively turns the previous line into a header.
            return False
        if control:
            if (table or fence or quoted or literal_block or body.startswith(">")
                    or literals.quotes or literals.end or literals.tag or literals.ticks):
                return False
            if indent >= 4:
                # A single tab-padded Sync line is allowed. Adjacent
                # indented text, even across blanks, makes it an example.
                if not sync or indented or not line.lstrip(" ").startswith("\t"):
                    return False
                padded = True
        indented = indent >= 4
        if quote_fence:
            inside, quote_fence = quoted_fence_line(expanded[columns[-1]:], quote_fence)
            if inside:
                quote_line = True
                continue
        if fence:
            marker, opening = fence
            if indent < columns[-1] + 4 and body.startswith(marker) and not body.rstrip(" ").strip(marker[0]):
                fences.add((opening, index))
                fence = None
            continue
        offset = 0
        if table:
            literals.ticks = 0
        elif continuation and not literal_block and not (raw and raw_html):
            # Indented code cannot interrupt prose. Keep scanning inline
            # literals even when the text resembles a heading or fence.
            paragraph = True
        elif not (literal_block or raw and raw_html or literals.end or literals.tag):
            # A list, fence or quotation inside a raw block cannot
            # interrupt the search for its HTML terminator.
            if thematic_break(body) or continuing and re.fullmatch(r"(?:=+|-+) *", body):
                continue
            while indent + offset < columns[-1] + 4 and (bullet := LIST_MARKER.match(body, offset)):
                empty = bullet.end() == len(body)
                # A standalone verdict separates the following findings from
                # prose. A finding's own paragraph still owns its continuations.
                after_verdict = control and previous_control and len(columns) == 1
                if continuing and not after_verdict and (empty or bullet["number"] and int(bullet["number"]) != 1):
                    # A non-interrupting marker belongs to the paragraph.
                    # Its backticks use the same inline rules as prose.
                    if control:
                        return False
                    break
                empty_item, continuing = empty, False
                columns.append(indent + list_content_column(bullet, empty))
                offset = bullet.end()
            # Indentation stays literal until the HTML block terminates,
            # even after a heading-like line inside it.
            if (indent + offset >= columns[-1] + 4 and not raw_html
                    and not (previous_quote and body.startswith(">", offset))):
                if control and offset:
                    # Five spaces after a bullet introduce indented code.
                    return False
                continue
            if body.startswith(">", offset):
                quote_line = True
                quoted, quote_fence, _ = quoted_block(body[offset:])
                continue
            marker = fence_marker(body[offset:])
            if marker and raw_html is _BLANK:
                if raw_fences is None:
                    raw_fences = _raw_fence_ends(lines, index)
                if raw_fences.get(marker[0], -1) <= index:
                    marker = None
            if marker:
                fence = marker, index
                quoted = False
                literals.ticks = 0
                continue
            # Only the original block opener determines whether Markdown
            # links are active. A literal image can contain real HTML.
            raw_html = raw_html or html_end(original_body[offset:], continuing)
            # A list may start at any number after a completed HTML block.
            # Only ordinary prose restricts paragraph interruption to 1.
            paragraph = not (empty_item or raw_html or re.match(r"#{1,6}(?: |$)", body[offset:]))
        if paragraph and not quoted:
            header = original_body[offset:]
        if raw_html:
            body = original_body
        literals.feed(body, index, columns[-1], raw=raw and bool(raw_html))
        if table:
            literals.ticks = 0
        if raw_html and raw_html.search(body):
            raw_html = None
    return True


_LINK_TOKEN = re.compile(r"`+|[\[\]]")
_REPORT_TOKEN = re.compile(r"`+|[\[\]<]")
_INLINE_TAG = re.compile(r"<[a-zA-Z][a-zA-Z0-9-]*" + OPEN_TAG_END)
_FILTERED_IMAGE = re.compile(r"(?:javascript|vbscript|data|file):", re.I)


def reference_key(label):
    # Continuation quote markers belong to the container, not the label.
    label = re.sub(r"\n[ \t>]*", " ", label)
    return " ".join(label.casefold().split())


def _report_definitions(text):
    """Only a real definition can hide an HTML tag or resolve an image."""
    if "]:" not in text:
        return
    from .tracker.core import reference_definitions
    for match in reference_definitions(text):
        if reference_key(match[1]):
            yield match


def _image_references(matches, filtered):
    seen = set()
    for match in matches:
        key = reference_key(match[1])
        if key in seen:
            continue
        seen.add(key)
        destination = match.string[match.end(1) + len("]:"):match.end()]
        if not filtered or not _FILTERED_IMAGE.match(destination.lstrip().removeprefix("<")):
            yield key


def _inline_targets(block, references=None, filtered=False):
    """Code in prose hides brackets. Once a link starts its title owns any backticks."""
    flat = block.replace("\n", " ")
    last = {len(run[0]): run.start() for run in _TICKS.finditer(flat)}
    brackets = ticks = end = 0
    images = []
    tokens = _LINK_TOKEN if references is None else _REPORT_TOKEN
    last_comment = flat.rfind("-->")
    for token in tokens.finditer(flat):
        pos = token.start()
        if pos < end:
            continue
        if token[0].startswith("`"):
            width = len(token[0])
            if not ticks:
                width -= int(escaped(flat, pos))
                if last.get(width, -1) > pos:
                    ticks = width
            elif ticks == width:
                ticks = 0
        elif not ticks and not escaped(flat, pos):
            if token[0] == "<":
                # Brackets in an HTML attribute or comment do not end a caption.
                if flat.startswith("<!--", pos) and last_comment >= pos + 4:
                    end = flat.index("-->", pos + 4) + 3
                elif tag := _INLINE_TAG.match(flat, pos):
                    end = tag.end()
            elif token[0] == "[":
                brackets += 1
                if references is not None and pos and flat[pos - 1] == "!" and not escaped(flat, pos - 1):
                    images.append((brackets, pos))
            elif brackets:
                image = images.pop()[1] if images and images[-1][0] == brackets else None
                brackets -= 1
                if target := INLINE_TARGET.match(flat, pos):
                    end = target.end()
                    if filtered and image and _FILTERED_IMAGE.match(target[0][2:].lstrip().removeprefix("<")):
                        image = None
                elif references:
                    label = REFERENCE.match(flat, pos + 1)
                    if label and reference_key(label[1]) in references:
                        end = label.end()
                    elif (not label and image and pos - image <= 1000
                          and reference_key(flat[image + 1:pos]) in references):
                        end = pos + (3 if flat.startswith("[]", pos + 1) else 1)
                if end > pos:
                    # Ordinary link text renders as markup. Image descriptions
                    # only supply alt text, including any nested links.
                    yield image if image is not None else pos, end


def _link_blocks(text):
    """Flatten soft breaks only within a paragraph, preserving original offsets."""
    start = 0
    heading = False
    for line in re.finditer(r"[^\n]*\n|[^\n]+$", text):
        expanded = line[0].rstrip("\n").expandtabs(4)
        body = expanded.lstrip(" ")
        if heading or not body or len(expanded) - len(body) < 4 and _paragraph_break(body):
            yield start, text[start:line.start()]
            start = line.start()
        heading = bool(re.match(r"#{1,6}(?: |$)", body))
    yield start, text[start:]


def link_targets(text, *, definitions=False, filtered=False):
    """Destinations and titles can contain literal backticks and angle brackets."""
    if "[" not in text:
        return
    matches = list(_report_definitions(text)) if definitions else []
    references = set(_image_references(matches, filtered)) if definitions else None

    def inline(base, content):
        for offset, block in _link_blocks(content):
            if "[" not in block:
                continue
            targets = _inline_targets(block, references, filtered)
            # An outer image closes after its nested links.
            if definitions and "![" in block:
                targets = sorted(targets)
            for start, stop in targets:
                yield base + offset + start, base + offset + stop

    cursor = 0
    for match in matches:
        yield from inline(cursor, text[cursor:match.start()])
        yield match.span()
        cursor = match.end()
    yield from inline(cursor, text[cursor:])


def code_spans(text, *, definitions=False):
    """Keep code spans line-local even when a link title wraps across lines."""
    if "`" not in text:
        return
    targets = link_targets(text, definitions=definitions)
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
    last = {len(run[0]): run.start() for run in _TICKS.finditer(line)}
    runs = _TICKS.finditer(line)
    for opener in runs:
        if literal(offset + opener.start()):
            continue
        start = opener.start() + int(escaped(line, opener.start()))
        width = opener.end() - start
        if last.get(width, -1) <= start:
            continue
        # Inside a code span backslashes are literal, including before the closer.
        for closer in runs:
            if len(closer[0]) == width:
                yield start, closer.end()
                break
