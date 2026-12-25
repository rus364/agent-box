"""Validate the Antigravity turn and its tool events before accepting a response."""
import json
import re

from .agy_launch import ORDINARY_DENIED_TOOLS
from .provider_runner import (
    HTTP_REJECTIONS, RESPONSE_LIMIT, REVIEWER_HTTP, ProviderFailure, invalid, json_events, note_tool_issue,
    note_unknown_event, response_metadata, unverified_denials, unverified_write,
)
from .role_tools import DIAGNOSTIC_TOOLS, read_only_call


COUNTERS = {
    "input_tokens": "input_tokens", "output_tokens": "output_tokens", "total_tokens": "total_tokens",
    "thinking_tokens": "reasoning_output_tokens", "cache_read_tokens": "cached_input_tokens",
    "cache_write_tokens": "cache_write_input_tokens",
}
HTTP_STATUS_NAMES = {
    401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL", 503: "UNAVAILABLE",
}
HTTP_ERROR = re.compile(r"^agent executor error: generating and executing: Error (\d{3}), "
                        r"Message: .*?, Status: ([A-Z_]+), Details: ", re.S)


def _reported_error(stderr):
    lines = [line.removeprefix("AGY_ERROR: ") for line in stderr.splitlines() if line.startswith("AGY_ERROR: ")]
    if len(lines) == 1:
        try:
            error = json.loads(lines[0])
            if isinstance(error, dict):
                return error
        except (ValueError, RecursionError):
            pass
    return {}


def _failure(result, stderr, turns):
    error = result.get("error")
    if result.get("finished_reason") == "print_timeout":
        return "timeout", False
    if not isinstance(error, str) or result.get("finished_reason") != "error":
        return "provider-error", False
    if turns == 0 and error.startswith("invalid model selection ("):
        detail = error.partition("): ")[2]
        if re.match(r"model \S+ is not recognized as a known model or custom model in settings", detail):
            return "model-unavailable", True
        if (re.match(r"--model \S+ conflicts with --effort=", detail)
                or re.match(r"--effort=\S+ is not supported for model ", detail)
                or detail.startswith("invalid effort ")):
            return "unsupported", True
    evidence = _reported_error(stderr)
    code, status = evidence.get("error_code"), evidence.get("status")
    if (type(code) is int and HTTP_STATUS_NAMES.get(code) == status and evidence.get("code_kind") == "http"
            and evidence.get("short_error") == f"{status} (code {code}): {error}"
            and (category := HTTP_REJECTIONS.get(code))):
        # An exhausted subscription window has its own wording and can end a run at any turn.
        return category, turns == 1
    if turns == 1 and (match := HTTP_ERROR.match(error)):
        code, status = int(match[1]), match[2]
        if (HTTP_STATUS_NAMES.get(code) == status
                and type(evidence.get("error_code")) is int and evidence["error_code"] == code
                and evidence.get("code_kind") == "http" and evidence.get("status") == status
                and evidence.get("short_error") == error):
            if category := HTTP_REJECTIONS.get(code):
                return category, True
    return "provider-error", False


def _zero_usage(usage):
    required = set(COUNTERS) - {"cache_write_tokens"}
    return isinstance(usage, dict) and required <= usage.keys() and all(
        type(count) is int and count == 0 for count in usage.values())


def _note_permission_denials(result, metadata, allowed, *, ordinary=False):
    denials = result.get("permission_denials")
    if not isinstance(denials, list):
        if denials:
            note_tool_issue(metadata, "permission_denied")
        return
    if ordinary:
        for entry in denials[:20]:
            name = entry.get("tool_name") if isinstance(entry, dict) else None
            blocked = isinstance(name, str) and (
                name in ORDINARY_DENIED_TOOLS or name.startswith("mcp__") or name == "call_mcp_tool"
            )
            note_tool_issue(metadata, "out_of_scope" if blocked else "permission_denied", name)
        return
    scoped = DIAGNOSTIC_TOOLS if allowed is None else {name.removeprefix("mcp__scope__") for name in allowed}
    for entry in denials[:20]:
        name = entry.get("tool_name") if isinstance(entry, dict) else None
        category = ("out_of_scope" if isinstance(name, str) and name.removeprefix("mcp__scope__") not in scoped
                    else "permission_denied")
        note_tool_issue(metadata, category, name)


