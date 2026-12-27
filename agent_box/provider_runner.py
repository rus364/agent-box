"""Fresh CLI contexts with explicit models: a reviewer's verdict, or a delegate's Markdown."""
from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import hashlib
import html
import io
import json
import math
import os
import re
import select
import shlex
import signal
import socket
import stat
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired
from urllib.parse import unquote, urlsplit

from . import pidfd, review_supervisor
from .atomicio import atomic_write_bytes, atomic_write_json
from .errors import AgentBoxError, FunesScopeError
from .external_config import toml_string
from .markdown import (BLOCK_TAG_NAME, INLINE_TARGET, OPEN_TAG_END, code_spans, escaped, link_targets,
                       report_fences, standalone_controls)
from .paths import SESSION_TEMP_ROOT, WORKFLOW_STATE, coordinator_path
from .plan_sync import SYNC_LINE, outcome, recovery_path
from .sessions import SESSION_ENV
from .timeout_notice import format_limit, worker_wrap_up_notice
from .workflow_state import open_directory, owned_storage_directory, storage_directories


# Failures retain bounded raw bytes privately, never provider text in public evidence.
RESPONSE_LIMIT = 4 * 1024 * 1024
DIAGNOSTIC_STREAM_LIMIT = 1024 * 1024
STDERR_LIMIT = 64 * 1024
DIAGNOSTIC_MAX_FILES = 20
DIAGNOSTIC_MAX_AGE = 7 * 24 * 3600
STREAM_LIMIT = 8 * 1024 * 1024
# Repeated partial messages and tool output can dwarf the final answer.
CAPTURE_LIMIT = 128 * 1024 * 1024
SYNC_EXECUTOR_ENV = "AGENT_BOX_SYNC_EXECUTOR"
CLAUDE_NATIVE_OVERRIDE_ENV = ("CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_EFFORT_LEVEL")
NOTICE_LEAD_SECONDS = 600


def timeout_notice_lead(timeout):
    """Warn ten minutes before the hard limit, or one sixth of the limit when shorter."""
    return min(NOTICE_LEAD_SECONDS, timeout / 6)


def timeout_notice_delay(timeout):
    """Seconds after launch when a managed worker receives its wrap-up notice."""
    return max(0.0, timeout - timeout_notice_lead(timeout))


def worker_time_limit_note(timeout_seconds):
    """State the run limit and required final report for managed workers."""
    return (f"Run time limit: {format_limit(timeout_seconds)}. Before the limit ends, finish with a final "
            "report listing finished work, remaining work and checks not run.")


def timeout_error_message(timeout, *, role="worker"):
    """Name the elapsed limit, setting, menu path and kept checkout edits."""
    tail = ("Any file changes were kept in the checkout."
            if role == "worker" else "Inspect work before retrying.")
    return (f"Timed out after {format_limit(timeout)}. "
            "Adjust workflow.timeout_seconds (agent-box config > Workflow > Delegation). "
            + tail)


def timeout_notice_command(private, root, fmt):
    """Build an isolated hook command, freezing the script out of an editable checkout."""
    import agent_box
    hook_script = Path(agent_box.__path__[0]) / "timeout_notice.py"
    if hook_script.parent.is_relative_to(Path(root).resolve()):
        frozen_hook = private / "timeout_notice.py"
        atomic_write_bytes(frozen_hook, hook_script.read_bytes(), 0o400)
        hook_script = frozen_hook
    notice_state = private / "timeout-notice.json"
    return shlex.join([sys.executable, "-B", "-I", "-S", "-X", "utf8",
                       str(hook_script), str(notice_state), fmt]), notice_state


