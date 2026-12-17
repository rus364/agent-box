"""Outbound Telegram delivery and filters for native agent events."""
from __future__ import annotations

import html
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .atomicio import atomic_write_json, read_json
from .markdown import LIST_MARKER, code_spans, escaped, list_content_column, thematic_break
from .paths import NOTIFY_CREDENTIALS

#: PATH-resolved so the same hook command works on the host and inside the
#: container, where `agent-box` is mounted onto PATH rather than living at a
#: host-specific path.
NOTIFY_COMMAND = "agent-box notify claude"
NOTIFY_TOKEN_ENV = "AGENT_BOX_NOTIFY_TOKEN"
NOTIFY_CHAT_ID_ENV = "AGENT_BOX_NOTIFY_CHAT_ID"
BOT_KEYS = (NOTIFY_TOKEN_ENV, NOTIFY_CHAT_ID_ENV)
#: Set by ``agent-box --no-notify``. Host hooks would otherwise still find the
#: credential file, so the session says "none" instead of withholding values.
NOTIFY_OFF_ENV = "AGENT_BOX_NOTIFY_OFF"
# Bot API limits: sendMessage text is 1-4096 characters after entity parsing;
# sendRichMessage accepts up to 32768 UTF-8 characters in the rich text.
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_RICH_TEXT_LIMIT = 32768
# A notification should remain a concise signal, not a burst of rich-message
# requests that can hit Telegram rate limits or duplicate a later fallback.
MAX_TELEGRAM_REPORT_MESSAGES = 8
MAX_RICH_MESSAGE_CHUNKS = MAX_TELEGRAM_REPORT_MESSAGES
# A reopened fenced block consumes its complete opening line and synthetic
# closing marker in every chunk.  Below this much payload capacity, a long
# report would become a request storm of almost entirely wrapper text.
MIN_FENCED_CODE_PAYLOAD = 256

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)(?:\r?\n)?$")
_MARKDOWN_PUNCTUATION_RE = re.compile(r"([\\`*_{}\[\]()#+.!|>~-])")


def sync_credentials(config: Any, path: Path = NOTIFY_CREDENTIALS) -> None:
    """Write, or delete, the minimal credential file the hooks read.

    This is the whole reason the container never sees ``config.json``: that
    file holds the bot token unconditionally, so mounting it would put the
    token in every container even with notifications switched off, alongside
    host-integration settings the container has no reason to read. Instead the
    host derives a two-key file and mounts it read-only *only* while
    notifications are actually usable. Turning notifications off removes it,
    so the credential stops being reachable rather than merely being ignored.
    """
    if config.host.notifications.usable:
        atomic_write_json(path, {
            "token": config.host.notifications.telegram_token,
            "chat_id": config.host.notifications.telegram_chat_id,
        }, stat.S_IRUSR | stat.S_IWUSR)
    else:
        path.unlink(missing_ok=True)


def bot_environment(config):
    return {NOTIFY_TOKEN_ENV: config.telegram_token, NOTIFY_CHAT_ID_ENV: config.telegram_chat_id}


def load_credentials(path: Path = NOTIFY_CREDENTIALS) -> tuple[str, str] | None:
    """The bot token and chat id, or None when notifications are not active.

    The same code path runs on the host (``agent-box notify test``) and inside
    the container (the Claude/Codex hooks). The host fallback uses the local
    file; persistent container sessions use the explicitly forwarded env.
    """
    # Runtime injects these values only into notification-capable exec
    # sessions so they never enter persistent box metadata or a shared file.
    # Same-user peers in the shared PID namespace may still inspect a running
    # process's environment; this is metadata minimisation, not isolation.
    if os.environ.get(NOTIFY_OFF_ENV):
        return None
    token = os.environ.get(NOTIFY_TOKEN_ENV, "")
    chat_id = os.environ.get(NOTIFY_CHAT_ID_ENV, "")
    if token and chat_id:
        return token, chat_id
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token, chat_id = str(data.get("token") or ""), str(data.get("chat_id") or "")
    return (token, chat_id) if token and chat_id else None


