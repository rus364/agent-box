"""Outbound Telegram delivery and filters for native agent events."""
from __future__ import annotations

from base64 import b64encode
from contextlib import ExitStack
from contextvars import ContextVar
import html
import http.client
import json
import os
import re
import secrets
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import notify_service
from .errors import AgentBoxError
from .markdown import LIST_MARKER, code_spans, escaped, list_content_column, thematic_break

#: PATH-resolved so the same hook command works on the host and inside the
#: container, where `agent-box` is mounted onto PATH rather than living at a
#: host-specific path.
NOTIFY_COMMAND = "agent-box notify claude"
NOTIFY_TOKEN_ENV = "AGENT_BOX_NOTIFY_TOKEN"
NOTIFY_CHAT_ID_ENV = "AGENT_BOX_NOTIFY_CHAT_ID"
BOT_KEYS = (NOTIFY_TOKEN_ENV, NOTIFY_CHAT_ID_ENV)
PRIVATE_KEYS = (*BOT_KEYS, *notify_service.ROUTE_KEYS)
# Managed roles and session overrides use the same suppression flag.
NOTIFY_OFF_ENV = "AGENT_BOX_NOTIFY_OFF"
TELEGRAM_HOST = "api.telegram.org"
# Bot API limits: sendMessage text is 1-4096 characters after entity parsing;
# sendRichMessage accepts up to 32768 UTF-8 characters in the rich text.
TELEGRAM_TEXT_LIMIT = 4096
NOTICE_DETAIL_LIMIT = 1000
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


def configured_credentials(settings):
    return (settings.telegram_token, settings.telegram_chat_id) if settings.usable else None


def load_credentials() -> tuple[str, str] | None:
    """Only standalone native hooks can read the local host configuration."""
    from .config import load_config
    from .runtime import inside_box

    if (os.environ.get(NOTIFY_OFF_ENV) or os.environ.get("AGENT_BOX_RUNTIME_CONFIG") or inside_box()):
        return None
    try:
        return configured_credentials(load_config().host.notifications)
    except AgentBoxError:
        return None


def telegram_proxy(settings, environment) -> str:
    """Resolve Telegram's proxy from host settings before handing off the launch."""
    from .config import AGENT_PROXY_ACTIVE

    selected = settings.environment()
    if not selected:
        if environment.get(AGENT_PROXY_ACTIVE) == "1":
            return ""
        selected = environment
    bypass = selected.get("no_proxy", selected.get("NO_PROXY", ""))
    if urllib.request.proxy_bypass_environment(TELEGRAM_HOST, {"no": bypass}):
        return ""
    return selected.get("https_proxy", selected.get("HTTPS_PROXY", ""))


class _TelegramProxyHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: str):
        super().__init__()
        self.proxy = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        if not self.proxy.hostname or self.proxy.scheme not in {"http", "https"}:
            raise ValueError("invalid Telegram proxy")

    def https_open(self, request):
        # urllib's ProxyHandler would check the service's ambient NO_PROXY again.
        request.set_proxy(self.proxy.netloc.rsplit("@", 1)[-1], self.proxy.scheme)
        if self.proxy.username is not None:
            user = urllib.parse.unquote(self.proxy.username)
            password = urllib.parse.unquote(self.proxy.password or "")
            auth = b64encode(f"{user}:{password}".encode()).decode("ascii")
            request.add_unredirected_header("Proxy-Authorization", f"Basic {auth}")
        return super().https_open(request)


# Report chunks and fallbacks all belong to the same notification.
_delivery = ContextVar("telegram_delivery", default=(None, None))
_message_controls = ContextVar("telegram_message_controls", default=(None, None))


def _multipart_png(body):
    """Keep screen bytes in memory and use only fixed Bot API field names."""
    boundary = secrets.token_hex(24)
    parts = []
    for name, value in body.items():
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        if isinstance(value, bytes):
            header += '; filename="screen.png"\r\nContent-Type: image/png'
        else:
            value = str(value).encode()
        parts.extend((header.encode(), b"\r\n\r\n", value, b"\r\n"))
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def bot_request(token, method, body, *, proxy=None, timeout=20):
    """Return a successful Bot API envelope without exposing request details."""

    url = f"https://{TELEGRAM_HOST}/bot{token}/{method}"
    try:
        if method in {"sendPhoto", "sendDocument"}:
            data, content_type = _multipart_png(body)
        else:
            data, content_type = json.dumps(body).encode(), "application/json"
        request = urllib.request.Request(
            url, data=data, headers={"Content-Type": content_type}, method="POST",
        )
        open_request = urllib.request.urlopen
        if proxy is not None:
            handlers = [urllib.request.ProxyHandler({})]
            if proxy:
                handlers.append(_TelegramProxyHandler(proxy))
            open_request = urllib.request.build_opener(*handlers).open
        with open_request(request, timeout=timeout) as response:
            raw = response.read(1024 * 1024 + 1)
        payload = json.loads(raw) if len(raw) <= 1024 * 1024 else None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) and payload.get("ok") is True else None