def codex_hook_trust_hash(hook_command):
    """Codex 0.180.0 trusts a session-flag hook by the SHA-256 of its compact sorted JSON."""
    payload = json.dumps(
        {
            "event_name": "post_tool_use",
            "hooks": [{"async": False, "command": hook_command, "timeout": 600, "type": "command"}],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_time_notice_hook(provider, role, profile, private, root):
    """Write a private-profile wrap-up hook for a managed worker."""
    if role != "worker":
        return None
    if provider == "mcode":
        hook_command, notice_state = timeout_notice_command(private, root, "post_tool_use")
        atomic_write_json(profile / "hooks.json", {
            "enabled": True,
            "hooks": {"PostToolUse": [{"matcher": "*", "hooks": [
                {"type": "command", "command": hook_command, "timeout": 5},
            ]}]},
        }, 0o600)
        return notice_state
    if provider == "agy":
        from .paths import agy_hooks_path
        hook_command, notice_state = timeout_notice_command(private, root, "pre_invocation")
        atomic_write_json(agy_hooks_path(profile), {
            "agent-box-time": {"enabled": True, "PreInvocation": [
                {"type": "command", "command": hook_command},
            ]},
        }, 0o600)
        return notice_state
    return None


def _claude_user_message(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False) + "\n"


class _ClaudeResultScanner:
    """Incrementally scan a growing stdout file via pread without moving its offset."""

    def __init__(self, fd, limit):
        self.fd = fd
        self.limit = limit
        self.offset = 0
        self.pending = bytearray()
        self.skipping = False
        self.found = False

    def poll(self):
        if self.found:
            return True
        while True:
            try:
                chunk = os.pread(self.fd, 65536, self.offset)
            except OSError:
                return self.found
            if not chunk:
                return self.found
            self.offset += len(chunk)
            while chunk:
                newline = chunk.find(b"\n")
                if newline < 0:
                    if not self.skipping:
                        if len(self.pending) + len(chunk) <= self.limit:
                            self.pending.extend(chunk)
                        else:
                            self.pending.clear()
                            self.skipping = True
                    break
                part, chunk = chunk[:newline], chunk[newline + 1:]
                if self.skipping:
                    self.skipping = False
                    continue
                if len(self.pending) + len(part) <= self.limit:
                    self.pending.extend(part)
                    if b'"result"' in self.pending:
                        try:
                            event = json.loads(self.pending)
                        except (ValueError, UnicodeError, RecursionError):
                            event = None
                        if isinstance(event, dict) and event.get("type") == "result":
                            self.pending.clear()
                            self.found = True
                            return True
                self.pending.clear()


def _claude_stream_communicate(process, stdout, prompt, timeout):
    """Stream the prompt and one wrap-up notice to a Claude worker, closing stdin after result."""
    started = time.monotonic()
    deadline = started + timeout
    notice_at = started + timeout_notice_delay(timeout)
    notice_sent = False
    stdin = process.stdin
    stdin_fd = stdin.fileno()
    stdin_open = True
    outbound = bytearray(_claude_user_message(prompt).encode("utf-8"))
    outbound_pos = 0
    scanner = _ClaudeResultScanner(stdout.fileno(), 6 * RESPONSE_LIMIT + 4096)

    def close_stdin():
        nonlocal stdin_open
        if stdin_open:
            stdin_open = False
            with contextlib.suppress(OSError):
                stdin.close()

    def queue_notice(now):
        nonlocal notice_sent
        notice_sent = True
        outbound.extend(_claude_user_message(worker_wrap_up_notice(deadline - now)).encode("utf-8"))

    def flush_outbound():
        nonlocal outbound_pos
        while stdin_open and outbound_pos < len(outbound):
            try:
                written = os.write(stdin_fd, memoryview(outbound)[outbound_pos:])
            except BlockingIOError:
                return
            except OSError:
                # Child closed stdin before exit; keep waiting for its exit status.
                close_stdin()
                return
            if not written:
                close_stdin()
                return
            outbound_pos += written
        if outbound_pos == len(outbound):
            outbound.clear()
            outbound_pos = 0

    try:
        os.set_blocking(stdin_fd, False)
        while True:
            now = time.monotonic()
            if process.poll() is not None:
                return
            if scanner.poll():
                close_stdin()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutExpired(process.args, timeout)
                process.wait(timeout=remaining)
                return
            if stdin_open and not notice_sent and now >= notice_at:
                queue_notice(now)
            if stdin_open and outbound:
                flush_outbound()
            now = time.monotonic()
            if now >= deadline:
                raise TimeoutExpired(process.args, timeout)
            wait = min(0.05, deadline - now)
            if stdin_open and not notice_sent and notice_at > now:
                wait = min(wait, notice_at - now)
            if stdin_open and outbound:
                poll = select.poll()
                poll.register(stdin_fd, select.POLLOUT)
                poll.poll(max(1, int(wait * 1000)))
            else:
                time.sleep(wait)
    finally:
        close_stdin()


_CLAUDE_STREAM_EVENTS = frozenset((
    "system", "assistant", "user", "result", "stream_event", "rate_limit_event",
    "control_request", "control_response", "tool_progress", "tool_use_summary", "auth_status",
))
_CODEX_EVENTS = frozenset((
    "thread.started", "turn.started", "turn.completed", "turn.failed", "error",
    "item.started", "item.updated", "item.completed",
))
_CODEX_ITEMS = frozenset((
    "agent_message", "reasoning", "command_execution", "file_change", "tool_call",
    "mcp_tool_call", "web_search", "todo_list", "error",
))


def claude_stream_result(stream, *, metadata=None):
    """Extract the final result event from a Claude stream-json capture."""
    result = None
    # A UTF-8 byte in the answer can occupy up to six bytes in the JSON string.
    for event in json_events(stream, 6 * RESPONSE_LIMIT + 4096):
        kind = event.get("type")
        if kind == "result":
            result = event
        elif isinstance(kind, str) and kind and kind not in _CLAUDE_STREAM_EVENTS:
            note_unknown_event(metadata, kind)
    if result is None:
        return b""
    try:
        return json.dumps(result, ensure_ascii=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeEncodeError):
        return b""


def require_sync_coordinator():
    """Diagnose accidental recursion before configuration or read-only lock access."""
    if os.environ.get(SYNC_EXECUTOR_ENV) == "1":
        raise AgentBoxError("Already a managed sync agent; use the scoped tracker tool. "
                            "Workflow sync launch/results/recovery belong to the coordinator")


class Interrupted(Exception):
    pass


# A background shell may have ignored SIGINT. The detached provider must still
# stop when its launcher receives a cancellation signal.
CANCEL_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGTSTP)


@contextlib.contextmanager
def cancellable():
    """Outside a provider exchange, every cancellation signal acts like Ctrl-C.

    Their default action skips every handler, so a caller that already reserved
    a round or a sync could not record that it was cancelled during setup.
    """
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    handlers = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in CANCEL_SIGNALS:
                handlers[signum] = signal.signal(signum, interrupt)
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


@contextlib.contextmanager
def _managed_signals():
    """Allow interruption of a blocking exchange only after its cleanup is armed."""
    pending = communicating = False
    handlers = {}

    def interrupt(signum, frame):
        nonlocal pending
        if not pending:
            pending = True
            if communicating:
                raise Interrupted(signum)

    def communicate(process, prompt, timeout, *, stream_stdout=None):
        nonlocal communicating
        try:
            communicating = True
            if pending:
                raise Interrupted
            if stream_stdout is not None:
                _claude_stream_communicate(process, stream_stdout, prompt, timeout)
            else:
                process.communicate(prompt, timeout=timeout)
        finally:
            communicating = False

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in CANCEL_SIGNALS:
                handlers[signum] = signal.signal(signum, interrupt)
        yield communicate
    except (Interrupted, KeyboardInterrupt):
        pending = True
    except ProviderFailure:
        # A cancelled launch must not take a pre-work fallback.
        if not pending:
            raise
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
    if pending:
        raise ProviderFailure("Managed execution was interrupted by a signal before a provider response",
                              "interrupted") from None


def note_tool_issue(metadata, category, name=None):
    """Provider event fields may carry arbitrary text, even in a tool name."""
    from .mcode_launch import DENIED_BUILTINS
    from .role_tools import DIAGNOSTIC_TOOLS

    if category not in ("out_of_scope", "operation_failed", "operation_incomplete", "permission_denied"):
        return
    item = {"category": category}
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", name):
        scoped_name = name.removeprefix("mcp__scope__")
        if scoped_name in DIAGNOSTIC_TOOLS:
            item["tool"] = scoped_name
        elif category == "out_of_scope" or category == "permission_denied" and name in DENIED_BUILTINS:
            item["tool"] = name
    issues = metadata.setdefault("provider_tool_issues", [])
    if item not in issues and len(issues) < 20:
        issues.append(item)


def tool_failure_reason(metadata):
    categories = {issue["category"] for issue in metadata.get("provider_tool_issues", ())}
    return ", ".join(reason for category, reason in (
        ("out_of_scope", "tool outside role scope"),
        ("permission_denied", "tool permission refused"),
        ("operation_failed", "scoped tool operation failed"),
        ("operation_incomplete", "scoped tool operation incomplete"),
    ) if category in categories) or None


class ProviderFailure(AgentBoxError):
    # A provider reports its own request timeouts too; only the launcher knows that the whole run was cut off.
    time_limit = False

    def __init__(self, message, category="provider-error", *, stage="execution", reason=None):
        super().__init__(message)
        self.category = category
        self.stage = stage
        self.reason = reason or category
        self.diagnostic = {}
        self.sync_read_only = False

    @property
    def before_work(self):
        return self.stage in ("preflight", "launch", "initial-rejection")


_SAFE_KEY = re.compile(r"[A-Za-z0-9_.:/-]{1,64}")
_MAX_SHAPE_KEYS = 32


def _safe_label(value):
    if isinstance(value, str) and _SAFE_KEY.fullmatch(value):
        return value
    return f"<{type(value).__name__}>" if value is not None else None


def _safe_keys(mapping):
    if not isinstance(mapping, dict):
        return []
    keys = sorted(key for key in mapping if isinstance(key, str) and _SAFE_KEY.fullmatch(key))
    result = keys[:_MAX_SHAPE_KEYS]
    if len(keys) > _MAX_SHAPE_KEYS:
        result.append(f"...(+{len(keys) - _MAX_SHAPE_KEYS})")
    return result


def event_shape(event, *, nested=None, nested_type_key="type"):
    """Capture event/item types and sorted top-level field names without values or secrets."""
    if not isinstance(event, dict):
        return {"type": f"<{type(event).__name__}>", "fields": []}
    kind = event.get("type") if "type" in event else event.get("event")
    shape = {"type": _safe_label(kind), "fields": _safe_keys(event)}
    if isinstance(nested, dict):
        if nested_type_key in nested:
            shape[nested_type_key if nested_type_key != "type" else "item_type"] = _safe_label(nested.get(nested_type_key))
        shape["item_fields" if nested_type_key == "type" else "step_fields"] = _safe_keys(nested)
    return shape


def note_unknown_event(metadata, kind, *, nested_kind=None):
    """Record a skipped unknown event or step/item type without storing payload values."""
    if metadata is None:
        return
    item = {"type": _safe_label(kind)}
    if nested_kind is not None:
        item["nested"] = _safe_label(nested_kind)
    entries = metadata.setdefault("unknown_events", [])
    if item not in entries and len(entries) < 20:
        entries.append(item)


def _issue_labels(issues):
    return [f"{item['category']}:{item['tool']}" if item.get("tool") else item["category"]
            for item in issues[:5]]


def stream_warnings(metadata, *, include_tool_issues=True):
    """Build compact warning sentences for stream oddities and tool issues."""
    warnings = []
    if unknown := metadata.get("unknown_events"):
        labels = [f"{item['type']}:{item['nested']}" if item.get("nested") else str(item["type"])
                  for item in unknown[:5]]
        warnings.append(f"Skipped stream events ({', '.join(labels)}); "
                        "check the effects in the working tree.")
    if include_tool_issues and (issues := metadata.get("provider_tool_issues")):
        warnings.append(f"Provider reported tool issues ({', '.join(_issue_labels(issues))}); "
                        "check the effects in the working tree.")
    return warnings


def _recovery_warning(exc, metadata):
    parts = [f"category={exc.category}", f"reason={exc.reason}"]
    if issues := metadata.get("provider_tool_issues"):
        parts.append("tool_issues=" + ",".join(_issue_labels(issues)))
    return (f"Recovered finished answer after stream warning ({'; '.join(parts)}); "
            "check the effects in the working tree.")


def invalid(stage, reason, *, event=None, nested=None, nested_type_key="type"):
    exc = ProviderFailure(f"Invalid provider report ({stage}: {reason}); no acceptance recorded",
                          "invalid-report", stage=stage, reason=reason)
    if event is not None:
        exc.stream_failure = event_shape(event, nested=nested, nested_type_key=nested_type_key)
    raise exc


VERDICT_LINE = re.compile(r"^[ \t>#*_`]*Verdict[*_`]*[ \t]*:")
VERDICT = re.compile(r"^[ \t#*_]*Verdict[*_]*:[*_ \t]*(PASS|NEEDS_WORK|INCONCLUSIVE)[*_ \t.]*$")
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_SEVERITY = r"\[(" + "|".join(SEVERITIES) + r")\]"
_LOG_LEVEL = re.compile(r"(?<=[ \t])" + _SEVERITY + r"(?=[ \t]+\S)")
_BULLET = r"(?:[-*+]|[0-9]{1,9}[.)])[ \t]+"
COVERAGE_LINE = re.compile(r"^[#*_]*Coverage[*_]*[ \t]*:[ \t]*\S", re.I)
_LINE_SPEC = r":[1-9][0-9]*(?:[-–][1-9][0-9]*)?"
_SPAN_1 = r"(?P<_q1>\x60+)(?!\x60)(?:(?!(?<!\x60)(?P=_q1)(?!\x60))[^\r\n])+?" + _LINE_SPEC + r"[ \t]*(?<!\x60)(?P=_q1)(?!\x60)"
_SPAN_2 = r"(?P<_q2>\x60+)(?!\x60)(?:(?!(?<!\x60)(?P=_q2)(?!\x60))[^\r\n])+?(?<!\x60)(?P=_q2)(?!\x60)" + _LINE_SPEC
FINDING = re.compile(
    r"^[ \t]*" + _BULLET + _SEVERITY
    + r"[ \t]+(" + _SPAN_1 + r"|" + _SPAN_2 + r"|\S(?:(?![ \t][—–-][ \t])[^\r\n])*?" + _LINE_SPEC
    + r"|(?P<unlocated>[^\s:](?:(?![ \t][—–-][ \t])[^:\r\n])*?))"
    + r"[ \t]+[—–-][ \t]+(?=\S)"
    # A leading severity label after the separator means two findings were joined.
    + r"(?![*_]*\[(?i:" + "|".join(SEVERITIES) + r")\]|[*_]{2}(?i:" + "|".join(SEVERITIES) + r")[*_]{2}"
    + r"|(?(unlocated)(?:" + "|".join(SEVERITIES) + r")\b|(?!)))"
)
_BREAK = re.compile(r"<(?:br|" + BLOCK_TAG_NAME + ")" + OPEN_TAG_END
                    + r"|</(?:br|" + BLOCK_TAG_NAME + r")\s*>", re.I | re.ASCII)
_LABEL = re.compile(r"\[([^\[\]\r\n]*)")
_LEADING_LABEL = re.compile(
    r"(?:[-+>*\#_~`\\ \t]|[0-9]{1,9}[.)][ \t])*\[[^\[\]]*(?:\]|" + INLINE_TARGET.pattern + r")[*_~`:]*[ \t]+", re.X)
_AFTER_LINK = re.compile(r"(?:[*_~:)\x60]|</\w+>)*\s+")
_HEADING_MARKS = re.compile(r"(?:[\s*_~>#:.,]|<[a-zA-Z][\w-]*" + OPEN_TAG_END + r"|</[\w-]+\s*>)*")
_PROBLEM = re.compile(r"[—–-]\s+")
_COORDINATE = re.compile(r"(?::|#L)[0-9]")
_LOCATION_BREAK = re.compile(r"\s[—–-]\s+|(?::|#L)[0-9]+(?:[-–]L?[0-9]+)?(?=[:\s\x60])")
_SOURCE_END = re.compile(r"(?::|#L)[0-9]+(?:[-–]L?[0-9]+)?[\])>*_~\x60]*\s+[—–-]\s+")
_LOCATION = re.compile(r"\S+(?::|#L)[0-9]|\[?[^\[\]]*(?::|#L)[0-9]+(?:\]|:\s|\s+[—–-]\s+)")
_SOURCE_LINK = re.compile(r"[*_`~]*\[[^\]]*" + INLINE_TARGET.pattern, re.X)
# A reserved bullet or field ends at punctuation too. Other words need
# a separated label so that prose like "high-level" stays ordinary text.
_BARE_LABEL = re.compile(r"[\W\d_]*(?:x\][\W_]*)?(?P<field>severity[\W_]+)?(?P<level>"
                         + "|".join(SEVERITIES) + r")(?:(?P<suffix>[*_~:)\x60.,|]*)(?:\s+|$)|(?=[\W_]))", re.I)
# Consume adjacent punctuation together, so repeated list markers cannot
# force a fresh scan of the same prefix for every bullet.
_FIELD_PREFIX = r"(?<![^\W\d_])severity[\W_][\W\d_]*"
# A linked heading such as [low severity](<guide>) is already complete.
_FIELD_END = re.compile(r"(?<![^\W\d_])severity[\]*_~` \t]*[:=—–-][\W_]*$", re.I)
_JOINED_START = re.compile(_BULLET + r"(?:\[x\][ \t]+)?[\W\d_]*|" + _FIELD_PREFIX, re.I)
_ENTITY = re.compile(r"&(?:#[xX][0-9a-fA-F]{1,6}|#[0-9]{1,7}|[a-zA-Z0-9]{1,32});")


def pending_field(text):
    return _FIELD_END.search(re.sub(r"<[^<>]*>", "", decode_entities(text)))


def mask_log_level(line):
    """A fenced log may have a level between a prefix and a diagnostic.

    Keep fields, bullets and possible source references visible, including
    an additional finding on the same line.
    """
    level = _LOG_LEVEL.search(line)
    if not level:
        return line
    prefix = line[:level.start()]
    if (not re.search(r"\w", prefix) or prefix.lstrip().startswith(("#", ">")) or "<" in prefix
            or _ENTITY.search(line) or level.start() in joined_labels(line)
            or _COORDINATE.search(line, level.end()) or _PROBLEM.match(line[level.end():].lstrip())):
        return line
    return line[:level.start()] + "..." + line[level.end():]


def marker_lines(text, fences):
    """Check a wrapped source against the preceding finding without joining valid bullets."""
    previous = ""
    in_finding = False
    closing = -1
    for index, line in enumerate(text.splitlines()):
        if index < closing:
            line = mask_log_level(line)
        closing = fences.get(index, closing)
        stripped = line.lstrip()
        if not stripped:
            in_finding = False
            continue
        if in_finding and stripped != line and not FINDING.match(line):
            # The standalone pass must see the same quoted examples as the
            # combined scan. Keep unquoted labels and quoted prefixes visible.
            line = mask_examples(line, continuation=True)
        else:
            in_finding = bool(FINDING.match(line))
        if previous:
            # Keep the continuation's own validation too. It may contain
            # malformed syntax even when the first line is unambiguous.
            if not FINDING.match(line) and (FINDING.match(previous) and _COORDINATE.search(line) or pending_field(previous)):
                yield previous + "\n" + line
            else:
                yield previous
        previous = line
    if previous:
        yield previous


def finding_markers(line):
    """Only FINDING accepts a label. Detect malformed labels before they can lower the ceiling."""
    if finding := FINDING.match(line):
        # A rendered line break can come between a second label and its
        # source. Check the full explanation before splitting it into blocks.
        yield from joined_severities(line[finding.end():])
    start = 0
    spans = code_spans(line)
    span = next(spans, None)
    targets = link_targets(line)
    target = None
    for boundary in _BREAK.finditer(line):
        while span and span[1] <= boundary.start():
            span = next(spans, None)
        if (span and span[0] <= boundary.start()) or escaped(line, boundary.start()):
            continue
        # Angle-delimited destinations and quoted titles are not HTML.
        while not target or target[1] <= boundary.start():
            target = next(targets, (len(line), len(line)))
        if target[0] <= boundary.start():
            continue
        yield from severity_labels(line[start:boundary.start()])
        start = boundary.end()
    yield from severity_labels(line[start:])


def location_follows(line, start):
    # Both the caption and the destination can carry a source coordinate.
    link = _SOURCE_LINK.match(line, start)
    return bool(_LOCATION.match(line, start) or link and _COORDINATE.search(link[0]))


def bare_severity(line, *, location=False):
    """A field or standalone heading can introduce a finding on the next line."""
    plain = re.sub(r"(?<!\]\()<[^<>]*>", "", line)
    label = _BARE_LABEL.match(plain)
    if not label:
        return None
    prefix = plain[:label.start("level")]
    if prefix.rfind("[") > prefix.rfind("]"):
        return None  # handled as a bracketed label or link
    rest = plain[label.end():]
    level, suffix = label["level"], label["suffix"]
    # A filename can start with a severity word in any case. Only explicit
    # fields or formatted labels can displace the recorded severity here.
    if location and not (label["field"] or suffix or prefix.strip()):
        return None
    # Uppercase severity bullets are reserved even if their source wraps
    # onto a later line. Title-case prose can still describe high effort.
    if level.isupper() and re.search(_BULLET, prefix):
        return level
    if label["field"] or not rest or _PROBLEM.match(rest):
        return level.upper()
    if suffix is None:
        return None
    # Ordinary prose can describe high effort and cite its implementation.
    # A decorated or uppercase label can also put its source after the problem.
    if (":" in suffix or location_follows(plain, label.end()) or _SOURCE_END.search(rest)
            or (suffix or level.isupper()) and _COORDINATE.search(rest)):
        return level.upper()
    return None


def decode_entities(line):
    return _ENTITY.sub(lambda m: html.unescape(m[0]), line) if "&" in line else line


def joined_starts(text):
    # Preserve offsets for comparison with coordinates in link targets.
    plain = re.sub(r"<[^<>]*>", lambda tag: " " * len(tag[0]), text)
    return _JOINED_START.finditer(plain)


def joined_level(text, *, source=None, problem=None, prose=False):
    """A list marker or explicit field can introduce the same label as at line start."""
    for start in joined_starts(text):
        if label := _BARE_LABEL.match(start.string, start.start()):
            prefix = start.string[start.start():label.start("level")]
            if prefix.rfind("[") > prefix.rfind("]"):
                continue  # bracketed_severities distinguishes links from labels
            # An explicit field or decorated list label starts another
            # issue even if the reviewer forgot the source entirely.
            if label["field"] or label["level"].isupper():
                return label["level"].upper()
            if prose:
                continue  # Title-case emphasis is also used in ordinary evidence.
            if label["suffix"]:
                return label["level"].upper()
            if label["suffix"] is None and not _PROBLEM.match(start.string, label.end()):
                continue
            if source is not None and label.start("level") >= source:
                continue
            if problem is not None and label.start("level") >= problem and not location_follows(text, label.end()):
                continue
            return label["level"].upper()
    return None


def prose_examples(line):
    """Quoting just the value of an explicit field does not quote the field."""
    previous = 0
    for start, end in code_spans(line):
        if not pending_field(line[previous:start]):
            yield start, end
        previous = end


def mask_examples(line, *, continuation=False):
    parts, cursor = [], 0
    for start, end in prose_examples(line):
        example = decode_entities(line[start:end])
        gap = _AFTER_LINK.match(line, end)
        if continuation and not _COORDINATE.search(example):
            continue  # A quoted prefix can still have a source on the next line.
        if (joined_level(example) or any(bracketed_severities(example))) and (
                _COORDINATE.search(example) or not gap or not location_follows(line, gap.end())):
            # Removing the entire prefix could turn later prose into a valid bullet.
            parts.extend((line[cursor:start], "..." if continuation else " "))
            cursor = end
    return "".join([*parts, line[cursor:]]) if parts else line


def report_prose(line, *, explanation=False):
    if explanation:
        line = mask_examples(line)
    if "`" in line:
        # Inline examples in prose are data. Preserve a quoted severity
        # at the finding prefix or immediately before a source location.
        word = re.search(r"[^\W\d_]", line)
        parts, cursor = [], 0
        for start, end in prose_examples(line):
            if not explanation and (not word or word.start() >= start or "[" not in line[start:end]):
                continue
            gap = _AFTER_LINK.match(line, end)
            if gap and location_follows(line, gap.end()):
                continue
            parts.extend((line[cursor:start], line[start:end].replace("[", " ")))
            cursor = end
        line = "".join([*parts, line[cursor:]])
    return decode_entities(line)


def joined_severities(explanation):
    """An explicit second finding remains ambiguous even with a malformed separator."""
    text = report_prose(explanation, explanation=True)
    source = max((m.start() for m in _COORDINATE.finditer(text)), default=0)
    problem = max((m.start() for m in _PROBLEM.finditer(text)), default=0)
    yield from bracketed_severities(text, source=source, problem=problem)
    if level := joined_level(text, source=source, problem=problem):
        yield level


def severity_labels(line):
    finding = FINDING.match(line)
    if finding:
        yield finding[1]
        # An incomplete first bullet can consume the next one as its
        # location. Only a single code span can quote the entire path.
        location = finding[2]
        path = location.rsplit(":", 1)[0]
        if next(code_spans(location), None) == (0, len(location)) or next(code_spans(path), None) == (0, len(path)):
            return
        line = re.sub(r"<[^<>]*>", "", decode_entities(finding[2]))
        end = 0
        while label := _LEADING_LABEL.match(line, end):
            end = label.end()
        # Plain brackets are legal in a path. Reserve leading labels,
        # list markers, severity fields and labels after a prior boundary.
        boundary = _LOCATION_BREAK.search(line)
        yield from bracketed_severities(line, filename=range(end, boundary.end() if boundary else len(line)))
        if level := joined_level(line, source=0):
            yield level
        if level := bare_severity(line[end:], location=True):
            yield level
        return
    plain = report_prose(line)
    if level := bare_severity(plain) or joined_level(report_prose(line, explanation=True), prose=True):
        yield level
        return
    yield from bracketed_severities(plain)


def joined_labels(line):
    """A bracketed value after a field is as explicit as one after a bullet."""
    for start in joined_starts(line):
        index = start.string.rfind("[", start.start(), start.end())
        if index >= 0:
            yield index


def bracketed_severities(line, *, filename=None, source=None, problem=None):
    prefixes = set(joined_labels(line))
    leading = _HEADING_MARKS.match(line).end()
    for match in _LABEL.finditer(line):
        label = re.sub(r"<[^<>]*>", "", match[1])
        words = re.findall(r"[^\W\d_]+", label.upper())
        # An explicit severity field can have its own decoration or prefix.
        # Keep the same rules for its value as for a standalone label.
        field = "SEVERITY" in words and words[0] not in SEVERITIES
        if field:
            words = words[words.index("SEVERITY") + 1:]
        explicit = field or match.start() in prefixes
        if not explicit and (filename is not None and match.start() in filename
                             or source is not None and match.start() >= source):
            continue
        if words and words[0] in SEVERITIES:
            # A link can name an effort setting. A linked severity followed
            # by a location or problem separator still introduces a finding.
            target = filename is None and not escaped(line, match.start()) and INLINE_TARGET.match(line, match.end())
            # A linked label can stand alone above its source or contain
            # the only coordinate. Keep prose and effort captions distinct.
            if target and words[1:] in ([], ["SEVERITY"]) and (
                    explicit or match.start() == leading and
                    (_COORDINATE.search(target[0]) or _HEADING_MARKS.fullmatch(line, target.end()))):
                yield words[0]
                continue
            if target or (not explicit and problem is not None and match.start() >= problem):
                # An explanation can mention a label, e.g. "missing [HIGH]
                # marker in f:1". A source immediately after it is ambiguous.
                gap = _AFTER_LINK.match(line, target.end() if target else match.end() + 1)
                if not gap or not (location_follows(line, gap.end()) or _PROBLEM.match(line, gap.end())):
                    continue
            yield words[0]
        elif (joined := "".join(words)) in SEVERITIES:
            yield joined


def redact_report(report, urls, secrets, custom):
    """Clean the final text before parsing findings or handing off a receipt."""
    original = report
    for url in sorted(urls, key=len, reverse=True):
        report = report.replace(url, "<redacted proxy URL>")
        with contextlib.suppress(ValueError):
            proxy = urlsplit(url if "://" in url else "//" + url)
            if proxy.username is not None:
                password = unquote(proxy.password or "")
                basic = unquote(proxy.username) + ":" + password
                secrets.add(base64.b64encode(basic.encode()).decode())
                if proxy.password:
                    secrets.update((proxy.password, password))
                if proxy.username:
                    secrets.update((proxy.username, unquote(proxy.username)))
    # Preserve only validated control syntax. Removing a severity can turn
    # an unresolved high finding into an eligible incremental acceptance.
    values = sorted((value for value in secrets | custom if value and value in report), key=len, reverse=True)
    if not values and original == report:
        return report
    # Match complete values before splitting at line or location boundaries.
    for value in values:
        if any(char.isspace() for char in value):
            report = report.replace(value, "<redacted credential>")

    def clean(text, *, location=False):
        for value in values:
            if value not in text:
                continue
            marker = "<redacted>" if location else "<redacted credential>"
            if value not in secrets and value.isdecimal():
                coordinates = re.search(_LINE_SPEC + r"[ \t]*\x60*\Z", text) if location else None
                end = coordinates.start() if coordinates else len(text)
                text = re.sub(r"(?<!\d)" + value + r"(?!\d)", marker, text[:end]) + text[end:]
            elif value not in secrets and len(value) < 4:
                text = re.sub(r"(?<!\w)" + re.escape(value) + r"(?!\w)", marker, text)
            else:
                text = text.replace(value, marker)
        return text

    def clean_line(line):
        if VERDICT.match(line.rstrip("\r\n")):
            return line
        if SYNC_LINE.match(line):
            with contextlib.suppress(AgentBoxError):
                outcome(line)
                return line
        if finding := FINDING.match(line):
            start, end = finding.span(2)
            orig_coord = re.search(_LINE_SPEC + r"[ \t]*\x60*\Z", finding[2])
            cleaned_loc = clean(finding[2], location=True)
            if orig_coord and not cleaned_loc.endswith(orig_coord[0]):
                invalid("response", "credential overlaps report control syntax")
            return line[:start] + cleaned_loc + clean(line[end:])
        return clean(line)

    def controls(text):
        fences = report_fences(text, VERDICT_LINE, FINDING)
        yield fences is not None
        yield standalone_controls(text, SYNC_LINE, sync=True)
        for line in marker_lines(text, fences or {}):
            if VERDICT_LINE.match(line) or SYNC_LINE.match(line):
                yield line
            else:
                if FINDING.match(line):
                    yield "finding"
                yield from finding_markers(line)

    cleaned = "".join(clean_line(line) for line in report.splitlines(keepends=True))
    if list(controls(original)) != list(controls(cleaned)):
        invalid("response", "credential overlaps report control syntax")
    return cleaned


REVIEW_REPAIR = (
    "Restate your original review in Markdown without doing new work or using tools. Preserve all findings, "
    "their severity, coverage and limitations. Give exactly one Verdict: line (PASS, NEEDS_WORK or INCONCLUSIVE) "
    "and each open finding as - [SEVERITY] path:line — text (LOW, MEDIUM, HIGH or CRITICAL). PASS allows only LOW. "
    "Begin a line about a resolved finding with - Resolved: and never with its severity. "
    "Use INCONCLUSIVE if the original answer does not support a decision."
)


class ReportFormatError(ProviderFailure):
    """The review is complete but its form is ambiguous; its author gets one turn to restate it."""

    def __init__(self, reason):
        super().__init__(f"Invalid provider report (verdict: {reason}); no acceptance recorded",
                         "invalid-report", stage="verdict", reason=reason)

    @property
    def repair(self):
        return f"Your review could not be read: {self.reason}. {REVIEW_REPAIR}"


class VerdictCountError(ReportFormatError):
    """Without one verdict a reviewer that also missed evidence may still restate it as INCONCLUSIVE."""

    def __init__(self, missing):
        super().__init__("response has no Verdict line" if missing else "response has more than one Verdict line")


# A PASS note naming a higher severity may hide a joined finding; fail safe instead.
_ESCALATED_NOTE = re.compile(r"\b(?:MEDIUM|HIGH|CRITICAL)\b|\[(?i:medium|high|critical)\]")


def review_report(text):
    """Parse one decision without guessing between conflicting verdicts.

    Keep LOW observations on PASS separate from actionable findings. The
    original Markdown retains the path and explanation even without a line.
    """
    lines = [line for line in text.splitlines() if VERDICT_LINE.match(line)]
    if len(lines) != 1:
        raise VerdictCountError(not lines)
    verdict = VERDICT.match(lines[0])
    if not verdict:
        raise ReportFormatError("Verdict must be PASS, NEEDS_WORK or INCONCLUSIVE")
    fences = report_fences(text, VERDICT_LINE, FINDING)
    if fences is None:
        raise ReportFormatError("Verdict and findings must be standalone lines outside examples or quotes")
    findings, escalated = [], False
    for line in marker_lines(text, fences):
        match = FINDING.match(line)
        if list(finding_markers(line)) != ([match[1]] if match else []):
            raise ReportFormatError("malformed finding, expected - [SEVERITY] path:line — problem")
        if match:
            findings.append({"severity": match[1], "location": None if match["unlocated"] else match[2]})
            # Only the note's own line; marker_lines may append following prose with a coordinate.
            escalated |= bool(_ESCALATED_NOTE.search(line[match.end():].split("\n", 1)[0]))
    if verdict[1] == "PASS" and findings:
        if escalated or any(item["severity"] != "LOW" for item in findings):
            raise ReportFormatError("PASS must not list findings")
        return {"verdict": "PASS", "findings": [], "notes": findings}
    if verdict[1] == "NEEDS_WORK" and not findings:
        raise ReportFormatError("NEEDS_WORK requires at least one severity-tagged finding")
    return {"verdict": verdict[1], "findings": findings}


def review_finding_texts(text):
    """Locate the numbered finding descriptions in a previously parsed report."""
    fences = report_fences(text, VERDICT_LINE, FINDING) or {}
    return [line[match.end():].split("\n", 1)[0].strip()
            for line in marker_lines(text, fences) if (match := FINDING.match(line))]


def coverage_lines(text):
    """Extract standalone top-level Coverage: disclosures using the shared Markdown boundary parser."""
    lines = text.splitlines()
    fences = report_fences(text, VERDICT_LINE, FINDING) or {}
    fenced = set()
    for start, end in fences.items():
        fenced.update(range(start, end + 1))

    def starts_block(index):
        if index == 0:
            return True
        prev = lines[index - 1]
        return (not prev.strip() or (index - 1) in fenced or prev.startswith("#")
                or prev.rstrip().endswith("-->") or bool(re.match(r"^ {0,3}([-*_])(?:\s*\1){2,}\s*$", prev))
                or VERDICT_LINE.match(prev) or FINDING.match(prev) or COVERAGE_LINE.match(prev))

    candidates = [i for i, line in enumerate(lines)
                  if i not in fenced and COVERAGE_LINE.match(line) and starts_block(i)]
    if not candidates:
        return []
    result = []
    for index in candidates:
        probe = [re.sub(r"(?i)Coverage", "Ok", line, count=1) if (i != index and COVERAGE_LINE.match(line)) else line
                 for i, line in enumerate(lines)]
        if standalone_controls("\n".join(probe), COVERAGE_LINE):
            result.append(lines[index])
    return result


TOKEN_COUNTERS = ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "cache_write_input_tokens",
                  "reasoning_output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def response_metadata(result, *, model_usage=None):
    """Whitelist numeric counters; arbitrary provider keys may contain secrets."""
    def number(value):
        return value if type(value) in (int, float) and 0 <= value <= 1e15 and math.isfinite(value) else None

    usage = result.get("usage")
    safe = {}
    if isinstance(usage, dict):
        for key in TOKEN_COUNTERS:
            safe[key] = number(usage.get(key))
        for key, fields in (("cache_creation", ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")),
                            ("server_tool_use", ("web_search_requests", "web_fetch_requests"))):
            if isinstance(usage.get(key), dict):
                safe[key] = {field: number(usage[key].get(field)) for field in fields}
    if safe.get("reasoning_output_tokens") is None and isinstance(model_usage, dict) and model_usage:
        # A missing model count makes the whole-run total unknown.
        counts = [number(model.get("thinkingTokens")) if isinstance(model, dict) else None
                  for model in model_usage.values()]
        if None not in counts and (total := number(sum(counts))) is not None:
            safe["reasoning_output_tokens"] = total
    # A CLI's own cost figure is priced by the CLI, not billed by an external API; only counters are facts.
    return {"usage": safe or None}


HTTP_REJECTIONS = {401: "authentication", 403: "authentication", 404: "model-unavailable",
                   429: "quota", 500: "unavailable", 502: "unavailable", 503: "unavailable", 504: "unavailable"}
# A request timeout is no pre-work rejection, but a read-only reviewer may still fall back on it.
REVIEWER_HTTP = {**HTTP_REJECTIONS, 408: "timeout"}


def claude_initial_rejection(result):
    """A final quota error can follow edits. Require the CLI's first, unused API turn."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return False
    required = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    if not all(key in usage for key in required):
        return False
    counters = [usage[key] for key in TOKEN_COUNTERS if key in usage]
    for key in ("server_tool_use", "cache_creation", "output_tokens_details"):
        details = usage.get(key, {})
        if not isinstance(details, dict):
            return False
        counters.extend(details.values())
    subagents = result.get("subagent_stats", {})
    cost = result.get("total_cost_usd", 0)
    if not isinstance(subagents, dict) or type(cost) not in (int, float):
        return False
    counters.append(subagents.get("spawned", 0))
    return (result.get("type") == "result" and result.get("is_error") is True
            and result.get("terminal_reason") == "api_error"
            and type(result.get("num_turns")) is int and result["num_turns"] == 1
            and result.get("modelUsage") == {}
            and all(type(count) is int and count == 0 for count in counters)
            and cost == 0
            and usage.get("iterations", []) == [] and result.get("permission_denials", []) == [])


def unverified_denials(denials):
    """A CLI permission refusal precedes dispatch. Malformed evidence proves nothing."""
    return bool(denials) and not (
        isinstance(denials, list) and all(isinstance(entry, dict) and isinstance(entry.get("tool_name"), str)
                                          and entry["tool_name"] for entry in denials))


def _claude_envelope(output, metadata, scope_tools):
    try:
        result = json.loads(output)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(result, dict):
        return None
    denials = result.get("permission_denials")
    if isinstance(denials, list):
        for entry in denials[:20]:
            name = entry.get("tool_name") if isinstance(entry, dict) else None
            kind = "permission_denied"
            if isinstance(name, str):
                allowed = name in scope_tools if scope_tools is not None else name.startswith("mcp__scope__")
                if not allowed:
                    kind = "out_of_scope"
            note_tool_issue(metadata, kind, name)
    return result


def parse_result(provider, returncode, output, stderr, *, metadata=None, on_denied_report=None, scope_tools=None):
    """Read the final message from plain output or a provider's JSON envelope."""
    metadata = metadata if metadata is not None else {}
    if provider == "agy":
        from .agy_result import json_message
        return json_message(output, returncode, stderr, metadata, on_denied_report=on_denied_report,
                            allowed=scope_tools)
    result = _claude_envelope(output, metadata, scope_tools) if provider == "claude" else None
    if result is not None:
        metadata.update(response_metadata(result, model_usage=result.get("modelUsage")))
    envelope = result if result is not None else {}
    denials = envelope.get("permission_denials")
    subtype = envelope.get("subtype")
    failed_envelope = (envelope.get("is_error") or
                       provider == "claude" and (isinstance(subtype, str) and subtype.startswith("error_") or envelope.get("errors")))
    if returncode or failed_envelope:
        # Error details are used for classification locally but never interpolated into evidence.
        message = str(envelope.get("result", ""))
        lowered = (message + str(envelope.get("errors", "")) + stderr).lower()
        claude_account_hold = (provider == "claude" and envelope.get("is_error") is True
                               and message.startswith("Your account is on hold and can't use Claude Code."))
        category = "provider-error"
        status = envelope.get("api_error_status")
        if status is None:
            # Claude can omit the structured status while retaining its own API error prefix.
            match = re.match(r"^API Error: (?:Request rejected \((\d{3})\)|(\d{3})\b)", message)
            if match:
                status = int(match[1] or match[2])
        if metadata.get("role") == "reviewer" and type(status) is int and status in REVIEWER_HTTP:
            # A read-only reviewer may fall back after activity; only the cause matters.
            category = REVIEWER_HTTP[status]
        elif envelope.get("api_error_status") == 404 or "model" in lowered and any(s in lowered for s in ("not found", "unavailable", "not supported", "does not exist")):
            category = "model-unavailable"
        elif (claude_account_hold or envelope.get("api_error_status") in (401, 403)
              or any(s in lowered for s in ("unauthorized", "authentication", "authenticate", "login"))):
            category = "authentication"
        elif envelope.get("api_error_status") == 429 or any(s in lowered for s in ("rate limit", "quota", "usage limit")):
            category = "quota"
        stage = "envelope" if failed_envelope else "execution"
        # An event the stream parser could not read proves the CLI did something, so the
        # turn is no longer a provably unused first request.
        if returncode >= 0 and not metadata.get("unknown_events") and claude_initial_rejection(envelope):
            if type(status) is int and status in HTTP_REJECTIONS:
                category = HTTP_REJECTIONS[status]
                stage = "initial-rejection"
            elif claude_account_hold:
                stage = "initial-rejection"
        reason = subtype if subtype in ("error_max_structured_output_retries", "error_max_turns", "error_during_execution", "error_max_budget_usd") else "provider error envelope" if failed_envelope else "nonzero exit"
        raise ProviderFailure(f"{provider} failed ({category}: {reason}, exit {returncode}); no task verdict",
                              category, stage=stage, reason=reason)
    if provider == "claude":
        if unverified_denials(denials):
            if on_denied_report and isinstance(envelope.get("result"), str):
                on_denied_report(envelope["result"])
            raise ProviderFailure("Claude Code reported denied tool calls; inspect effects", "denied",
                                  reason=tool_failure_reason(metadata))
        if not isinstance(result, dict) or not isinstance(result.get("result"), str):
            invalid("envelope", "Claude envelope has no result text", event=result)
        metadata["response_source"] = "stdout.result"
        output = result["result"]
    if not output.strip():
        invalid("response", "the final message is empty")
    return output


def _extract_sync_report(provider, output, *, metadata=None):
    from .role_tools import names

    if len(output) > RESPONSE_LIMIT:
        return {}
    report = {}

    def retain(text):
        if text.strip() and len(text.encode("utf-8")) <= RESPONSE_LIMIT:
            report["report"] = text

    with contextlib.suppress(ValueError, ProviderFailure):
        # A denied Claude turn can still have a final answer. Its outcome
        # remains evidence only, even if it claims success.
        retain(parse_result(provider, 0, output.decode("utf-8"), "", metadata=metadata,
                            on_denied_report=retain, scope_tools=names("sync")))
    return report


def tool_issue_fields(items):
    safe = {}
    if isinstance(items, list):
        for item in items[:20]:
            if isinstance(item, dict):
                note_tool_issue(safe, item.get("category"), item.get("tool"))
    return safe.get("provider_tool_issues")


def recovered_tool_issues(private):
    """Read the bounded diagnostic receipt without opening a provider capture."""
    from .role_tools import open_private_file

    with contextlib.suppress(OSError, ValueError, RecursionError), open_private_file(private / "provider-tool-issues") as stream:
        return tool_issue_fields(json.loads(stream.read(4096)))


def recovered_sync_report(recovery):
    """Recover a final capture after the managed provider has stopped."""
    from .role_tools import names, open_private_file

    provider = recovery.get("provider")
    value = recovery.get("report_path")
    if provider not in ("claude", "codex") or not isinstance(value, str):
        return {}
    path = Path(value)
    expected = "stdout" if provider == "claude" else "result.json"
    if path.name != expected or not recovery_path(str(path.parent), "agent-box-run-"):
        return {}
    recovered, diagnostics = {}, {}
    with contextlib.suppress(OSError, ValueError), open_private_file(path) as stream:
        recovered.update(_extract_sync_report(provider, stream.read(RESPONSE_LIMIT + 1), metadata=diagnostics))
    if provider == "codex":
        with contextlib.suppress(OSError, ValueError), open_private_file(path.with_name("stdout")) as stream:
            if os.fstat(stream.fileno()).st_size <= CAPTURE_LIMIT:
                diagnostics = codex_usage(stream, scope_tools=names("sync"))
    if issues := diagnostics.get("provider_tool_issues"):
        recovered["provider_tool_issues"] = issues
    return recovered


def cleanup_sync_recovery(recovery):
    """Remove the original temporary directories after the recovery evidence is saved."""
    for key, prefix in (("private", "agent-box-api-"), ("capture", "agent-box-run-")):
        path = recovery_path(recovery.get(f"{key}_dir"), prefix)
        if path is None:
            continue
        with contextlib.suppress(OSError), open_directory(path.parent) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                    and recovery.get(f"{key}_identity") == [info.st_dev, info.st_ino]):
                shutil.rmtree(path.name, dir_fd=parent)


def failure_metadata(route, role):
    def identifier(value):
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/#-]{1,128}", value) else None
    return {**{key: identifier(route.get(key)) for key in ("provider", "model", "effort")},
            **({"api_provider": identifier(route["api_provider"])} if route.get("api_provider") else {}),
            "speed": route.get("speed", "inherit") if route.get("speed", "inherit") in ("inherit", "standard", "fast") else None,
            "role": identifier(role), "exit_code": None, "duration_seconds": None,
            "response_source": None, "stdout_bytes": None, "stderr_bytes": None,
            "result_bytes": None, "usage": None}


def _private_files(directory, suffix):
    for name in os.listdir(directory):
        if not name.endswith(suffix) or not re.fullmatch(r"[0-9a-f]{32}", name.removesuffix(suffix)):
            continue
        with contextlib.suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1:
                yield info.st_mtime_ns, name


def _prune_archive(directory, suffix, keep):
    cutoff = time.time_ns() - DIAGNOSTIC_MAX_AGE * 10**9
    files = sorted(_private_files(directory, suffix), reverse=True)
    for index, (mtime, name) in enumerate(files):
        if index >= keep or mtime < cutoff:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)


