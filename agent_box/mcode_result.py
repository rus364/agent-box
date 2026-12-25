"""Validate a single mcode exec turn before exposing its Markdown to the workflow."""
import re

from .mcode_launch import DENIED_BUILTINS, ORDINARY_DENIED_BUILTINS
from .role_tools import read_only_call
from .provider_runner import (
    REVIEWER_HTTP, RESPONSE_LIMIT, ProviderFailure, invalid, json_events, note_tool_issue, note_unknown_event,
    response_metadata, tool_failure_reason, unverified_write,
)


_TOOL_KEYS = frozenset(("toolCall", "tool_name", "tool_call", "tool"))
_EVENTS = frozenset(("exec.started", "session.started", "turn.started", "turn.completed", "turn.failed",
                     "item.started", "item.updated", "item.completed", "exec.completed"))


def _informational(event):
    """An unknown event without tool metadata cannot change what the turn did."""
    kind = event.get("type")
    return (isinstance(kind, str) and bool(kind) and kind not in _EVENTS
            and not (event.keys() & _TOOL_KEYS
                     or isinstance(event.get("item"), dict) and event["item"].keys() & _TOOL_KEYS))


def _identity(event):
    return tuple(event.get(key) for key in ("runId", "sessionId", "turnId"))


def _matches(event, ids):
    return (type(event.get("schemaVersion")) is int and event["schemaVersion"] == 1
            and _identity(event) == ids)


def _usage(usage):
    if not isinstance(usage, dict):
        return None
    return response_metadata({"usage": {"input_tokens": usage.get("inputTokens"),
                                        "cached_input_tokens": usage.get("cacheReadTokens"),
                                        "cache_write_input_tokens": usage.get("cacheWriteTokens"),
                                        "total_tokens": usage.get("totalTokens"),
                                        "output_tokens": usage.get("outputTokens")}})["usage"]


def failure_category(status, error, code):
    """The CLI emits some upstream status codes only in text. Never authorize retry from it."""
    if status in ("timeout", "limit_exceeded", "cancelled"):
        return {"timeout": "timeout", "limit_exceeded": "limit", "cancelled": "interrupted"}[status]
    if not isinstance(error, dict):
        return {2: "unsupported", 3: "configuration", 6: "timeout", 7: "limit", 130: "interrupted"}.get(
            code, "provider-error")
    if error.get("code") in ("STRUCTURED_OUTPUT_INVALID", "REVIEW_RESULT_INVALID", "REVIEW_RESULT_MISSING"):
        return "invalid-report"
    if error.get("category") == "config":
        return "configuration"
    message = error.get("message")
    if isinstance(message, str):
        match = re.match(r"BYOK provider [^ ]+ upstream error: (\d{3})\b", message)
        if match:
            # Text never proves a pre-work rejection, so 408 as timeout cannot enable a retry.
            return REVIEWER_HTTP.get(int(match[1]), "provider-error")
        if message.startswith('Model "') and '" is not available for the "' in message:
            return "model-unavailable"
    return "provider-error"


