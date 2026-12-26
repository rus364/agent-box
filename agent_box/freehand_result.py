"""Validate Freehand's live JSON Lines stream without consulting its editable session."""
import io
import json
import os
import re
import shlex

from . import freehand, role_tools
from .freehand_gate import json_object, parse_command
from .provider_runner import (HTTP_REJECTIONS, RESPONSE_LIMIT, ProviderFailure, invalid, json_events,
                              note_tool_issue, note_unknown_event, response_metadata, tool_failure_reason)


_HTTP = re.compile(r"^(?:error:\s*)?(?:HTTP(?: error)?|API error|error code|status code|\S+ answered HTTP)[: ]+(\d{3})\b",
                   re.I)
# Only Freehand's failure header can establish a refusal. The provider's
# detail after the colon can quote other HTTP statuses.
_HTTP_SUMMARY = re.compile(
    r"^(?:\S+ (?:asked for an API key and none was sent|did not accept the (?:API key|ChatGPT sign-in)|"
    r"says the account has no credit or quota left|refused the request|does not know the model \S+ or the address|"
    r"is limiting requests from this account|is failing)|The request is too large for \S+)"
    r" \(HTTP (\d{3})\)(?:, still after retrying for \d+s)?:"
)
# Freehand 0.2.0 appends one status line even when a completed Bash command produced no output.
_EXIT_STATUS_LINE = re.compile(r"(?:\A|\r?\n)\[exit (\d+), [0-9]+(?:\.[0-9]+)?s\]\r?\n?\Z")
_KNOWN_ACTIVITY = frozenset(("text", "thinking", "reasoning", "context_edit", "retry", "transport_fallback",
                             "compaction_start", "compaction", "compaction_failed"))
_KNOWN_EVENTS = frozenset(("session", "result", "model_call", "tool_start", "tool_end", "error", "fatal",
                           *_KNOWN_ACTIVITY))
_TOOL_KEYS = frozenset(("tool_name", "tool_call", "toolCall", "tool"))


def _strip_exit_status(output):
    match = _EXIT_STATUS_LINE.search(output)
    if not match:
        return output, 0
    return output[:match.start()], int(match[1])


def _http_codes(summary, stderr):
    codes = {int(match[1]) for line in [summary, *stderr.splitlines()] if (match := _HTTP.match(line))}
    if match := _HTTP_SUMMARY.match(summary):
        codes.add(int(match[1]))
    return codes


def _rejection(status, exit_code, codes):
    if status == "error" and exit_code == 2 and codes and codes <= {401, 403}:
        return "authentication"
    if status == "stopped_usage_limit" and exit_code == 1 and codes == {429}:
        return "quota"
    if status == "error" and exit_code == 1 and len(codes) == 1:
        return HTTP_REJECTIONS.get(next(iter(codes)))
    return None


REFUSED = object()
_NOT_RUN = re.compile(r"bash: timeout_s [^\n]*; the command was not run")
def _named(word):
    # Any name counts, digits first included; flags, JSON and redirections do not.
    return bool(word) and word[0] not in "-{[" and not _REDIRECTION.match(word)


_REDIRECTION = re.compile(r"\d*[<>]")
_OPERATORS = frozenset((";", "&", "&&", "|", "||", "|&", ";;", "(", ")", "\n"))


# Consume whole shell words, comments and here-strings so a quoted or
# incidental << cannot hide a later command. Only the gate admits commands.
_HEADER_WORD = re.compile(
    r"#.*|<<<|(?:(?P<op><<-?)[ \t]*)?"
    r"""(?P<word>(?:[^ \t;&|()<>\\'"]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)"""
)


def _shell_text(command):
    if "<<" not in command:
        return command
    lines = io.StringIO(command)
    kept = []
    for line in lines:
        text = line.removesuffix("\n")
        pending = []
        for token in _HEADER_WORD.finditer(text):
            if token[0].startswith("#"):
                # shlex would also consume the newline separating the next command.
                text = text[:token.start()]
                break
            if op := token["op"]:
                word = shlex.shlex(token["word"], posix=True)
                word.whitespace = word.commenters = ""
                word.whitespace_split = True
                pending.append((op, word.get_token()))
        kept.append(text)
        # Bash reads pending here-documents in order after any command line, even for refused openers.
        for op, delimiter in pending:
            for body in lines:
                if op == "<<-":
                    body = body.lstrip("\t")
                if body.removesuffix("\n") == delimiter:
                    break
    return "\n".join(kept)