def inline_keyboard(*buttons):
    if buttons:
        return {"inline_keyboard": [[{"text": label, "callback_data": data}] for label, data in buttons]}
    return None


def telegram_install_menu(credentials, *, proxy):
    """Publish the merged unlocalized menu for the configured private chat."""
    token, chat_id = credentials
    chat_scope = {"type": "chat", "chat_id": int(chat_id)}
    for scope in (chat_scope, {"type": "all_private_chats"}, {"type": "default"}):
        payload = bot_request(token, "getMyCommands", {"scope": scope}, proxy=proxy)
        commands = payload.get("result") if payload else None
        if (not isinstance(commands, list)
                or any(not isinstance(item, dict) or not isinstance(item.get("command"), str)
                       or not isinstance(item.get("description"), str) for item in commands)):
            raise AgentBoxError("Could not read Telegram commands. The menu was left unchanged.")
        if commands:
            break
    merged = {item["command"]: item["description"] for item in commands
              if item["command"] not in {"send", "allow", "deny"}}
    for command, description in (
        ("sessions", "List live agent-box sessions"),
        ("status", "Check the selected session"),
        ("screen", "Show the selected session's pane"),
        ("usage", "Show remaining limits of all agents"),
        ("help", "Show agent-box Telegram help"),
    ):
        merged.setdefault(command, description)
    payload = bot_request(token, "setMyCommands", {
        "scope": chat_scope,
        "commands": [{"command": command, "description": description}
                     for command, description in merged.items()],
    }, proxy=proxy)
    if not payload or payload.get("result") is not True:
        raise AgentBoxError("Could not install the Telegram menu.")


def _telegram_post(method: str, body: dict[str, Any], *, credentials=None, proxy=None) -> bool:
    registered_credentials, registered_proxy = _delivery.get()
    credentials = credentials or registered_credentials or load_credentials()
    proxy = registered_proxy if proxy is None else proxy
    if credentials is None:
        return True
    token, chat_id = credentials
    receipt, markup = _message_controls.get()
    if markup:
        body = {**body, "reply_markup": markup}
    payload = bot_request(token, method, {**body, "chat_id": chat_id}, proxy=proxy)
    if payload and receipt:
        # Both sendMessage and sendRichMessage return the sent message.
        result = payload.get("result")
        if isinstance(result, dict) and type(result.get("message_id")) is int and result["message_id"] > 0:
            receipt(result["message_id"])
    return bool(payload)


def telegram_send(text: str, *, credentials=None, proxy=None) -> bool:
    """POST one regular HTML message to the configured chat."""
    return _telegram_post("sendMessage", {
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }, credentials=credentials, proxy=proxy)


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


SCREEN_BUTTON = ("Screen", "screen")
ASK_PERMISSION = "Allow Claude to ask?\n"
NOTICE_KINDS = {
    "permission": ("🔐", "Permission required"),
    "native-permission": ("🔐", "Tap Allow or Deny for this request. Reply /allow or /deny to decide by text."),
    "native-question": ("💬", "Tap an option or reply with its exact label to answer Claude."),
    "terminal-question": ("💬", "Claude is asking a question in the terminal"),
    "native-input": ("💬", "Reply with an answer to this Claude question"),
    "terminal-permission": ("🔐", "Permission required in the terminal"),
    "input": ("💬", "Waiting for input"),
    "terminal-input": ("💬", "Waiting for input in the terminal"),
    "auth": ("🔑", "Sign-in required in the terminal"),
    "failed": ("❌", "Stopped with an error"),
    "oversized": ("✅", "Turn finished"),
    "finished": ("✅", "Turn finished"),
}


def event_granted(environment):
    return not environment.get(NOTIFY_OFF_ENV) and bool(notify_service.route_environment(environment))


def _render_event(agent, project, kind, detail, *, choices=None):
    if kind == "finished":
        turn_finished(agent, project, detail)
    elif kind == "oversized":
        _telegram_report_notice(agent, project, "Turn finished", "Full report was too large for bounded Telegram delivery.")
    else:
        icon, title = NOTICE_KINDS[kind]
        if kind == "native-permission" and choices:
            action, = choices
            title = f"Tap {choices[action]} or reply /{action}. Use Codex for other decisions."
        telegram_send(telegram_notice(icon, agent, project, title, detail[:NOTICE_DETAIL_LIMIT]))


