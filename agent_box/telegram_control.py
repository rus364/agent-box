"""Guarded terminal access for host-registered Telegram sessions."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from html import escape, unescape
from itertools import count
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
from .notify import SCREEN_BUTTON, TELEGRAM_TEXT_LIMIT, event_notice, inline_keyboard, telegram_agent
from .notify_service import AGENTS, PERMISSION_NOTICES, Turn
from .screen_image import HEIGHT, WIDTH, render, styled_lines, visible_text

if TYPE_CHECKING:
    from .notify_service import Registration

PANE_MARKER = "@agent-box-telegram-pane"
UPDATE_AGE = 90
MAX_RECEIPTS = 512
SESSION_PAGE_SIZE = 20
HELP = (
    "/menu or /start lists sessions. Tap one to select it and see its pane. "
    "/usage shows remaining limits. /help opens this help.\n\n"
    "Picture keys go to the terminal and update the picture. Use PgUp and PgDn for earlier output, "
    "Refresh for the live pane, and Menu to switch sessions. If the pane changed, review it before retrying. "
    "Reply to a dialog picture to fill its text field, then tap Enter. "
    "Tap Tab first if the dialog offers it for editing. Esc can interrupt a turn.\n\n"
    "Send text to the selected session or reply to its latest notice. Text goes straight to the session, "
    "even during a turn. Provider Remote Control sessions use their app for text."
)
NO_SESSIONS = "No live sessions. Start a session with Telegram control enabled."
UNAVAILABLE = "That session is unavailable. Use /menu."
OFFLINE = "The bot was offline. Please resend your commands and replies or tap the buttons again."
TERMINAL = "Use agent-box attach (agent-box --host attach for host sessions) or return to Herdr Desktop."
DIALOG = "A dialog is open. Use its picture buttons or reply to the picture with text. Tap Screen to see it."
DIALOG_PENDING = "The session is checking for an open dialog. Tap Screen to check."
ACTIVE_TURN = "The terminal shows an active turn. Wait for it to finish, then tap Screen to check."
DRAFT = "The input contains a local draft. Clear it first."
PANE_CHANGED = "The pane changed. Tap Screen to check."
SCREEN_CHANGED = "The screen changed. Review it before tapping again."
PANE_LOCKED = "The terminal is in copy mode or locked. Leave copy mode or unlock it to send input."
PICTURE_GONE = "This picture is unavailable. Open /menu for a new one."
PASTE_CHANGED = "The screen changed. Review it and resend your reply."
PASTE_DIALOG_CLOSED = "The dialog closed. Nothing was sent. "
UNSURE = "Cannot verify an empty input field. Tap Screen to check."
PROVIDER_REMOTE = "Use the provider's Remote Control or the terminal to send text."
CODEX_UNAVAILABLE = "Cannot verify one available Codex conversation. Tap Screen to check."
USAGE_FAILED = "Could not read the limits. Run agent-box usage all on the host."
UNCONFIRMED = "Input unconfirmed. Tap Screen to check before retrying."
UNSENT_DRAFT = "Your text may be left unsent in the editor. Tap Screen to check it, then Enter to send."


# Numeric formats can be reused in tmux's final guard without parsing TUI content.
_PANE_FIELDS = (PANE_MARKER, "pid", "session_id", "window_id", "pane_id", "pane_pid", "session_created")
# Output can advance window_activity without changing the captured editor.
_FORMATS = (
    *_PANE_FIELDS, "session_activity", "session_attached", "session_windows", "window_panes",
    "pane_dead", "pane_in_mode", "pane_input_off", "bracket_paste_flag",
    "cursor_x", "cursor_y", "cursor_flag", "pane_width", "pane_height", "history_size", "alternate_on",
)
_FORMAT = "|".join("#{" + name + "}" for name in _FORMATS)
# Transcript output can scroll without moving focus. Both writes pin the cursor
# and paste mode as well as the pane so a redraw into a dialog inhibits input.
_EDITOR_FIELDS = tuple(name for name in _FORMATS
                       if name not in {"session_activity", "session_attached", "history_size"})
_FIELDS = re.compile(
    r"[0-9a-f]{64}:[0-9]+:[0-9]+\|[0-9]+\|\$[0-9]+\|@[0-9]+\|%[0-9]+"
    # tmux 3.6 leaves this format empty. Every other field must still verify.
    + "".join(r"\|[0-9]*" if name == "bracket_paste_flag" else r"\|[0-9]+" for name in _FORMATS[5:])
)


def _box_exec(origin, command, *, stdin):
    return [origin.executable, "--remote=false", "exec", *(["-i"] if stdin else []), origin.container, *command]


def _codex_turn(origin, endpoint, value):
    from .remote_control import TURN_TIMEOUT
    from .runtime import helper

    command = [*helper(bool(origin.container)), "notify", "codex-turn", endpoint]
    env = None
    if origin.container:
        if not origin.executable:
            return "unavailable"
        command = _box_exec(origin, command, stdin=True)
        env = host_podman.local_environment()
    try:
        result = subprocess.run(command, input=value.encode("utf-8"), capture_output=True,
                                timeout=TURN_TIMEOUT + 2, env=env)
    except (FileNotFoundError, PermissionError, ValueError):
        return "unavailable"
    except (OSError, subprocess.SubprocessError):
        return None
    # Even Podman status 125 can follow a successful exec. Only a complete
    # helper reply can confirm whether the server took the text.
    if result.returncode:
        return None
    word = result.stdout.strip()
    return word.decode("ascii") if word in (b"sent", b"dialog", b"unavailable") else None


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

    @property
    def accepts_keys(self):
        return self.fields["pane_in_mode"] == "0" and self.fields["pane_input_off"] == "0"

    @property
    def accepts_text(self):
        return self.accepts_keys and self.fields["bracket_paste_flag"] in {"", "1"}

    @property
    def single_line_only(self):
        return self.fields["bracket_paste_flag"] == ""

    @property
    def identity(self):
        return pane_identity(self.fields)

    @property
    def size(self):
        return self.fields["pane_width"], self.fields["pane_height"]


_PROMPTS = {"claude": "❯", "codex": "›", "mcode": "❯›>", "agy": "❯›>"}
_RULE = re.compile(r"\s*[─━]{3,}\s*")
_AGY_LOWER_RULE = re.compile(r"\s*[─━]{3,}(?:\s+ctx \d+%\s+[─━]{2,})?\s*")
_AGY_TASK = re.compile(r"\s*\S \[\d\d:\d\d:\d\d\] .*")
_AGY_BUSY_FOOTER = re.compile(r"^\s*esc to cancel\b", re.I)
_MENU_FOOTER = re.compile(r"enter (?:to )?(?:select|confirm|submit)|esc to (?:cancel|go back)", re.I)
_CLAUDE_QUEUE_HINT = re.compile(r"❯\sPress up to edit queued messages\s*")
_ACTIVE_TURN = re.compile(r"\besc(?:ape)?\s+to\s+(?:interrupt|stop)\b|^\s*[✢✳✶✻✽]\s+.+…", re.I | re.M)
_MENU = re.compile(
    r"^\s*(?:[❯›>]\s*)?\d+[.)]\s+(?:yes|no|allow|deny)\b|^\s*[❯›>]\s*\d+[.)]\s+"
    rf"|{_MENU_FOOTER.pattern}|do you want to proceed\?"
    r"|(?:permission|approval) required|allow once|choose an option|\[y/n\]", re.I | re.M,
)


_FRAME = "❯›>─━"


def _placeholder(style):
    red, green, blue = style.fg
    return style.dim or style.hidden or (red == green == blue and 0x40 <= red <= 0xc0)


_FREEHAND_RULE = re.compile(r"\s*[-─━╌╍┄┅┈┉]{3,}\s*")
# A new session shows no context meter until its first turn.
_FREEHAND_FOOTER = re.compile(r"\s*\S.*? · \S+\s+(?:\? for shortcuts|enter queues a message)"
                              r"(?:\s+context\s+[\u2500-\u259f]+\s*\d+%)?\s*")
_FREEHAND_IDLE = "› Ask anything · / commands · @ files"
_FREEHAND_BUSY = "› Write to the model; it reads this before its next step"


def _freehand_busy(raw):
    return "enter queues a message" in visible_text(raw).rstrip().split("\n")[-1]


def _freehand_refusal(screen, lines, require_idle):
    # Check the complete frame against visible text. A dim draft must
    # never pass as a placeholder, even while the transcript is streaming.
    row = len(lines) - 3
    if (row < 1 or int(screen.fields["cursor_y"]) != row
            or not _FREEHAND_RULE.fullmatch(lines[row - 1]) or not _FREEHAND_RULE.fullmatch(lines[row + 1])
            or not _FREEHAND_FOOTER.fullmatch(lines[-1])):
        return UNSURE
    prompt = lines[row].strip()
    if not prompt.startswith("›"):
        return UNSURE
    if prompt not in (_FREEHAND_IDLE, _FREEHAND_BUSY) or int(screen.fields["cursor_x"]) > lines[row].index("›") + 2:
        return DRAFT
    if prompt == _FREEHAND_BUSY:
        # The rows above quote the running command and waiting messages.
        return ACTIVE_TURN if require_idle else ""
    status = "\n".join(lines[max(0, row - 4):row - 1]).rstrip()
    if not re.search(r"╰─\s*✓ Worked for [^\n]+$", status):
        if _MENU.search(status):
            return DIALOG
        if re.search(r"esc (?:to )?(?:interrupt|stop)|\b(?:working|thinking)\b", status, re.I):
            return UNSURE
    return ""


def input_refusal(agent, screen, raw, value, *, require_idle=False, for_keys=False, editor_row=None):
    """A prompt in the transcript is insufficient evidence of an empty composer."""
    if not screen or (not for_keys and not screen.accepts_text):
        return "The pane is unavailable, changing or not accepting input."
    if not for_keys and screen.single_line_only and value.splitlines() != [value]:
        return "This pane accepts only one line."
    visible = visible_text(raw).rstrip().split("\n")
    if agent == "freehand":
        if editor_row is not None and editor_row != len(visible) - 3:
            return UNSURE
        return _freehand_refusal(screen, visible, require_idle)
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
    if for_keys and start is not None and int(screen.fields["cursor_y"]) == row:
        # The focused composer can contain menu words in a draft. Only a
        # hint outside the editor can override the draft check below.
        if agent == "claude":
            area = visible[lower + 1:]
        elif upper == row - 1 and row + 1 < len(visible) and _RULE.fullmatch(visible[row + 1]):
            area = area[2:]
        else:
            area = area[1:]
    if _MENU.search("\n".join(area)):
        return DIALOG
    if row is None or (editor_row is not None and row != editor_row):
        return UNSURE
    if busy_footer and visible[row].strip() != ">":
        return DRAFT
    # The status can be dimmed above the editor (Codex) or below it (Claude).
    if require_idle and (busy_footer or _ACTIVE_TURN.search("\n".join(visible[max(0, row - 3):]))):
        return ACTIVE_TURN
    # Claude hints at its own queue inside the empty editor. After typed text the cursor is at its end.
    if (agent == "claude" and _CLAUDE_QUEUE_HINT.fullmatch(visible[row])
            and (int(screen.fields["cursor_x"]), int(screen.fields["cursor_y"])) == (2, row)):
        lines[row] = lines[row][:1]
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


def capture(entry, *, fields_to_match=_FORMATS):
    fields = pane_fields(entry)
    if not fields or int(fields["pane_width"]) * int(fields["pane_height"]) > 100_000:
        return None, b""
    # -N keeps trailing blanks so a colored bar keeps its background to the right edge.
    raw = _tmux(entry.origin, ("capture-pane", "-p", "-e", "-N", "-t", fields["pane_id"]))
    if raw is not None:
        after = pane_fields(entry)
        if after and all(after[key] == fields[key] for key in fields_to_match):
            return Screen(after), raw
    return None, b""


EDITOR_READS = 5
EDITOR_PAUSE = 0.05
# A busy computer can delay a CLI's redraw well past a second.
REDRAW_TIMEOUT = 4


def editor_frames(entry, timeout=0):
    deadline = time.monotonic() + timeout
    for attempt in count():
        if attempt >= EDITOR_READS and time.monotonic() >= deadline:
            return
        if attempt:
            time.sleep(EDITOR_PAUSE)
        screen, raw = capture(entry, fields_to_match=_EDITOR_FIELDS)
        if screen:
            yield screen, raw


# Long pastes are folded: "[Pasted text #1 +2 lines]", "[Pasted text #2]" (Claude),
# "[Pasted Content 1446 chars]" (Codex), "[paste #1 1446 chars]" (MiniMax, Antigravity alike).
_FOLDED = re.compile(r"\[paste(?:d (?:text|content))?(?: #\d+)?(?: \+?(\d+) (chars|lines?))?\]", re.I)


def _folded(shown, value):
    match = _FOLDED.fullmatch(shown.strip())
    breaks = value.count("\n")
    if not match or not match[1]:
        # Claude gives no size for one long line, and never folds a short one.
        return bool(match) and not breaks and len(value) > 200
    sizes = (len(value), len(value.encode("utf-16-le")) // 2) if match[2] == "chars" else (breaks, breaks + 1)
    return int(match[1]) in sizes


def pasted_draft(agent, screen, raw, value):
    """Verify the whole draft inside the composer, excluding it from the dialog scan."""
    visible = visible_text(raw).split("\n")
    rows = raw.split(b"\n")
    prompt = "›" if agent == "freehand" else _PROMPTS[agent]
    marker = re.compile(("" if agent == "claude" else r" *") + rf"[{prompt}](?=\s)")
    # Each CLI wraps at words or characters in its own way, so only whitespace may differ.
    expected = "".join(unicodedata.normalize("NFC", value).split())
    cursor = int(screen.fields["cursor_y"])
    for row, line in enumerate(visible):
        match = marker.match(line)
        if not match:
            continue
        shown, end = "".join(line[match.end():].split()), row + 1
        if not _folded(line[match.end():], value):
            while shown != expected and end < len(visible) and not visible[end][:2].strip() and expected.startswith(shown):
                shown += "".join(visible[end].split())
                end += 1
            if shown != expected:
                continue
        # Codex moves the cursor to an extra blank row after a full last line.
        while end <= cursor and end < len(visible) and not visible[end].strip():
            end += 1
        if agent != "claude" and not row <= cursor < end:
            continue
        prefix = match[0] + " "
        if agent == "freehand":
            prefix = match[0][:-1] + (_FREEHAND_BUSY if _freehand_busy(raw) else _FREEHAND_IDLE)
        blank = b"\n".join([*rows[:row], prefix.encode(), *rows[end:]])
        editor = replace(screen, fields=screen.fields | {"cursor_x": str(match.end() + 1), "cursor_y": str(row)})
        if not input_refusal(agent, editor, blank, value, editor_row=row):
            return True
    return False


_KEY_ROWS = (
    (("←", "Left"), ("↑", "Up"), ("↓", "Down"), ("→", "Right")),
    (("Enter", "Enter"), ("Tab", "Tab"), ("Space", "Space"), ("Esc", "Escape")),
)
# A running tool blinks its bullet in the first column of the transcript and
# counts its seconds after a while ("· 43s", "(43s"), both too slowly for
# sampling to catch.
# Dialogs indent their rows or use other markers.
_SGR = r"\x1b\[[0-9;:]*m"
_COUNTER_GAP = rf"(?: |{_SGR})*"
_BLINKING_BULLET = re.compile(rf"^((?:{_SGR})*)(?:●|⏺|•|◦)".encode())
# A duration inside a sentence can be part of the action the owner is about to approve.
_ELAPSED = re.compile(
    (rf"(?:{_SGR})* (?:{_SGR})*(?:·|\(){_COUNTER_GAP}(?:\d+[hm]{_COUNTER_GAP})*\d+s(?:{_SGR})*"
     rf"(?=(?:…)?{_COUNTER_GAP}(?:$|\){_COUNTER_GAP}$|·|•))").encode()
)
DIALOG_KEYS = {key for row in _KEY_ROWS for _, key in row}
SELECTION_KEYS = {key for _, key in _KEY_ROWS[0]}
_CHOICE_ROW = re.compile(r"^\s*[│|]?\s*(?:[❯›>]|\d+(?:[.)]|\s))")
_SELECTION_MARKER = re.compile(r"^(\s*(?:[│|]\s*)?)[❯›>](?=\s|$)")
_STATUS_ROW = re.compile(r"\d{1,2}:\d{2}|[│|·].*[│|·]")


PAGE_KEYS = (("PgUp", "PPage"), ("PgDn", "NPage"))
REFRESH_BUTTON = ("🔄 Refresh", "refresh")
MENU_BUTTON = ("☰ Menu", "menu")


def screen_keyboard(revision):
    rows = [[{"text": label, "callback_data": f"key:{key}:{revision}"} for label, key in row] for row in _KEY_ROWS]
    row = [{"text": label, "callback_data": data} for label, data in (*PAGE_KEYS, REFRESH_BUTTON, MENU_BUTTON)]
    return {"inline_keyboard": [*rows, row]}


@dataclass(frozen=True)
class Picture:
    screen: Screen
    raw: bytes = field(repr=False)
    rows: tuple[bytes, ...] = field(repr=False)
    footer: frozenset[int] = field(repr=False)
    refusal: str
    volatile: frozenset[int] = field(default_factory=frozenset, repr=False)

    @classmethod
    def capture(cls, entry):
        screen, raw = capture(entry)
        if screen is None:
            return None
        cursor = int(screen.fields["cursor_y"])
        refusal = input_refusal(entry.origin.agent, screen, raw, "text", for_keys=True)
        rows = tuple(raw.split(b"\n"))
        if refusal == DIALOG:
            rows = tuple((row if i == cursor else _ELAPSED.sub(b"", _BLINKING_BULLET.sub(rb"\1 ", row))).rstrip(b" ")
                         for i, row in enumerate(rows))
        nonempty = [(i, row) for i, row in enumerate(visible_text(raw).split("\n")) if row.strip()]
        footer = frozenset(i for i, row in nonempty[-2:]
                           if i != cursor and _STATUS_ROW.search(row) and not _CHOICE_ROW.match(row))
        if refusal not in (DIALOG, UNSURE):
            # Enter would submit a draft, so an editor near the bottom has to match too.
            footer = frozenset(i for i in footer if i > cursor)
        return cls(screen, raw, rows, footer, refusal)

    @property
    def dialog(self):
        """Text fills the open field instead of starting a turn."""
        return self.refusal in (DIALOG, UNSURE)

    def _dialog_rows(self):
        return [_SELECTION_MARKER.sub(r"\1 ", row).rstrip() for row in visible_text(b"\n".join(self.rows)).split("\n")]

    def changes(self, other, *, dialog_text=False):
        if (self.screen.identity != other.screen.identity or len(self.rows) != len(other.rows)
                or self.screen.size != other.screen.size):
            return None
        # Input checks retain the styles because a selection can change by color alone.
        a_rows, b_rows = (self._dialog_rows(), other._dialog_rows()) if dialog_text else (self.rows, other.rows)
        footer = self.footer & other.footer
        return frozenset(i for i, (a, b) in enumerate(zip(a_rows, b_rows)) if i not in footer and a != b)

    def matches(self, other, *, dialog_text=False):
        changes = self.changes(other, dialog_text=dialog_text)
        return changes is not None and len(self.volatile) <= 3 and changes <= self.volatile

    def same_dialog(self, other):
        if not (self.dialog and other.dialog and self.screen.identity == other.screen.identity):
            return False
        if self.screen.size == other.screen.size:
            return self.matches(other, dialog_text=True)
        # A resize can add padding, but reflow makes the request ambiguous.
        def content(picture):
            return [row for i, row in enumerate(picture._dialog_rows()) if row and i not in picture.footer]

        return content(self) == content(other)


SAMPLE_PAUSE = 0.5


def sample_picture(entry, picture=None, *, deadline=None):
    # Consecutive frames avoid mistaking the redraw after a key for an animation.
    # A spinner can keep changing throughout the sampling window.
    if deadline is None:
        deadline = time.monotonic() + 1.5
    previous = picture or Picture.capture(entry)
    picture = None
    for _ in range(3):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(SAMPLE_PAUSE, remaining))
        current = Picture.capture(entry)
        if current and previous:
            changes = previous.changes(current)
            if changes is not None:
                picture = replace(current, volatile=changes)
                if not changes:
                    return picture
            else:
                picture = None
        else:
            picture = None
        previous = current
    return picture


def fresh_picture(entry, picture=None):
    return sample_picture(entry, picture) or Picture.capture(entry)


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


def _guarded_input(screen, command, fields=_FORMATS):
    expected = "|".join(screen.fields[name] for name in fields)
    formats = "|".join("#{" + name + "}" for name in fields)
    test = "#{==:" + formats + "," + expected + "}"
    return (
        "if-shell", "-F", "-t", screen.fields["pane_id"], test,
        command + " ; display-message -p sent", "display-message -p changed",
    )


def text_refusal(value):
    if value.lstrip().startswith(("/", "!")):
        return "Text starting with / or ! is reserved."
    if len(value) > 4096 or any(c != "\n" and unicodedata.category(c).startswith("C") for c in value):
        return "Text is too long or contains unsupported control characters."
    return ""


def dialog_paste_refusal(screen, value):
    if not screen.accepts_text:
        return "This pane has bracketed paste disabled. Use the keys or enter text in the terminal."
    if screen.single_line_only and value.splitlines() != [value]:
        return "This pane accepts only one line."
    return ""


def paste_text(entry, value, *, commit, confirm, fields=_FORMATS):
    # Telegram text travels on stdin. The parsed command contains only pinned
    # tmux identifiers, numeric fields and our generated buffer name.
    buffer = "agent-box-telegram-" + secrets.token_hex(8)
    origin = entry.origin
    try:
        if _tmux(origin, ("load-buffer", "-b", buffer, "-"), data=value.encode("utf-8")) is None:
            return b"changed\n"
        latest = confirm()
        if not latest:
            return b"changed\n"
        pane = latest.fields["pane_id"]
        command = f"paste-buffer -dpr -b {buffer} -t {pane}"
        return commit(_guarded_input(latest, command, fields))
    finally:
        _tmux(origin, ("delete-buffer", "-b", buffer))


@dataclass(frozen=True)
class Receipt:
    entry: Registration
    generation: int
    text: bool = True
    picture: Picture | None = None
    scroll: int = 0  # Lines above the live screen that the message shows.
    kind: str = "screen"
    detail: str = ""
    project: str = ""
    revision: str = ""
    pictured_turn: tuple[int, int] | None = None  # Generation and prompts at the capture.
    dialog_closed_at: int | None = None

    def current_text(self):
        # The latest finished turn and its report still identify a busy session. Once a
        # newer completion arrives, replies to the old turn can only request a screen.
        # Freehand reports no start, so a picture of its turn shares the previous report's generation.
        working = (self.entry.pane_only and self.picture is not None and _freehand_busy(self.picture.raw)
                   and self.pictured_turn is not None and self.pictured_turn[0] == self.generation)
        return self.text and self.generation >= self.entry.replies_since - working

    @property
    def accepts(self):
        return (self.picture is not None and not self.text or self.entry.generation == self.generation
                or self.current_text())

    def caption(self, note=""):
        origin = self.entry.origin
        return event_notice(AGENTS[origin.agent], self.project or origin.project, self.kind, self.detail,
                            session_id=self.entry.session_id, caption=True, note=note)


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
        self.selected = None
        self.connected = False
        self.published_chat = None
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
            entry = receipt.entry
            if not entry.origin.target or not self.has_entry_locked(entry):
                return
            if entry.generation != receipt.generation and not (notice or receipt.picture):
                return
            self.receipts[message_id] = receipt
            while len(self.receipts) > MAX_RECEIPTS:
                del self.receipts[next(iter(self.receipts))]

    def say(self, text, *, screen=False, reply_to=None, reply_markup=None, chat=None):
        body = {"text": text, "link_preview_options": {"is_disabled": True}}
        if screen:
            body["parse_mode"] = "HTML"
        if reply_to is not None:
            body["reply_parameters"] = {"message_id": reply_to}
        if reply_markup:
            body["reply_markup"] = reply_markup
        return self._send("sendMessage", body, chat=chat)

    def _send(self, method, body, *, timeout=5, chat=None, proxy=None):
        chat = self.chat if chat is None else chat
        payload = self.request(self.token, method, {**body, "chat_id": chat},
                               proxy=self.proxy if proxy is None else proxy, timeout=timeout)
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
                publish = False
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
                        # Closing can begin while getUpdates is in flight. A group's
                        # list would send "/usage@bot_name" and mix with other bots.
                        publish = (self.chat == self.user and bool(self.registrations_locked())
                                   and not self.service.stopped.is_set()
                                   and self.published_chat != self.chat)
                if publish:
                    self.publish_commands()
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

    COMMANDS = (
        ("menu", "Choose an agent-box session"),
        ("usage", "Show remaining limits of all agents"),
        ("help", "Show agent-box Telegram help"),
    )

    def publish_commands(self):
        """Replace the chat's stored list; leave a failed write unrecorded to retry on reconnect."""
        payload = self.request(self.token, "setMyCommands", {
            "scope": {"type": "chat", "chat_id": self.chat},
            "commands": [{"command": command, "description": description}
                         for command, description in self.COMMANDS],
        }, proxy=self.proxy, timeout=5)
        if isinstance(payload, dict) and payload.get("result") is True:
            self.published_chat = self.chat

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
        if command in {"/menu", "/start"} and not arg:
            self.show_menu(entries)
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
                self.refuse(message_id, "This reply does not identify a local session. Use /menu.")
                return
            self.reply(target_id, value, source_id=message_id, date=date)
            return

        if command in {"/menu", "/start", "/help", "/usage"} and arg:
            self.say(f"Use {command} without arguments.")
        elif command.startswith(("/", "!")):
            self.refuse(message_id, "Unknown command. Text starting with / or ! is reserved. Use /help.")
        elif not entries or self.selected is None:
            self.refuse(message_id, "No session selected. Choose one with /menu." if entries else NO_SESSIONS)
        else:
            self.accept_text(self.selected, value, message_id)

    def show_usage(self):
        """A slow usage request must leave polling available for input."""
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
        message_id, date = message.get("message_id"), message.get("date")
        self.request(self.token, "answerCallbackQuery", {"callback_query_id": query_id}, proxy=self.proxy, timeout=5)
        entries = self.entries()
        if not entries:
            self.say(NO_SESSIONS)
            return
        data = query.get("data")
        # InaccessibleMessage has date 0. An accessible button's date is the
        # bot message's date, so the poll offset determines when it was pressed.
        if (type(date) is not int or date <= 0 or type(message_id) is not int or message_id <= 0
                or not isinstance(data, str)):
            self.say("This button is unavailable. Use /menu.")
            return
        action, sep, arg = data.partition(":")
        # Session IDs outlive the message, so a menu of any age still works.
        if action == "select" and sep:
            self.select(next((item for item in entries if item.session_id == arg), None))
        elif action == "menu-page" and re.fullmatch(r"[0-9]{1,4}", arg):
            self.show_menu(entries, number=int(arg), edit_id=message_id)
        elif data == "menu":
            self.show_menu(entries)
        elif data == "usage":
            self.show_usage()
        elif data == "help":
            self.say(HELP)
        elif data == "screen":
            self.show_origin(message_id)
        elif data == "refresh":
            self.refresh(message_id)
        elif data in ("PPage", "NPage"):
            self.page(message_id, data)
        elif action == "key":
            key, _, revision = arg.partition(":")
            if key in DIALOG_KEYS and re.fullmatch(r"[0-9a-f]{16}", revision):
                self.interact_picture(message_id, key=key, revision=revision)
            else:
                self.say(PICTURE_GONE)
        else:
            self.say("Unknown button. Use /menu.")

    def select(self, entry):
        with self.service.lock:
            registered = entry is not None and self.has_entry_locked(entry)
        if not registered or not pane_fields(entry):
            self.say(UNAVAILABLE)
            return
        with self.service.lock:
            if self.has_entry_locked(entry):
                self.selected = entry
        self.show(entry)

    def show_menu(self, entries, *, number=1, edit_id=None):
        pages = (len(entries) + SESSION_PAGE_SIZE - 1) // SESSION_PAGE_SIZE
        # Closed sessions can shorten the list since the page was drawn.
        number = max(1, min(number, pages))
        start = (number - 1) * SESSION_PAGE_SIZE
        offered = entries[start:start + SESSION_PAGE_SIZE]
        lines = [("✓ " if entry is self.selected else "") + self.describe(entry, pane_fields(entry))
                 for entry in offered]
        rows = [[{"text": self.label(entry), "callback_data": f"select:{entry.session_id}"}] for entry in offered]
        if pages > 1:
            rows.append([{"text": label, "callback_data": f"menu-page:{page}"}
                         for label, page in (("‹", number - 1), ("›", number + 1)) if 1 <= page <= pages])
        rows.append([{"text": "📊 Usage", "callback_data": "usage"}, {"text": "❓ Help", "callback_data": "help"}])
        text = "\n".join(lines) or NO_SESSIONS
        markup = {"inline_keyboard": rows}
        if edit_id:
            self._send("editMessageText", {"message_id": edit_id, "text": text, "reply_markup": markup,
                                           "link_preview_options": {"is_disabled": True}})
        else:
            self.say(text, reply_markup=markup)

    @staticmethod
    def label(entry):
        origin = entry.origin
        # Keep twenty complete rows within Telegram's message limit.
        project = "".join(ch for ch in origin.project if ch.isprintable())[:56]
        return f"{telegram_agent(AGENTS[origin.agent])} · {project} · {entry.session_id}"

    def describe(self, entry, fields):
        origin = entry.origin
        mode = ("workspace" if origin.container else "host") + (" · Desktop" if origin.desktop else "")
        status = "unavailable"
        if fields:
            status = "attached" if fields["session_attached"] != "0" else "detached"
            if entry.turn is Turn.DIALOG:
                status += " · dialog open"
        return f"{self.label(entry)} · {mode} · {status}"

    def send_picture(self, receipt, picture, note, *, edit_id=None, proxy=None, closed_dialog=False):
        entry = receipt.entry
        if edit_id:
            # The time proves that a refresh happened, and Telegram rejects an unchanged message.
            note += f"\nUpdated {time.strftime('%H:%M:%S')}"
        caption = receipt.caption(note)
        media = _screen_media(picture.screen, picture.raw)
        with self.service.lock:
            if not media or not self.has_entry_locked(entry) or self.service.stopped.is_set():
                return None
        method, attachment = media
        # Even an identical redraw must retire a queued tap of a submit key.
        receipt = replace(receipt, revision=secrets.token_hex(8))
        markup = screen_keyboard(receipt.revision)
        request_options = {"chat": int(entry.credentials[1]), "proxy": proxy}
        message_id = None
        if edit_id:
            media_type, png = next(iter(attachment.items()))
            message_id = self._send("editMessageMedia", {
                "message_id": edit_id,
                "media": {"type": media_type, "media": "attach://screen", "caption": caption, "parse_mode": "HTML"},
                "screen": png, "reply_markup": markup,
            }, timeout=20, **request_options)
            if message_id and closed_dialog:
                # A reply in the same second may have been sent before the edit reached the phone.
                receipt = replace(receipt, dialog_closed_at=int(time.time()))
        if not message_id:
            with self.service.lock:
                if not self.has_entry_locked(entry) or self.service.stopped.is_set():
                    return None
            message_id = self._send(method, {**attachment, "caption": caption, "parse_mode": "HTML",
                                             "reply_markup": markup}, timeout=20, **request_options)
        if message_id:
            self.remember(message_id, receipt, notice=True)
        return message_id

    def picture_receipt(self, message_id):
        with self.service.lock:
            receipt = self.receipts.get(message_id)
            if (isinstance(receipt, Receipt) and receipt.picture and self.has_entry_locked(receipt.entry)
                    and not self.service.stopped.is_set()):
                return receipt
        return None

    def refresh(self, message_id):
        if receipt := self.picture_receipt(message_id):
            self.show(receipt.entry, refreshed=(message_id, receipt))
        else:
            self.say(PICTURE_GONE)

    def page(self, message_id, key):
        """A full-screen CLI scrolls itself. For the others tmux holds the history, so the pane stays untouched."""
        receipt = self.picture_receipt(message_id)
        if receipt is None:
            self.say(PICTURE_GONE)
            return
        entry = receipt.entry
        live = Picture.capture(entry)
        scroll = 0
        if live and live.screen.fields["alternate_on"] == "1":
            # Scrolling answers nothing, so it needs no comparison with the displayed frame.
            same = receipt.picture.matches(live)
            with self.service.lock:
                if live.screen.accepts_keys and self.has_entry_locked(entry) and not self.service.stopped.is_set():
                    _tmux(entry.origin, _guarded_input(live.screen, f"send-keys -t {live.screen.fields['pane_id']} {key}"))
            self.show(entry, refreshed=(message_id, receipt), same=same)
            return
        if live:
            height = int(live.screen.fields["pane_height"])
            step = max(1, height - 2)
            scroll = min(int(live.screen.fields["history_size"]), receipt.scroll + (step if key == "PPage" else -step))
        raw = _tmux(entry.origin, ("capture-pane", "-p", "-e", "-N", "-t", live.screen.fields["pane_id"],
                                   "-S", str(-scroll), "-E", str(height - 1 - scroll))) if scroll > 0 else None
        if raw is None:
            self.show(entry, refreshed=(message_id, receipt))
            return
        receipt = replace(receipt, scroll=scroll)
        with self.service.lock:
            self.receipts[message_id] = receipt
        shown = replace(live, raw=raw)
        note = f"📜 {scroll} lines up. Tap Refresh for the live screen."
        if not self.send_picture(receipt, shown, note, edit_id=message_id):
            self.picture_fallback(receipt, shown, note)

    def show(self, entry, *, generation=None, refreshed=None, same=False, note=""):
        with self.service.lock:
            registered = self.has_entry_locked(entry)
            capture_generation, prompts = entry.generation, entry.prompts
            generation = capture_generation if generation is None else generation
        if not registered:
            self.say(UNAVAILABLE)
            return
        picture = fresh_picture(entry)
        request = None
        with self.service.lock:
            if not self.current_locked(entry, capture_generation):
                picture = None
            elif picture:
                self.settle_locked(entry, picture)
                if entry.dialog_picture and entry.dialog_picture.same_dialog(picture):
                    request = entry.dialog_request
        if picture is None:
            self.say_about(entry, "The pane is unavailable or changed during capture. Tap Screen to try again.")
            return
        if note == PASTE_CHANGED and not picture.dialog:
            note = PASTE_DIALOG_CLOSED + self.screen_note(entry, picture, generation)
        else:
            note = note or self.screen_note(entry, picture, generation)
        receipt = Receipt(entry, generation, text=not picture.dialog, picture=picture,
                          pictured_turn=(capture_generation, prompts))
        edit_id, closed_dialog = None, False
        if refreshed:
            edit_id, previous = refreshed
            receipt = replace(receipt, project=previous.project, dialog_closed_at=previous.dialog_closed_at)
            closed_dialog = previous.picture.dialog and not picture.dialog
            # The request still describes the same dialog, but not whatever replaced it.
            if request is None and picture.dialog and (same or previous.picture.matches(picture)):
                request = previous
            with self.service.lock:
                self.receipts[edit_id] = replace(previous, picture=None)
        if request:
            receipt = replace(receipt, kind=request.kind, detail=request.detail, project=request.project)
        if self.send_picture(receipt, picture, note, edit_id=edit_id, closed_dialog=closed_dialog):
            return
        # The grant or turn can disappear while the upload is in flight.
        with self.service.lock:
            current = self.current_locked(entry, capture_generation)
            registered = current or self.has_entry_locked(entry)
        if not current:
            self.say_about(entry, "The pane changed while the screen was uploading. Tap Screen to try again."
                           if registered else UNAVAILABLE)
            return
        self.picture_fallback(receipt, picture, note)

    def settle_locked(self, entry, picture):
        """Catch up with the pane: neither a local answer nor an interrupted turn always sends an event."""
        if picture.dialog or not picture.screen.accepts_keys:
            return
        # Antigravity reports its own resumption. A pending notice can precede its dialog's redraw.
        if entry.turn is Turn.DIALOG and entry.origin.agent != "agy" and entry.dialog_notice is None:
            self.service.answer_dialog_locked(entry, None, interrupted=False)
        if entry.turn is not Turn.BUSY or picture.volatile:
            return
        refusal = input_refusal(entry.origin.agent, picture.screen, picture.raw, "text", require_idle=True)
        # Claude can put an interrupted prompt back into its editor. Antigravity's draft check precedes its busy check.
        if refusal and (refusal != DRAFT or entry.origin.agent == "agy"):
            return
        if not entry.codex_endpoint:
            entry.turn = Turn.UNKNOWN

    def screen_note(self, entry, picture, generation):
        if not picture.screen.accepts_keys:
            return PANE_LOCKED
        if picture.dialog:
            return "Use the keys or reply to fill a text field. Tap Enter when ready."
        return self.screen_state(entry, picture) + self.reply_note(entry, picture, generation)

    @staticmethod
    def screen_state(entry, picture):
        refusal = input_refusal(entry.origin.agent, picture.screen, picture.raw, "text", require_idle=True)
        if refusal == ACTIVE_TURN or entry.turn is Turn.BUSY:
            return "⏳ Working. "
        return "💤 Idle. " if refusal in ("", DRAFT) or entry.turn is Turn.WAITING else ""

    def reply_note(self, entry, picture, generation):
        if entry.origin.provider_remote and not entry.codex_endpoint:
            return PROVIDER_REMOTE
        screen = picture.screen
        if (generation == entry.generation and entry.turn is not Turn.DIALOG
                and (entry.codex_endpoint or not input_refusal(entry.origin.agent, screen, picture.raw, "text"))):
            single_line = not entry.codex_endpoint and screen.single_line_only
            return "Reply with text for this session" + (" (one line only)." if single_line else ".")
        return "Use the keys for this screen." if screen.accepts_keys else "Input is unavailable for this screen. " + TERMINAL

    def picture_fallback(self, receipt, picture, note):
        if note.startswith("Use the keys"):
            note = "Tap Screen for a fresh picture."
        caption = receipt.caption(note)
        body = visible_text(picture.raw)
        heading_length = len(unescape(caption.replace("<b>", "").replace("</b>", "")))
        limit = min(3600, TELEGRAM_TEXT_LIMIT - heading_length - 3)
        if len(body) > limit:
            body = "…\n" + body[-limit:]
        message_id = self.say(f"{caption}\n<pre>{escape(body or ' ')}</pre>", screen=True,
                              reply_markup=inline_keyboard(SCREEN_BUTTON), chat=int(receipt.entry.credentials[1]))
        if message_id:
            self.remember(message_id, replace(receipt, picture=None), notice=True)

    def interact_picture(self, message_id, *, key=None, revision=None, value=None, source_id=None):
        receipt = self.picture_receipt(message_id)
        if receipt is None:
            self.refuse(source_id, PICTURE_GONE)
            return
        if value is not None and (reason := text_refusal(value)):
            self.refuse(source_id, reason, receipt.entry)
            return
        entry = receipt.entry
        if receipt.scroll or (key and key not in SELECTION_KEYS and revision != receipt.revision):
            # A history picture or a queued tap can show an older selection.
            self.show(entry, refreshed=(message_id, receipt), note=PASTE_CHANGED if value is not None else SCREEN_CHANGED)
            return
        with self.service.lock:
            entry.dialog_input = True
            generation, prompts = entry.generation, entry.prompts
        try:
            self._interact_picture(message_id, receipt, generation, prompts, key=key, value=value, source_id=source_id)
        finally:
            with self.service.lock:
                entry.dialog_input = False

    def _interact_picture(self, message_id, receipt, generation, prompts, *, key, value, source_id):
        entry = receipt.entry
        current = Picture.capture(entry)

        def matches(frame):
            if not frame or not frame.screen.accepts_keys:
                return False
            if key == "Escape" and not receipt.picture.dialog and not frame.dialog:
                # Output can move while Esc is in flight, and the next turn can look the same.
                return (receipt.pictured_turn == (generation, prompts)
                        and frame.screen.identity == receipt.picture.screen.identity
                        # Freehand reports no start, so its idle picture cannot stand for a turn.
                        and (not entry.pane_only or _freehand_busy(receipt.picture.raw) or receipt.picture.matches(frame)))
            return receipt.picture.matches(frame) and (value is None or frame.dialog)

        result = b"changed\n"

        def commit(args):
            nonlocal result
            with self.service.lock:
                if (self.current_locked(entry, generation) and entry.prompts == prompts
                        and not self.service.stopped.is_set()):
                    result = _tmux(entry.origin, args)
                else:
                    result = b"changed\n"
                return result

        if matches(current):
            if value is None:
                screen = current.screen
                commit(_guarded_input(screen, f"send-keys -t {screen.fields['pane_id']} {key}"))
            else:
                reason = dialog_paste_refusal(current.screen, value)
                if reason:
                    self.refuse(source_id, reason, entry)
                    return

                def confirm():
                    nonlocal current, result, reason
                    current = Picture.capture(entry)
                    if not matches(current):
                        result = b"changed\n"
                    else:
                        reason = dialog_paste_refusal(current.screen, value)
                        if not reason:
                            return current.screen
                    return None

                result = None
                paste_text(entry, value, commit=commit, confirm=confirm)
                if reason:
                    self.refuse(source_id, reason, entry)
                    return
        changed = result == b"changed\n"
        sent = result == b"sent\n"
        picture = fresh_picture(entry, current if changed else None)
        note = "" if sent else UNCONFIRMED
        if changed:
            if any(frame and not frame.screen.accepts_keys for frame in (current, picture)):
                note = PANE_LOCKED
            else:
                note = PASTE_CHANGED if value is not None else SCREEN_CHANGED
        answered = key is not None and sent and current.dialog
        closed = bool(answered and picture and not picture.dialog)
        frame_changed = picture is not None and not receipt.picture.matches(picture)
        # A selection moved in the terminal withholds the key, but the question is still the same.
        forget_request = changed and any(frame and not (receipt.picture.matches(frame) or receipt.picture.same_dialog(frame))
                                         for frame in (current, picture))
        next_request = None
        with self.service.lock:
            # The watcher can resume once the answer and its redraw have been accounted for.
            entry.dialog_input = False
            if not self.has_entry_locked(entry) or self.service.stopped.is_set():
                return
            # Retire this frame before trying another upload. It may still be
            # visible on the phone if Telegram rejects the edit.
            self.receipts[message_id] = replace(receipt, picture=None)
            previous = entry.dialog_picture
            tracked = previous is not None and current is not None and previous.matches(current)
            kind = entry.dialog_request.kind if tracked and entry.dialog_request else receipt.kind
            replaced = (answered and key in {"Enter", "Escape"} and kind in PERMISSION_NOTICES
                        and frame_changed and picture.dialog)
            forget_request |= replaced
            if entry.generation == generation or entry.generation == entry.last_completion == generation + 1:
                # The redrawn picture belongs to the live turn, even if that turn ended during the redraw.
                receipt = replace(receipt, generation=entry.generation, pictured_turn=(entry.generation, prompts))
            if picture and entry.generation == generation:
                if closed and entry.turn in (Turn.DIALOG, Turn.BUSY, Turn.UNKNOWN):
                    self.service.answer_dialog_locked(entry, None, interrupted=key == "Escape")
                elif entry.turn is Turn.DIALOG:
                    if replaced:
                        next_request = self.service.answer_dialog_locked(entry, picture, interrupted=False)
                    elif sent and tracked:
                        entry.dialog_picture = picture
                if key in {"Enter", "Escape"} and sent:
                    self.settle_locked(entry, picture)
        if next_request:
            receipt = replace(receipt, kind=next_request.kind, detail=next_request.detail, project=next_request.project)
        elif forget_request:
            receipt = replace(receipt, kind="screen", detail="")
        if not picture:
            message = self.say(receipt.caption(note or PANE_CHANGED), screen=True, reply_markup=inline_keyboard(SCREEN_BUTTON),
                               chat=int(entry.credentials[1]))
            if message:
                self.remember(message, replace(receipt, picture=None, text=False), notice=True)
            return
        if (value is not None and sent and receipt.picture.matches(picture)
                and all(current.screen.fields[name] == picture.screen.fields[name] for name in ("cursor_x", "cursor_y"))):
            note = "The dialog took no text."
        closed_dialog = receipt.picture.dialog and not picture.dialog
        receipt = replace(receipt, picture=picture, text=not picture.dialog)
        if note == PASTE_CHANGED and closed_dialog:
            note = PASTE_DIALOG_CLOSED + self.screen_note(entry, picture, receipt.generation)
        elif not note:
            # The caption still names the request, so say that it is over.
            note = ("The dialog closed. " if closed else "") + self.screen_note(entry, picture, receipt.generation)
        if not self.send_picture(receipt, picture, note, edit_id=message_id, closed_dialog=closed_dialog):
            with self.service.lock:
                if not self.has_entry_locked(entry) or self.service.stopped.is_set():
                    return
            self.picture_fallback(receipt, picture, note)

    def receipt_target(self, message_id):
        with self.service.lock:
            receipt = self.receipts.get(message_id)
            if receipt is None or not self.has_entry_locked(receipt.entry):
                return None, 0
            return receipt, receipt.entry.generation if receipt.current_text() else receipt.generation

    def show_origin(self, message_id):
        receipt, generation = self.receipt_target(message_id)
        if receipt:
            self.show(receipt.entry, generation=generation)
        else:
            self.say("This message has no controllable session. Use /menu.")

    def reply(self, message_id, value, *, source_id, date):
        receipt, _ = self.receipt_target(message_id)
        if receipt and receipt.dialog_closed_at is not None and date <= receipt.dialog_closed_at:
            self.refuse(source_id, "The dialog closed before your reply arrived. Nothing was sent. "
                        "Reply again to send it as a new message.", receipt.entry)
            return
        if not receipt or not receipt.accepts:
            self.refuse(source_id, "This reply target expired, changed or has no controllable session. "
                        "Tap Screen on it or use /menu.", receipt and receipt.entry)
            return
        entry = receipt.entry
        if receipt.picture and not receipt.text:
            self.interact_picture(message_id, value=value, source_id=source_id)
        elif not receipt.text:
            self.refuse(source_id, DIALOG if entry.turn is Turn.DIALOG
                        else "This notice takes no text. Tap Screen for the live pane.", entry)
        else:
            self.accept_text(entry, value, source_id)

    def react(self, chat, source_id, emoji):
        # Some chats disallow reactions. Neither their policy nor a timeout vetoes input.
        with suppress(OSError, ValueError):
            self.request(self.token, "setMessageReaction", {
                "chat_id": chat, "message_id": source_id, "reaction": [{"type": "emoji", "emoji": emoji}],
            }, proxy=self.proxy, timeout=2)

    def refuse(self, source_id, reason, entry=None):
        if source_id is not None:
            self.react(self.chat, source_id, "👎")
        self.say_about(entry, reason, reply_to=source_id)

    def screen_receipt(self, entry):
        with self.service.lock:
            return Receipt(entry, entry.generation) if entry and self.has_entry_locked(entry) else None

    def say_about(self, entry, text, *, reply_to=None):
        """Offer the pane right where the message sends the user to look at it."""
        receipt = self.screen_receipt(entry)
        message_id = self.say(text, reply_to=reply_to, reply_markup=inline_keyboard(SCREEN_BUTTON) if receipt else None)
        if message_id and receipt:
            self.remember(message_id, receipt, notice=True)

    def accept_text(self, entry, value, source_id):
        reason = text_refusal(value)
        with self.service.lock:
            if not self.has_entry_locked(entry) or self.service.stopped.is_set():
                reason = reason or UNAVAILABLE
            generation = entry.generation
            endpoint = entry.codex_endpoint
            if entry.turn is Turn.DIALOG and entry.origin.agent == "agy":
                reason = reason or DIALOG
            elif entry.origin.provider_remote and not endpoint:
                reason = reason or (DIALOG if entry.turn is Turn.DIALOG else PROVIDER_REMOTE)
        if reason:
            self.refuse(source_id, reason, entry)
            return

        # The poller processes updates serially, so two replies cannot interleave
        # their writes or overtake each other while the terminal redraws.
        if endpoint:
            result = _codex_turn(entry.origin, endpoint, value)
            if result == "sent":
                with self.service.lock:
                    if self.current_locked(entry, generation):
                        self.service.advance_locked(entry, "started")
                reason = ""
            elif result is None:
                reason = UNCONFIRMED
            else:
                reason = DIALOG if result == "dialog" else CODEX_UNAVAILABLE
        else:
            reason = self.deliver_text(entry, value, generation)
        if reason and reason != UNCONFIRMED:
            self.refuse(source_id, reason, entry)
        else:
            if not reason:
                self.react(self.chat, source_id, "👍")
            self.say_about(entry, reason or "Delivered.", reply_to=source_id)

    def deliver_text(self, entry, value, generation):
        agent = entry.origin.agent

        def check_empty(screen, raw):
            if not screen.accepts_keys:
                return PANE_LOCKED
            return input_refusal(agent, screen, raw, value)

        initial, raw = next(editor_frames(entry), (None, b""))
        if initial is None:
            return PANE_CHANGED
        if reason := check_empty(initial, raw):
            if entry.turn is Turn.DIALOG and reason == UNSURE:
                return DIALOG
            return reason

        def same_pane(screen):
            return (screen.identity == initial.identity and screen.size == initial.size
                    and screen.fields["alternate_on"] == initial.fields["alternate_on"])

        reason = PANE_CHANGED

        def confirm_empty():
            nonlocal reason
            for screen, raw in editor_frames(entry):
                if same_pane(screen):
                    reason = check_empty(screen, raw)
                    return None if reason else screen
                break
            return None

        def paste(args):
            nonlocal reason
            with self.service.lock:
                if not self.has_entry_locked(entry) or self.service.stopped.is_set():
                    reason = UNAVAILABLE
                elif entry.turn is Turn.DIALOG and entry.generation != generation:
                    reason = DIALOG
                elif entry.dialog_notice:
                    reason = DIALOG_PENDING
                elif entry.turn is Turn.DIALOG and agent == "agy":
                    reason = DIALOG
                else:
                    if entry.turn is Turn.DIALOG:
                        self.service.answer_dialog_locked(entry, None, interrupted=False)
                    return _tmux(entry.origin, args)
                return b"changed\n"

        pasted = paste_text(entry, value, commit=paste, confirm=confirm_empty, fields=_EDITOR_FIELDS)
        if pasted == b"changed\n":
            return reason or PANE_CHANGED
        if pasted != b"sent\n":
            return UNSENT_DRAFT

        for screen, raw in editor_frames(entry, REDRAW_TIMEOUT):
            if not same_pane(screen) or not screen.accepts_text:
                break
            if not pasted_draft(agent, screen, raw, value):
                if input_refusal(agent, screen, raw, value, for_keys=True) == DIALOG:
                    break
                continue
            args = _guarded_input(screen, f"send-keys -t {screen.fields['pane_id']} Enter", _EDITOR_FIELDS)
            with self.service.lock:
                if (not self.has_entry_locked(entry) or self.service.stopped.is_set()
                        or entry.turn is Turn.DIALOG or entry.dialog_notice):
                    break
                sent = _tmux(entry.origin, args)
            if sent == b"changed\n":
                continue  # The guard withheld Enter, so check the redrawn editor again.
            if sent != b"sent\n":
                return UNCONFIRMED
            # A CLI that is still starting can ignore Enter. Never press it twice.
            # Only an empty editor proves the send: a dialog can hide the draft.
            deadline = time.monotonic() + REDRAW_TIMEOUT
            while input_refusal(agent, screen, raw, value):
                if time.monotonic() >= deadline or self.service.stopped.wait(EDITOR_PAUSE):
                    return UNSENT_DRAFT if pasted_draft(agent, screen, raw, value) else UNCONFIRMED
                screen, raw = next(editor_frames(entry), (screen, raw))
            with self.service.lock:
                if self.current_locked(entry, generation):
                    self.service.advance_locked(entry, "started")
            return ""
        return UNSENT_DRAFT