def _telegram_post(method: str, body: dict[str, Any]) -> bool:
    """POST one Bot API request. Never raises or exposes the bot token."""
    credentials = load_credentials()
    if credentials is None:
        return True
    token, chat_id = credentials
    url = f"https://api.telegram.org/bot{token}/{method}"
    body = json.dumps({"chat_id": chat_id, **body}).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    return bool(isinstance(payload, dict) and payload.get("ok"))


def telegram_send(text: str) -> bool:
    """POST one regular HTML message to the configured chat."""
    return _telegram_post("sendMessage", {
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })


def _escape_markdown_inline(text: str) -> str:
    """Make trusted context data literal inside a Rich Markdown inline span."""
    return _MARKDOWN_PUNCTUATION_RE.sub(r"\\\1", text.replace("\r", " ").replace("\n", " "))


def _literal_spans(text: str):
    """Exempt only code that cannot start inside a link or cross a table cell."""
    target = text.find("](")
    bracket = text.find("[")
    for start, end in code_spans(text, definitions=True):
        # Quote prefixes, unmatched ticks and chunk boundaries can change
        # which links resolve. A span straddling a possible closing delimiter
        # must remain safe under either interpretation.
        if (0 <= target < start and ")" in text[start:end]
                or 0 <= bracket < start and "]" in text[start:end]
                or "|" in text[start:end]):
            continue
        yield start, end


def _sanitize_prose(text: str, *, literal_code=True) -> str:
    """Neutralize Rich Markdown extensions outside inline code spans.

    Rich Markdown intentionally accepts raw Rich HTML, including interactive
    buttons and media blocks. Model output gets ordinary Markdown semantics,
    but raw tags, media image syntax, and Telegram-specific URLs are rendered
    inert. Dangerous introducers become character references, which CommonMark
    resolves as text without parsing the result again. Existing ampersands are
    encoded first so model-provided references can't synthesize an introducer.
    Only unambiguous code spans can be copied byte-for-byte.
    """
    result: list[str] = []
    # Titles can wrap. Only line-local code outside their full source
    # ranges can remain literal when delivery splits at a line boundary.
    spans = _literal_spans(text) if literal_code else iter(())
    span = next(spans, None)
    index = 0
    while index < len(text):
        if span and index == span[0]:
            result.append(text[index:span[1]])
            index = span[1]
            span = next(spans, None)
            continue
        if span and text[index] == "`" and not escaped(text, index):
            # An unmatched run or a title orphaned by a message split
            # must not consume the opening delimiter of a later span.
            result.append("&#96;")
            index += 1
            continue
        if text.startswith("![", index):
            result.append("&#33;[")
            index += 2
            continue
        if text[index] == "<":
            result.append("&lt;")
            index += 1
            continue
        if text[index] == "&":
            result.append("&amp;")
            index += 1
            continue
        if text[index:index + 2].lower() == "tg":
            target = index + 2
            while target < len(text) and text[target] == "\\":
                target += 1
            if target < len(text) and text[target] == ":":
                result.append(f"{text[index]}\u200b{text[index + 1]}")
                index += 2
                continue
        result.append(text[index])
        index += 1
    return "".join(result)


def _fence_opening(line: str) -> re.Match[str] | None:
    match = _FENCE_RE.match(line)
    if not match:
        return None
    marker, info = match.groups()
    if marker[0] == "`" and "`" in info:
        return None
    return match


def _fence_closes(line: str, character: str, length: int) -> bool:
    match = _FENCE_RE.match(line)
    return bool(
        match
        and match.group(1)[0] == character
        and len(match.group(1)) >= length
        and not match.group(2).strip(" \t")
    )


def _markdown_lines(text: str):
    # Unicode separators do not start a Markdown block. Splitting on
    # them during delivery could also tear a trusted code span in two.
    for match in re.finditer(r"[^\n]*\n|[^\n]+$", text.replace("\r\n", "\n").replace("\r", "\n")):
        yield match[0]