def deliver_event(origin, agent, kind, detail, credentials, *, proxy="", display_project="", receipt=None, choices=None):
    marker = _delivery.set((credentials, proxy))
    buttons = [SCREEN_BUTTON]
    if choices:
        buttons.extend((label, data) for data, label in choices.items())
    elif kind == "native-permission":
        buttons.extend((("Allow", "allow"), ("Deny", "deny")))
    controls = _message_controls.set((receipt, inline_keyboard(*buttons) if receipt else None))
    try:
        _render_event(agent, display_project or origin.project, kind, detail, choices=choices)
    finally:
        _message_controls.reset(controls)
        _delivery.reset(marker)


def emit(agent, project, kind, detail="", *, environment=None):
    env = os.environ if environment is None else environment
    if env.get(NOTIFY_OFF_ENV):
        return
    if route := notify_service.route_environment(env):
        notify_service.submit(route, agent, kind, detail if isinstance(detail, str) else "",
                              display_project=project if agent == "mcode" else "")
    elif not env.get("AGENT_BOX_RUNTIME_CONFIG"):
        _render_event(notify_service.AGENTS[agent], project, kind, detail)


def _turn_boundary(agent, kind, *, environment=None):
    """Only a launch grant needs the boundary. Never forward the user's prompt."""
    env = os.environ if environment is None else environment
    if not env.get(NOTIFY_OFF_ENV) and (route := notify_service.route_environment(env)):
        notify_service.submit(route, agent, kind, "")


def notify_claude() -> None:
    obj = parse_payload(sys.stdin.read())
    if os.environ.get(NOTIFY_OFF_ENV) or obj.get("agent_id"):
        return
    event = obj.get("hook_event_name")
    kind = obj.get("notification_type")
    project = notify_project(str(obj.get("cwd") or ""))
    if event == "UserPromptSubmit":
        _turn_boundary("claude", "started")
    elif event in {"PermissionRequest", "Elicitation", "PreToolUse"}:
        _claude_prompt(event, obj)
    elif event == "Notification":
        # These notifications correspond to visible prompts. PermissionRequest
        # can also run in print mode, and idle_prompt follows ordinary replies.
        if kind == "permission_prompt":
            emit("claude", project, "permission")
        elif kind == "elicitation_dialog":
            emit("claude", project, "input")
    elif event == "Stop":
        tasks = obj.get("background_tasks")
        if not isinstance(tasks, list) or not tasks:
            emit("claude", project, "finished", obj.get("last_assistant_message"))
        else:
            # Background work keeps the notice for the final Stop, but the prompt
            # is idle now and queued Telegram text may go in.
            _turn_boundary("claude", "stopped")
    elif event == "StopFailure":
        detail = str(obj.get("message") or obj.get("error") or "Claude stopped because of an API error.")
        emit("claude", project, "failed", detail)


def question_notice(question, *, permission=False):
    """Permission can cover a whole form. A choice must answer it completely."""
    if not isinstance(question, dict) or (not permission and question.get("multiSelect") is not False):
        return "", ()
    title, options = question.get("question"), question.get("options")
    # Leave one of Telegram's 100 keyboard buttons for Screen.
    if (not isinstance(title, str) or not title.strip() or not isinstance(options, list)
            or not 1 <= len(options) <= 99):
        return "", ()
    labels = []
    lines = [title]
    for option in options:
        if not isinstance(option, dict):
            return "", ()
        label, description = option.get("label"), option.get("description", "")
        if (not isinstance(label, str) or not label.strip() or not label.isprintable()
                or not isinstance(description, str)
                or not permission and (label.strip().casefold() == SCREEN_BUTTON[0].casefold() or label in labels)):
            return "", ()
        labels.append(label)
        lines.append(f"{label} — {description}" if description else label)
    detail = "\n".join(lines)
    if len(detail) > NOTICE_DETAIL_LIMIT:
        return "", ()
    return detail, () if permission else tuple(labels)


def _claude_question(route, tool_input):
    if not isinstance(tool_input, dict) or tool_input.get("answers"):
        return
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        return
    question = questions[0] if len(questions) == 1 else None
    _, options = question_notice(question)
    # A terminal-only notice also needs a control grant. The host declines
    # the wait when no complete answer can be offered.
    result = notify_service.submit_prompt(route, "native-question", question if options else {})
    if result in options:
        updated = {**tool_input, "answers": {question["question"]: result}}
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": updated,
        }}))