def _misuse(command, allowed):
    """Whether a refused command aimed at another server or a tool outside the role.

    Only words in command position count: quoted prose that mentions a tool
    is not a call, and the gate stopped the command either way.
    """
    if not isinstance(command, str):
        return True
    command = _shell_text(command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        # Bash never ran it either; still judge the destination it names.
        words = re.split(r"([;&|()\n]+)|[ \t]+", command)
        words = [word for word in words if word]
    segment = []
    for word in [*words, ";"]:
        if word not in _OPERATORS and not set(word) <= set(";&|()\n"):
            segment.append(word)
            continue
        # A wrapper such as env or timeout may precede the call; quoted prose
        # stays one word, so a mention inside it never matches.
        start = next((i for i in range(len(segment) - 1)
                      if os.path.basename(segment[i]) == "freehand" and segment[i + 1] == "mcp"), None)
        if start is not None:
            action, server, tool = (segment[start + 2:start + 5] + ["", "", ""])[:3]
            if _named(action) and action not in ("tools", "call"):
                return True
            if action in ("tools", "call") and _named(server) and server != "scope":
                return True
            if server == "scope" and _named(tool) and tool not in allowed:
                return True
        segment = []
    return False


def _event(line):
    try:
        return json_object(line.decode("utf-8"))
    except (ValueError, RecursionError):
        invalid("stream", "invalid Freehand JSON event")


def _confirmed(receipts, name, args, output):
    try:
        digest, evidence = json.loads(receipts.readline())
        if digest != role_tools.call_digest(name, args):
            return False
        output, status = _strip_exit_status(output)
        if status != 0:
            return False
        if not output.strip():
            return evidence is not None and not evidence.strip()
        if evidence is None:
            return True
        # Freehand can render MCP text directly or inside a JSON envelope.
        text = evidence.strip()
        return bool(text) and (text in output or any(json.dumps(text, ensure_ascii=ascii_only)[1:-1] in output
                                                    for ascii_only in (True, False)))
    except (ValueError, TypeError, AttributeError, RecursionError):
        return False


def final_message(stream, exit_code, stderr, model, cwd, allowed, metadata, *, on_denied_report=None,
                  diagnostics_only=False):
    private = cwd.parent
    replies = private / "freehand-replies"
    try:
        with (role_tools.open_private_file(replies) if not diagnostics_only and replies.exists()
              else io.BytesIO()) as receipts:
            return _parse(stream, exit_code, stderr, model, private, allowed, metadata, receipts,
                          on_denied_report, diagnostics_only)
    except OSError:
        invalid("stream", "cannot verify Freehand tool receipts")


def _parse(stream, exit_code, stderr, model, private, allowed, metadata, receipts, on_denied_report, diagnostics_only):
    session = active = result = turn = None
    calls = tools = refused = not_run = 0
    activity = misuse = unconfirmed = False
    try:
        for event in json_events(stream, 6 * RESPONSE_LIMIT + 65536, decode=_event):
            kind = event.get("type")
            if result is not None:
                # Only an unknown informational event may follow the terminal result.
                if (not isinstance(kind, str) or not kind or kind in _KNOWN_EVENTS or kind.startswith("tool")
                        or event.keys() & _TOOL_KEYS or ("delta" in event and not isinstance(event["delta"], str))):
                    invalid("stream", "invalid event or data after Freehand result", event=event)
                note_unknown_event(metadata, kind)
                activity = True
                continue
            if not isinstance(kind, str) or not kind:
                invalid("stream", "invalid event or data after Freehand result", event=event)
            if session is None:
                identifier = event.get("id")
                if (kind != "session" or type(event.get("schema")) is not int or event["schema"] != 1
                        or event.get("resumed") is not False or event.get("version") != freehand.IMAGE_VERSION
                        or not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", identifier)
                        or event.get("path") != str(private / "profile" / "sessions" / identifier)):
                    invalid("stream", "Freehand did not open a fresh private session", event=event)
                session = event["path"]
            elif kind == "session":
                invalid("stream", "repeated Freehand session", event=event)
            elif kind == "result":
                result = event
            elif kind == "model_call":
                if type(event.get("turn")) is not int or event["turn"] < 0 or active is not None:
                    invalid("stream", "invalid Freehand model call", event=event)
                turn = event["turn"]
                calls += 1
            elif kind == "tool_start":
                if active is not None or not calls:
                    invalid("stream", "unmatched Freehand tool start", event=event)
                tools += 1
                args = event.get("args")
                # Freehand's only tool is bash; anything else is not its stream.
                if event.get("name") != "bash" or not isinstance(args, dict):
                    invalid("stream", "unexpected Freehand tool", event=event)
                misuse = False
                try:
                    active = parse_command(args.get("command"), allowed)
                except (ValueError, RecursionError):
                    command = args.get("command") if isinstance(args, dict) else None
                    misuse = _misuse(command, allowed)
                    if misuse:
                        note_tool_issue(metadata, "out_of_scope", "bash")
                    # Only the gate's refusal may answer a command outside the grammar.
                    active = REFUSED
            elif kind == "tool_end":
                output = event.get("result")
                if active is None or event.get("name") != "bash" or not isinstance(output, str):
                    invalid("stream", "unmatched Freehand tool result", event=event)
                if _NOT_RUN.fullmatch(output):
                    # Freehand rejected the arguments before the hook or the command ran.
                    not_run += 1
                    active = None
                    unconfirmed |= misuse
                    continue
                if active is REFUSED:
                    # Models with a shell try shell commands first. The gate
                    # stopped this one before it ran, so it changed nothing.
                    if not output.startswith("bash: blocked by hook:"):
                        note_tool_issue(metadata, "out_of_scope", "bash")
                        unconfirmed = True
                    refused += 1
                    active = None
                    continue
                name, args = active
                if output.startswith("bash: blocked by hook:"):
                    note_tool_issue(metadata, "permission_denied", name)
                elif output.startswith("bash: "):
                    note_tool_issue(metadata, "operation_failed", name)
                elif name is None:
                    stripped, status = _strip_exit_status(output)
                    if status != 0 or not stripped.strip():
                        note_tool_issue(metadata, "operation_failed", name)
                elif not diagnostics_only and not _confirmed(receipts, name, args, output):
                    note_tool_issue(metadata, "operation_failed", name)
                active = None
            elif (kind in ("error", "fatal") or kind.startswith("tool") or event.keys() & _TOOL_KEYS
                  or "delta" in event and not isinstance(event["delta"], str)):
                invalid("stream", "unexpected Freehand error, tool or malformed delta", event=event)
            else:
                if kind not in _KNOWN_ACTIVITY:
                    note_unknown_event(metadata, kind)
                # Context edits, deltas and other activity cannot establish
                # that a subsequent error rejected the initial request.
                activity = True
    finally:
        if active is not None:
            note_tool_issue(metadata, "operation_incomplete", "bash" if active is REFUSED else active[0])
            unconfirmed |= active is REFUSED and misuse
    if diagnostics_only:
        return
    if result is None or result.get("session") != session or result.get("model") != model:
        invalid("stream", "missing Freehand result or mismatched session or model", event=result)
    summary, status, usage = result.get("summary"), result.get("status"), result.get("usage")
    if not isinstance(summary, str) or not isinstance(status, str) or not isinstance(usage, dict):
        invalid("envelope", "malformed Freehand result", event=result)
    counters = ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in (*counters, "model_calls", "tool_calls")):
        invalid("envelope", "invalid Freehand usage counters", event=result)
    metadata.update(response_source="stdout.result.summary", **response_metadata({"usage": {
        "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
        "cached_input_tokens": usage["cached_tokens"], "cache_write_input_tokens": usage["cache_write_tokens"],
    }}))
    try:
        gate_refusals = len((private / "tool-refused").read_text().splitlines())
    except FileNotFoundError:
        gate_refusals = 0
    if refused:
        metadata["refused_commands"] = refused
    if ((private / "tool-failed").exists() or receipts.read(1) or bool(tools - not_run) != (private / "tool-called").exists()
            or gate_refusals != refused):
        note_tool_issue(metadata, "operation_failed")
    if metadata.get("provider_tool_issues"):
        # A read-only role may try a call outside it and go on once the hook refused it.
        # A refusal the gate did not count adds operation_failed above and stays fatal.
        if (metadata.get("role") not in ("reviewer", "scout") or unconfirmed
                or metadata["provider_tool_issues"] != [{"category": "out_of_scope", "tool": "bash"}]):
            if on_denied_report and not exit_code:
                on_denied_report(summary)
            raise ProviderFailure("Freehand reported a denied or incomplete operation. Inspect effects", "denied",
                                  reason=tool_failure_reason(metadata))
    failed = bool(exit_code or status != "done")
    # Freehand announces every model call but counts only answered ones, so a refused last call is not in usage.
    if usage["model_calls"] not in ({calls, calls - 1} if failed else {calls}) or usage["tool_calls"] != tools:
        invalid("stream", "Freehand usage does not match the event stream", event=result)
    if failed:
        if exit_code in (129, 130, 137, 143):
            raise ProviderFailure("Freehand was interrupted", "interrupted")
        # Fallback needs a clean rejection even when cost is only an estimate.
        cost = usage.get("cost_usd", 0)
        initial = (not tools and not activity and calls <= 1 and turn in (None, 1)
                   and not any(usage[key] for key in counters) and type(cost) in (int, float) and cost == 0)
        codes = _http_codes(summary, stderr)
        category = _rejection(status, exit_code, codes)
        # The status is the only trace of the refusal: scoped runs keep no stream.
        answered = "the provider answered HTTP " + ", ".join(map(str, sorted(codes))) if codes else ""
        detail = f": {answered}" if answered else ""
        if initial and category:
            raise ProviderFailure(f"Freehand rejected the initial request ({category}){detail}", category,
                                  stage="initial-rejection", reason=answered)
        if category == "authentication":
            raise ProviderFailure(f"Freehand authentication failed during the run{detail}", category, reason=answered)
        raise ProviderFailure(f"Freehand failed (exit {exit_code}){detail}", reason=answered)
    if not calls or not summary.strip() or result.get("error"):
        invalid("response", "incomplete Freehand response")
    try:
        return summary.encode("utf-8")
    except UnicodeEncodeError:
        invalid("response", "invalid Freehand text")