def _possible_list_fence(prose: list[str], indent: int) -> bool:
    """A list needs at least two columns. A blank followed by dedented prose ends it."""
    if indent < 2:
        return False
    column = 4
    blank = False
    for prior in prose:
        line = prior.rstrip("\n").expandtabs(4)
        body = line.lstrip(" ")
        if not body:
            blank = True
            continue
        start = len(line) - len(body)
        if blank and start < column:
            column = 4
        blank = False
        if (marker := LIST_MARKER.match(line, start)) and not thematic_break(body):
            column = min(column, list_content_column(marker, marker.end() == len(line)))
    return indent >= column


def sanitize_rich_markdown(markdown: str) -> str:
    """Allow ordinary Markdown while disabling Telegram-specific extensions."""
    result: list[str] = []
    prose = []
    fence_character = ""
    fence_length = 0
    lines = _markdown_lines(markdown)
    for line in lines:
        if fence_character:
            result.append(line)
            if _fence_closes(line, fence_character, fence_length):
                fence_character = ""
                fence_length = 0
            continue
        match = _fence_opening(line)
        if match:
            result.append(_sanitize_prose("".join(prose)))
            # Inside a list a dedent can end the fence without a closing marker.
            if _possible_list_fence(prose, match.start(1)):
                result.append(_sanitize_prose(line + "".join(lines), literal_code=False))
                return "".join(result)
            prose.clear()
            marker = match.group(1)
            fence_character = marker[0]
            fence_length = len(marker)
            result.append(line)
            continue
        prose.append(line)
    result.append(_sanitize_prose("".join(prose)))
    return "".join(result)


def _fence_transition(
    line: str, opening_line: str, closing_marker: str,
) -> tuple[str, str]:
    """Return updated fence reopening/closing strings after one whole line."""
    match = _FENCE_RE.match(line)
    if not match:
        return opening_line, closing_marker
    marker = match.group(1)
    if not opening_line:
        if not _fence_opening(line):
            return "", ""
        return line.rstrip("\r\n"), marker[0] * len(marker)
    if _fence_closes(line, closing_marker[0], len(closing_marker)):
        return "", ""
    return opening_line, closing_marker