def _claude_permission_detail(obj):
    tool, tool_input = obj.get("tool_name"), obj.get("tool_input")
    if not isinstance(tool, str) or not tool or not isinstance(tool_input, dict):
        return ""
    if tool == "AskUserQuestion":
        questions = tool_input.get("questions")
        if not isinstance(questions, list) or not questions:
            return ""
        parts = [question_notice(question, permission=True)[0] for question in questions]
        detail = ASK_PERMISSION + "\n\n".join(parts)
        return detail if all(parts) and len(detail) <= NOTICE_DETAIL_LIMIT else ""
    detail = json.dumps(tool) + "\n" + json.dumps(tool_input)
    return detail if len(detail) <= 900 else ""


def _claude_prompt(event, obj):
    route = notify_service.route_environment(os.environ)
    if not route or route[notify_service.ROUTE_ENV].endswith(notify_service.INHERITED_ROUTE_SUFFIX):
        return
    if event == "PreToolUse":
        if obj.get("tool_name") == "AskUserQuestion":
            _claude_question(route, obj.get("tool_input"))
        return
    if event == "PermissionRequest":
        detail = _claude_permission_detail(obj)
        if not detail:
            # Retire any previous buttons before the generic permission_prompt
            # notification arrives, without sending a partial request.
            notify_service.submit(route, "claude", "unsupported-permission", "")
            return
        field = ""
        kind = "native-permission"
    else:
        # A URL, structured form, enum or constrained string still needs the native dialog.
        schema = obj.get("requested_schema")
        message = obj.get("message")
        if obj.get("mode", "form") != "form" or not isinstance(schema, dict) or not isinstance(message, str):
            return
        properties = schema.get("properties")
        if (schema.get("type") != "object" or not isinstance(properties, dict) or len(properties) != 1
                or schema.keys() - {"type", "properties", "required", "additionalProperties", "$schema"}):
            return
        field, spec = next(iter(properties.items()))
        if (not field or not isinstance(spec, dict) or spec.get("type") != "string"
                or spec.keys() - {"type", "title", "description"}):
            return
        detail = message + "\n" + field + " " + json.dumps(spec, ensure_ascii=False)
        if len(detail) > 900:
            return
        kind = "native-input"
    result = notify_service.submit_prompt(route, kind, detail)
    if kind == "native-permission" and result in ("allow", "deny"):
        output = {"decision": {"behavior": result}}
        if result == "deny":
            output["decision"]["message"] = "Denied by the user in Telegram."
    elif kind == "native-input" and result:
        output = {"action": "accept", "content": {field: result}}
    else:
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, **output}}))


def notify_mcode(event: str, project: str, detail: str = "") -> None:
    if os.environ.get(NOTIFY_OFF_ENV):
        return
    if event == "UserPromptSubmit":
        _turn_boundary("mcode", "started")
    elif event == "PermissionRequest":
        emit("mcode", project, "terminal-permission")
    elif event == "Stop":
        emit("mcode", project, "finished", detail)


def _codex_background_rollout(transcript: str) -> bool:
    """An unreadable or unfamiliar rollout is no reason to lose a user completion."""
    path = Path(transcript)
    limit = 1024 * 1024
    try:
        with ExitStack() as stack:
            # O_NOFOLLOW protects only the last component of each open.
            parent = None
            for part in path.parent.parts:
                parent = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)

            def opener(name, flags):
                return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)

            with open(path.name, "rb", opener=opener) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return False
                first = stream.readline(limit + 1)
        if len(first) > limit:
            return False
        record = json.loads(first)
    except (OSError, ValueError, RecursionError):
        return False

    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return False
    meta = record.get("payload")
    if not isinstance(meta, dict):
        return False
    for key in ("thread_source", "source"):
        source = meta.get(key)
        if isinstance(source, dict):
            if len(source) == 1 and (isinstance(source.get("feature"), str)
                                     or isinstance(source.get("subagent"), (str, dict))):
                return True
            source = source.get("type")
        if source in ("feature", "background", "subagent", "ambient_suggestions"):
            return True
    return False


def notify_codex(payload: str | None = None) -> None:
    obj = parse_payload(sys.stdin.read() if payload is None else payload)
    event = obj.get("hook_event_name")
    if os.environ.get(NOTIFY_OFF_ENV) or event not in ("Stop", "UserPromptSubmit") or obj.get("agent_id"):
        return
    transcript = obj.get("transcript_path")
    if isinstance(transcript, str) and _codex_background_rollout(transcript):
        return
    if event == "UserPromptSubmit":
        _turn_boundary("codex", "started")
        return
    # Ambient suggestions run Stop without a local rollout. A user's reply can contain the same JSON.
    if transcript is None:
        return
    project = notify_project(str(obj.get("cwd") or os.getcwd()))
    emit("codex", project, "finished", obj.get("last_assistant_message"))