def _accept(result, exit_code, stderr, metadata, *, source, initial_turns=None, denial=False, on_denied_report=None,
            ordinary=False):
    status = result.get("status")
    usage = result.get("usage")
    metadata.update(response_source=source, **response_metadata({"usage": {
        normalized: usage.get(native) for native, normalized in COUNTERS.items()
    } if isinstance(usage, dict) else None}))
    response = result.get("response")
    if denial or unverified_denials(result.get("permission_denials")):
        if on_denied_report and not exit_code and status == "SUCCESS" and isinstance(response, str):
            on_denied_report(response)
        label = "tool failure" if ordinary else "scoped tool failure"
        raise ProviderFailure(f"Antigravity reported a {label}; inspect effects", "denied")
    if exit_code or status != "SUCCESS":
        category, recognized = _failure(result, stderr, result.get("num_turns"))
        if (category == "provider-error" and metadata.get("role") == "reviewer"
                and isinstance(result.get("error"), str) and (match := HTTP_ERROR.match(result["error"]))):
            # A read-only reviewer may fall back after activity; the code alone names the cause.
            category = REVIEWER_HTTP.get(int(match[1]), category)
        initial = (exit_code > 0 and status == "ERROR" and recognized and initial_turns is not None
                   and type(result.get("num_turns")) is int and result["num_turns"] == initial_turns
                   and response == "" and "structured_output" not in result and _zero_usage(usage))
        reason = "model and effort combination rejected" if category == "unsupported" else category
        raise ProviderFailure(f"Antigravity failed ({reason}, exit {exit_code}); no task verdict", category,
                              stage="initial-rejection" if initial else "execution", reason=reason)
    if (result.get("error") or result.get("finished_reason") in ("error", "print_timeout")
            or any(line.startswith("AGY_ERROR: ") for line in stderr.splitlines())
            or type(result.get("num_turns")) is not int or result["num_turns"] != 1):
        invalid("envelope", "inconsistent Antigravity terminal status",
                event={"event": "result", "result": result}, nested=result)
    structured = result.get("structured_output")
    if structured is not None and response in ("", None):
        try:
            response = json.dumps(structured, ensure_ascii=False, allow_nan=False)
        except (ValueError, RecursionError):
            invalid("response", "invalid Antigravity structured output")
    if not isinstance(response, str) or not response.strip():
        invalid("response", "Antigravity result has no response text")
    try:
        size = len(response.encode("utf-8"))
    except UnicodeEncodeError:
        invalid("response", "invalid Antigravity text")
    if size > RESPONSE_LIMIT:
        invalid("response", "response exceeds 4 MiB limit")
    return response


def json_message(output, exit_code, stderr, metadata, *, on_denied_report=None, allowed=None):
    """The non-streaming envelope cannot attest to pre-work rejection after initialization."""
    try:
        result = json.loads(output)
    except (ValueError, RecursionError):
        result = None
    if not isinstance(result, dict):
        invalid("envelope", "Antigravity did not return a JSON result")
    _note_permission_denials(result, metadata, allowed)
    return _accept(result, exit_code, stderr, metadata, source="stdout.response",
                   initial_turns=0 if result.get("conversation_id") == "" else None,
                   on_denied_report=on_denied_report)


def _scoped_tool(step, allowed):
    name = step.get("tool_name")
    info = step.get("tool_info")
    if name != "call_mcp_tool" or not isinstance(info, dict) or info.get("name") != name:
        return name, False
    args = info.get("parameters")
    if not isinstance(args, dict):
        return None, False
    name = args.get("ToolName")
    return name, (args.get("ServerName") == "scope" and isinstance(name, str) and name in allowed
                  and isinstance(args.get("Arguments"), dict))