def split_rich_markdown(
    markdown: str, *, first_prefix: str = "", limit: int = TELEGRAM_RICH_TEXT_LIMIT,
) -> list[str]:
    """Split Markdown without leaving a fence malformed at a message boundary."""
    if len(first_prefix) > limit:
        raise ValueError("rich message prefix exceeds Telegram limit")
    if not markdown:
        return [first_prefix] if first_prefix else []

    chunks: list[str] = []
    chunk = first_prefix
    base_length = len(first_prefix)
    opening_line = ""
    closing_marker = ""

    def close_and_store() -> None:
        nonlocal chunk, base_length
        if closing_marker:
            if chunk and not chunk.endswith("\n"):
                chunk += "\n"
            chunk += closing_marker
        if chunk:
            chunks.append(chunk)
        chunk = f"{opening_line}\n" if opening_line else ""
        base_length = len(chunk)

    for source_line in _markdown_lines(markdown):
        line = source_line
        while line:
            is_fence_line = _FENCE_RE.match(line) is not None
            next_opening, next_closing = _fence_transition(
                line, opening_line, closing_marker,
            ) if is_fence_line else (opening_line, closing_marker)
            if (
                not opening_line
                and next_opening
                and (
                    len(next_opening)
                    + len(next_closing)
                    + 2
                    + MIN_FENCED_CODE_PAYLOAD
                    > limit
                )
            ):
                raise ValueError("fenced-code opener leaves too little room for content")
            closer_size = len(next_closing) + (1 if next_closing and not line.endswith("\n") else 0)
            if len(chunk) + len(line) + closer_size <= limit:
                chunk += line
                opening_line, closing_marker = next_opening, next_closing
                line = ""
                continue

            # Both delimiters establish the sanitizer's literal region.
            # Retry a complete delimiter only when flushing frees space.
            if opening_line != next_opening:
                if len(chunk) > base_length or (not opening_line and chunk):
                    close_and_store()
                    continue
                raise ValueError("fenced-code delimiter exceeds Telegram limit")

            fresh_prefix_size = len(opening_line) + 1 if opening_line else 0
            reserve = len(closing_marker) + 1 if closing_marker else 0
            if len(chunk) > base_length and (
                is_fence_line or len(line) + fresh_prefix_size + reserve <= limit
            ):
                close_and_store()
                continue

            # Inline-code spans are sanitizer-trusted literal regions too,
            # but their state is local to a source line.  Do not split any
            # oversized non-fenced line that might contain one; use the
            # complete escaped HTML fallback instead.
            if not opening_line and "`" in line:
                raise ValueError("oversized line may contain inline code")

            # A new list at a chunk boundary could also absorb a later
            # indented fence. Keep such markers attached to the prose.
            state = opening_line, closing_marker
            cut = limit - len(chunk) - reserve
            if not opening_line and cut > 0 and LIST_MARKER.match(line[cut:].lstrip(" ")):
                cut = len(line[:cut].rstrip(" 0123456789")) - 1
            if cut > 0 and _fence_transition(line[cut:], *state) != state:
                cut = len(line[:cut].rstrip(" `~")) - 1
            if (cut <= 0 or _fence_transition(line[:cut], *state) != state
                    or not opening_line and LIST_MARKER.match(line[cut:].lstrip(" "))):
                if len(chunk) > base_length:
                    close_and_store()
                    continue
                raise ValueError("splitting a line would change a code fence")
            chunk += line[:cut]
            line = line[cut:]
            close_and_store()

    if chunk:
        close_and_store()
    return chunks


def _take_text_chunk(text: str, capacity: int) -> tuple[str, str]:
    if len(text) <= capacity:
        return text, ""
    cut = text.rfind("\n", 0, capacity)
    if cut > 0:
        cut += 1
    else:
        cut = capacity
    return text[:cut], text[cut:]


def plan_plain_report(agent: str, project: str, status: str, detail: str) -> list[str]:
    """Serialize a complete escaped report into regular Telegram messages."""
    visible_header = f"✅ {agent} · {project}\n{status}\n"
    html_header = f"✅ <b>{html.escape(agent)} · {html.escape(project)}</b>\n{html.escape(status)}\n"
    remaining = detail
    first = True
    chunks: list[str] = []
    while remaining or first:
        capacity = TELEGRAM_TEXT_LIMIT - (len(visible_header) if first else 0)
        if capacity <= 0:
            raise ValueError("plain message header exceeds Telegram limit")
        piece, remaining = _take_text_chunk(remaining, capacity)
        chunks.append((html_header if first else "") + html.escape(piece))
        first = False
    return chunks


def _telegram_report_notice(agent: str, project: str, status: str, message: str) -> bool:
    """Send one explicit, bounded notice when a full report cannot be sent."""
    return telegram_send(
        f"✅ <b>{html.escape(agent)} · {html.escape(project)}</b>\n"
        f"{html.escape(status)}\n{message}",
    )


def telegram_send_plain_report(
    agent: str, project: str, status: str, detail: str,
    *, max_messages: int = MAX_TELEGRAM_REPORT_MESSAGES,
) -> bool:
    """Send a complete escaped report only when its complete plan is bounded."""
    if max_messages <= 0:
        return False
    try:
        chunks = plan_plain_report(agent, project, status, detail)
    except ValueError:
        return _telegram_report_notice(
            agent, project, status,
            "Full report was too large for bounded Telegram delivery.",
        )
    if len(chunks) > max_messages:
        return _telegram_report_notice(
            agent, project, status,
            "Full report was too large for bounded Telegram delivery.",
        )
    for chunk in chunks:
        if not telegram_send(chunk):
            return False
    return True