def notify_freehand() -> None:
    obj = parse_payload(sys.stdin.read())
    status = obj.get("status")
    if (obj.get("event") != "post_turn" or obj.get("parent_session") or obj.get("agent_id")
            or not isinstance(obj.get("session"), str) or not obj["session"]
            or not isinstance(status, str) or not status.strip() or os.environ.get(NOTIFY_OFF_ENV)):
        return
    project = notify_project(str(obj.get("cwd") or ""))
    if status in ("replied", "done"):
        emit("freehand", project, "finished")
    else:
        emit("freehand", project, "failed", status[:NOTICE_DETAIL_LIMIT])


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


AGY_BLOCKED_NOTICES = {"permission": "terminal-permission", "question": "terminal-input", "auth": "auth"}


def _agy_notification_allowed() -> bool:
    return event_granted(os.environ) or load_credentials() is not None


def notify_agy(stdin_text=None, *, event=None, kind=None, message=None):
    """Acknowledge every hook invocation, including disabled and child events."""
    if event is not None:
        if event == "blocked" and kind in AGY_BLOCKED_NOTICES and _agy_notification_allowed():
            emit("agy", notify_project(os.getcwd()), AGY_BLOCKED_NOTICES[kind], message or "")
        return
    try:
        obj = parse_payload(sys.stdin.read() if stdin_text is None else stdin_text)
        if obj.get("rootConversationId") and obj["rootConversationId"] != obj.get("conversationId"):
            return
        if obj.get("hookEventName") == "PreInvocation":
            _turn_boundary("agy", "started")
            return
        if obj.get("hookEventName") != "Stop":
            return
        if obj.get("terminationReason") == "USER_CANCELED":
            _turn_boundary("agy", "stopped")
            return
        if not _agy_notification_allowed():
            return
        workspace = obj.get("workspacePaths")
        cwd = obj.get("cwd") or (workspace[0] if isinstance(workspace, list) and workspace else "")
        project = notify_project(cwd if isinstance(cwd, str) else "")
        if obj.get("terminationReason") == "ERROR":
            detail = str(obj.get("error") or "Antigravity stopped with an error.")[:1000]
            emit("agy", project, "failed", detail)
        elif obj.get("terminationReason") == "NO_TOOL_CALL" and (reply := _agy_reply(obj.get("transcriptPath"))):
            emit("agy", project, "finished", reply)
        else:
            emit("agy", project, "finished")
    finally:
        print("{}")


class AgyStatusWatcher:
    """Watch the provider's OSC stream without waiting on Telegram."""

    def __init__(self, dispatch=None, *, environment=None):
        from queue import Queue

        self.environment = dict(os.environ if environment is None else environment)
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
        while (kind := self.queue.get()) is not None:
            if kind == "resumed":
                _turn_boundary("agy", kind, environment=self.environment)
            else:
                emit("agy", notify_project(os.getcwd()), AGY_BLOCKED_NOTICES[kind], environment=self.environment)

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
            if self.blocked and fields[b"state"] == b"working":
                self.dispatch("resumed")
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


def reconcile_claude_notify_hooks(settings, enabled, path, report, *, control=False):
    from .claude_settings import reconcile_exact_hook

    changed = False
    for event, matcher, install in (
        ("Notification", "idle_prompt", False),
        ("Notification", "permission_prompt", enabled),
        ("Notification", "elicitation_dialog", enabled),
        ("UserPromptSubmit", None, enabled),
        ("Stop", None, enabled),
        ("StopFailure", None, enabled),
    ):
        changed = reconcile_exact_hook(settings, event, hook_entry(matcher), install,
                                       path, report, "Claude") or changed
    for event, matcher in (("PermissionRequest", None), ("Elicitation", None), ("PreToolUse", "AskUserQuestion")):
        entry = hook_entry(matcher)
        entry["hooks"][0]["timeout"] = notify_service.PROMPT_TIMEOUT + 2
        changed = reconcile_exact_hook(settings, event, entry, enabled and control,
                                       path, report, "Claude") or changed
    return changed


def install_claude_notify_hooks(settings_path: Path) -> None:
    from .claude_settings import reconcile_hook_entries
    reconcile_hook_entries(settings_path, {}, [], claude_notify=True)


def remove_claude_notify_hooks(settings_path: Path) -> None:
    from .claude_settings import reconcile_hook_entries
    reconcile_hook_entries(settings_path, {}, [], claude_notify=False)