def final_message(stream, exit_code, expected, allowed_tools, metadata, *, on_denied_report=None,
                  diagnostics_only=False, write_possible=unverified_write, ordinary=False):
    """A denied tool can still produce exit zero and a successful final message."""
    denied_tools = ORDINARY_DENIED_BUILTINS if ordinary else DENIED_BUILTINS
    prefix = ("exec.started", "session.started", "turn.started")
    ids = turn = result = message = None
    denial = stream_error = None
    active = {}
    try:
        for number, event in enumerate(json_events(stream, 6 * RESPONSE_LIMIT + 65536), 1):
            if number == 1:
                ids = _identity(event)
                if not all(isinstance(value, str) and value for value in ids):
                    invalid("stream", "missing MiniMax run identity", event=event)
            if (not _matches(event, ids) or type(event.get("sequence")) is not int
                    or event["sequence"] != number):
                invalid("stream", "inconsistent MiniMax event sequence", event=event)
            kind = event.get("type")
            if result is not None:
                # Only an unknown informational event may follow the terminal result.
                if not _informational(event):
                    invalid("stream", "inconsistent MiniMax event sequence", event=event)
                note_unknown_event(metadata, kind)
                continue
            if number <= len(prefix):
                if kind != prefix[number - 1]:
                    invalid("stream", "unexpected MiniMax startup", event=event)
            elif turn is not None:
                if _informational(event):
                    note_unknown_event(metadata, kind)
                    continue
                result = event.get("result")
                if (kind != "exec.completed" or not isinstance(result, dict)
                        or result.get("type") != "exec.result" or not _matches(result, ids)):
                    invalid("stream", "invalid MiniMax terminal event", event=event, nested=result)
            elif kind in ("turn.completed", "turn.failed"):
                turn = event
            elif kind in ("item.started", "item.updated", "item.completed"):
                item = event.get("item")
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    invalid("stream", "invalid MiniMax item", event=event, nested=item)
                name = arguments = None
                if item.get("type") == "tool_call":
                    call = item.get("toolCall")
                    if isinstance(call, dict):
                        name, arguments = call.get("name"), call.get("arguments")
                    if name in denied_tools:
                        # Only a completed failure under the unconditional deny rule
                        # establishes refusal. A successful or unknown status is unsafe.
                        status = call.get("status")
                        if kind == "item.completed" and type(status) is int and status == 3:
                            note_tool_issue(metadata, "permission_denied", name)
                        elif kind == "item.completed" or status == 2:
                            note_tool_issue(metadata, "out_of_scope", name)
                            denial = "MiniMax used a tool outside the role"
                    elif ordinary:
                        if not isinstance(name, str) or name.startswith("mcp__"):
                            note_tool_issue(metadata, "out_of_scope", name)
                            denial = "MiniMax attempted a tool outside the role"
                        elif kind == "item.completed" and call.get("status") != 2:
                            # An ordinary worker may hit a failing test command
                            # and recover within the turn. Record without denying.
                            note_tool_issue(metadata, "operation_failed", name)
                    elif not isinstance(name, str) or name not in allowed_tools:
                        note_tool_issue(metadata, "out_of_scope", name)
                        # The scope server refuses a name it does not offer, so a read-only role can go on.
                        if not (metadata.get("role") in ("reviewer", "scout") and isinstance(name, str)
                                and name.startswith("mcp__scope__")
                                and (kind != "item.completed" or call.get("status") == 3)):
                            denial = "MiniMax attempted a tool outside the role"
                    elif kind == "item.completed" and call.get("status") != 2:
                        note_tool_issue(metadata, "operation_failed", name)
                        if call.get("status") != 3 or write_possible(name.removeprefix("mcp__scope__"), arguments):
                            denial = denial or "MiniMax role operation did not succeed"
                elif item.get("type") not in ("agent_message", "reasoning"):
                    if not ordinary and item.keys() & _TOOL_KEYS:
                        invalid("stream", "unknown MiniMax item", event=event, nested=item)
                    note_unknown_event(metadata, kind, nested_kind=item.get("type"))
                    continue
                key = item["id"]
                signature = (item["type"], name)
                if kind == "item.started" and key not in active:
                    read_only = isinstance(name, str) and read_only_call(
                        name.removeprefix("mcp__scope__"), arguments)
                    active[key] = (signature, read_only)
                elif kind == "item.started" or key not in active or active[key][0] != signature:
                    invalid("stream", "inconsistent MiniMax item", event=event, nested=item)
                if kind == "item.completed":
                    del active[key]
                    message = item.get("content") if item["type"] == "agent_message" else None
            elif not isinstance(kind, str) or not kind or (
                    not ordinary and (event.keys() & _TOOL_KEYS
                                      or isinstance(event.get("item"), dict) and event["item"].keys() & _TOOL_KEYS)):
                invalid("stream", "unknown MiniMax event", event=event)
            else:
                note_unknown_event(metadata, kind)
    except ProviderFailure as exc:
        # A truncated final line can fail validation while a write is still active.
        stream_error = exc
    finally:
        for (item_type, name), read_only in active.values():
            if item_type == "tool_call" and name in denied_tools:
                note_tool_issue(metadata, "out_of_scope", name)
                # The call never ended, so its refusal is unconfirmed as well as out of scope.
                note_tool_issue(metadata, "operation_incomplete", name)
                denial = denial or "MiniMax did not confirm a built-in refusal"
            elif item_type == "tool_call" and (ordinary or isinstance(name, str) and name in allowed_tools):
                note_tool_issue(metadata, "operation_incomplete", name)
                if not ordinary and not read_only:
                    denial = denial or "MiniMax did not complete a role operation"
            elif item_type == "tool_call":
                note_tool_issue(metadata, "operation_incomplete", name)
                denial = denial or "MiniMax did not complete a call outside the role"
    if not diagnostics_only and denial and (stream_error or result is None):
        raise ProviderFailure(denial, "denied", reason=tool_failure_reason(metadata))
    if stream_error:
        raise stream_error
    if diagnostics_only:
        return
    if result is None and exit_code and ids is None:
        category = failure_category(None, None, exit_code)
        raise ProviderFailure(f"MiniMax exited without a report ({category}, exit {exit_code})", category)
    if result is None:
        invalid("stream", "missing MiniMax terminal event")
    # A denied operation can still be billed. Retain only counters confirmed
    # by both events, and never let a later success authorize the denied turn.
    # Raw JSON equality alone treats a boolean as the integer zero or one.
    # Apply the counter allowlist independently before comparing both events.
    usage = _usage(result.get("usage"))
    agreed = turn.get("usage") == result.get("usage") and _usage(turn.get("usage")) == usage
    complete = turn.get("usageIncomplete", False) is False and result.get("usageIncomplete") is False
    metadata.update(response_source="stdout.exec.completed", usage=usage if agreed and complete else None)
    if denial:
        if (on_denied_report and not exit_code and turn["type"] == "turn.completed"
                and result.get("status") == "succeeded" and isinstance(message, str) and message == result.get("output")):
            on_denied_report(message)
        raise ProviderFailure(denial, "denied", reason=tool_failure_reason(metadata))
    status = result.get("status")
    if exit_code or turn["type"] != "turn.completed" or status != "succeeded":
        # The runtime's retryable flag and upstream error text do not prove
        # that an earlier request or tool had no effects.
        category = failure_category(status, result.get("error"), exit_code)
        raise ProviderFailure(f"MiniMax failed ({category}, exit {exit_code})", category)
    # The native key route reports its concrete billing provider only after a
    # completed response. The requested identity must still match in full.
    actual = ({"providerId": "minimax_api", "modelId": expected["modelId"]}
              if expected.get("providerKind") == "minimax-api-key" else expected)
    if (active or "modelReplacement" in result or "error" in result or "error" in turn or result.get("model") != actual
            or result.get("requestedModel") != expected or turn.get("model") != actual
            or not agreed):
        invalid("envelope", "inconsistent MiniMax turn or model",
                event={"type": "exec.completed", "result": result}, nested=result)
    if not isinstance(message, str) or message != result.get("output"):
        invalid("response", "inconsistent MiniMax final message")
    try:
        return message.encode("utf-8")
    except UnicodeEncodeError:
        invalid("response", "invalid MiniMax text")