def telegram_send_rich_report(
    agent: str, project: str, status: str, detail: str,
) -> bool:
    """Sanitize assistant Markdown and bound delivery, including plain HTML fallback."""
    safe_agent = _escape_markdown_inline(agent)
    safe_project = _escape_markdown_inline(project)
    safe_status = _escape_markdown_inline(status)
    prefix = f"✅ **{safe_agent} · {safe_project}**\n{safe_status}\n\n"
    # The first line's indentation determines how a fenced block renders.
    detail = detail.strip("\r\n")
    markdown = sanitize_rich_markdown(detail)
    try:
        chunks = split_rich_markdown(markdown, first_prefix=prefix)
    except ValueError:
        return telegram_send_plain_report(
            agent, project, status, detail,
            max_messages=MAX_TELEGRAM_REPORT_MESSAGES,
        )
    if len(chunks) > MAX_RICH_MESSAGE_CHUNKS:
        return telegram_send_plain_report(
            agent, project, status, detail,
            max_messages=MAX_TELEGRAM_REPORT_MESSAGES,
        )
    rich_successes = 0
    for chunk in chunks:
        if not _telegram_post("sendRichMessage", {
            "rich_message": {"markdown": chunk},
        }):
            remaining_messages = MAX_TELEGRAM_REPORT_MESSAGES - rich_successes - 1
            if rich_successes:
                if remaining_messages <= 0:
                    return False
                return _telegram_report_notice(
                    agent, project, status,
                    "Some of the rich report was delivered; the remainder could not be sent.",
                )
            return telegram_send_plain_report(
                agent, project, status, detail,
                max_messages=remaining_messages,
            )
        rich_successes += 1
    return True


def notify_project(cwd: str) -> str:
    if not cwd or cwd == "/":
        return "unknown"
    return Path(cwd).name or "unknown"


def parse_payload(payload: str) -> dict[str, Any]:
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    return obj if isinstance(obj, dict) else {}


def telegram_notice(icon: str, agent: str, project: str, status: str, detail: str = "") -> str:
    lines = [f"{icon} <b>{html.escape(agent)} · {html.escape(project)}</b>", html.escape(status)]
    if detail.strip():
        lines.append(html.escape(detail.strip()))
    return "\n".join(lines)


def turn_finished(agent: str, project: str, detail: Any = "") -> None:
    if isinstance(detail, str) and detail.strip():
        telegram_send_rich_report(agent, project, "Turn finished", detail)
    else:
        telegram_send(telegram_notice("✅", agent, project, "Turn finished"))


def notify_claude() -> None:
    obj = parse_payload(sys.stdin.read())
    if os.environ.get(NOTIFY_OFF_ENV) or obj.get("agent_id"):
        return
    event = obj.get("hook_event_name")
    kind = obj.get("notification_type")
    project = notify_project(str(obj.get("cwd") or ""))
    if event == "Notification":
        # These notifications correspond to visible prompts. PermissionRequest
        # can also run in print mode, and idle_prompt follows ordinary replies.
        if kind == "permission_prompt":
            telegram_send(telegram_notice("🔐", "Claude", project, "Permission required"))
        elif kind == "elicitation_dialog":
            telegram_send(telegram_notice("💬", "Claude", project, "Waiting for input"))
    elif event == "Stop":
        tasks = obj.get("background_tasks")
        if not isinstance(tasks, list) or not tasks:
            turn_finished("Claude", project, obj.get("last_assistant_message"))
    elif event == "StopFailure":
        detail = str(obj.get("message") or obj.get("error") or "Claude stopped because of an API error.")
        telegram_send(telegram_notice("❌", "Claude", project, "Stopped with an error", detail[:1000]))


