"""Guarded terminal access for host-registered Telegram sessions."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
import hashlib
from html import escape, unescape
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
    "Send text to the selected session or reply to its latest notice. A busy session queues one message "
    "with a Cancel button. Freehand needs an idle pane and has no permission requests."
)
NO_SESSIONS = "No live sessions. Start a session with Telegram control enabled."
UNAVAILABLE = "That session is unavailable. Use /menu."
OFFLINE = "The bot was offline. Please resend your commands and replies or tap the buttons again."
TERMINAL = "Use agent-box attach (agent-box --host attach for host sessions) or return to Herdr Desktop."
DIALOG = "A dialog is open. Use its picture buttons or reply to the picture with text. Tap Screen to see it."
ACTIVE_TURN = "The terminal shows an active turn. Wait for it to finish, then tap Screen to check."
DRAFT = "The input contains a local draft. Clear it first."
PANE_CHANGED = "The pane changed. Tap Screen to check."
SCREEN_CHANGED = "The screen changed. Review it before tapping again."
PANE_LOCKED = "The terminal is in copy mode or locked. Leave copy mode or unlock it to send input."
PICTURE_GONE = "This picture is unavailable. Open /menu for a new one."
PASTE_CHANGED = "The screen changed. Review it and resend your reply."
PASTE_DIALOG_CLOSED = "The dialog closed. Nothing was sent. "
CODEX_RECHECK = 10  # Seconds Codex may stay active after its Stop hook.
UNSURE = "Cannot verify an empty input field. Tap Screen to check."
PROVIDER_REMOTE = "Use the provider's Remote Control or the terminal to send text."
TURN_CHANGED = "The turn changed. Please resend."
USAGE_FAILED = "Could not read the limits. Run agent-box usage all on the host."
UNCONFIRMED = "Input unconfirmed. Tap Screen to check before retrying."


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
    r"|(?:permission|approval) required|allow once|choose an option|\[y/n\]", re.I | re.M,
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


def input_refusal(agent, screen, raw, value, *, require_idle=False, for_keys=False):
    """A prompt in the transcript is insufficient evidence of an empty composer."""
    if not screen or (not for_keys and not screen.accepts_text):
        return "The pane is unavailable, changing or not accepting input."
    if not for_keys and screen.single_line_only and value.splitlines() != [value]:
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
    if row is None:
        return UNSURE
    if busy_footer and visible[row].strip() != ">":
        return DRAFT
    # The status can be dimmed above the editor (Codex) or below it (Claude).
    if require_idle and (busy_footer or _ACTIVE_TURN.search("\n".join(visible[max(0, row - 3):]))):
        return ACTIVE_TURN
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
QUEUED_KEYBOARD = {"inline_keyboard": [[{"text": label, "callback_data": data}
                                        for label, data in (("Cancel", "cancel"), SCREEN_BUTTON)]]}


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


def read_screen(entry):
    return capture(entry)[0]


def _guarded_input(screen, command):
    expected = "|".join(screen.fields[name] for name in _FORMATS)
    test = "#{==:" + _FORMAT + "," + expected + "}"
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


def send_text(entry, screen, value, *, commit, enter=True, confirm=None):
    # Telegram text travels on stdin. The parsed command contains only pinned
    # tmux identifiers, numeric fields and our generated buffer name.
    buffer = "agent-box-telegram-" + secrets.token_hex(8)
    origin = entry.origin
    if _tmux(origin, ("load-buffer", "-b", buffer, "-"), data=value.encode("utf-8")) is None:
        return False
    try:
        latest = confirm() if confirm else read_screen(entry)
        if not latest or not latest.accepts_text or (confirm is None and latest != screen):
            return False
        if latest.single_line_only and value.splitlines() != [value]:
            return False
        pane = latest.fields["pane_id"]
        command = f"paste-buffer -dpr -b {buffer} -t {pane}"
        if enter:
            command += f" ; send-keys -t {pane} Enter"
        sent = commit(_guarded_input(latest, command))
        return sent == b"sent\n"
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
    picture_generation: int | None = None
    dialog_closed_at: int | None = None

    def current_text(self):
        # The latest completion still identifies a busy session. Once a newer
        # completion arrives, replies to the old turn can only request a screen.
        return self.text and self.generation in (self.entry.generation, self.entry.last_completion)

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
            capture_generation = entry.generation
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
        receipt = Receipt(entry, generation, text=not picture.dialog, picture=picture, picture_generation=capture_generation)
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

    @staticmethod
    def idle_picture(entry, screen, raw):
        """An interrupted turn has no Stop, so text queued behind it would wait forever."""
        if input_refusal(entry.origin.agent, screen, raw, "text", require_idle=True):
            return None
        # A spinner can sit above a task list, too far from the editor. Only a still pane is idle.
        return sample_picture(entry)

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
        if entry.queued and entry.queued.message_id:
            self.schedule_locked(entry)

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
        if (generation == entry.generation and (entry.codex_endpoint or screen.accepts_text)
                and (entry.turn in (Turn.BUSY, Turn.PAUSED, Turn.WAITING) or entry.turn is Turn.UNKNOWN
                     and (entry.codex_endpoint or not input_refusal(entry.origin.agent, screen, picture.raw, "text",
                                                                    require_idle=True)))):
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
            generation = entry.generation
        try:
            self._interact_picture(message_id, receipt, generation, key=key, value=value, source_id=source_id)
        finally:
            with self.service.lock:
                entry.dialog_input = False

    def _interact_picture(self, message_id, receipt, generation, *, key, value, source_id):
        entry = receipt.entry
        current = Picture.capture(entry)

        def matches(frame):
            if not frame or not frame.screen.accepts_keys:
                return False
            # Output can move while Esc is in flight, but only the pictured turn can take that shortcut.
            interrupts = (key == "Escape" and receipt.picture_generation == generation
                          and not receipt.picture.dialog and not frame.dialog
                          and frame.screen.identity == receipt.picture.screen.identity)
            return (interrupts or receipt.picture.matches(frame)) and (value is None or frame.dialog)

        result = b"changed\n"

        def commit(args):
            nonlocal result
            with self.service.lock:
                if self.current_locked(entry, generation) and not self.service.stopped.is_set():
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
                send_text(entry, current.screen, value, commit=commit, enter=False, confirm=confirm)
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
                receipt = replace(receipt, generation=entry.generation, picture_generation=entry.generation)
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
        receipt, generation = self.receipt_target(message_id)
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
            self.accept_text(entry, value, source_id, generation=generation)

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

    def outcome(self, entry, pending, reason):
        # The last grant can retire and the poller change chats during delivery.
        self.react(pending.chat, pending.source_id, "👎" if reason else "👍")
        receipt = self.screen_receipt(entry)
        text, markup = reason or "Delivered.", inline_keyboard(SCREEN_BUTTON) if receipt else {"inline_keyboard": []}
        message_id = self._send("editMessageText", {
            "message_id": pending.message_id, "text": text, "reply_markup": markup}, chat=pending.chat)
        if not message_id:
            message_id = self._send("sendMessage", {
                "text": text, "reply_markup": markup, "reply_parameters": {"message_id": pending.source_id},
            }, chat=pending.chat)
        if message_id and receipt:
            self.remember(message_id, receipt, notice=True)

    def drop_locked(self, entry, reason):
        pending = entry.queued
        if pending:
            entry.queued = None
            pending.reason = "Not delivered. " + reason
            if pending.message_id:
                self.service.text_jobs.put(partial(self.outcome, entry, pending, pending.reason))

    def schedule_locked(self, entry):
        self.service.text_jobs.put(partial(self.deliver_text, entry, entry.queued, after_stop=True))

    def blocked_locked(self, entry, *, probe_dialog=False):
        if not self.has_entry_locked(entry):
            return UNAVAILABLE
        if entry.turn is Turn.DIALOG and (not probe_dialog or entry.origin.provider_remote):
            return DIALOG
        if entry.origin.provider_remote and not entry.codex_endpoint:
            return PROVIDER_REMOTE
        if entry.turn is Turn.PROBING:
            return "Codex is checking the previous message. Please retry shortly."
        return ""

    def accept_text(self, entry, value, source_id, *, generation=None):
        if reason := text_refusal(value):
            self.refuse(source_id, reason, entry)
            return
        with self.service.lock:
            reason = self.blocked_locked(entry, probe_dialog=True)
            if generation is None:
                generation = entry.generation
            for_queue = entry.turn in (Turn.BUSY, Turn.DIALOG)
            require_idle = entry.turn is Turn.UNKNOWN
            endpoint = entry.codex_endpoint
        if reason:
            self.refuse(source_id, reason, entry)
            return
        screen, refusal, picture = None, "", None
        if not endpoint:
            screen, raw = capture(entry, for_queue=for_queue)
            refusal = input_refusal(entry.origin.agent, screen, raw, value, require_idle=require_idle)
            if for_queue and not refusal:
                picture = self.idle_picture(entry, screen, raw)
        with self.service.lock:
            reason = self.blocked_locked(entry, probe_dialog=True)
            if entry.generation != generation:
                reason = reason or TURN_CHANGED
            # Claude and MiniMax have no resume hook. Only these results reached the pane's menu check.
            # Antigravity reports its own resumption, so its blocked state stands.
            if (not reason and not endpoint and entry.turn is Turn.DIALOG and entry.origin.agent != "agy"
                    and refusal in ("", DRAFT)):
                self.service.answer_dialog_locked(entry, None, interrupted=False)
            if not reason and picture:
                self.settle_locked(entry, picture)
                if entry.turn is Turn.UNKNOWN:
                    screen = picture.screen
            reason = reason or (DIALOG if entry.turn is Turn.DIALOG and not endpoint else refusal)
            if not reason:
                # A lost turn/start reply can leave us without a matching Stop.
                busy = entry.turn is Turn.BUSY and not endpoint
                self.drop_locked(entry, "Replaced by newer text.")
                pending = PendingText(source_id, self.chat, value, screen.identity if screen else None)
                entry.queued = pending
        if reason:
            self.refuse(source_id, reason, entry)
            return
        self.react(self.chat, source_id, "👀")
        self.acknowledge_text(entry, pending, busy, screen)

    def acknowledge_text(self, entry, pending, busy, screen=None, *, edit_id=None):
        text = ("Queued for " if busy else "Sending to ") + self.label(entry) + "."
        markup = QUEUED_KEYBOARD if busy else None
        if edit_id:
            ack = self._send("editMessageText", {"message_id": edit_id, "text": text, "reply_markup": markup})
        else:
            ack = self.say(text, reply_to=pending.source_id, reply_markup=markup)
        if ack and busy and (receipt := self.screen_receipt(entry)):
            self.remember(ack, receipt, notice=True)
        with self.service.lock:
            # Stop, a new turn or retirement can arrive before Telegram returns the button ID.
            if not ack:
                if entry.queued is pending:
                    entry.queued = None
            else:
                pending.message_id = ack
                reason = pending.reason
                if not reason and busy:
                    if entry.turn in (Turn.PAUSED, Turn.WAITING, Turn.UNKNOWN):
                        self.schedule_locked(entry)
                    return
        if not ack:
            self.refuse(pending.source_id, "Could not acknowledge the message. Text was not sent.", entry)
        elif reason:
            self.outcome(entry, pending, reason)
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
            self.outcome(entry, pending, "Cancelled.")
        elif result in ("sent", None):
            self.outcome(entry, pending, "" if result else UNCONFIRMED)
        else:
            reason = {"busy": TURN_CHANGED, "dialog": DIALOG}.get(result, UNAVAILABLE)
            if result == "busy" and after_stop and changed:
                reason = "A newer local turn started."
            elif result == "busy" and previous is Turn.UNKNOWN and not changed:
                # Nothing promises a Stop for a thread this service never saw start.
                reason = "Codex is not idle yet. Resend when its turn finishes."
            self.outcome(entry, pending, "Not delivered. " + reason)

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
            self.outcome(entry, pending, "" if sent else UNCONFIRMED)
        else:
            with self.service.lock:
                if ready_locked():
                    self.drop_locked(entry, reason or self.blocked_locked(entry) or PANE_CHANGED)
