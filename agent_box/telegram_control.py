"""Guarded terminal access for host-registered Telegram sessions."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
import hashlib
from html import escape
import json
from pathlib import Path
import re
import secrets
import subprocess
from threading import Lock, Thread
from typing import TYPE_CHECKING
import time
import unicodedata

from . import host_podman, sessions, usage_message
from .errors import AgentBoxError
from .notify import ASK_PERMISSION, SCREEN_BUTTON, inline_keyboard
from .notify_service import AGENTS, Turn
from .screen_image import HEIGHT, WIDTH, render, styled_lines, visible_text

if TYPE_CHECKING:
    from .notify_service import Prompt, Registration

PANE_MARKER = "@agent-box-telegram-pane"
PAGE_AGE = 300
UPDATE_AGE = 90
MAX_RECEIPTS = 512
SESSION_PAGE_SIZE = 20
HELP = (
    "/sessions lists enabled sessions. Use /sessions 2 for the next page if available. "
    "Tap a session or use /select ID. /status checks it. "
    "/usage shows the remaining limits of all agents. "
    "Tap Screen or use /screen to see the pane. Send text to the selection or reply to a turn notice or screen. "
    "Freehand needs an idle pane. Other busy sessions queue one message. "
    "Tap Cancel to withdraw it or send new text to replace it. "
    "Tap Allow or Deny on a Claude or Codex permission request, or reply /allow or /deny. "
    "Tap an option or reply with its label to answer a Claude question. Use the terminal for other dialogs."
)
NO_SESSIONS = "No live sessions. Start a session with Telegram control enabled."
UNAVAILABLE = "That session is unavailable. Use /sessions."
OFFLINE = "The bot was offline. Please resend your commands and replies or tap the buttons again."
TERMINAL = "Use agent-box attach (agent-box --host attach for host sessions) or return to Herdr Desktop."
DIALOG = "A dialog is open. Answer it first."
DRAFT = "The input contains a local draft. Clear it first."
PANE_CHANGED = "The pane changed. Check /screen."
MENU_CHANGED = "Cannot verify the same Claude dialog and option. Check Screen before answering."
CODEX_RECHECK = 10  # Seconds Codex may stay active after its Stop hook.
UNSURE = "Cannot verify an empty input field. Check /screen."
PROVIDER_REMOTE = "Use the provider's Remote Control or the terminal to send text."
TURN_CHANGED = "The turn changed. Please resend."
USAGE_FAILED = "Could not read the limits. Run agent-box usage all on the host."
UNCONFIRMED = "Input unconfirmed. Check /screen before retrying."


# Numeric formats can be reused in tmux's final guard without parsing TUI content.
_PANE_FIELDS = (PANE_MARKER, "pid", "session_id", "window_id", "pane_id", "pane_pid", "session_created")
# Output can advance window_activity without changing the captured editor.
_FORMATS = (
    *_PANE_FIELDS, "session_activity", "session_attached", "session_windows", "window_panes",
    "pane_dead", "pane_in_mode", "pane_input_off", "bracket_paste_flag",
    "cursor_x", "cursor_y", "pane_width", "pane_height", "history_size", "alternate_on",
)
_FORMAT = "|".join("#{" + name + "}" for name in _FORMATS)
# Output may move while queueing. Delivery still needs every tmux field to match.
_QUEUE_FIELDS = (*_PANE_FIELDS, "pane_width", "pane_height", "alternate_on",
                 "pane_in_mode", "pane_input_off", "bracket_paste_flag")
_FIELDS = re.compile(
    r"[0-9a-f]{64}:[0-9]+:[0-9]+\|[0-9]+\|\$[0-9]+\|@[0-9]+\|%[0-9]+"
    # tmux 3.6 leaves this format empty. Every other field must still verify.
    + "".join(r"\|[0-9]*" if name == "bracket_paste_flag" else r"\|[0-9]+" for name in _FORMATS[5:])
)


def _box_exec(origin, command, *, stdin):
    return [origin.executable, "--remote=false", "exec", *(["-i"] if stdin else []), origin.container, *command]


def _codex_turn(origin, endpoint, pending):
    from .remote_control import TURN_TIMEOUT
    from .runtime import helper

    command = [*helper(bool(origin.container)), "notify", "codex-turn", endpoint]
    if pending.thread_id is not None:
        command.extend(["--thread", pending.thread_id])
    env = None
    if origin.container:
        if not origin.executable:
            return "unavailable"
        command = _box_exec(origin, command, stdin=True)
        env = host_podman.local_environment()
    try:
        result = subprocess.run(command, input=pending.value.encode("utf-8"), capture_output=True,
                                timeout=TURN_TIMEOUT + 2, env=env)
    except (FileNotFoundError, PermissionError, ValueError):
        return "unavailable"
    except (OSError, subprocess.SubprocessError):
        return None
    # Even Podman status 125 can follow a successful exec. Only a complete
    # helper reply can confirm that the turn did or did not start.
    if result.returncode:
        return None
    word = result.stdout.strip()
    if match := re.fullmatch(rb"busy ([!-~]+)", word):
        thread_id = match[1].decode("ascii")
        if pending.thread_id is not None and pending.thread_id != thread_id:
            return "unavailable"
        pending.thread_id = thread_id
        return "busy"
    return word.decode("ascii") if word in (b"sent", b"busy", b"dialog", b"unavailable") else None


def _tmux(origin, args, *, data=None):
    root = Path(origin.host_root) if origin.host_root else None
    if not origin.executable or not (root or origin.container):
        return None
    try:
        command = sessions.tmux_argv(*args, host_root=root, desktop=origin.desktop)
        if origin.container:
            command = _box_exec(origin, command, stdin=data is not None)
            env = host_podman.local_environment()
        else:
            command[0] = origin.executable
            env = sessions.host_tmux_env()
        result = subprocess.run(command, input=data, capture_output=True, timeout=2, env=env)
    except (AgentBoxError, OSError, ValueError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def pane_fields(entry):
    target = "=" + entry.origin.target + ":"
    raw = _tmux(entry.origin, ("display-message", "-p", "-t", target, _FORMAT))
    if not raw:
        return None
    line = raw.decode("ascii", errors="replace").strip()
    if not _FIELDS.fullmatch(line):
        return None
    fields = dict(zip(_FORMATS, line.split("|")))
    marker = f"{entry.control_marker}:{fields['pane_pid']}:{fields['pid']}"
    if (fields[PANE_MARKER] != marker or fields["session_windows"] != "1"
            or fields["window_panes"] != "1" or fields["pane_dead"] != "0"):
        return None
    return fields


def pane_identity(fields):
    return tuple(fields[name] for name in _PANE_FIELDS)


@dataclass(frozen=True)
class Screen:
    fields: dict = field(repr=False)
    digest: bytes = field(repr=False)

    @property
    def accepts_text(self):
        return (self.fields["pane_in_mode"] == "0"
                and self.fields["pane_input_off"] == "0" and self.fields["bracket_paste_flag"] in {"", "1"})

    @property
    def single_line_only(self):
        return self.fields["bracket_paste_flag"] == ""

    @property
    def identity(self):
        return pane_identity(self.fields)


@dataclass
class PendingText:
    source_id: int
    chat: int
    value: str = field(repr=False)
    pane: tuple | None = field(repr=False)
    message_id: int | None = None
    reason: str = ""
    thread_id: str | None = None
    # Set by Cancel while a Codex probe holds the text outside the queue.
    cancelled: bool = False


_PROMPTS = {"claude": "❯", "codex": "›", "mcode": "❯›>", "agy": "❯›>"}
_RULE = re.compile(r"\s*[─━]{3,}\s*")
_AGY_LOWER_RULE = re.compile(r"\s*[─━]{3,}(?:\s+ctx \d+%\s+[─━]{2,})?\s*")
_AGY_TASK = re.compile(r"\s*\S \[\d\d:\d\d:\d\d\] .*")
_AGY_BUSY_FOOTER = re.compile(r"^\s*esc to cancel\b", re.I)
_MENU_FOOTER = re.compile(r"enter (?:to )?(?:select|confirm|submit)|esc to (?:cancel|go back)", re.I)
_ACTIVE_TURN = re.compile(r"\besc(?:ape)?\s+to\s+(?:interrupt|stop)\b|^\s*[✢✳✶✻✽]\s+.+…", re.I | re.M)
_MENU = re.compile(
    r"^\s*(?:[❯›>]\s*)?\d+[.)]\s+(?:yes|no|allow|deny)\b|^\s*[❯›>]\s*\d+[.)]\s+"
    rf"|{_MENU_FOOTER.pattern}|do you want to proceed\?"
    r"|permission required|allow once|choose an option|\[y/n\]", re.I | re.M,
)


_FRAME = "❯›>─━"


def _placeholder(style):
    red, green, blue = style.fg
    return style.dim or style.hidden or (red == green == blue and 0x40 <= red <= 0xc0)


_FREEHAND_RULE = re.compile(r"\s*[-─━╌╍┄┅┈┉]{3,}\s*")
# A new session shows no context meter until its first turn.
_FREEHAND_FOOTER = re.compile(r"\s*\S.*? · \S+\s+\? for shortcuts(?:\s+context\s+[\u2500-\u259f]+\s*\d+%)?\s*")


def _freehand_refusal(screen, lines):
    # Check the complete idle frame against visible text. A dim draft must
    # never pass as a placeholder, even while the transcript is streaming.
    row = len(lines) - 3
    if (row < 1 or int(screen.fields["cursor_y"]) != row
            or not _FREEHAND_RULE.fullmatch(lines[row - 1]) or not _FREEHAND_RULE.fullmatch(lines[row + 1])
            or not _FREEHAND_FOOTER.fullmatch(lines[-1])):
        return UNSURE
    prompt = lines[row].strip()
    if not prompt.startswith("›"):
        return UNSURE
    if prompt != "› Ask anything · / commands · @ files" or int(screen.fields["cursor_x"]) > lines[row].index("Ask"):
        return DRAFT
    status = "\n".join(lines[max(0, row - 4):row - 1]).rstrip()
    if not re.search(r"╰─\s*✓ Worked for [^\n]+$", status):
        if _MENU.search(status):
            return DIALOG
        if re.search(r"esc (?:to )?(?:interrupt|stop)|\b(?:working|thinking)\b", status, re.I):
            return UNSURE
    return ""


def input_refusal(agent, screen, raw, value, *, require_idle=False):
    """A prompt in the transcript is insufficient evidence of an empty composer."""
    if not screen or not screen.accepts_text:
        return "The pane is unavailable, changing or not accepting input."
    if screen.single_line_only and value.splitlines() != [value]:
        return "This pane accepts only one line."
    visible = visible_text(raw).rstrip().split("\n")
    if agent == "freehand":
        return _freehand_refusal(screen, visible)
    # Faint or grey text in a composer is a placeholder, not a draft: Codex dims
    # "Ask Codex to do anything", Antigravity and MiniMax draw theirs in grey.
    # Busy Claude greys its own prompt and rules; those still frame the editor.
    lines = "\n".join("".join(" " if _placeholder(style) and char not in _FRAME else char for char, style in cells).rstrip()
                      for cells in styled_lines(raw)).rstrip().split("\n")
    if agent == "agy":
        # Running background commands get their own block between the input and the footer.
        # Any number of them would push the input out of the search below.
        first = end = int(screen.fields["cursor_y"]) + 2
        while end < len(visible) and _AGY_TASK.fullmatch(visible[end]):
            end += 1
        if first < end < len(visible) and _RULE.fullmatch(visible[end]) and _AGY_LOWER_RULE.fullmatch(visible[first - 1]):
            del visible[first:end + 1], lines[first:end + 1]
    markers = tuple(_PROMPTS.get(agent, ""))
    # Claude draws its prompt and rules from the first column and indents draft
    # lines, so a prompt frame typed into a draft cannot pose as the editor.
    flush = agent == "claude"
    row = next((i for i in range(len(lines) - 1, max(-1, len(lines) - 7), -1)
                if (lines[i] if flush else lines[i].lstrip()).startswith(markers)), None)

    # A dialog can replace the composer. Otherwise ignore menu words in the transcript.
    start = None
    if row is not None:
        top = 0 if agent == "claude" else max(0, row - 6)
        upper = next((i for i in reversed(range(top, row))
                      if _RULE.fullmatch(visible[i]) and not (flush and visible[i][:1].isspace())), None)
        if agent == "claude":
            lower = next((i for i in range(row + 1, len(visible))
                          if _RULE.fullmatch(visible[i]) and not visible[i][:1].isspace()), None)
            if upper is not None and lower is not None:
                start = upper + 1
        elif int(screen.fields["cursor_y"]) == row:
            start = row
    area = visible[start:][-8:]
    busy_footer = (agent == "agy" and start is not None and upper == row - 1
                   and len(area) in (3, 4) and _AGY_LOWER_RULE.fullmatch(area[1])
                   and _AGY_BUSY_FOOTER.match(area[2]))
    if busy_footer:
        # Menus share this shortcut. Ignore only the shortcut itself and
        # check the visible input so a dim draft cannot pass as a placeholder.
        area[2] = area[2][busy_footer.end():]
    if _MENU.search("\n".join(area)):
        return DIALOG
    if row is None:
        return UNSURE
    if busy_footer and visible[row].strip() != ">":
        return DRAFT
    # The status can be dimmed above the editor (Codex) or below it (Claude).
    if require_idle and (busy_footer or _ACTIVE_TURN.search("\n".join(visible[max(0, row - 3):]))):
        return "The terminal shows an active turn. Wait for it to finish and check /screen."
    # The last line of a multiline draft can itself be a bare prompt marker.
    if lines[row].lstrip()[1:].strip() or (upper is not None and any(lines[upper + 1:row])):
        return DRAFT
    if agent == "claude":
        if any(lines[row + 1:lower]):
            return DRAFT
        return "" if upper == row - 1 and lower == row + 1 else UNSURE
    if upper is None:
        # Without an upper rule an indented marker can be a draft's continuation
        # line, even across blank lines; frame-less composers draw it flush.
        previous = lines[row - 1] if row else ""
        if lines[row][:1].isspace() or previous[:1].isspace() or previous.startswith(markers):
            return DRAFT
    if start is None:
        return UNSURE
    # Antigravity labels its lower rule ("─── ctx 0% ──").
    if row + 1 < len(visible) and re.match(r"\s*[─━]{3,}", visible[row + 1]):
        return ""
    tail = lines[row + 1:]
    if any(tail):
        if len(tail) > 2 or not re.search(r"for shortcuts|context left|esc to interrupt", tail[-1], re.I):
            return DRAFT
        if any(tail[:-1]):
            return DRAFT
    return ""


_OPTION = re.compile(r"(?:[❯›>]\s*)?([0-9]+)[.)]\s+(.+)")
_PERMISSION = re.compile(
    r"(?:do you want to (?:allow )?|allow |permission (?:required|request) for )"
    r"(?:claude to )?(?:(run|use|read|write|edit|create|make this edit to) )?(.+?)\??", re.I,
)
_DASHES = re.compile(r"[╌┄─━-]{3,}")
_WRAP_INDENT = 4
_ALLOW_ONCE = {"yes", "allow", "allow once", "yes, allow once"}
_DENY = {"no", "deny"}


def _take_wrapped(body, text, width=0):
    """Drop TEXT from the end of BODY when its rows reproduce it exactly.

    Claude wraps long commands and descriptions; only the spaces of TEXT
    itself may disappear at a row break, so a changed command never matches.
    A break counts as wrapping only when the next word could not have fit on
    the row; a short row followed by more text is a real newline. A frame
    rule is never part of the text.
    """
    for count in range(1, min(len(body), 64 if width else 1) + 1):
        position = 0
        rows = body[-count:]
        for index, row in enumerate(rows):
            if index:
                # Rows are stripped; allow Claude's frame indentation.
                if len(rows[index - 1]) + 1 + len(row.split(" ", 1)[0]) <= width - _WRAP_INDENT:
                    break
                while text.startswith(" ", position):
                    position += 1
            if not row or _DASHES.fullmatch(row) or not text.startswith(row, position):
                break
            position += len(row)
        else:
            if position == len(text):
                del body[-count:]
                return True
    return False


def _same_permission(detail, lines, width=0):
    """Require the specific request in the current dialog, never a match in scrollback."""
    if not lines:
        return False
    if detail.startswith(ASK_PERMISSION):
        tool, args = "AskUserQuestion", {}
    else:
        try:
            encoded_tool, payload = detail.split("\n", 1)
            tool, args = json.loads(encoded_tool), json.loads(payload)
        except (ValueError, RecursionError):
            return False
        if not isinstance(tool, str) or not isinstance(args, dict):
            return False
    # A tool name alone cannot distinguish two commands, two files or two URLs.
    target = args.get("command", args.get("file_path", args.get("path", None if args else tool)))
    if not isinstance(target, str) or not target.strip() or not target.isprintable():
        return False
    heading = lines[-1]
    name = tool.casefold()
    if heading.casefold() in {"do you want to proceed?", "permission required", "permission request"}:
        # A different command's description could repeat the old command.
        # Only accept the request row, with its own optional description
        # above or below it; Claude frames the request with dashed rules.
        body = lines[:-1]
        description = args.get("description")
        if body and _DASHES.fullmatch(body[-1]):
            # The frame bounds the request exactly, so its rows may wrap
            # without a description being read as part of the command.
            body.pop()
            if not _take_wrapped(body, target, width) or not body or not _DASHES.fullmatch(body.pop()):
                return False
        else:
            if isinstance(description, str) and _take_wrapped(body, description):
                description = None
            if not _take_wrapped(body, target):
                return False
        if isinstance(description, str):
            _take_wrapped(body, description, width)
        return not body or body[-1].casefold() in {name, f"{name} command", f"{name} file"}
    match = _PERMISSION.fullmatch(heading)
    if not match or match[2] != target:
        return False
    action = (match[1] or "").casefold()
    if "command" in args:
        return action in {"", "run"}
    if "file_path" in args or "path" in args:
        return action in {"", name} or (name, action) in {("edit", "make this edit to"), ("write", "create")}
    return action in {"", "use"}


def menu_keys(prompt, screen, raw):
    """Bind a single digit to a visible choice, never to an option in the transcript."""
    if not screen or screen.identity != prompt.pane or not screen.accepts_text:
        return {}
    lines = [line.strip() for line in visible_text(raw).splitlines() if line.strip()]
    # Only the last menu can be active. A later composer or dialog supersedes it.
    rows = []
    for first in reversed(range(len(lines))):
        line = lines[first]
        if match := _OPTION.fullmatch(line):
            rows.append(match)
            if match[1] == "1":
                break
        elif line.startswith(("❯", "›", ">")) or _RULE.fullmatch(line):
            return {}
    else:
        return {}
    rows.reverse()
    if (not _MENU.search("\n".join(lines[first:]))
            or not (_OPTION.fullmatch(lines[-1]) or _MENU_FOOTER.search(lines[-1]))
            or any(row[1] != str(n) for n, row in enumerate(rows, 1))):
        return {}
    if prompt.kind == "native-question":
        # Claude can wrap the title and place descriptions below individual options.
        # The capture is NFC-normalized; compare the prompt the same way.
        title = " ".join(unicodedata.normalize("NFC", prompt.question).split())
        heading = ""
        for line in reversed(lines[:first]):
            heading = (" ".join(line.split()) + " " + heading).strip()
            if len(heading) >= len(title):
                break
        if not title or heading != title:
            return {}
        keys = {}
        for row, label in zip(rows, prompt.choices.values()):
            if row[2] != unicodedata.normalize("NFC", label).strip():
                return {}
            if len(row[1]) == 1:
                keys[label] = row[1]
        return keys
    # "Yes, and ..." rows are different grants. No is always the last row.
    labels = [row[2].casefold() for row in rows]
    if (len(labels) >= 2 and labels[0] in _ALLOW_ONCE and labels[-1] in _DENY
            and not any(label in _ALLOW_ONCE | _DENY for label in labels[1:-1])
            and _same_permission(prompt.permission_detail, lines[:first], int(screen.fields.get("pane_width") or 0))):
        return {"allow": rows[0][1], "deny": rows[-1][1]}
    return {}


def capture(entry, *, for_queue=False):
    fields = pane_fields(entry)
    if not fields or int(fields["pane_width"]) * int(fields["pane_height"]) > 100_000:
        return None, b""
    # -N keeps trailing blanks so a colored bar keeps its background to the right edge.
    raw = _tmux(entry.origin, ("capture-pane", "-p", "-e", "-N", "-t", fields["pane_id"]))
    if raw is not None:
        after = pane_fields(entry)
        if after == fields or (for_queue and after and all(after[key] == fields[key] for key in _QUEUE_FIELDS)):
            return Screen(fields, hashlib.sha256(raw).digest()), raw
    return None, b""


def _screen_media(screen, raw):
    cols, rows = int(screen.fields["pane_width"]), int(screen.fields["pane_height"])
    try:
        png = render(raw, cols, rows)
    except Exception:
        # A renderer failure must leave the shared poller and text delivery usable.
        return None
    width, height = cols * WIDTH, rows * HEIGHT
    if width + height > 10_000 or max(width, height) > 20 * min(width, height) or len(png) > 10 * 1024 * 1024:
        return "sendDocument", {"document": png}
    return "sendPhoto", {"photo": png}


def read_screen(entry):
    return capture(entry)[0]


def _guarded_input(screen, command):
    expected = "|".join(screen.fields[name] for name in _FORMATS)
    test = "#{==:" + _FORMAT + "," + expected + "}"
    return (
        "if-shell", "-F", "-t", screen.fields["pane_id"], test,
        command + " ; display-message -p sent", "display-message -p changed",
    )


def send_text(entry, screen, value, *, commit):
    # Telegram text travels on stdin. The parsed command contains only pinned
    # tmux identifiers, numeric fields and our generated buffer name.
    buffer = "agent-box-telegram-" + secrets.token_hex(8)
    origin = entry.origin
    if _tmux(origin, ("load-buffer", "-b", buffer, "-"), data=value.encode("utf-8")) is None:
        return False
    try:
        if read_screen(entry) != screen or not screen.accepts_text:
            return False
        pane = screen.fields["pane_id"]
        sent = commit(_guarded_input(screen, f"paste-buffer -dpr -b {buffer} -t {pane} ; send-keys -t {pane} Enter"))
        return sent == b"sent\n"
    finally:
        _tmux(origin, ("delete-buffer", "-b", buffer))


@dataclass(frozen=True)
class Receipt:
    entry: Registration
    generation: int
    prompt: Prompt | None = None
    text: bool = True

    def current_text(self):
        # The latest completion still identifies a busy session. Once a newer
        # completion arrives, replies to the old turn can only request a screen.
        return self.text and (self.entry.generation == self.generation
                              or self.entry.last_completion == self.generation
                              and self.entry.turn in (Turn.BUSY, Turn.PAUSED, Turn.DIALOG))

    def current_prompt(self):
        active = self.entry.prompt
        return (self.entry.generation == self.generation and active is not None
                and (active is self.prompt or active.prior_question is self.prompt))

    def accepts(self, value, callback):
        if value == "/screen":
            return True
        if self.prompt:
            if not self.current_prompt() or not self.prompt.answerable():
                return False
            if not callback:
                return True
            if self.prompt.kind == "native-permission":
                return value in {"/allow", "/deny"}
            return self.prompt.kind == "native-question" and value in self.prompt.choices
        return not callback and (self.entry.generation == self.generation or self.current_text())


@dataclass(frozen=True)
class SessionPage:
    entries: tuple[Registration, ...]
    expires: float


class Bot:
    def __init__(self, service, token, chat, user, proxy, *, request=None):
        from .notify import bot_request

        self.service = service
        self.token = token
        self.chat = chat
        self.user = user
        self.proxy = proxy
        self.request = request or bot_request
        self.receipts = {}
        # Queued Codex texts by acknowledgement ID while a probe holds them outside the queue.
        self.probing = {}
        self.selected = None
        self.connected = False
        self.last_message_id = 0
        self.usage_running = Lock()

    def start(self):
        Thread(target=self.poll, daemon=True).start()

    def entries(self):
        with self.service.lock:
            return self.entries_locked()

    def registrations_locked(self):
        return [entry for entry in self.service.registrations.values()
                if entry.control_marker and entry.credentials[0] == self.token]

    @staticmethod
    def identity(entry):
        return int(entry.credentials[1]), entry.control_user

    def identity_matches(self, entries):
        return all(self.identity(entry) == (self.chat, self.user) for entry in entries)

    def entries_locked(self):
        entries = self.registrations_locked()
        return entries if self.identity_matches(entries) else []

    def has_entry_locked(self, entry):
        return any(entry is item for item in self.entries_locked())

    def current_locked(self, entry, generation):
        return entry.generation == generation and self.has_entry_locked(entry)

    def remember(self, message_id, receipt, *, notice=False):
        with self.service.lock:
            if isinstance(receipt, Receipt):
                entry = receipt.entry
                if not entry.origin.target or not self.has_entry_locked(entry):
                    return
                if entry.generation != receipt.generation and not notice:
                    return
                if prompt := receipt.prompt:
                    prompt.message_id = message_id
                    if prompt.resolved:
                        self.resolved_locked(entry, prompt)
                    if not receipt.current_prompt() or not prompt.answerable():
                        receipt = replace(receipt, text=False, prompt=None)
            self.receipts[message_id] = receipt
            while len(self.receipts) > MAX_RECEIPTS:
                del self.receipts[next(iter(self.receipts))]

    def remembers_prompt_locked(self, entry, prompt):
        receipt = self.receipts.get(prompt.message_id)
        return (isinstance(receipt, Receipt) and receipt.entry is entry and receipt.prompt is prompt
                and self.current_locked(entry, receipt.generation))

    def resolved_locked(self, entry, prompt):
        # A local answer can arrive on either side of the Telegram upload.
        if prompt.message_id:
            body = {"chat_id": int(entry.credentials[1]), "message_id": prompt.message_id,
                    "text": f"{self.label(entry)} · Approval closed here. Check the terminal or the ChatGPT app.",
                    "reply_markup": inline_keyboard(SCREEN_BUTTON)}
            self.service.text_jobs.put(partial(self.request, self.token, "editMessageText", body,
                                               proxy=self.proxy, timeout=5))

    def say(self, text, *, screen=False, reply_to=None, reply_markup=None, chat=None):
        body = {"text": text, "link_preview_options": {"is_disabled": True}}
        if screen:
            body["parse_mode"] = "HTML"
        if reply_to is not None:
            body["reply_parameters"] = {"message_id": reply_to}
        if reply_markup:
            body["reply_markup"] = reply_markup
        return self._send("sendMessage", body, chat=chat)

    def _send(self, method, body, *, timeout=5, chat=None):
        chat = self.chat if chat is None else chat
        payload = self.request(self.token, method, {**body, "chat_id": chat}, proxy=self.proxy, timeout=timeout)
        result = payload.get("result") if payload else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return message_id if type(message_id) is int and message_id > 0 else None

    def _get_updates(self, offset, *, limit, timeout):
        payload = self.request(self.token, "getUpdates", {
            "offset": offset, "limit": limit, "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }, proxy=self.proxy, timeout=7)
        updates = payload.get("result") if payload else None
        return updates if isinstance(updates, list) else None

    def poll(self):
        offset = 0
        unconfirmed = False
        discarded = False
        started = 0
        try:
            while True:
                with self.service.lock:
                    entries = self.registrations_locked()
                    closing = not entries or self.service.stopped.is_set()
                    if closing and not unconfirmed:
                        # Release the token while holding the registration lock so
                        # a new launch can start a poller after this one has stopped.
                        if self.service.bots.get(self.token) is self:
                            del self.service.bots[self.token]
                        return
                    identities = {self.identity(entry) for entry in entries}
                    if len(identities) != 1:
                        self.connected = False
                    else:
                        identity, = identities
                        if identity != (self.chat, self.user):
                            self.chat, self.user = identity
                            self.receipts.clear()
                            self.selected = None
                            self.last_message_id = 0
                            offset = 0
                            discarded = False
                            self.connected = False
                    initializing = not self.connected
                if closing:
                    # Telegram confirms our last answers only on the next poll.
                    # Keep the token reserved and recheck registrations after I/O.
                    updates = self._get_updates(offset, limit=1, timeout=0)
                elif len(identities) != 1:
                    self.service.stopped.wait(1)
                    continue
                elif initializing:
                    started = int(time.time())
                    # Twenty maximal messages stay well under bot_request's 1 MiB response cap.
                    updates = self._get_updates(offset, limit=20, timeout=0)
                else:
                    updates = self._get_updates(offset, limit=8, timeout=4)
                received = time.time()

                # A failed final confirmation must not hold the bot token indefinitely.
                if updates is not None or closing:
                    unconfirmed = False
                with self.service.lock:
                    if updates is None:
                        self.connected = False
                    elif (not self.identity_matches(self.registrations_locked())
                          or not initializing and not self.connected):
                        continue
                    elif initializing and not updates and not closing:
                        # A new prompt's buttons must not be discarded with the backlog.
                        self.connected = True
                if updates is None:
                    # Keep the offset across retries so an unconfirmed answer
                    # cannot be mistaken for a command sent while offline.
                    if not closing:
                        self.service.stopped.wait(2)
                    continue
                if closing or (initializing and not updates):
                    if discarded:
                        self.say(OFFLINE)
                        discarded = False
                    continue
                for update in updates:
                    if self.service.stopped.is_set() or (not initializing and not self.connected):
                        break
                    update_id = update.get("update_id") if isinstance(update, dict) else None
                    if type(update_id) is not int or update_id < offset:
                        continue
                    offset = update_id + 1
                    unconfirmed = True
                    if initializing:
                        query = update.get("callback_query")
                        discarded = discarded or (self.authorized_callback(query) if isinstance(query, dict)
                                                  else self.authorized_message(update.get("message")))
                    else:
                        self.handle(update, started=started, received=received)
        finally:
            with self.service.lock:
                self.connected = False
                if self.service.bots.get(self.token) is self:
                    del self.service.bots[self.token]

    def authorized(self, chat, sender):
        return (isinstance(chat, dict) and type(chat.get("id")) is int and chat["id"] == self.chat
                and isinstance(sender, dict) and type(sender.get("id")) is int and sender["id"] == self.user
                and sender.get("is_bot") is False)

    def authorized_callback(self, query):
        message = query.get("message")
        return isinstance(message, dict) and self.authorized(message.get("chat"), query.get("from"))

    def authorized_message(self, message):
        return (isinstance(message, dict) and self.authorized(message.get("chat"), message.get("from"))
                and not message.get("sender_chat") and not message.get("forward_origin"))

    def handle(self, update, *, started, received=None):
        with self.service.lock:
            # A last pane may have closed during getUpdates. Conflicting grants
            # still suspend all responses until there is a single identity.
            entries = self.registrations_locked()
            if not self.identity_matches(entries):
                return
        query = update.get("callback_query")
        if isinstance(query, dict):
            self.handle_callback(query)
            return
        message = update.get("message")
        if not self.authorized_message(message):
            return
        date, value = message.get("date"), message.get("text")
        # Age counts to the fetch: slow uploads earlier in a batch must not expire later commands.
        now = time.time() if received is None else received
        if type(date) is not int or not max(started, now - UPDATE_AGE) <= date <= now + 5:
            return
        message_id = message.get("message_id")
        if (type(message_id) is not int or message_id <= self.last_message_id
                or not isinstance(value, str) or not value.strip()):
            return
        self.last_message_id = message_id
        command, _, arg = value.strip().partition(" ")
        if command == "/help" and not arg:
            self.say(HELP)
            return
        # Limits belong to the account, so a reply to some session notice changes nothing.
        if command == "/usage" and not arg:
            if entries:
                self.show_usage()
            return
        # Telegram can include a reply to another chat or forum. It can
        # never turn into a message for the selected local session.
        if "reply_to_message" in message or "external_reply" in message:
            original = message.get("reply_to_message")
            original_chat = original.get("chat") if isinstance(original, dict) else None
            target_id = original.get("message_id") if isinstance(original, dict) else None
            if (not isinstance(original_chat, dict) or original_chat.get("id") != self.chat
                    or type(target_id) is not int or "external_reply" in message):
                self.refuse(message_id, "This reply does not identify a local session. Use /sessions.")
                return
            self.reply(target_id, value, source_id=message_id)
            return

        if command in {"/allow", "/deny"}:
            self.say(f"Use {command} as a reply to the permission notice.")
        elif command in {"/screen", "/status", "/help", "/usage"} and arg:
            self.say(f"Use {command} without arguments.")
        elif command == "/sessions":
            self.show_sessions(entries, arg.strip())
        elif command == "/select":
            if not entries:
                self.say(NO_SESSIONS)
            elif not arg:
                self.say("Use /select ID with a session ID from /sessions.")
            else:
                self.select(next((item for item in entries if item.control_marker[:12] == arg.strip()), None))
        elif command in {"/status", "/screen"}:
            entry = self.selected
            if not entries:
                self.say(NO_SESSIONS)
            elif entry is None:
                self.say("No session selected. Choose one with /sessions.")
            elif not any(entry is item for item in entries):
                self.say(UNAVAILABLE)
            elif command == "/status":
                self.say(self.describe(entry, pane_fields(entry)))
            else:
                self.show(entry)
        elif command == "/start":
            self.say("Use /sessions to select a session or /help for commands." if entries else NO_SESSIONS)
        elif command.startswith(("/", "!")):
            self.refuse(message_id, "Unknown command. Text starting with / or ! is reserved. Use /help.")
        elif not entries or self.selected is None:
            self.refuse(message_id, "No session selected. Choose one with /sessions." if entries else NO_SESSIONS)
        else:
            self.accept_text(self.selected, value, message_id)

    def show_usage(self):
        """Providers can take seconds to answer, so neither polling nor queued texts wait for them."""
        if not self.usage_running.acquire(blocking=False):
            return  # The answer already on its way covers a repeated command.
        chat, user = self.chat, self.user

        def still_authorized():
            # Grants can change while the worker waits for providers or Telegram.
            with self.service.lock:
                return (self.chat, self.user) == (chat, user) and bool(self.entries_locked())

        def answer():
            try:
                if not still_authorized():
                    return
                self.request(self.token, "sendChatAction", {"chat_id": chat, "action": "typing"},
                             proxy=self.proxy, timeout=5)
                try:
                    parts = usage_message.messages()
                except Exception:
                    parts = [USAGE_FAILED]
                for text in parts:
                    if not still_authorized():
                        return
                    self.say(text, screen=True, chat=chat)
            finally:
                self.usage_running.release()

        try:
            Thread(target=answer, daemon=True).start()
        except RuntimeError:  # Out of threads: this command fails, polling must go on.
            self.usage_running.release()
            self.say(USAGE_FAILED)

    def handle_callback(self, query):
        message, query_id = query.get("message"), query.get("id")
        if not self.authorized_callback(query) or not isinstance(query_id, str) or not query_id:
            return
        # Claim a cancellation before a slow Bot API answer can let a Stop overtake it.
        message_id, date = message.get("message_id"), message.get("date")
        cancel = (query.get("data") == "cancel" and type(date) is int and date > 0
                  and type(message_id) is int and message_id > 0)
        if cancel:
            with self.service.lock:
                entry = next((e for e in self.entries_locked() if e.queued and e.queued.message_id == message_id), None)
                if entry:
                    self.drop_locked(entry, "Cancelled.")
                elif (probing := self.probing.get(message_id)) is not None:
                    # The probe reports the outcome: cancelled unless the turn already started.
                    probing.cancelled = True
                    entry = True
        self.request(self.token, "answerCallbackQuery", {"callback_query_id": query_id}, proxy=self.proxy, timeout=5)
        if cancel:
            if not entry:
                self.say("This queued message is no longer available.")
            return
        if not self.entries():
            self.say(NO_SESSIONS)
            return
        data = query.get("data")
        # InaccessibleMessage has date 0. An accessible button's date is the
        # bot message's date, so the poll offset determines when it was pressed.
        if (type(date) is not int or date <= 0 or type(message_id) is not int or message_id <= 0
                or not isinstance(data, str)):
            self.say("This button is unavailable. Use /sessions.")
            return
        action, sep, arg = data.partition(":")
        if action == "select" and sep:
            with self.service.lock:
                page = self.receipts.get(message_id)
                entry = None
                if isinstance(page, SessionPage) and time.monotonic() < page.expires:
                    entry = next((item for item in page.entries
                                  if item.control_marker[:12] == arg and self.has_entry_locked(item)), None)
            self.select(entry)
        elif data in {"screen", "allow", "deny"}:
            self.reply(message_id, "/" + data, source_id=None, callback=True)
        elif action == "choice" and sep:
            self.reply(message_id, data, source_id=None, callback=True)
        else:
            self.say("Unknown button. Use /sessions.")

    def select(self, entry):
        fields = pane_fields(entry) if entry is not None else None
        with self.service.lock:
            if not fields or not self.has_entry_locked(entry):
                entry = None
            else:
                self.selected = entry
                generation = entry.generation
        if entry is None:
            self.say(UNAVAILABLE)
            return
        message_id = self.say(self.describe(entry, fields), reply_markup=inline_keyboard(SCREEN_BUTTON))
        if message_id:
            self.remember(message_id, Receipt(entry, generation), notice=True)

    def show_sessions(self, entries, arg):
        if not entries:
            self.say(NO_SESSIONS)
            return
        pages = (len(entries) + SESSION_PAGE_SIZE - 1) // SESSION_PAGE_SIZE
        if arg and (len(arg) > len(str(pages)) or not arg.isascii() or not arg.isdecimal()
                    or not 1 <= int(arg) <= pages):
            self.say(f"Choose a page from 1 to {pages} with /sessions PAGE.")
            return
        page = int(arg) if arg else 1
        start = (page - 1) * SESSION_PAGE_SIZE
        lines, buttons, offered = [], [], []
        for entry in entries[start:start + SESSION_PAGE_SIZE]:
            fields = pane_fields(entry)
            lines.append(self.describe(entry, fields))
            if fields:
                session_id = entry.control_marker[:12]
                buttons.append((f"{self.label(entry)} · {session_id}", f"select:{session_id}"))
                offered.append(entry)
        if pages > 1:
            navigation = [f"/sessions {n}" for n in (page - 1, page + 1) if 1 <= n <= pages]
            lines.append(f"Page {page} of {pages} · " + " · ".join(navigation))
        message_id = self.say("\n".join(lines), reply_markup=inline_keyboard(*buttons))
        if message_id and offered:
            self.remember(message_id, SessionPage(tuple(offered), time.monotonic() + PAGE_AGE))

    @staticmethod
    def label(entry):
        origin = entry.origin
        # Keep twenty complete rows within Telegram's message limit.
        project = "".join(ch for ch in origin.project if ch.isprintable())[:56]
        return f"{project} · {AGENTS[origin.agent]}"

    def describe(self, entry, fields):
        origin = entry.origin
        mode = ("workspace" if origin.container else "host") + (" · Desktop" if origin.desktop else "")
        status = "unavailable"
        if fields:
            status = "attached" if fields["session_attached"] != "0" else "detached"
            if (prompt := entry.prompt) and (time.monotonic() < prompt.deadline or prompt.menu_ready()):
                status += f" · {AGENTS[origin.agent]} prompt"
        return f"{entry.control_marker[:12]}  {self.label(entry)} · {mode} · {status}"

    def show(self, entry, *, generation=None):
        with self.service.lock:
            registered = self.has_entry_locked(entry)
            capture_generation = entry.generation
            generation = capture_generation if generation is None else generation
        if not registered:
            self.say(UNAVAILABLE)
            return
        screen, raw = capture(entry)
        media = _screen_media(screen, raw) if screen else None
        with self.service.lock:
            if not self.current_locked(entry, capture_generation):
                screen = None
        if screen is None:
            self.say("The pane is unavailable or changed during capture. Try /screen again.")
            return
        note = "Input is unavailable for this screen. " + TERMINAL
        if entry.origin.provider_remote and not entry.codex_endpoint:
            note = PROVIDER_REMOTE
        elif (generation == capture_generation and (entry.codex_endpoint or screen.accepts_text)
              and (entry.turn in (Turn.BUSY, Turn.PAUSED, Turn.WAITING) or entry.turn is Turn.UNKNOWN
                   and (entry.codex_endpoint or not input_refusal(entry.origin.agent, screen, raw, "text",
                                                                   require_idle=True)))):
            single_line = not entry.codex_endpoint and screen.single_line_only
            note = "Reply with text for this session" + (" (one line only)." if single_line else ".")
        message_id = None
        if media:
            method, attachment = media
            # An upload that times out after delivery would be followed by a duplicate text screen.
            message_id = self._send(method, {**attachment, "caption": escape(note[:1024]), "parse_mode": "HTML"},
                                    timeout=20)
        if not message_id:
            # The grant or turn can disappear while the upload is in flight.
            with self.service.lock:
                current = self.current_locked(entry, capture_generation)
                registered = current or self.has_entry_locked(entry)
            if not current:
                self.say("The pane changed while the screen was uploading. Try /screen again."
                         if registered else UNAVAILABLE)
                return
            body = visible_text(raw)
            if len(body) > 3600:
                body = "…\n" + body[-3600:]
            message_id = self.say(f"{escape(note)}\n<pre>{escape(body or ' ')}</pre>", screen=True)
        if message_id:
            self.remember(message_id, Receipt(entry, generation))

    def reply(self, message_id, value, *, source_id, callback=False):
        with self.service.lock:
            receipt = self.receipts.get(message_id)
            available = (isinstance(receipt, Receipt) and self.has_entry_locked(receipt.entry)
                         and receipt.accepts(value, callback))
            if available:
                generation = receipt.entry.generation if receipt.current_text() else receipt.generation
        if not available:
            self.refuse(source_id, "This reply target expired, changed or has no controllable session. "
                        "Check Screen or use /sessions.")
            return
        entry = receipt.entry
        if value == "/screen":
            self.show(entry, generation=generation)
        elif receipt.prompt:
            self.answer_prompt(receipt, value, source_id, callback=callback)
        elif value in {"/allow", "/deny"}:
            self.say("Reply to a pending permission notice to use this command.")
        elif not receipt.text:
            self.refuse(source_id, DIALOG if entry.turn is Turn.DIALOG else "This notice is for /screen only.")
        else:
            self.accept_text(entry, value, source_id, generation=generation)

    def react(self, chat, source_id, emoji):
        # Some chats disallow reactions. Neither their policy nor a timeout vetoes input.
        with suppress(OSError, ValueError):
            self.request(self.token, "setMessageReaction", {
                "chat_id": chat, "message_id": source_id, "reaction": [{"type": "emoji", "emoji": emoji}],
            }, proxy=self.proxy, timeout=2)

    def refuse(self, source_id, reason):
        if source_id is not None:
            self.react(self.chat, source_id, "👎")
        self.say(reason, reply_to=source_id)

    def outcome(self, pending, reason):
        # The last grant can retire and the poller change chats during delivery.
        self.react(pending.chat, pending.source_id, "👎" if reason else "👍")
        body = {"chat_id": pending.chat, "message_id": pending.message_id,
                "text": reason or "Delivered.", "reply_markup": {"inline_keyboard": []}}
        if not self.request(self.token, "editMessageText", body, proxy=self.proxy, timeout=5):
            self.request(self.token, "sendMessage", {
                "chat_id": pending.chat, "text": body["text"], "reply_parameters": {"message_id": pending.source_id},
            }, proxy=self.proxy, timeout=5)

    def drop_locked(self, entry, reason):
        pending = entry.queued
        if pending:
            entry.queued = None
            pending.reason = "Not delivered. " + reason
            if pending.message_id:
                self.service.text_jobs.put(partial(self.outcome, pending, pending.reason))

    def schedule_locked(self, entry):
        self.service.text_jobs.put(partial(self.deliver_text, entry, entry.queued, after_stop=True))

    def blocked_locked(self, entry, *, probe_dialog=False):
        if not self.has_entry_locked(entry):
            return UNAVAILABLE
        if entry.origin.provider_remote and not entry.codex_endpoint:
            return PROVIDER_REMOTE
        if entry.prompt_overlap or (entry.turn is Turn.DIALOG and not probe_dialog):
            return DIALOG
        if entry.prompt and not (entry.turn is Turn.DIALOG and entry.prompt.menu_ready()):
            return DIALOG
        if entry.turn is Turn.PROBING:
            return "Codex is checking the previous message. Please retry shortly."
        return ""

    def accept_text(self, entry, value, source_id, *, generation=None):
        if value.lstrip().startswith(("/", "!")):
            self.refuse(source_id, "Text starting with / or ! is reserved.")
            return
        if len(value) > 4096 or any(c != "\n" and unicodedata.category(c).startswith("C") for c in value):
            self.refuse(source_id, "Text is too long or contains unsupported control characters.")
            return
        with self.service.lock:
            reason = self.blocked_locked(entry, probe_dialog=True)
            if generation is None:
                generation = entry.generation
            for_queue = entry.turn in (Turn.BUSY, Turn.DIALOG)
            require_idle = entry.turn is Turn.UNKNOWN
            endpoint = entry.codex_endpoint
        if reason:
            self.refuse(source_id, reason)
            return
        screen, refusal = None, ""
        if not endpoint:
            screen, raw = capture(entry, for_queue=for_queue)
            refusal = input_refusal(entry.origin.agent, screen, raw, value, require_idle=require_idle)
        with self.service.lock:
            reason = self.blocked_locked(entry, probe_dialog=True)
            if entry.generation != generation:
                reason = reason or TURN_CHANGED
            # Claude and MiniMax have no resume hook. Only these results reached the pane's menu check.
            # Antigravity reports its own resumption, so its blocked state stands.
            if (not reason and not endpoint and entry.turn is Turn.DIALOG and entry.origin.agent != "agy"
                    and refusal in ("", DRAFT, UNSURE)):
                self.service.advance_locked(entry, "resumed")
            reason = reason or (DIALOG if entry.turn is Turn.DIALOG and not endpoint else refusal)
            if not reason:
                # A lost turn/start reply can leave us without a matching Stop.
                busy = entry.turn is Turn.BUSY and not endpoint
                self.drop_locked(entry, "Replaced by newer text.")
                pending = PendingText(source_id, self.chat, value, screen.identity if screen else None)
                entry.queued = pending
        if reason:
            self.refuse(source_id, reason)
            return
        self.react(self.chat, source_id, "👀")
        self.acknowledge_text(entry, pending, busy, screen)

    def acknowledge_text(self, entry, pending, busy, screen=None, *, edit_id=None):
        text = ("Queued for " if busy else "Sending to ") + self.label(entry) + "."
        markup = inline_keyboard(("Cancel", "cancel")) if busy else None
        if edit_id:
            ack = self._send("editMessageText", {"message_id": edit_id, "text": text, "reply_markup": markup})
        else:
            ack = self.say(text, reply_to=pending.source_id, reply_markup=markup)
        with self.service.lock:
            # Stop, a new turn or retirement can arrive before Telegram returns the button ID.
            if not ack:
                if entry.queued is pending:
                    entry.queued = None
            else:
                pending.message_id = ack
                reason = pending.reason
                if not reason and busy:
                    if entry.turn in (Turn.PAUSED, Turn.WAITING):
                        self.schedule_locked(entry)
                    return
        if not ack:
            self.refuse(pending.source_id, "Could not acknowledge the message. Text was not sent.")
        elif reason:
            self.outcome(pending, reason)
        else:
            self.deliver_text(entry, pending, screen)

    def deliver_codex(self, entry, pending, *, deadline=None, generation=None):
        after_stop = deadline is not None
        if generation is not None and self.service.stopped.wait(0.5):
            return
        with self.service.lock:
            if entry.queued is not pending:
                return
            if generation is not None and entry.generation != generation:
                return
            # A delayed worker may reach an expired deadline: probe once more, then wait for the next Stop.
            final = after_stop and time.monotonic() >= deadline
            reason = self.blocked_locked(entry, probe_dialog=True)
            if reason or not entry.codex_endpoint or self.service.stopped.is_set():
                self.drop_locked(entry, reason or UNAVAILABLE)
                return
            # Claim the send without holding the service lock across turn/start.
            # Its own UserPromptSubmit or Stop hook can arrive before the reply.
            entry.queued = None
            generation = entry.generation
            endpoint = entry.codex_endpoint
            previous, entry.turn = entry.turn, Turn.PROBING
            if pending.message_id:
                self.probing[pending.message_id] = pending

        result = _codex_turn(entry.origin, endpoint, pending)
        with self.service.lock:
            self.probing.pop(pending.message_id, None)
            changed = entry.generation != generation
            if not changed:
                entry.turn = previous
                if result == "sent":
                    self.service.advance_locked(entry, "started")
                elif result == "busy" and previous is not Turn.UNKNOWN:
                    entry.turn = Turn.BUSY
            # A Stop during the probe cannot schedule delivery while the queue is
            # claimed, and an active answer may predate it: recheck after that Stop.
            # Exactly one boundary, the Stop itself: a turn that also started and
            # finished during the probe supersedes the text.
            settling = result == "busy" and entry.generation == generation + 1 and entry.turn is Turn.WAITING
            if settling and after_stop:
                deadline, generation, final = time.monotonic() + CODEX_RECHECK, entry.generation, False
            # Only fresh text can queue behind a turn that started during the probe.
            if (result == "busy" and (settling or entry.turn is Turn.BUSY and not (after_stop and changed))
                    and not pending.cancelled and not entry.queued and not self.blocked_locked(entry)
                    and not self.service.stopped.is_set()):
                entry.queued = pending
                if after_stop:
                    # Codex can stay active past Stop. Yield to other text jobs between checks.
                    if not final:
                        self.service.text_jobs.put(partial(self.deliver_codex, entry, pending,
                                                           deadline=deadline, generation=generation))
                    return
                # Offer Cancel on the original acknowledgement.
                edit_id, pending.message_id = pending.message_id, None
                recheck = entry.generation
            else:
                edit_id = None
        if edit_id:
            self.acknowledge_text(entry, pending, True, edit_id=edit_id)
            # Text sent right after Stop can find Codex still active, and no later Stop may follow.
            self.service.text_jobs.put(partial(self.deliver_codex, entry, pending,
                                               deadline=time.monotonic() + CODEX_RECHECK, generation=recheck))
        elif pending.cancelled and result not in ("sent", None):
            self.outcome(pending, "Cancelled.")
        elif result in ("sent", None):
            self.outcome(pending, "" if result else UNCONFIRMED)
        else:
            reason = {"busy": TURN_CHANGED, "dialog": DIALOG}.get(result, UNAVAILABLE)
            if result == "busy" and after_stop and changed:
                reason = "A newer local turn started."
            elif result == "busy" and previous is Turn.UNKNOWN and not changed:
                # Nothing promises a Stop for a thread this service never saw start.
                reason = "Codex is not idle yet. Resend when its turn finishes."
            self.outcome(pending, "Not delivered. " + reason)

    def deliver_text(self, entry, pending, screen=None, *, after_stop=False):
        if after_stop:
            # Stop runs inside the CLI. Let it finish before checking the thread or editor.
            self.service.stopped.wait(0.2)
        if pending.pane is None:
            self.deliver_codex(entry, pending, deadline=time.monotonic() + CODEX_RECHECK if after_stop else None)
            return

        def ready_locked():
            # Antigravity can resume during a pause's paste checks. The next
            # idle prompt will schedule this same message again.
            return entry.queued is pending and entry.turn in (Turn.UNKNOWN, Turn.PAUSED, Turn.WAITING)

        reason = ""
        if screen is None:
            with self.service.lock:
                if not ready_locked():
                    return
            screen, raw = capture(entry)
            reason = input_refusal(entry.origin.agent, screen, raw, pending.value)
            if not reason and screen.identity != pending.pane:
                reason = "The pane was replaced."

        attempted = False

        def commit(args):
            nonlocal attempted
            with self.service.lock:
                if not ready_locked() or self.blocked_locked(entry) or self.service.stopped.is_set():
                    return None
                result = _tmux(entry.origin, args)
                if result == b"changed\n":
                    self.drop_locked(entry, PANE_CHANGED)
                    return result
                # Only the guard's explicit refusal proves the paste did not run.
                entry.queued = None
                self.service.advance_locked(entry, "started")
                attempted = True
                return result

        sent = not reason and send_text(entry, screen, pending.value, commit=commit)
        if attempted:
            self.outcome(pending, "" if sent else UNCONFIRMED)
        else:
            with self.service.lock:
                if ready_locked():
                    self.drop_locked(entry, reason or self.blocked_locked(entry) or PANE_CHANGED)

    def answer_prompt(self, receipt, value, source_id, *, callback=False):
        prompt = receipt.prompt
        if prompt.kind == "native-permission":
            if prompt.choices and value not in {"/" + key for key in prompt.choices}:
                offered = " or ".join(prompt.choices.values())
                action = {"/deny": "decline", "/allow": "approve"}.get(value)
                hint = f"Use Codex to {action}." if action else "Use Codex for other decisions."
                self.refuse(source_id, f"Codex offers only {offered} here. {hint}")
                return
            if value not in {"/allow", "/deny"}:
                self.refuse(source_id, "Permission dialog open. Tap Allow or Deny, or reply /allow or /deny.")
                return
            value = value[1:]
        elif prompt.kind == "native-question":
            if callback:
                value = prompt.choices[value]
            else:
                reply = value.strip()
                matches = [label for label in prompt.choices.values() if label.strip() == reply]
                if not matches:
                    folded = reply.casefold()
                    matches = [label for label in prompt.choices.values() if label.strip().casefold() == folded]
                if len(matches) != 1:
                    self.refuse(source_id, "Question dialog open. Tap an option or reply with its exact label.")
                    return
                value, = matches
        elif value.lstrip().startswith(("/", "!")) or len(value) > 1000:
            self.refuse(source_id, "Reply with a text answer to this question.")
            return
        entry = receipt.entry
        if not prompt.menu_ready():
            fields = pane_fields(entry)
            with self.service.lock:
                valid = (fields is not None and entry.prompt is prompt
                         and self.current_locked(entry, receipt.generation))
                ok = valid and prompt.finish(value)
                # The deadline can pass while probing tmux.
                use_menu = not ok and prompt.menu_ready()
                if valid and not use_menu:
                    self.close_prompt_locked(entry, prompt, value if ok else None)
            if not use_menu:
                agent = AGENTS[entry.origin.agent]
                self.say(f"Response sent to {agent}." if ok
                         else f"{agent}'s prompt is no longer available. Check Screen. " + TERMINAL)
                return
        reason = self.answer_menu(receipt, value)
        if reason:
            self.refuse(source_id, reason)
        else:
            self.say("Response sent to Claude.")

    @staticmethod
    def close_prompt_locked(entry, prompt, value):
        if value == "allow" and prompt.prior_question:
            entry.prompt = prompt.prior_question
            return
        entry.generation += 1
        entry.prompt = None
        if value is not None:
            entry.turn = Turn.BUSY

    def answer_menu(self, receipt, value):
        entry, prompt = receipt.entry, receipt.prompt
        screen, raw = capture(entry)
        digit = menu_keys(prompt, screen, raw).get(value)
        if not digit or read_screen(entry) != screen:
            return MENU_CHANGED
        with self.service.lock:
            if (not receipt.current_prompt() or not entry.prompt.menu_ready() or not self.has_entry_locked(entry)
                    or entry.turn is not Turn.DIALOG or entry.prompt_overlap or self.service.stopped.is_set()):
                return MENU_CHANGED
            pane = screen.fields["pane_id"]
            result = _tmux(entry.origin, _guarded_input(screen, f"send-keys -t {pane} {digit}"))
            if result == b"changed\n":
                return MENU_CHANGED
            # A lost acknowledgement must not let another tap send a second key.
            entry.prompt.finish()
            ok = result == b"sent\n"
            self.close_prompt_locked(entry, prompt, value if ok else None)
            return "" if ok else UNCONFIRMED