def notify_mcode(event: str, project: str, detail: str = "") -> None:
    if os.environ.get(NOTIFY_OFF_ENV):
        return
    if event == "PermissionRequest":
        telegram_send(telegram_notice("🔐", "MiniMax", project, "Permission required in the terminal"))
    elif event == "Stop":
        turn_finished("MiniMax", project, detail)


def notify_codex(payload: str | None = None) -> None:
    obj = parse_payload(sys.stdin.read() if payload is None else payload)
    if (os.environ.get(NOTIFY_OFF_ENV) or obj.get("hook_event_name") != "Stop"
            or obj.get("agent_id")):
        return
    project = notify_project(str(obj.get("cwd") or os.getcwd()))
    turn_finished("Codex", project, obj.get("last_assistant_message"))


def _agy_reply(path):
    if not isinstance(path, str) or not path:
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return ""
            start = max(0, info.st_size - 1024 * 1024)
            stream.seek(start)
            tail = stream.read(1024 * 1024)
            current = os.fstat(stream.fileno())
            if (current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                return ""
            if start:
                _, _, tail = tail.partition(b"\n")
    except (OSError, ValueError):
        return ""
    # A later user, tool, or incomplete record cannot confirm the previous reply.
    try:
        entry = json.loads(tail.rstrip(b"\r\n").rpartition(b"\n")[2])
    except (ValueError, RecursionError):
        return ""
    if (isinstance(entry, dict) and entry.get("type") == "PLANNER_RESPONSE"
            and entry.get("status", "DONE") == "DONE" and entry.get("tool_calls") in (None, [])):
        if isinstance(content := entry.get("content"), str) and content.strip():
            return content
    return ""


AGY_BLOCKED_NOTICES = {
    "permission": ("🔐", "Permission required in the terminal"),
    "question": ("💬", "Waiting for input in the terminal"),
    "auth": ("🔑", "Sign-in required in the terminal"),
}


def _agy_notification_allowed() -> bool:
    # A rendered launch inherits only the pair admitted by its launcher.
    if os.environ.get("AGENT_BOX_RUNTIME_CONFIG"):
        return not os.environ.get(NOTIFY_OFF_ENV) and all(os.environ.get(key) for key in BOT_KEYS)
    return load_credentials() is not None


def notify_agy(stdin_text=None, *, event=None, kind=None, message=None):
    """Acknowledge every hook invocation, including disabled and child events."""
    if event is not None:
        if event == "blocked" and kind in AGY_BLOCKED_NOTICES and _agy_notification_allowed():
            icon, title = AGY_BLOCKED_NOTICES[kind]
            telegram_send(telegram_notice(icon, "Antigravity", notify_project(os.getcwd()), title,
                                          (message or "")[:1000]))
        return
    try:
        obj = parse_payload(sys.stdin.read() if stdin_text is None else stdin_text)
        if (obj.get("hookEventName") != "Stop" or obj.get("terminationReason") == "USER_CANCELED"
                or not _agy_notification_allowed()):
            return
        if obj.get("rootConversationId") and obj["rootConversationId"] != obj.get("conversationId"):
            return
        workspace = obj.get("workspacePaths")
        cwd = obj.get("cwd") or (workspace[0] if isinstance(workspace, list) and workspace else "")
        project = notify_project(cwd if isinstance(cwd, str) else "")
        if obj.get("terminationReason") == "ERROR":
            detail = str(obj.get("error") or "Antigravity stopped with an error.")[:1000]
            telegram_send(telegram_notice("❌", "Antigravity", project, "Stopped with an error", detail))
        elif obj.get("terminationReason") == "NO_TOOL_CALL" and (reply := _agy_reply(obj.get("transcriptPath"))):
            telegram_send_rich_report("Antigravity", project, "Turn finished", reply)
        else:
            telegram_send(telegram_notice("✅", "Antigravity", project, "Turn finished"))
    finally:
        print("{}")


class AgyStatusWatcher:
    """Watch the provider's OSC stream without waiting on Telegram."""

    def __init__(self, dispatch=None):
        from queue import Queue

        self.pending = b""
        self.blocked = False
        self.dispatch = dispatch or self._dispatch
        self.queue = Queue(maxsize=4)
        self.worker = None

    def _dispatch(self, kind):
        from queue import Full
        from threading import Thread

        try:
            self.queue.put_nowait(kind)
        except Full:
            return
        if self.worker is None:
            self.worker = Thread(target=self._send, daemon=True)
            self.worker.start()

    def _send(self):
        while True:
            notify_agy(event="blocked", kind=self.queue.get())

    def feed(self, chunk, incoming):
        from .herdr_pane import CAPABILITIES, END, OPEN, STATES

        data = self.pending + chunk
        self.pending = b""
        output = bytearray()
        while data:
            start = data.find(OPEN)
            if start == -1:
                # Only a partial introducer has to survive to the next read.
                cut = next((n for n in range(len(OPEN) - 1, 0, -1) if data.endswith(OPEN[:n])), 0)
                if cut:
                    self.pending = data[-cut:]
                    data = data[:-cut]
                output.extend(data)
                break
            output.extend(data[:start])
            data = data[start:]
            end = re.search(rb"\x07|\x1b\\|\x18|\x1a", data[len(OPEN):])
            if end is None:
                if len(data) <= 8192:
                    self.pending = data
                else:
                    output.extend(data)
                break
            body = data[len(OPEN):len(OPEN) + end.start()]
            length = len(OPEN) + end.end()
            if end.group() in (END, b"\x07") and body == b"?":
                # Answer locally once. A tmux client might never relay this query.
                incoming.extend(CAPABILITIES)
            else:
                output.extend(data[:length])
                if end.group() in (END, b"\x07") and len(body) <= 8192:
                    fields = dict(part.split(b"=", 1) for part in body.split(b":") if b"=" in part)
                    if not fields.get(b"id") and fields.get(b"state") in STATES:
                        self._state(fields)
            data = data[length:]
        return bytes(output)

    def _state(self, fields):
        if fields[b"state"] != b"blocked":
            self.blocked = False
            return
        kind = fields.get(b"kind", b"").decode("ascii", errors="replace")
        if not self.blocked and kind in AGY_BLOCKED_NOTICES:
            self.blocked = True
            self.dispatch(kind)


# -- Claude settings.json hook wiring -------------------------------------

def hook_entry(matcher: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"hooks": [{"type": "command", "command": NOTIFY_COMMAND}]}
    if matcher:
        item["matcher"] = matcher
    return item


def claude_notify_plan(
    enabled: bool,
) -> tuple[dict[str, tuple[str, ...]], list[tuple[str, dict[str, Any]]]]:
    """The owned commands and managed entries for a notification state.

    Returned rather than applied, so a caller reconciling several unrelated
    parts of ``settings.json`` can write the file once instead of once per
    concern.
    """
    events = ("Notification", "Stop", "StopFailure")
    if not enabled:
        # Disabling notifications removes all of their managed commands.
        # While they are on, the managed command must NOT be listed as owned:
        # reconciliation removes owned commands before installing the current
        # entries, so claiming it here would strip and re-append the same
        # handlers on every apply, rewriting the file each time and drifting
        # their position among the user's own hooks.
        return {event: (NOTIFY_COMMAND,) for event in events}, []
    owned: dict[str, tuple[str, ...]] = {}
    return owned, [
        ("Notification", hook_entry("permission_prompt")),
        ("Notification", hook_entry("elicitation_dialog")),
        ("Stop", hook_entry()),
        ("StopFailure", hook_entry()),
    ]


def install_claude_notify_hooks(settings_path: Path) -> None:
    from .claude_settings import reconcile_hook_entries
    reconcile_hook_entries(settings_path, *claude_notify_plan(True), retire_claude_idle=True)


def remove_claude_notify_hooks(settings_path: Path) -> None:
    from .claude_settings import reconcile_hook_entries
    reconcile_hook_entries(settings_path, *claude_notify_plan(False))
