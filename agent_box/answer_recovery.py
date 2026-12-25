"""Tolerant extraction of the last answer text and terminal success from provider stdout."""
from __future__ import annotations

import json
from typing import NamedTuple


class Recovery(NamedTuple):
    text: str | None
    succeeded: bool


def _bound(text, succeeded, limit):
    if not isinstance(text, str) or not text.strip():
        return Recovery(None, False)
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        bounded = text.encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")
        return Recovery(bounded if bounded.strip() else None, False)
    if len(data) > limit:
        bounded = data[:limit].decode("utf-8", errors="ignore")
        return Recovery(bounded if bounded.strip() else None, False)
    return Recovery(text, bool(succeeded))


def _append_bounded(parts, used, text, limit):
    if not isinstance(text, str) or not text or used >= limit:
        return used
    size = len(text.encode("utf-8", errors="replace"))
    parts.append(text)
    return used + size


def _codex(stream, events, line_limit, response_limit):
    message = last_text = None
    succeeded = False
    for event in events(stream, line_limit):
        kind = event.get("type")
        if kind in ("turn.failed", "error"):
            succeeded = False
        elif kind in ("thread.started", "turn.started"):
            message = None
            succeeded = False
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    message = last_text = text
                    succeeded = False
        elif kind == "turn.completed":
            if isinstance(message, str) and message.strip():
                last_text = message
                succeeded = True
            else:
                succeeded = False
            message = None
    return _bound(last_text, succeeded, response_limit)


def _claude_event(event, last_text, succeeded):
    kind = event.get("type")
    if kind == "assistant":
        # Work after a result means the answer was not the last word.
        succeeded = False
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            joined = "".join(block["text"] for block in content
                             if isinstance(block, dict) and block.get("type") == "text"
                             and isinstance(block.get("text"), str))
            if joined.strip():
                last_text = joined
    elif kind == "result":
        text = event.get("result")
        if isinstance(text, str) and text.strip():
            last_text = text
        succeeded = (event.get("subtype") == "success" and not event.get("is_error")
                     and isinstance(text, str) and bool(text.strip()))
        return last_text, succeeded, True
    return last_text, succeeded, False


def _claude(stream, events, line_limit, response_limit):
    last_text = None
    succeeded = saw_result = False
    for event in events(stream, line_limit):
        last_text, succeeded, is_result = _claude_event(event, last_text, succeeded)
        saw_result |= is_result
    if not saw_result:
        # Non-worker Claude roles emit one JSON envelope that may span multiple lines.
        stream.seek(0)
        raw = stream.read(line_limit + 1)
        if raw and len(raw) <= line_limit:
            try:
                envelope = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                envelope = None
            if isinstance(envelope, dict):
                last_text, succeeded, _ = _claude_event(envelope, last_text, succeeded)
    return _bound(last_text, succeeded, response_limit)


def _mcode(stream, events, line_limit, response_limit):
    last_text = None
    succeeded = turn_failed = False
    for event in events(stream, line_limit):
        kind = event.get("type")
        if kind in ("turn.completed", "turn.failed"):
            turn_failed = kind == "turn.failed"
        elif kind == "item.completed":
            succeeded = False
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                content = item.get("content")
                if isinstance(content, str) and content.strip():
                    last_text = content
        elif kind == "exec.completed":
            result = event.get("result")
            if isinstance(result, dict):
                output = result.get("output")
                if isinstance(output, str) and output.strip():
                    last_text = output
                succeeded = (not turn_failed and result.get("status") == "succeeded"
                             and isinstance(output, str) and bool(output.strip()))
            else:
                succeeded = False
    return _bound(last_text, succeeded, response_limit)


def _agy(stream, events, line_limit, response_limit):
    accumulated = []
    used = 0
    last_text = None
    succeeded = False
    for event in events(stream, line_limit):
        kind = event.get("event")
        if kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict) and step.get("step_type") == "agent_response":
                used = _append_bounded(accumulated, used, step.get("text_delta"), response_limit)
        elif kind == "result":
            result = event.get("result")
            if isinstance(result, dict):
                response = result.get("response")
                if isinstance(response, str) and response.strip():
                    last_text = response
                    # An explicit terminal failure is not a success, as agy_result._accept reads it.
                    succeeded = (result.get("status") == "SUCCESS" and not result.get("error")
                                 and result.get("finished_reason") not in ("error", "print_timeout"))
                else:
                    succeeded = False
            else:
                succeeded = False
    if last_text is None and accumulated:
        joined = "".join(accumulated)
        if joined.strip():
            last_text = joined
    return _bound(last_text, succeeded, response_limit)


def _freehand(stream, events, line_limit, response_limit):
    deltas = []
    used = 0
    last_text = None
    succeeded = False
    for event in events(stream, line_limit):
        kind = event.get("type")
        if kind == "text":
            used = _append_bounded(deltas, used, event.get("delta"), response_limit)
        elif kind == "result":
            summary = event.get("summary")
            if event.get("status") == "done":
                if isinstance(summary, str) and summary.strip():
                    last_text = summary
                succeeded = isinstance(summary, str) and bool(summary.strip())
            else:
                # A failed turn's summary is its error message; the agent's own text is the better answer.
                succeeded = False
                joined = "".join(deltas)
                if joined.strip():
                    last_text = joined
                elif isinstance(summary, str) and summary.strip():
                    last_text = summary
    if last_text is None and deltas:
        joined = "".join(deltas)
        if joined.strip():
            last_text = joined
    return _bound(last_text, succeeded, response_limit)


_EXTRACTORS = {
    "codex": _codex,
    "claude": _claude,
    "mcode": _mcode,
    "agy": _agy,
    "freehand": _freehand,
}


def recover(provider, stream) -> Recovery:
    """Return the last answer text and whether stdout proves a terminal success.

    Skips malformed lines and unknown events, bounds returned text to
    RESPONSE_LIMIT bytes, and never raises.
    """
    extractor = _EXTRACTORS.get(provider)
    if extractor is None or stream is None:
        return Recovery(None, False)
    from .provider_runner import RESPONSE_LIMIT, json_events
    # A UTF-8 byte in JSON text can occupy up to six bytes when escaped.
    line_limit = 6 * RESPONSE_LIMIT + 65536
    try:
        return extractor(stream, json_events, line_limit, RESPONSE_LIMIT)
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError, AttributeError):
        return Recovery(None, False)