def final_message(stream, exit_code, stderr, model, cwd, allowed, metadata, *, on_denied_report=None,
                  diagnostics_only=False, write_possible=unverified_write, ordinary=False):
    """Bind one terminal result to the assigned model, directory and optional scope agent."""
    conversation = result = None
    activity = user_done = initial_error = failed_step = response_done = denial = False
    # An unknown event proves the CLI did something we cannot read, so it rules out a pre-work
    # classification. It stays apart from activity, which also decides whether a turn is complete.
    unknown_seen = False
    active_tools = {}
    unrecovered_error = False
    active_responses = set()
    try:
        for number, event in enumerate(json_events(stream, 6 * RESPONSE_LIMIT + 65536), 1):
            kind = event.get("event")
            if result is not None:
                # Only an unknown informational event may follow the terminal result.
                if (not isinstance(kind, str) or not kind or kind in ("init", "step_update", "result")
                        or event.keys() & {"tool_name", "tool_info", "tool_call", "toolCall"}):
                    invalid("stream", "events after the Antigravity terminal result", event=event)
                note_unknown_event(metadata, kind)
                unknown_seen = True
                continue
            if kind == "init" and number == 1:
                conversation = event.get("conversation_id")
                init = event.get("init")
                if (not isinstance(conversation, str) or not conversation or not isinstance(init, dict)
                        or init.get("model") != model or init.get("cwd") != str(cwd)
                        or (not ordinary and init.get("agent") != "scope")):
                    reason = ("Antigravity did not start the assigned model and directory" if ordinary else
                              "Antigravity did not start the assigned model, directory and scope agent")
                    invalid("stream", reason, event=event, nested=init)
            elif kind == "result":
                result = event.get("result")
                if not isinstance(result, dict) or result.get("conversation_id") != (conversation or ""):
                    invalid("stream", "Antigravity result has the wrong conversation",
                            event=event, nested=result)
                if conversation is None and result.get("status") == "SUCCESS":
                    invalid("stream", "Antigravity success has no matching initialization",
                            event=event, nested=result)
                _note_permission_denials(result, metadata, allowed, ordinary=ordinary)
            elif kind == "step_update" and conversation:
                step = event.get("step_update")
                if not isinstance(step, dict) or step.get("conversation_id") != conversation:
                    invalid("stream", "Antigravity step has the wrong conversation",
                            event=event, nested=step, nested_type_key="step_type")
                step_type, state = step.get("step_type"), step.get("state")
                if step_type == "user_input" and not (user_done or activity or failed_step) and state == "DONE":
                    user_done = True
                elif step_type == "error_message":
                    # agy can retry a rejected request inside one turn. A bare
                    # pre-output error step can precede a completed response.
                    if (state == "DONE" and user_done and not activity and type(step.get("step_index")) is int
                            and not (step.get("text_delta") or step.get("thinking_delta"))
                            and ("usage" not in step or _zero_usage(step["usage"]))
                            and step.keys() <= {"conversation_id", "step_index", "step_type", "state",
                                                "duration_seconds", "text_delta", "thinking_delta", "usage"}):
                        initial_error = True
                    else:
                        # A later completed response shows that agy recovered.
                        unrecovered_error = True
                elif step_type == "agent_response":
                    activity = True
                    index = step.get("step_index")
                    if type(index) is not int or state not in ("ACTIVE", "DONE"):
                        failed_step = True
                    elif state == "ACTIVE":
                        active_responses.add(index)
                    else:
                        active_responses.discard(index)
                        response_done = True
                        if unrecovered_error:
                            # agy retried inside the turn. The recovery stays visible next to the answer.
                            note_unknown_event(metadata, "step_update", nested_kind="error_message")
                        unrecovered_error = False
                elif step_type in ("tool", "subagent"):
                    activity = True
                    index = step.get("step_index")
                    if ordinary:
                        name = step.get("tool_name")
                        if (step_type == "subagent" or name in ORDINARY_DENIED_TOOLS
                                or (isinstance(name, str) and name.startswith("mcp__")) or name == "call_mcp_tool"):
                            note_tool_issue(metadata, "out_of_scope", name)
                            denial = True
                        elif type(index) is not int or state not in ("ACTIVE", "DONE", "ERROR"):
                            note_tool_issue(metadata, "operation_incomplete", name)
                        elif state == "ERROR":
                            # An ordinary worker may hit a failing command (e.g. tests)
                            # and recover in the same turn. Record without denying.
                            note_tool_issue(metadata, "operation_failed", name)
                            active_tools.pop(index, None)
                        elif state == "ACTIVE":
                            if active_tools.setdefault(index, (name, False)) != (name, False):
                                note_tool_issue(metadata, "operation_incomplete", name)
                        elif active_tools.pop(index, None) != (name, False):
                            # An ordinary worker can report DONE without a paired ACTIVE event.
                            note_tool_issue(metadata, "operation_incomplete", name)
                        continue
                    name, scoped = (_scoped_tool(step, allowed) if step_type == "tool"
                                    else (step.get("tool_name"), False))
                    arguments = step["tool_info"]["parameters"]["Arguments"] if scoped else None
                    signature = (name, read_only_call(name, arguments))
                    if not scoped:
                        note_tool_issue(metadata, "out_of_scope", name or step.get("tool_name"))
                        # Permissions refuse every tool but the scope server's. A read-only role
                        # may try one and go on, so only a completed or open call spoils its answer.
                        if (metadata.get("role") in ("reviewer", "scout") and step_type == "tool" and type(index) is int
                                and step.get("tool_name") not in ORDINARY_DENIED_TOOLS and state in ("ACTIVE", "ERROR")):
                            known = (active_tools.setdefault(index, (name, False)) if state == "ACTIVE"
                                     else active_tools.pop(index, (name, False)))
                            if known != (name, False):
                                note_tool_issue(metadata, "operation_incomplete", known[0])
                                denial = True
                        else:
                            denial = True
                    elif state == "ERROR":
                        note_tool_issue(metadata, "operation_failed", name)
                        denial |= write_possible(name, arguments) or type(index) is not int
                        if type(index) is int:
                            denial |= active_tools.pop(index, signature) != signature
                    elif type(index) is not int or state not in ("ACTIVE", "DONE"):
                        note_tool_issue(metadata, "operation_incomplete", name)
                        denial = True
                    else:
                        info = step["tool_info"]
                        output = info.get("output")
                        if info.get("error") is not None or (isinstance(output, dict)
                                and (output.get("isError") or output.get("error"))):
                            note_tool_issue(metadata, "operation_failed", name)
                            denial |= write_possible(name, arguments)
                        if state == "ACTIVE":
                            matched = active_tools.setdefault(index, signature) == signature
                        else:
                            matched = active_tools.pop(index, None) == signature
                        if not matched:
                            note_tool_issue(metadata, "operation_incomplete", name)
                            denial = True
                elif step_type == "user_input" or not isinstance(step_type, str) or (
                        not ordinary and step.keys() & {"tool_name", "tool_info"}):
                    invalid("stream", "unrecognized Antigravity step",
                            event=event, nested=step, nested_type_key="step_type")
                elif step_type != "system_message":
                    # Unknown steps are recorded, not fatal.
                    note_unknown_event(metadata, "step_update", nested_kind=step_type)
                    unknown_seen = True
            elif kind in ("init", "step_update") or not isinstance(kind, str) or not kind or (
                    not ordinary and event.keys() & {"tool_name", "tool_info", "tool_call", "toolCall"}):
                invalid("stream", "unrecognized Antigravity event", event=event)
            else:
                note_unknown_event(metadata, kind)
                unknown_seen = True
    finally:
        for name, read_only in active_tools.values():
            note_tool_issue(metadata, "operation_incomplete", name)
            if not ordinary and not read_only:
                denial = True
    if diagnostics_only:
        return
    if result is None:
        if denial:
            label = "tool failure" if ordinary else "scoped tool failure"
            raise ProviderFailure(f"Antigravity reported a {label}; inspect effects", "denied")
        invalid("stream", "missing Antigravity terminal result")
    if not denial and result.get("status") == "SUCCESS" and (
            (active_tools and not ordinary) or active_responses or not user_done or not response_done
            or failed_step or unrecovered_error):
        invalid("stream", "incomplete or failed Antigravity turn",
                event={"event": "result", "result": result}, nested=result)
    initial_turns = 0 if conversation is None else 1 if initial_error and not (
        activity or failed_step or unrecovered_error or unknown_seen) else None
    return _accept(result, exit_code, stderr, metadata, source="stdout.result.response", initial_turns=initial_turns,
                   denial=denial, on_denied_report=on_denied_report, ordinary=ordinary).encode("utf-8")