@contextlib.contextmanager
def _archive_lock(directory, *, saving):
    # NFS exclusive flock requires write access to the lock inode.
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(".lock", flags | (os.O_CREAT if saving else 0), 0o600, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("Expected an owned regular archive lock")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if saving else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def prune_delegate_responses(state, *, default_state=None):
    """Retire abandoned replies without letting one checkout evict another's originals."""
    with contextlib.suppress(AgentBoxError, OSError), owned_storage_directory(state, state, default_state) as root:
        for parent in storage_directories(root):
            # Managed task worktrees keep their own failure archives beside their replies.
            for kind, suffix in (("delegate-responses", ".md"), ("provider-failures", ".json"), ("provider-failures", ".md")):
                with contextlib.suppress(OSError), open_directory(kind, parent) as directory:
                    with _archive_lock(directory, saving=False):
                        _prune_archive(directory, suffix, DIAGNOSTIC_MAX_FILES)


def save_private(kind, suffix, write, *, checkout_key=""):
    """Keep at most 20 private artifacts of a kind for seven days; prune on each save.

    ``write(path, reference)`` creates the artifact; the returned reference is
    relative to workflow state, the form diagnostics name it by.
    """
    from .workflow_state import scratch
    target = scratch(WORKFLOW_STATE, checkout_key) / kind
    if target.is_symlink():
        raise AgentBoxError(f"Refusing a linked workflow artifact directory: {target}")
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open_directory(target) as directory:
        os.fchmod(directory, 0o700)
        # Overlapping saves share the archive lock; launch cleanup can remove an older answer.
        with _archive_lock(directory, saving=True):
            _prune_archive(directory, suffix, DIAGNOSTIC_MAX_FILES - 1)
            ident = uuid.uuid4().hex + suffix
            reference = str((target / ident).relative_to(WORKFLOW_STATE))
            write(Path("/proc/self/fd") / str(directory) / ident, reference)
            return reference


def save_last_answer(text, *, checkout_key=""):
    """Save extracted answer text privately beside other failure evidence."""
    raw = text.encode("utf-8", errors="replace")
    return save_private("provider-failures", ".md",
                        lambda path, _: atomic_write_bytes(path, raw, 0o600),
                        checkout_key=checkout_key)


def save_failure(metadata, directory=None, *, checkout_key=""):
    def write(path, reference):
        streams = {}
        if directory is not None:
            for name in ("stdout", "stderr", "result.json"):
                source = directory / name
                if source.exists():
                    limit = STDERR_LIMIT if name == "stderr" else DIAGNOSTIC_STREAM_LIMIT
                    with source.open("rb") as stream:
                        data = stream.read(limit)
                    streams[name] = {"base64": base64.b64encode(data).decode("ascii"),
                                     "truncated": source.stat().st_size > len(data)}
        atomic_write_json(path, {"metadata": {**metadata, "artifact": reference},
                                 "created_at": time.time(), "streams": streams}, 0o600)
    return save_private("provider-failures", ".json", write, checkout_key=checkout_key)


def check_settings(route, *, environment=None):
    """Reject invalid settings and return any built-in Claude speed advisory."""
    from .config import AGENT_PROVIDERS
    from .external_config import API_EFFORTS, valid_model
    if route.get("provider") not in AGENT_PROVIDERS:
        raise ProviderFailure("Unsupported managed provider", "unsupported")
    if not route.get("model") or not route.get("effort"):
        raise ProviderFailure("Managed execution requires a candidate with a model and an effort", "unsupported")
    if route["provider"] == "freehand":
        if not valid_model(route["model"], "freehand") or route["effort"] not in API_EFFORTS["freehand"]:
            raise ProviderFailure("Unsupported Freehand model ID or effort", "unsupported", stage="preflight")
    if route["provider"] == "mcode":
        if not valid_model(route["model"], "mcode"):
            raise ProviderFailure("Invalid MiniMax model or variant", "unsupported")
        if not route.get("api_provider"):
            from .mcode import model_error
            if reason := model_error(route["model"], route["effort"]):
                raise ProviderFailure(reason, "unsupported")
        elif route["effort"] not in API_EFFORTS["mcode"]:
            raise ProviderFailure("Unsupported MiniMax effort", "unsupported")
    if route["provider"] == "agy":
        from . import agy
        external = bool(route.get("api_provider"))
        if reason := agy.managed_model_error(route["model"], external=external):
            raise ProviderFailure(reason[0].upper() + reason[1:], "unsupported")
        if route["effort"] not in (agy.EXTERNAL_EFFORTS if external else agy.EFFORTS):
            raise ProviderFailure("Unsupported Antigravity effort", "unsupported")
        if route.get("mode") not in (None, "default"):
            raise ProviderFailure("Managed Antigravity does not support --mode", "unsupported")
    from .speed import configuration_error
    speed = route.get("speed", "inherit")
    if error := configuration_error(route):
        raise ProviderFailure(error, "unsupported", stage="preflight")
    if route["provider"] == "claude" and speed == "fast" and not route.get("api_provider"):
        from .external_launch import builtin_environment
        return check_claude_fast(builtin_environment(os.environ) if environment is None else environment)
    return {}


def check_claude_fast(environment):
    from .speed import CLAUDE_TRANSPORTS_WITHOUT_FAST, default_speed

    def enabled(name):
        return environment.get(name) not in (None, "", "0", "false")

    if enabled("CLAUDE_CODE_DISABLE_FAST_MODE"):
        raise ProviderFailure("Claude fast is unsupported with CLAUDE_CODE_DISABLE_FAST_MODE",
                              "unsupported", stage="preflight")
    for selector, transport in CLAUDE_TRANSPORTS_WITHOUT_FAST.items():
        if enabled(selector):
            return default_speed(f"Claude Code ({transport})", "fast")
    return {}


def role_binary(executable, original, env, cwd, *, bundled, check_path=None):
    """Resolve a host shim before the role loses access to the installer's home."""
    from . import paths

    def resolve(path):
        target = os.path.realpath(path, strict=True)
        if check_path is not None:
            check_path(path, target)
        return target

    search = paths.coordinator_path(original)
    binary = shutil.which(executable, path=search)
    if not binary:
        raise FileNotFoundError
    resolved = resolve(binary)
    if bundled:
        return binary
    if os.path.basename(resolved) == "mise":
        installer = paths.anchored_launch_paths(original, include_profiles=True)
        probe = subprocess.run([resolved, "which", executable], env=env | {
            **{key: value for key, value in installer.items() if key.startswith(("MISE_", "XDG_"))},
            "HOME": str(paths.HOST_HOME), "PATH": search,
        }, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
        resolved = os.fsdecode(probe.stdout).strip()
        if probe.returncode or not os.path.isabs(resolved) or not os.access(resolved, os.X_OK):
            raise FileNotFoundError
        resolved = resolve(resolved)
    return resolved


def preflight(route):
    """Check local launch facts without guessing live model or account availability."""
    from .external_launch import builtin_environment
    from .repo_binding import command_root
    env = builtin_environment(os.environ)
    check_settings(route, environment=env)
    if route.get("api_provider"):
        from .config import effective_config
        from .external_launch import check_model_effort, check_route
        config = effective_config(project_root=command_root())
        try:
            check_route(config, route, environment=env)
            check_model_effort(config, route)
        except AgentBoxError as exc:
            raise ProviderFailure(str(exc), 'unsupported', stage='preflight') from None
    if route["provider"] == "agy":
        from . import agy
        from .agy_launch import role_environment
        from .config import effective_config
        from .runtime import provider_transport_environment
        try:
            config = effective_config(include_project=False)
            env = provider_transport_environment(config, env, command_root())
            with private_api_temp({}, Path.cwd()) as directory:
                role_environment(Path(directory), env, config,
                                 bundled=agy.in_managed_workspace(), external=bool(route.get("api_provider")))
        except ProviderFailure:
            raise
        except (OSError, AgentBoxError):
            raise ProviderFailure("Cannot prepare private Antigravity version or workspace mount check",
                                  "configuration", stage="preflight") from None
        return
    if route["provider"] in ("mcode", "freehand"):
        from .runtime import provider_transport_environment, runtime_config_base
        label = "Freehand" if route["provider"] == "freehand" else "MiniMax"
        try:
            config = runtime_config_base()
            env = provider_transport_environment(config, env, command_root())
            with private_api_temp({}, Path.cwd()) as directory:
                if route["provider"] == "freehand":
                    from .freehand_auth import plan_login
                    from .freehand_launch import role_environment
                    role_environment(Path(directory), env, connection=route.get("api_provider"), config=config)
                    if not route.get("api_provider"):
                        plan_login()
                else:
                    from .mcode_launch import role_environment
                    role_environment(Path(directory), env)
        except ProviderFailure:
            raise
        except (OSError, AgentBoxError):
            raise ProviderFailure(f"Cannot prepare {label} version probe", "configuration", stage="preflight") from None
    elif not shutil.which(route["provider"], path=coordinator_path(env)):
        raise ProviderFailure(f"Cannot find {route['provider']} CLI", "unavailable")


def build_command(route, role, root, result_path, read_paths=(), *, environment=None):
    advisory = check_settings(route, environment=environment)
    from .routing import SCOPED_PROVIDERS
    if route["provider"] in SCOPED_PROVIDERS:
        raise ProviderFailure(f"{route['provider']} requires a private role profile", "unsupported")
    from . import role_tools
    scoped = role_tools.uses_scope(route, role)
    readonly = role != "worker" or scoped
    speed = advisory.get("speed", route.get("speed", "inherit"))
    if route["provider"] == "codex":
        command = ["codex", "exec", "--ephemeral", "--ignore-user-config", "--json", "-C", str(root),
                   "--disable", "multi_agent", "--disable", "goals",
                   "--model", route["model"]]
        if role == "reviewer" and not scoped:
            command += ["--disable", "memories"]
        command += ["--sandbox", "read-only" if readonly else "workspace-write"]
        if route["effort"] != "default":
            command += ["-c", 'model_reasoning_effort=' + toml_string(route["effort"])]
        if speed != "inherit":
            command += ["-c", 'service_tier=' + toml_string("fast" if speed == "fast" else "default"),
                        "-c", "features.fast_mode=" + str(speed == "fast").lower()]
        command += [*([] if readonly else ["-c", "sandbox_workspace_write.network_access=true"]),
                    *(["-o", str(result_path)] if result_path is not None else []), "-"]
        return command
    # Excluding Bash prevents a read-only reviewer from gaining shell write access.
    command = ["claude", "-p", "--model", route["model"]]
    if speed != "inherit":
        command += ["--settings", json.dumps({"fastMode": speed == "fast"})]
    if route["effort"] != "default":
        command += ["--effort", route["effort"]]
    if not scoped:
        for path in read_paths:
            command += ["--add-dir", str(path)]
    output_flags = (["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
                    if role == "worker" else ["--output-format", "json"])
    command += [*output_flags, "--no-session-persistence", "--strict-mcp-config",
                "--mcp-config", '{"mcpServers":{}}', "--permission-mode", "dontAsk"]
    if scoped:
        # Safe mode hides even an explicitly granted MCP server. No built-in
        # tools, shell, user settings or project configuration are needed here.
        command += ["--setting-sources", "", "--disable-slash-commands", "--tools", "",
                    "--allowedTools", ",".join(sorted(role_tools.names(role)))]
        if route.get("api_provider"):
            command.append("--bare")
    else:
        tools = "Read,Grep,Glob" if readonly else "Read,Grep,Glob,Bash,Edit,Write"
        command += ["--safe-mode", "--tools", tools, "--allowedTools", tools]
    return command


def _json_event(line):
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return {}
    return event if isinstance(event, dict) else {}


def json_events(stream, limit, *, decode=_json_event):
    stream.seek(0)
    while line := stream.readline(limit + 1):
        if len(line) > limit:
            while line and not line.endswith(b"\n"):
                line = stream.readline(limit + 1)
            yield {}
            continue
        yield decode(line)


def codex_final_message(stream, *, metadata=None):
    """Codex exec JSONL carries the last completed agent message and the turn outcome."""
    message = completed = None
    # A UTF-8 byte in the answer can occupy up to six bytes in the JSON string.
    for event in json_events(stream, 6 * RESPONSE_LIMIT + 4096):
        kind = event.get("type")
        if not kind or kind in ("thread.started", "turn.started", "turn.failed", "error"):
            message = completed = None
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                message = item.get("text")
                completed = None
            elif isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"] not in _CODEX_ITEMS:
                note_unknown_event(metadata, kind, nested_kind=item["type"])
        elif kind == "turn.completed":
            completed, message = message, None
        elif isinstance(kind, str) and kind not in _CODEX_EVENTS:
            note_unknown_event(metadata, kind)
    if not isinstance(completed, str):
        invalid("response", "Codex wrote no final message")
    try:
        return completed.encode("utf-8")
    except UnicodeEncodeError:
        invalid("response", "response is not valid UTF-8")


def codex_failure_category(event, table=HTTP_REJECTIONS):
    """A failed turn can identify the provider error even after a read-only tool call."""
    if event.get("type") != "turn.failed" or not isinstance(event.get("error"), dict):
        return None
    message = event["error"].get("message")
    if not isinstance(message, str):
        return None
    status = re.match(r"(?:unexpected status |exceeded retry limit, last status: )(\d{3})\b", message)
    if status:
        return table.get(int(status[1]))
    # Codex replaces some HTTP errors with its own terminal message.
    if message.startswith(("You’ve hit your usage limit.", "You've hit your usage limit.")):
        return "quota"
    if re.match(r"The (?:'[^']+' model|model .+?) (?:does not exist|is not supported)\b", message):
        return "model-unavailable"
    return None


def codex_initial_rejection(stream):
    """Only a complete first failed turn without agent activity proves a safe restart."""
    if os.fstat(stream.fileno()).st_size > RESPONSE_LIMIT:
        return
    events = json_events(stream, RESPONSE_LIMIT)
    if next(events, {}).get("type") != "thread.started":
        return
    started = False
    for event in events:
        kind = event.get("type")
        if not started and kind == "item.completed" and isinstance(event.get("item"), dict):
            if event["item"].get("type") == "error":  # CLI startup warnings, e.g. missing model metadata.
                continue
        if not started and kind == "turn.started":
            started = True
            continue
        if started and kind == "error":
            continue
        if started and kind == "turn.failed" and next(events, None) is None:
            return codex_failure_category(event)
        return


def unverified_write(name, arguments):
    """Without server receipts a failed write may have reached its destination."""
    from .role_tools import read_only_call
    return not read_only_call(name, arguments)


def codex_usage(stream, *, scope_tools=None, write_possible=unverified_write):
    """The final text omits both turn counters and client-side tool failures."""
    from .role_tools import read_only_call

    totals = {}
    complete = True
    issues, active = {}, {}
    # Out-of-scope calls whose end was never reported, and the events of open scoped calls.
    outside, started = {}, {}
    scope_failed = False
    # An unknown event after the end of a turn must not hide how the turn ended.
    last = {}
    for event in json_events(stream, RESPONSE_LIMIT):
        kind = event.get("type")
        item = event.get("item")
        if isinstance(kind, str) and kind and kind not in _CODEX_EVENTS:
            note_unknown_event(issues, kind)
            continue
        last = event
        if (kind in ("item.started", "item.updated", "item.completed")
              and isinstance(item, dict) and isinstance(item.get("type"), str)
              and item["type"] not in _CODEX_ITEMS):
            note_unknown_event(issues, kind, nested_kind=item["type"])
        if (scope_tools is not None and kind in ("item.started", "item.completed")
                and isinstance(item, dict) and item.get("type") == "mcp_tool_call"):
            index, name = item.get("id"), item.get("tool")
            if (kind == "item.completed" and isinstance(index, str) and index in active
                    and active.pop(index)[0] != name):
                note_tool_issue(issues, "operation_incomplete")
                scope_failed = True
            if kind == "item.completed" and isinstance(index, str):
                started.pop(index, None)
            if item.get("server") != "scope" or isinstance(name, str) and f"mcp__scope__{name}" not in scope_tools:
                note_tool_issue(issues, "out_of_scope", name)
                scope_failed = True
                if isinstance(index, str):
                    if kind == "item.started":
                        outside[index] = name
                    else:
                        outside.pop(index, None)
            elif not isinstance(name, str) or kind == "item.started" and not isinstance(index, str):
                note_tool_issue(issues, "operation_incomplete")
                scope_failed = True
            elif kind == "item.started":
                if index in active:
                    note_tool_issue(issues, "operation_incomplete", name)
                    scope_failed = True
                active[index] = (name, read_only_call(name, item.get("arguments")))
                started[index] = (event, item)
            elif item.get("status") == "failed" or _codex_tool_error(item):
                note_tool_issue(issues, "operation_failed", name)
                scope_failed |= write_possible(name, item.get("arguments"))
        if event.get("type") != "turn.completed":
            continue
        usage = response_metadata(event)["usage"] or {}
        complete &= usage.get("total_tokens") is not None
        for key in TOKEN_COUNTERS:
            value = usage.get(key)
            if value is not None:
                totals[key] = totals.get(key, 0) + value
    if not complete:
        totals.pop("total_tokens", None)
    counters = response_metadata({"usage": totals or None})
    # Only reviewers act on a terminal failure, so it uses their mapping.
    if category := codex_failure_category(last, REVIEWER_HTTP):
        counters["terminal_failure"] = category
    for name, read_only in active.values():
        note_tool_issue(issues, "operation_incomplete", name)
        scope_failed |= not read_only
    for name in outside.values():
        # A completed or failed out-of-scope call is closed; only one left open stays incomplete.
        note_tool_issue(issues, "operation_incomplete", name)
    if issues:
        counters.update(scope_failed=scope_failed, **issues)
        # Codex can finish its turn without reporting how a read ended. The answer is still whole.
        if active and not scope_failed and last.get("type") != "turn.completed":
            counters["incomplete_read"] = True
            for index in active:
                if index in started:
                    open_event, open_item = started[index]
                    counters["incomplete_read_event"], counters["incomplete_read_item"] = open_event, open_item
                    break
    return counters


def _codex_tool_error(item):
    result = item.get("result")
    return (item.get("error") is not None or
            isinstance(result, dict) and (result.get("isError") is True or result.get("is_error") is True))


def _compact_codex_event(line):
    event = _json_event(line)
    item = event.get("item")
    if (event.get("type") == "item.completed" and isinstance(item, dict)
            and item.get("type") == "mcp_tool_call" and item.get("server") == "scope"
            and item.get("tool") == "inspect_path" and item.get("status") == "completed"
            and not _codex_tool_error(item)):
        result = item.get("result")
        if isinstance(result, dict) and isinstance(result.get("content"), list):
            del result["content"]
            try:
                return json.dumps(event, separators=(",", ":")).encode("ascii") + b"\n"
            except RecursionError:
                invalid("stream", "managed Codex event is too deeply nested")
    # Only final message events need the JSON escape allowance above the tool
    # parser's limit. A larger tool event could otherwise hide a failed call.
    if len(line) > RESPONSE_LIMIT and not (event.get("type") == "item.completed"
                                           and isinstance(item, dict) and item.get("type") == "agent_message"):
        invalid("stream", "managed Codex event exceeded the capture limit")
    return line


@contextlib.contextmanager
def _codex_worker_capture(stdout, enabled):
    """Drain the CLI pipe independently of communicate and retain bounded JSONL."""
    if not enabled:
        yield stdout, None
        return

    read_fd, write_fd = os.pipe()
    stopped = threading.Event()
    errors = []

    def drain():
        pending = bytearray()
        retained = 0
        # The final message may use six JSON bytes per UTF-8 byte.
        limit = 6 * RESPONSE_LIMIT + 4096

        def retain():
            nonlocal retained
            if len(pending) > limit:
                invalid("stream", "managed Codex event exceeded the capture limit")
            line = _compact_codex_event(pending)
            retained += len(line)
            if retained > CAPTURE_LIMIT:
                invalid("stream", "managed output exceeded the per-file capture limit")
            # Capture writes must fail here, before cleanup flushes the stream.
            with memoryview(line) as view:
                offset = 0
                while offset < len(view):
                    written = os.write(capture_fd, view[offset:])
                    if not written:
                        raise OSError(errno.EIO, "managed capture write made no progress")
                    offset += written
            pending.clear()

        try:
            capture_fd = stdout.fileno()
            poll = select.poll()
            poll.register(read_fd, select.POLLIN)
            while not stopped.is_set():
                if not poll.poll(100):
                    continue
                chunk = os.read(read_fd, 65536)
                if not chunk:
                    if pending:
                        retain()
                    return
                parts = chunk.split(b"\n")
                for part in parts[:-1]:
                    pending.extend(part)
                    pending.append(10)
                    retain()
                pending.extend(parts[-1])
                if len(pending) > limit:
                    invalid("stream", "managed Codex event exceeded the capture limit")
        except ProviderFailure as exc:
            errors.append(exc)
        except OSError:
            errors.append(ProviderFailure("Cannot capture managed Codex stdout",
                                          reason="managed Codex stdout capture failed"))
        finally:
            os.close(read_fd)

    def check():
        if errors:
            raise errors[0]

    with os.fdopen(write_fd, "w", encoding="utf-8") as writer:
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            yield writer, check
        finally:
            with contextlib.suppress(BrokenPipeError):
                writer.close()
            reader.join(timeout=1)
            stalled = reader.is_alive()
            if stalled:
                stopped.set()
                reader.join()
        check()
        if stalled:
            invalid("stream", "managed Codex stdout stayed open after provider exit")


def managed_environment(env):
    """Startup hooks run before CLI role restrictions, including on named routes."""
    from .notify import PRIVATE_KEYS
    from .paths import anchor_ca_paths, anchored_launch_paths
    anchored = anchor_ca_paths(env) | anchored_launch_paths(env, include_profiles=True)
    return {k: v for k, v in anchored.items()
            if k not in {*SESSION_ENV, *PRIVATE_KEYS, "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "OPENSSL_CONF", "OPENSSL_MODULES",
                         "SSLKEYLOGFILE", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
            and not k.startswith(("LD_", "DYLD_", "BASH_FUNC_"))
            and (not k.startswith("NODE_") or k in {"NODE_EXTRA_CA_CERTS", "NODE_USE_SYSTEM_CA", "NODE_USE_ENV_PROXY"})}


def private_api_temp(env, root):
    excluded = (Path(root).resolve(), WORKFLOW_STATE.resolve())
    for location in (env.get("TMPDIR"), env.get("TEMP"), env.get("TMP"), SESSION_TEMP_ROOT):
        if not location or not Path(location).is_absolute():
            continue
        try:
            parent = Path(location).resolve()
            if any(parent.is_relative_to(path) for path in excluded):
                continue
            return tempfile.TemporaryDirectory(prefix="agent-box-api-", dir=parent)
        except (OSError, RuntimeError):
            continue
    raise ProviderFailure("External API setup needs writable private temporary storage outside the checkout",
                          "unavailable", stage="preflight")


def _kill_group(process, handle):
    with contextlib.suppress(ProcessLookupError):
        if handle is not None:
            # Linux 6.9 added PIDFD_SIGNAL_PROCESS_GROUP, including
            # delivery after the group leader has been reaped.
            try:
                pidfd.send_signal(handle, signal.SIGKILL, flags=1 << 2)
                return
            except ProcessLookupError:
                return
            except OSError:
                # A sandbox can allow pidfd_open but deny pidfd_send_signal.
                pass
        # Never signal a numeric ID already in use by a new leader.
        if process.returncode is None or not Path(f"/proc/{process.pid}").exists():
            os.killpg(process.pid, signal.SIGKILL)


@contextlib.contextmanager
def _managed_group(process, *, supervised=False):
    # communicate does not wait for capture EOF while a tool still has
    # stdout open. Pin the group before the PID can be reused.
    handle = None
    with contextlib.ExitStack() as cleanup:
        if isinstance(process.pid, int) and process.pid > 1:
            # If both signal paths fail, cleanup must not wait forever.
            if process.stdin is not None:
                cleanup.callback(process.stdin.close)
            cleanup.callback(process.wait, timeout=5)
            with contextlib.suppress(OSError):
                handle = pidfd.open_process(process.pid)
                cleanup.callback(os.close, handle)
            cleanup.callback(_kill_group, process, handle)
            if supervised:
                def stop_supervisor():
                    # The subreaper must drain detached children before the
                    # unconditional group kill can take away their parent.
                    if process.poll() is None:
                        process.terminate()
                        with contextlib.suppress(TimeoutExpired):
                            process.wait(timeout=5)
                cleanup.callback(stop_supervisor)
        yield


def _finish_delivery(private):
    # A client can exit as soon as it reads the last frame. Let the server
    # finish recording it, but never wait indefinitely for a blocked pipe.
    from .role_tools import delivery_lock
    try:
        with delivery_lock(private, timeout=2):
            pass
    except (AgentBoxError, OSError) as exc:
        raise ProviderFailure("Cannot confirm managed evidence delivery", "invalid-report") from exc


def _check_captures(stdout, stderr, result):
    sizes = [os.fstat(stream.fileno()).st_size for stream in (stdout, stderr)]
    with contextlib.suppress(FileNotFoundError):
        sizes.append(result.stat().st_size)
    if max(sizes) > CAPTURE_LIMIT:
        invalid("stream", "managed output exceeded the per-file capture limit")


@contextlib.contextmanager
def _monitor_provider(process, stdout, stderr, result, listener, work_fds, *, check_stdout=None, checkpoint=None,
                      supervised=False):
    """Bound crash captures and hand off locks while the owner waits for the CLI."""
    stopped = threading.Event()
    errors = []

    def monitor():
        while not stopped.wait(0.1):
            try:
                _check_captures(stdout, stderr, result)
                if check_stdout is not None:
                    check_stdout()
                if listener is not None:
                    # Stdio servers can outlive the CLI or start with clean
                    # descriptors. Retain the same reservation before serving.
                    with contextlib.suppress(BlockingIOError, BrokenPipeError, ConnectionResetError):
                        client, _ = listener.accept()
                        with client:
                            socket.send_fds(client, [b"1"], work_fds)
                if checkpoint is not None:
                    checkpoint()
            except (OSError, ProviderFailure) as exc:
                errors.append(exc)
                # Wake communicate. The owner reaps the entire pinned group.
                if supervised:
                    process.terminate()
                else:
                    process.kill()
                return

    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        watcher.join()
    if errors:
        raise errors[0]


@dataclass
class _ReviewRepair:
    prompt: str
    evidence_error: str | None
    original: str


def run(route, role, root, prompt, *, timeout=3600, read_paths=(), diagnostics=None, on_completed=None,
        streams=None, on_sync_checkpoint=None, work_fds=()):
    """A reviewer returns its verdict and text; a worker or scout its Markdown text.

    ``streams()`` returns a private directory that receives stdout, stderr and the
    result during execution, so a killed runner leaves evidence. Scoped Codex
    worker captures omit successful read content as the CLI emits it.
    ``work_fds`` carries the caller's workflow reservation through CLI and tool processes.
    """
    def turn(message, repair=None):
        return _run_once(route, role, root, message, timeout=timeout, read_paths=read_paths,
                         diagnostics=diagnostics, on_completed=on_completed, streams=streams,
                         on_sync_checkpoint=on_sync_checkpoint, work_fds=work_fds, repair=repair)

    result = turn(prompt)
    if isinstance(result, _ReviewRepair):
        # Managed sessions are ephemeral. Reuse the candidate and grants, never the full assignment.
        try:
            return turn(result.prompt, result)
        except ProviderFailure as exc:
            if exc.before_work:
                # A failed format repair cannot erase the first turn.
                exc.stage = exc.diagnostic["stage"] = "execution"
            raise
    return result


def _run_once(route, role, root, prompt, *, timeout, read_paths, diagnostics, on_completed, streams,
              on_sync_checkpoint, work_fds, repair):
    from .config import effective_config
    from .external_launch import API_ENV, builtin_environment, prepare
    from .git_workflow import ORIGINAL_OBJECTS
    from .runtime import provider_transport_environment
    from .herdr import PRIVATE_ENV
    from .workflow_state import checkout_key, managed_storage_key, note_work_child, scratch
    try:
        setup = "provider configuration"
        env = builtin_environment(os.environ)
        api_config = effective_config(include_project=bool(route.get("api_provider")), project_root=Path(root))
        setup = "agent proxy settings or workspace proxy handoff"
        env = provider_transport_environment(api_config, env, Path(root))
        setup = "workflow scratch directory"
        managed_key = managed_storage_key(Path(root))
        key = managed_key or checkout_key()
        workdir = scratch(WORKFLOW_STATE, key) if key else None
    except (AgentBoxError, OSError, ValueError):
        # None of these shared inputs can be repaired by a provider switch.
        # The underlying exception may include paths or credentials.
        reason = f"Cannot prepare {setup}"
        exc = ProviderFailure(reason, "configuration", stage="preflight", reason=reason)
        exc.diagnostic = dict(failure_metadata(route, role), stage=exc.stage, reason=reason)
        raise exc from None
    def proxy_credentials(environment):
        return {value for name, value in environment.items()
                if name.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"} and "@" in value}

    authenticated_urls = proxy_credentials(env)
    # A provider can echo credentials in either stream, including on failure.
    # Never publish raw captures for a route with a launcher-supplied secret.
    secret_names = {"ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                    "OPENAI_API_KEY", "CODEX_API_KEY", API_ENV}
    from .routing import SCOPED_PROVIDERS
    antigravity = route["provider"] == "agy"
    if antigravity:
        from .runtime import AGY_API_KEY_ENV
        secret_names.add(AGY_API_KEY_ENV)
    secrets = set()
    private_names = set()
    confidential = bool(authenticated_urls or route.get("api_provider") or route["provider"] in SCOPED_PROVIDERS
                        or any(env.get(name) for name in secret_names))
    if confidential:
        if streams is not None and diagnostics is not None:
            diagnostics["raw_streams"] = "temporary"
        streams = None
    for name in (*CLAUDE_NATIVE_OVERRIDE_ENV, *SESSION_ENV):
        env.pop(name, None)
    from .notify import NOTIFY_OFF_ENV
    env[NOTIFY_OFF_ENV] = "1"
    metadata = failure_metadata(route, role)
    started = time.monotonic()
    process = None
    with contextlib.ExitStack() as temporary:
        try:
            if workdir is not None:
                workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = Path(temporary.enter_context(tempfile.TemporaryDirectory(prefix="agent-box-run-", dir=workdir)))
        except OSError:
            raise ProviderFailure("Cannot create private managed-provider temporary storage", "unavailable",
                                  stage="preflight") from None
        reviewer = role == "reviewer"
        output_directory = directory
        if streams is not None:
            try:
                output_directory = streams()
            except OSError as exc:
                if not key or exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise
                # The reservation can be writable while durable raw capture is not.
                # Run with checkout-local captures and report their actual lifetime.
                streams = None
                if diagnostics is not None:
                    diagnostics["raw_streams"] = "temporary"
        result = output_directory / "result.json"
        # Only the protected archive may name a verdict-bearing capture.
        anonymous = confidential or (key and reviewer and streams is None)
        # Leave raw replies unlinked and keep stdin independent of the CLI's output.
        json_reply = anonymous and route["provider"] == "codex"
        def clean_report(report):
            secrets.update(env[name] for name in secret_names if env.get(name))
            custom = {env[name] for name in private_names if env.get(name)}
            # Gateways can return just one header or strip its authentication scheme.
            headers = env.get("ANTHROPIC_CUSTOM_HEADERS", "")
            for line in headers.splitlines():
                _, separator, value = line.partition(":")
                value = (value if separator else line).strip()
                if value:
                    (custom if value.isdecimal() else secrets).add(value)
            for value in secrets | custom:
                # Split authentication schemes in individual header values,
                # never the header block itself (e.g. "X-Version: 1").
                if value == headers:
                    continue
                parts = value.split(None, 1)
                if len(parts) == 2:
                    secrets.add(parts[1].strip())
            return redact_report(report, authenticated_urls | proxy_credentials(env), secrets, custom)

        report_saved = False

        def save_sync_report(text):
            # Only the private, tracker-bound checkpoint may carry report
            # text. Provider diagnostics also appear in errors and stdout.
            nonlocal report_saved
            if not text.strip():
                return
            try:
                size = len(text.encode("utf-8"))
            except UnicodeEncodeError:
                invalid("response", "invalid text in sync report")
            if size > RESPONSE_LIMIT:
                invalid("response", "response exceeds 4 MiB limit")
            cleaned = clean_report(text) if confidential else text
            checkpoint = {"report": cleaned}
            if issues := metadata.get("provider_tool_issues"):
                checkpoint["provider_tool_issues"] = issues
            on_sync_checkpoint(checkpoint)
            report_saved = True
            return cleaned

        checkpoint_report = save_sync_report if role == "sync" and on_sync_checkpoint else None

        def sync_read_only():
            # Check only after CLI group shutdown. A lost launcher cannot make
            # this observation and must leave its RUNNING receipt in place.
            with os.scandir(private) as entries:
                return not any(entry.name in ("tracker-attempted", "tracker-pending", "tracker-verified")
                               or entry.name.startswith(("journal-", "confirmed-")) for entry in entries)

        def sync_checkpoint():
            evidence = role_tools.sync_evidence(private, clean_report)
            if entries := role_tools.read_diagnostics(private):
                evidence["tool_diagnostics"] = entries
            return evidence

        def record(exc, stdout=None, stderr=None):
            if getattr(exc, "stream_failure", None) and "stream_failure" not in metadata:
                metadata["stream_failure"] = exc.stream_failure
            if role == "worker" and exc.category == "denied":
                entries = [item for item in metadata.get("tool_diagnostics", ())
                           if not role_tools.read_scope_hint(item["tool"], item["code"], item.get("path"))]
                refusals = dict.fromkeys(
                    role_tools.DIAGNOSTIC_MESSAGES[item["code"]] for item in entries
                    if item["code"] in ("path_outside_scope", "tool_outside_scope", "source_permission"))
                if refusals:
                    issues = metadata.get("provider_tool_issues", ())
                    explained = (len(issues) == 1 and len(entries) == 1
                                 and issues[0].get("tool") == entries[0]["tool"]
                                 and issues[0]["category"] == "operation_failed")
                    if exc.reason != "denied" and not explained:
                        refusals[exc.reason] = None
                    exc.reason = ", ".join(refusals)
            metadata.update(category=exc.category, stage=exc.stage, reason=exc.reason,
                            duration_seconds=round(time.monotonic() - started, 3),
                            exit_code=process.returncode if process is not None else None)
            for name, stream in (("stdout", stdout), ("stderr", stderr)):
                metadata[name + "_bytes"] = os.fstat(stream.fileno()).st_size if stream is not None else None
            metadata["result_bytes"] = result.stat().st_size if not json_reply and result.exists() else None
            try:
                metadata["artifact"] = save_failure(metadata, None if anonymous or role == "sync" else output_directory,
                                                    checkout_key=managed_key or "")
            except (OSError, AgentBoxError):
                metadata.update(artifact=None, diagnostic_error="cannot persist private diagnostic")
            exc.diagnostic = metadata

        private = directory
        cwd = root
        from . import role_tools
        mini = route["provider"] == "mcode"
        freehand = route["provider"] == "freehand"
        private_profile = route["provider"] in SCOPED_PROVIDERS
        scoped = role_tools.uses_scope(route, role)
        scope_tools = role_tools.names(role) if scoped else None
        compact_stdout = scoped and role == "worker" and route["provider"] == "codex"
        claude_stream = route["provider"] == "claude" and role == "worker"
        codex_notice = route["provider"] == "codex" and role == "worker"
        mcode_notice = mini and role == "worker"
        agy_notice = antigravity and role == "worker"
        scope_notice = scoped and role == "worker" and not (codex_notice or mcode_notice or agy_notice or claude_stream)
        notice_state = None
        listener = None
        assignment = route.get("assignment", {})
        summary = role == "scout" and assignment.get("pages_only")
        reading = assignment.get("required_reads")
        try:
            if private_profile:
                check_settings(route)
            else:
                command = build_command(route, role, Path(root), None if json_reply else result, read_paths, environment=env)
                # Scoped roles switch cwd. Anchor relative search entries here
                # for helpers and keep a mise shim's invocation name intact.
                env["PATH"] = coordinator_path(env)
                if binary := shutil.which(command[0], path=env["PATH"]):
                    command[0] = binary
            if route.get("api_provider"):
                from .external_launch import check_model_effort, check_route
                try:
                    route = {**route, **check_route(api_config, route, environment=env)}
                    check_model_effort(api_config, route)
                except AgentBoxError as exc:
                    raise ProviderFailure(str(exc), 'unsupported') from None
            if private_profile:
                from .speed import launch_diagnostics
                if speed := launch_diagnostics(route):
                    metadata.update(speed)
                    if diagnostics is not None:
                        diagnostics.update(speed)
                    route = dict(route, speed=speed["speed"])
            # API setup can hold credentials. Keep it in process-local temporary storage.
            if scoped or private_profile or key and route.get("api_provider"):
                # Do not start a scoped or private-profile CLI in a caller-selected project.
                private = Path(temporary.enter_context(private_api_temp({} if scoped else env, root)))
            if scoped and work_fds:
                listener = temporary.enter_context(role_tools.work_socket(private, listen=True))
                route = dict(route, work_locks=len(work_fds))
            if scoped and summary:
                root, = read_paths
                read_paths = ()
            if scope_notice:
                notice_state = private / "timeout-notice.json"
                route = dict(route, timeout_notice=str(notice_state))
            if mcode_notice or agy_notice:
                notice_state = private / "timeout-notice.json"
            if scoped and not private_profile:
                cwd = private / "work"
                cwd.mkdir(mode=0o700)
                server, failed = role_tools.server(route, role, private, root, read_paths, config=api_config)
                if route["provider"] == "codex":
                    # Shell and native tools would bypass the assignment's file grants.
                    command[command.index("-C") + 1] = str(cwd)
                    command[-1:-1] = [
                        "--skip-git-repo-check", "--disable", "shell_tool",
                        "--disable", "memories", "--disable", "view_image",
                        "-c", 'web_search="disabled"', "-c", "mcp_servers.scope.required=true",
                        "-c", f"mcp_servers.scope.tool_timeout_sec={role_tools.CLIENT_TOOL_TIMEOUT_SECONDS}",
                        "-c", "mcp_servers.scope.command=" + toml_string(server["command"]),
                        "-c", "mcp_servers.scope.args=[" + ",".join(map(toml_string, server["args"])) + "]"]
                    # Exec cannot prompt. The server checks each operation
                    # against the assignment before it can have side effects.
                    for tool in role_tools.tools(role):
                        if not tool["annotations"]["readOnlyHint"]:
                            command[-1:-1] = ["-c", f'mcp_servers.scope.tools.{tool["name"]}.approval_mode="approve"']
                else:
                    command[command.index("--mcp-config") + 1] = json.dumps({"mcpServers": {"scope": server}})
                    env["MCP_TOOL_TIMEOUT"] = str(role_tools.CLIENT_TOOL_TIMEOUT_SECONDS * 1000)
            if codex_notice:
                # Add the hook before external launch consolidates all -c options in one scope.
                hook_command, notice_state = timeout_notice_command(private, root, "post_tool_use")
                # Trust only our hook hash so user hooks in ~/.codex/hooks.json stay untrusted.
                # If Codex changes its hash rule, this hook simply stays silent.
                command[-1:-1] = [
                    "-c", 'hooks.PostToolUse=[{hooks=[{type="command",command='
                    + toml_string(hook_command) + '}]}]',
                    "-c", 'hooks.state={"/<session-flags>/config.toml:post_tool_use:0:0"={trusted_hash='
                    + toml_string(codex_hook_trust_hash(hook_command)) + '}}',
                ]
            if private_profile:
                # An editable worker may rewrite its own parser during this run.
                if mini:
                    from .mcode_launch import managed
                    from .mcode_result import final_message
                elif antigravity:
                    from .agy_launch import managed
                    from .agy_result import final_message
                    prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
                else:
                    from .freehand_gate import PREFIX
                    from .freehand_launch import managed
                    from .freehand_result import final_message
                    prompt = PREFIX + prompt
                command, env, cwd, expected, allowed, failed = managed(
                    route, role, api_config, private, env, root, read_paths, redactions=secrets,
                    **({"stack": temporary} if freehand else {}))
            elif route.get("api_provider"):
                command, env = prepare(command, route["api_provider"], route["provider"], api_config,
                                       private, env, model=route["model"], private_names=private_names,
                                       speed=route.get("speed", "inherit"))
            if route["provider"] == "claude" and route.get("speed") == "fast":
                speed = check_claude_fast(env)
                metadata.update(speed)
                if diagnostics is not None:
                    diagnostics.update(speed)
            if not private_profile:
                env = managed_environment(env)
            if api_config.agents.funes:
                # Shell-capable roles can inherit the coordinator's session snapshot.
                env["AGENT_BOX_MANAGED_ROLE"] = role
            if not (freehand or (antigravity and scoped)):
                env.update(ORIGINAL_OBJECTS)
            for name in PRIVATE_ENV:
                env.pop(name, None)
            if role == "sync" and not (antigravity or freehand):
                env[SYNC_EXECUTOR_ENV] = "1"
                if "parent" in route.get("assignment", {}):
                    env.update(role_tools.sync_environment(route["assignment"]))
                # Keep temporary sync data private even for clients that use a shared /tmp.
                sync_temp = private / "tmp"
                sync_temp.mkdir(mode=0o700)
                env["TMPDIR"] = str(sync_temp)
        except (AgentBoxError, OSError) as error:
            reason = (FunesScopeError.message if isinstance(error, FunesScopeError)
                      else "Cannot prepare private managed role configuration")
            exc = error if isinstance(error, ProviderFailure) else ProviderFailure(reason, "configuration", stage="preflight")
            # A refusal before launch has no output, but it still gets an artifact
            # naming the refused settings, like every other provider failure.
            exc.stage, exc.reason = "preflight", str(exc)
            record(exc)
            if streams is not None:
                with contextlib.suppress(OSError):
                    output_directory.rmdir()
            raise exc from None
        def capture(name):
            try:
                if anonymous:
                    return tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=output_directory)
                return (output_directory / name).open("w+", encoding="utf-8")
            except OSError:
                raise ProviderFailure("Cannot prepare managed output storage", "unavailable",
                                      stage="preflight") from None

        def stream_tool_issues(stream):
            issues = {}
            with contextlib.suppress(ProviderFailure):
                if mini:
                    final_message(stream, 1, expected, allowed, issues, diagnostics_only=True, ordinary=not scoped)
                else:
                    final_message(stream, 1, "", expected, cwd, allowed, issues, diagnostics_only=True,
                                  **({"ordinary": not scoped} if antigravity else {}))
            if unknown := issues.get("unknown_events"):
                metadata["unknown_events"] = unknown
            return issues.get("provider_tool_issues", [])

        recovery = None
        stream_diagnostics = private_profile
        with capture("stdout") as stdout, capture("stderr") as stderr:
            counters = None
            parsed = False
            hit_time_limit = False
            sampled_bytes, next_sample, saved_issues = 0, 0.0, []

            def checkpoint_tool_issues():
                # Confidential captures are anonymous. Save bounded tool metadata
                # while the launcher is alive and cap parsing to a fixed prefix.
                nonlocal sampled_bytes, next_sample, saved_issues
                now = time.monotonic()
                if now < next_sample:
                    return
                with contextlib.suppress(OSError):
                    size = min(os.fstat(stdout.fileno()).st_size, RESPONSE_LIMIT)
                    if size <= sampled_bytes:
                        return
                    next_sample = now + 0.5
                    # pread keeps the writer's shared file offset intact.
                    prefix = os.pread(stdout.fileno(), size, 0)
                    issues = stream_tool_issues(io.BytesIO(prefix))
                    if issues != saved_issues:
                        atomic_write_json(private / "provider-tool-issues", issues, 0o600)
                        saved_issues = issues
                    sampled_bytes = len(prefix)

            checkpoint = checkpoint_tool_issues if role == "sync" and stream_diagnostics and on_sync_checkpoint else None
            try:
                # The CLI runs in its own session, so a signal to this process
                # alone would leave it spending unobserved; the default SIGTERM
                # would also skip every failure record and cleanup.
                with _managed_signals() as communicate:
                    if scoped and role == "sync" and on_sync_checkpoint:
                        recovery = {"provider": route["provider"]}
                        for label, path in (("private", private), ("capture", directory)):
                            info = path.stat()
                            recovery[f"{label}_dir"] = str(path.resolve())
                            recovery[f"{label}_identity"] = [info.st_dev, info.st_ino]
                        if not anonymous and output_directory == directory:
                            recovery["report_path"] = str(result if route["provider"] == "codex" else directory / "stdout")
                        on_sync_checkpoint({"recovery": recovery})
                    try:
                        with _codex_worker_capture(stdout, compact_stdout) as (provider_stdout, check_stdout):
                            try:
                                # The CLI can be waiting for a model before it starts
                                # any tool server, even after the launcher dies.
                                if notice_state is not None:
                                    now = time.monotonic()
                                    atomic_write_json(notice_state, {
                                        "notice_at": now + timeout_notice_delay(timeout),
                                        "deadline": now + timeout,
                                        "sent_path": str(private / "timeout-notice.sent"),
                                    }, 0o600)
                                # Setup can outlive the waiter. Only an already dispatched
                                # review may continue without it, including on a repair turn.
                                if reviewer and review_supervisor.waiter_gone():
                                    if repair:
                                        invalid("verdict", "answer needs a format repair but the waiting command exited")
                                    raise ProviderFailure("Waiting command exited before reviewer launch",
                                                          "waiter-lost", stage="launch")
                                process = subprocess.Popen(
                                    command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=provider_stdout,
                                    stderr=stderr, text=True, encoding="utf-8", start_new_session=True, pass_fds=work_fds)
                            except ValueError:
                                raise ProviderFailure("Invalid managed CLI arguments or environment", "configuration",
                                                      stage="launch") from None
                            except OSError:
                                raise ProviderFailure(f"Cannot start {route['provider']} CLI", "unavailable",
                                                      stage="launch") from None
                            with _managed_group(process, supervised=freehand), _monitor_provider(
                                    process, stdout, stderr, result, listener, work_fds,
                                    check_stdout=check_stdout, checkpoint=checkpoint, supervised=freehand):
                                if role == "worker" and work_fds:
                                    note_work_child(process.pid)
                                communicate(process, prompt, timeout, stream_stdout=stdout if claude_stream else None)
                                if scoped and reading is not None and not process.returncode:
                                    _finish_delivery(private)
                        # A fast exit can precede the first sample. Include
                        # trailing tool output after group shutdown.
                        stdout.flush()
                        stderr.flush()
                        _check_captures(stdout, stderr, result)
                    except TimeoutExpired:
                        hit_time_limit = True
                        expired = ProviderFailure(timeout_error_message(timeout, role=role), "timeout")
                        expired.time_limit = True
                        raise expired from None
                    except OSError:
                        raise ProviderFailure(f"Cannot communicate with {route['provider']} CLI", "unavailable") from None
                    finally:
                        # The provider is gone. Checkpoint its writes before
                        # restoring signal handlers or parsing any response.
                        if scoped and role == "sync":
                            evidence = sync_checkpoint()
                            metadata.update(evidence)
                            if on_sync_checkpoint and evidence:
                                on_sync_checkpoint(evidence)
                        elif scoped and (entries := role_tools.read_diagnostics(private)):
                            metadata["tool_diagnostics"] = [
                                {key: item[key] for key in ("tool", "code", "path") if key in item} for item in entries
                            ]
                denial = None
                tracker_writes = scoped and role == "sync" and not sync_read_only()
                tracker_attempts = role_tools.tracker_attempts(private) if tracker_writes else set()
                file_attempts = role_tools.worker_attempts(private) if scoped and role == "worker" else {}
                if file_attempts is None:
                    denial = "Managed file operation did not complete; inspect effects"

                def write_possible(name, arguments):
                    if file_attempts is None:
                        return unverified_write(name, arguments)
                    if keys := file_attempts.get(name):
                        # Missing arguments cannot distinguish two edits by the same tool.
                        key = role_tools.file_write_key(Path(root), name, arguments)
                        return key is None or key in keys
                    if tracker_writes and unverified_write(name, arguments):
                        key = role_tools.tracker_write_key(arguments)
                        return tracker_attempts is None or key is None or key in tracker_attempts
                    return False

                if process.returncode in (
                        -signal.SIGHUP, -signal.SIGINT, -signal.SIGTERM, -signal.SIGKILL, 129, 130, 143, 137):
                    raise ProviderFailure(f"Managed {role} process was interrupted", "interrupted")
                if route["provider"] == "codex":
                    counters = codex_usage(stdout.buffer, scope_tools=scope_tools, write_possible=write_possible)
                    metadata["usage"] = counters["usage"]
                    if issues := counters.get("provider_tool_issues"):
                        metadata["provider_tool_issues"] = issues
                    if unknown := counters.get("unknown_events"):
                        metadata["unknown_events"] = unknown
                    if counters.get("scope_failed"):
                        denial = "Codex reported a scoped tool failure; inspect effects"
                    elif counters.get("incomplete_read") and not denial and not (
                            reviewer and process.returncode > 0 and counters.get("terminal_failure")):
                        # A provider outage interrupts a read; it is the reason the turn ended.
                        invalid("stream", "Codex did not complete a scoped read",
                                event=counters.get("incomplete_read_event"),
                                nested=counters.get("incomplete_read_item"))
                if (route["provider"] == "codex" and not denial and process.returncode > 0
                        and (json_reply or not result.exists() or not result.stat().st_size)):
                    category = codex_initial_rejection(stdout.buffer)
                    if category:
                        metadata["response_source"] = "stdout.turn.failed"
                        raise ProviderFailure(f"Codex rejected the initial request ({category})", category,
                                              stage="initial-rejection")
                # A partial answer file does not change why a read-only reviewer's turn failed.
                if (route["provider"] == "codex" and reviewer and not denial and process.returncode > 0
                        and (category := counters.get("terminal_failure"))):
                    metadata["response_source"] = "stdout.turn.failed"
                    raise ProviderFailure(f"Codex review failed ({category})", category)
                stderr.buffer.seek(0)
                error = stderr.buffer.read(STDERR_LIMIT).decode("utf-8", errors="replace")
                if mini:
                    parsed = True
                    output = final_message(stdout.buffer, process.returncode, expected, allowed, metadata,
                                           on_denied_report=checkpoint_report, write_possible=write_possible,
                                           ordinary=not scoped)
                elif antigravity or freehand:
                    parsed = True
                    output = final_message(stdout.buffer, process.returncode, error, expected, cwd, allowed,
                                           metadata, on_denied_report=checkpoint_report,
                                           **({"write_possible": write_possible, "ordinary": not scoped}
                                              if antigravity else {}))
                elif json_reply and not process.returncode:
                    metadata["response_source"] = "stdout.agent_message"
                    output = codex_final_message(stdout.buffer, metadata=metadata)
                elif route["provider"] == "codex" and not json_reply and result.exists():
                    metadata["response_source"] = "result-file"
                    with result.open("rb") as stream:
                        output = stream.read(RESPONSE_LIMIT + 1)
                elif route["provider"] == "codex" and not process.returncode:
                    invalid("response", "Codex wrote no final message")
                elif claude_stream:
                    metadata["response_source"] = "stdout.result"
                    output = claude_stream_result(stdout.buffer, metadata=metadata)
                else:
                    metadata["response_source"] = "stdout"
                    stdout.buffer.seek(0)
                    output = stdout.buffer.read(RESPONSE_LIMIT + 1)
                if scoped and (failed.exists() or (private / "tracker-pending").exists()):
                    if (private / "tracker-pending").exists():
                        note_tool_issue(metadata, "operation_incomplete", "tracker")
                    denial = denial or "Managed role tool failed; inspect effects"
                denial_reason = tool_failure_reason(metadata) if denial else None
                if denial and (not checkpoint_report or process.returncode):
                    raise ProviderFailure(denial, "denied", reason=denial_reason)
                if len(output) > RESPONSE_LIMIT:
                    if not process.returncode:
                        invalid("response", "response exceeds 4 MiB limit")
                    # A valid JSON prefix cannot attest to a complete failed attempt.
                    output = b""
                try:
                    output = output.decode("utf-8")
                except UnicodeDecodeError:
                    if process.returncode:
                        output = ""
                    else:
                        invalid("response", "response is not valid UTF-8")
                parsed = True
                report = output if antigravity or freehand else parse_result(
                    route["provider"], process.returncode, output, error, metadata=metadata,
                    on_denied_report=checkpoint_report, scope_tools=scope_tools)
                if checkpoint_report:
                    report = checkpoint_report(report)
                elif confidential:
                    report = clean_report(report)
                if denial:
                    raise ProviderFailure(denial, "denied", reason=denial_reason)
                if scoped and role == "sync":
                    status = None
                    # Plan sync retains malformed reports with their format diagnostic.
                    with contextlib.suppress(AgentBoxError):
                        status = outcome(report)
                    if status in (None, "ERROR") and not tracker_writes:
                        if status is None:
                            invalid("response", "invalid plan sync report before tracker writes")
                        raise ProviderFailure("Sync reported an error before tracker writes",
                                              reason="read-only sync error")
                    # A failed read after a write must stay available for reconciliation.
                    if status != "ERROR" and any(private.glob("pending-read-*")):
                        note_tool_issue(metadata, "operation_incomplete", "tracker")
                        raise ProviderFailure("Unresolved tracker read; inspect effects",
                                              "denied" if tracker_writes else "provider-error",
                                              reason="unresolved tracker read")
                    if route.get("assignment", {}).get("source") and status in ("UPDATED", "UNCHANGED") and (
                            any(private.glob("journal-*")) or not (private / "tracker-read").exists()
                            or (status == "UPDATED") != (private / "tracker-verified").exists()
                            or (status == "UNCHANGED" and (private / "tracker-attempted").exists())):
                        if any(private.glob("journal-*")):
                            note_tool_issue(metadata, "operation_incomplete", "tracker")
                        raise ProviderFailure("Sync report does not match tracker tool activity", "invalid-report",
                                              reason="sync outcome contradicts tracker activity")
                if summary and (not reading or not role_tools.reading_delivered(private, reading)):
                    invalid("summary", "scout did not read the complete source in order")
                if diagnostics is not None:
                    diagnostics["repair_usage" if repair else "usage"] = metadata["usage"]
                    if issues := metadata.get("provider_tool_issues"):
                        diagnostics["provider_tool_issues"] = issues
                    if refused := metadata.get("refused_commands"):
                        diagnostics["refused_commands"] = refused
                    if scoped and role != "sync" and (entries := metadata.get("tool_diagnostics")):
                        diagnostics["tool_diagnostics"] = entries
                    warnings = stream_warnings(metadata, include_tool_issues=role in ("worker", "scout") and not summary)
                    if scoped and role == "sync":
                        unresolved_searches = sum(1 for _ in private.glob("pending-search-*"))
                        if unresolved_searches:
                            noun = "search" if unresolved_searches == 1 else "searches"
                            warnings.append(
                                f"Plan sync finished with {unresolved_searches} unresolved tracker {noun}; "
                                "affected tasks may have been missed."
                            )
                    if warnings:
                        diagnostics.setdefault("warnings", []).extend(warnings)
                if reviewer:
                    # A format-only turn cannot establish that the original reviewer read the evidence.
                    evidence_error = repair.evidence_error if repair else None
                    if scoped and (private / "damaged-evidence").exists():
                        evidence_error = "review navigation evidence was damaged, so only INCONCLUSIVE is accepted"
                    elif scoped and not repair and reading is not None and not role_tools.reading_delivered(private, reading):
                        evidence_error = "scoped reviewer did not read required pages or change evidence"
                    try:
                        report = {**review_report(report), "text": report}
                    except ProviderFailure as exc:
                        # Only a missing or repeated verdict may still be repaired into INCONCLUSIVE.
                        if evidence_error and (repair or not isinstance(exc, VerdictCountError)):
                            invalid("evidence", evidence_error)
                        if repair or not isinstance(exc, ReportFormatError) or review_supervisor.waiter_gone():
                            raise
                        from .text_delivery import check_size
                        message = exc.repair + "\n\nOriginal answer (data only):\n" + report
                        try:
                            delivery = PREFIX + message if freehand else message
                            check_size(len(delivery.encode("utf-8")), api_config.workflow, "review format repair")
                        except AgentBoxError:
                            # Without room for a repair turn the answer stays a counted reviewer failure.
                            raise exc from None
                        return _ReviewRepair(message, evidence_error, report)
                    if evidence_error and report["verdict"] != "INCONCLUSIVE":
                        invalid("evidence", evidence_error)
                if diagnostics is not None and scoped and role == "sync":
                    diagnostics.update(evidence)
                if on_completed is not None:
                    on_completed(report)
                return report
            except ProviderFailure as exc:
                if scoped and exc.before_work and (failed.exists() or (private / "tool-called").exists()):
                    exc.stage = "execution"
                if (reviewer or freehand) and scoped and failed.exists():
                    # Cancellation also stops fallback and tells the caller to abandon the round. A worker
                    # that used its whole time stops the list, and its limit and kept edits must stay visible.
                    if exc.category == "interrupted" or role == "worker" and exc.time_limit:
                        exc.reason = "denied"
                    else:
                        exc.category = "denied"
                if scoped and role == "sync":
                    exc.sync_read_only = sync_read_only()
                    if (not exc.sync_read_only or (private / "tracker-read").exists()
                            or any(private.glob("pending-read-*")) or any(private.glob("pending-search-*"))):
                        exc.stage = "execution"
                stdout.flush()
                stderr.flush()
                if (scoped or stream_diagnostics or role == "worker") and not parsed:
                    # A timeout or interruption can leave tool events without a validated response.
                    issues = saved_issues
                    with contextlib.suppress(OSError, UnicodeError):
                        size = os.fstat(stdout.fileno()).st_size
                        if stream_diagnostics and size <= CAPTURE_LIMIT:
                            issues = stream_tool_issues(stdout.buffer)
                        elif route["provider"] == "codex" and counters is None and 0 < size <= CAPTURE_LIMIT:
                            usage_info = codex_usage(stdout.buffer, scope_tools=scope_tools)
                            issues = usage_info.get("provider_tool_issues")
                            if unknown := usage_info.get("unknown_events"):
                                metadata["unknown_events"] = unknown
                        elif route["provider"] == "claude" and not checkpoint_report:
                            if claude_stream and size <= CAPTURE_LIMIT:
                                result_line = claude_stream_result(stdout.buffer, metadata=metadata)
                                if result_line and len(result_line) <= RESPONSE_LIMIT:
                                    _claude_envelope(result_line.decode("utf-8"), metadata, scope_tools)
                            elif not claude_stream and size <= RESPONSE_LIMIT:
                                stdout.buffer.seek(0)
                                envelope = stdout.buffer.read(RESPONSE_LIMIT + 1)
                                if len(envelope) <= RESPONSE_LIMIT:
                                    _claude_envelope(envelope.decode("utf-8"), metadata, scope_tools)
                    if issues:
                        metadata["provider_tool_issues"] = issues
                if checkpoint_report and not report_saved:
                    # Keep any final answer available for reconciliation after capture cleanup.
                    with contextlib.suppress(AgentBoxError, OSError):
                        if route["provider"] == "claude":
                            stdout.buffer.seek(0)
                            recovered = _extract_sync_report("claude", stdout.buffer.read(RESPONSE_LIMIT + 1),
                                                             metadata=metadata)
                        elif route["provider"] == "codex" and json_reply:
                            recovered = _extract_sync_report("codex", codex_final_message(stdout.buffer))
                        elif recovery and not anonymous:
                            recovered = recovered_sync_report(recovery)
                            if issues := recovered.get("provider_tool_issues"):
                                metadata["provider_tool_issues"] = issues
                        else:
                            recovered = {}
                        if "report" in recovered:
                            checkpoint_report(recovered["report"])
                from . import answer_recovery
                stdout_stat = os.fstat(stdout.fileno())
                if stat.S_ISREG(stdout_stat.st_mode) and 0 < stdout_stat.st_size <= CAPTURE_LIMIT:
                    recovered_text, recovered_ok = answer_recovery.recover(route["provider"], stdout.buffer)
                else:
                    recovered_text, recovered_ok = None, False
                eligible = (role in ("worker", "scout") and not summary
                            and exc.category in ("invalid-report", "denied", "timeout")
                            and not exc.before_work
                            and (hit_time_limit or (process is not None and process.returncode == 0))
                            and recovered_ok and recovered_text)
                if eligible:
                    report = recovered_text
                    if confidential:
                        try:
                            report = clean_report(report)
                        except ProviderFailure:
                            eligible = False
                if eligible:
                    if diagnostics is not None:
                        diagnostics["repair_usage" if repair else "usage"] = metadata["usage"]
                        if issues := metadata.get("provider_tool_issues"):
                            diagnostics["provider_tool_issues"] = issues
                        if refused := metadata.get("refused_commands"):
                            diagnostics["refused_commands"] = refused
                        if scoped and role != "sync" and (entries := metadata.get("tool_diagnostics")):
                            diagnostics["tool_diagnostics"] = entries
                        warnings = [_recovery_warning(exc, metadata)]
                        for extra in stream_warnings(metadata, include_tool_issues=False):
                            if extra not in warnings:
                                warnings.append(extra)
                        diagnostics.setdefault("warnings", []).extend(warnings)
                    if on_completed is not None:
                        on_completed(report)
                    return report
                if recovered_text or repair:
                    saved_text = recovered_text
                    if saved_text and confidential:
                        try:
                            saved_text = clean_report(saved_text)
                        except ProviderFailure:
                            saved_text = None
                    if repair:
                        # The first answer holds the paid review; a failed restatement must not hide it.
                        saved_text = repair.original + (f"\n\n---\n\nFailed restatement:\n\n{saved_text}"
                                                        if saved_text else "")
                    if saved_text is not None:
                        with contextlib.suppress(OSError, AgentBoxError):
                            ref = save_last_answer(saved_text, checkout_key=managed_key or "")
                            answer_path = str(WORKFLOW_STATE / ref)
                            metadata["last_answer_path"] = answer_path
                            exc.args = (f"{exc} Last answer text saved to {answer_path}.",)
                if exc.sync_read_only and (failed.exists() or exc.category == "denied"):
                    # A scope violation or an unaccounted provider operation can hide
                    # a write, so the next agent must reread tasks instead of trusting a clean start.
                    exc.sync_read_only = False
                    exc.stage = "execution"
                record(exc, stdout, stderr)
                raise
            finally:
                stdout.flush()
                stderr.flush()
                if streams is not None:
                    for name in ("stdout", "stderr", "result.json"):
                        with contextlib.suppress(OSError):
                            path = output_directory / name
                            if path.stat().st_size > STREAM_LIMIT:
                                os.truncate(path, STREAM_LIMIT)
                            path.chmod(0o400)
