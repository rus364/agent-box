"""Guarded terminal access for host-registered Telegram sessions."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
from html import escape
from pathlib import Path
import re
import secrets
import subprocess
from threading import Thread
from typing import TYPE_CHECKING
import time
import unicodedata

from . import host_podman, sessions
from .errors import AgentBoxError
from .notify import SCREEN_BUTTON, inline_keyboard
from .screen_image import HEIGHT, WIDTH, render, visible_text

if TYPE_CHECKING:
    from .notify_service import Prompt, Registration

PANE_MARKER = "@agent-box-telegram-pane"
REPLY_AGE = 300
CONFIRM_AGE = 45
UPDATE_AGE = 90
MAX_RECEIPTS = 512
SESSION_PAGE_SIZE = 20
HELP = (
    "/sessions lists enabled sessions. Use /sessions 2 for the next page if available. "
    "Tap a session or use /select ID. /status checks it. "
    "Tap Screen or use /screen to see the pane. Reply to a turn notice or eligible screen to preview text. "
    "Tap Send or reply /send to that preview only if the editor is empty and idle. "
    "Tap Allow or Deny on a Claude permission request, or reply /allow or /deny. "
    "Tap an option to answer a Claude question. Use the terminal for other dialogs."
)
NO_SESSIONS = "No live sessions. Start a session with Telegram control enabled."
UNAVAILABLE = "That session is unavailable. Use /sessions."
OFFLINE = "The bot was offline. Please resend your commands and replies or tap the buttons again."
TERMINAL = "Use agent-box attach (agent-box --host attach for host sessions) or return to Herdr Desktop."
CONFIRM = ("Verify the text to send and check that the editor in the current pane is empty and idle. "
           "Tap Send or reply /send to this preview to submit the text shown here. "
           "If you see a draft or a dialog, return to the terminal. ")
PROVIDER_REMOTE = "Use the provider's Remote Control or the terminal to send text."


# Numeric formats can be reused in tmux's final guard without parsing TUI content.
_TURN_FIELDS = (
    PANE_MARKER, "pid", "session_id", "window_id", "pane_id", "pane_pid",
    "session_created", "session_activity",
)
# Output can advance window_activity without changing the captured editor.
_FORMATS = (
    *_TURN_FIELDS, "session_attached", "session_windows", "window_panes",
    "pane_dead", "pane_in_mode", "pane_input_off", "bracket_paste_flag",
    "cursor_x", "cursor_y", "pane_width", "pane_height", "history_size", "alternate_on",
)
_FORMAT = "|".join("#{" + name + "}" for name in _FORMATS)
_FIELDS = re.compile(
    r"[0-9a-f]{64}:[0-9]+:[0-9]+\|[0-9]+\|\$[0-9]+\|@[0-9]+\|%[0-9]+"
    # tmux 3.6 leaves this format empty. Every other field must still verify.
    + "".join(r"\|[0-9]*" if name == "bracket_paste_flag" else r"\|[0-9]+" for name in _FORMATS[5:])
)


def _tmux(origin, args, *, data=None):
    root = Path(origin.host_root) if origin.host_root else None
    if not origin.executable or not (root or origin.container):
        return None
    try:
        command = sessions.tmux_argv(*args, host_root=root, desktop=origin.desktop)
        if origin.container:
            command = [origin.executable, "--remote=false", "exec",
                       *(["-i"] if data is not None else []), origin.container, *command]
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


@dataclass(frozen=True)
class Screen:
    fields: dict = field(repr=False)
    digest: bytes = field(repr=False)

    @property
    def accepts_text(self):
        return (self.fields["session_attached"] == "0" and self.fields["pane_in_mode"] == "0"
                and self.fields["pane_input_off"] == "0" and self.fields["bracket_paste_flag"] in {"", "1"})

    @property
    def single_line_only(self):
        return self.fields["bracket_paste_flag"] == ""


@dataclass(frozen=True)
class Confirmation:
    message_id: int
    screen: Screen = field(repr=False)
    value: str = field(repr=False)
    expires: float


@dataclass
class Turn:
    fields: dict = field(repr=False)
    expires: float
    confirmation: Confirmation | None = field(default=None, repr=False)

    @classmethod
    def from_completion(cls, fields, received):
        # tmux reports activity in whole seconds. Input or detach in the
        # hook's second is ambiguous even when the editor looks idle.
        if (fields and fields["session_attached"] == "0"
                and int(fields["session_activity"]) < received[1]):
            return cls({name: fields[name] for name in _TURN_FIELDS}, received[0] + REPLY_AGE)
        return None

    def matches(self, fields):
        return fields is not None and all(fields[name] == value for name, value in self.fields.items())


def capture(entry):
    fields = pane_fields(entry)
    if not fields or int(fields["pane_width"]) * int(fields["pane_height"]) > 100_000:
        return None, b""
    # -N keeps trailing blanks so a colored bar keeps its background to the right edge.
    raw = _tmux(entry.origin, ("capture-pane", "-p", "-e", "-N", "-t", fields["pane_id"]))
    if raw is not None and pane_fields(entry) == fields:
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
        expected = "|".join(screen.fields[name] for name in _FORMATS)
        test = "#{==:" + _FORMAT + "," + expected + "}"
        sent = commit((
            "if-shell", "-F", "-t", pane, test,
            f"paste-buffer -dpr -b {buffer} -t {pane} ; send-keys -t {pane} Enter ; display-message -p sent",
        ))
        return sent == b"sent\n"
    finally:
        _tmux(origin, ("delete-buffer", "-b", buffer))


@dataclass(frozen=True)
class Receipt:
    entry: Registration
    generation: int
    expires: float
    can_propose: bool = False
    prompt: Prompt | None = None
    confirmation: bool = False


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
        self.selected = None
        self.connected = False
        self.last_message_id = 0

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

    def turn_locked(self, entry, generation):
        if not entry.origin.provider_remote and self.current_locked(entry, generation) and entry.prompt is None:
            turn = entry.turn
            if turn and turn.expires > time.monotonic():
                return turn
        return None

    def remember(self, message_id, receipt, *, notice=False):
        with self.service.lock:
            if receipt.expires <= time.monotonic():
                return
            if isinstance(receipt, Receipt):
                entry = receipt.entry
                if not entry.origin.target or not self.has_entry_locked(entry):
                    return
                if entry.generation != receipt.generation:
                    if not notice:
                        return
                    # A delayed notice can still identify its pane for /screen.
                    receipt = replace(receipt, can_propose=False, prompt=None)
                elif (prompt := receipt.prompt) and (entry.prompt is not prompt or not prompt.pending()):
                    receipt = replace(receipt, prompt=None)
            self.receipts[message_id] = receipt
            while len(self.receipts) > MAX_RECEIPTS:
                del self.receipts[next(iter(self.receipts))]

    def say(self, text, *, screen=False, reply_to=None, reply_markup=None):
        body = {"text": text, "link_preview_options": {"is_disabled": True}}
        if screen:
            body["parse_mode"] = "HTML"
        if reply_to is not None:
            body["reply_parameters"] = {"message_id": reply_to}
        if reply_markup:
            body["reply_markup"] = reply_markup
        return self._send("sendMessage", body)

    def _send(self, method, body, *, timeout=5):
        payload = self.request(self.token, method, {**body, "chat_id": self.chat}, proxy=self.proxy, timeout=timeout)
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
                        self.handle(update, started=started)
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

    def handle(self, update, *, started):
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
        now = time.time()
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
        # Telegram can include a reply to another chat or forum. It can
        # never turn into a message for the selected local session.
        if "reply_to_message" in message or "external_reply" in message:
            original = message.get("reply_to_message")
            original_chat = original.get("chat") if isinstance(original, dict) else None
            target_id = original.get("message_id") if isinstance(original, dict) else None
            if (not isinstance(original_chat, dict) or original_chat.get("id") != self.chat
                    or type(target_id) is not int or "external_reply" in message):
                self.say("This reply does not identify a local session. Use /sessions.")
                return
            self.reply(target_id, value, source_id=message_id)
            return

        if command in {"/allow", "/deny"}:
            self.say(f"Use {command} as a reply to the Claude permission notice.")
        elif command == "/send":
            self.say("Use /send as a reply to the text preview.")
        elif command in {"/screen", "/status", "/help"} and arg:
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
            self.say("Unknown command. Use /help for commands.")
        else:
            self.say("Reply to a notice to send text, or use /sessions." if entries else NO_SESSIONS)

    def handle_callback(self, query):
        message, query_id = query.get("message"), query.get("id")
        if not self.authorized_callback(query) or not isinstance(query_id, str) or not query_id:
            return
        self.request(self.token, "answerCallbackQuery", {"callback_query_id": query_id}, proxy=self.proxy, timeout=5)
        if not self.entries():
            self.say(NO_SESSIONS)
            return
        date, message_id, data = message.get("date"), message.get("message_id"), query.get("data")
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
        elif data in {"screen", "send", "allow", "deny"}:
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
            self.remember(message_id, Receipt(entry, generation, time.monotonic() + REPLY_AGE), notice=True)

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
            self.remember(message_id, SessionPage(tuple(offered), time.monotonic() + REPLY_AGE))

    @staticmethod
    def label(entry):
        from .notify_service import AGENTS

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
            if (prompt := entry.prompt) and time.monotonic() < prompt.deadline:
                status += " · Claude prompt"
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
            # Input stays bound to the source receipt even when the capture shows a newer turn.
            turn = self.turn_locked(entry, generation)
            ready = bool(turn and screen and screen.accepts_text and turn.matches(screen.fields))
            expires = turn.expires if ready else time.monotonic() + REPLY_AGE
        if screen is None:
            self.say("The pane is unavailable or changed during capture. Try /screen again.")
            return
        note = "Input is unavailable for this screen. " + TERMINAL
        if entry.origin.provider_remote:
            note = PROVIDER_REMOTE
        elif ready:
            note = "Reply with text to request a preview"
            note += " (one line only)." if screen.single_line_only else "."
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
            self.remember(message_id, Receipt(entry, generation, expires, can_propose=ready))

    def reply(self, message_id, value, *, source_id, callback=False):
        is_screen = value == "/screen"
        with self.service.lock:
            receipt = self.receipts.get(message_id)
            now = time.monotonic()
            available = (
                isinstance(receipt, Receipt) and receipt.expires > now
                and (not callback or is_screen
                     or (value == "/send" and receipt.confirmation)
                     or (receipt.prompt and receipt.prompt.kind == "native-permission" and value in {"/allow", "/deny"})
                     or (receipt.prompt and receipt.prompt.kind == "native-question" and value in receipt.prompt.choices))
                and (is_screen or receipt.prompt is None
                     or (receipt.entry.prompt is receipt.prompt and receipt.prompt.deadline > now))
                and (self.has_entry_locked(receipt.entry) if is_screen
                     else self.current_locked(receipt.entry, receipt.generation))
            )
        if not available:
            self.say("This reply target expired, changed or has no controllable session. Use /sessions.")
            return
        entry = receipt.entry
        if is_screen:
            self.show(entry, generation=receipt.generation)
        elif receipt.prompt:
            self.answer_prompt(receipt, value, callback=callback)
        elif value in {"/allow", "/deny"}:
            self.say("Reply to a pending Claude permission notice to use this command.")
        elif entry.origin.provider_remote:
            self.say(PROVIDER_REMOTE)
        elif value == "/send":
            self.confirm_text(receipt, message_id)
        elif receipt.confirmation:
            self.say("Tap Send or reply /send to this preview only if the editor is empty and idle. " + TERMINAL)
        elif (not receipt.can_propose or value.lstrip().startswith(("/", "!")) or len(value) > 4096
              or any(c != "\n" and unicodedata.category(c).startswith("C") for c in value)):
            self.say("This reply cannot be entered at the current prompt. " + TERMINAL)
        else:
            self.preview_text(receipt, value, source_id)

    def preview_text(self, receipt, value, source_id):
        entry = receipt.entry
        with self.service.lock:
            turn = self.turn_locked(entry, receipt.generation)
            if turn:
                turn.confirmation = None
        screen, raw = capture(entry) if turn else (None, b"")
        with self.service.lock:
            ready = (turn is not None and turn is self.turn_locked(entry, receipt.generation)
                     and screen and screen.accepts_text and turn.matches(screen.fields))
        if not ready:
            self.say("Text is unavailable for this reply. " + TERMINAL)
            return
        if screen.single_line_only and value.splitlines() != [value]:
            self.say("Reply to the same notice or screen with one line. " + TERMINAL)
            return
        body = visible_text(raw) or " "
        # Keep both blocks complete and leave room for labels and instructions.
        if len((value + body).encode("utf-16-le")) > 7000:
            self.say("The text and pane are too large to preview together. " + TERMINAL)
            return
        expires = min(turn.expires, time.monotonic() + CONFIRM_AGE)
        message_id = self.say(
            f"{escape(CONFIRM + TERMINAL)}\n"
            f"Text to send\n<pre>{escape(value)}</pre>\n"
            f"Current pane\n<pre>{escape(body)}</pre>",
            screen=True, reply_to=source_id, reply_markup=inline_keyboard(("Send", "send")),
        )
        if message_id:
            with self.service.lock:
                if turn is not self.turn_locked(entry, receipt.generation) or time.monotonic() >= expires:
                    return
                turn.confirmation = Confirmation(message_id, screen, value, expires)
            self.remember(message_id, Receipt(entry, receipt.generation, expires, confirmation=True))

    def confirm_text(self, receipt, message_id):
        entry = receipt.entry
        with self.service.lock:
            turn = self.turn_locked(entry, receipt.generation)
            pending = turn.confirmation if turn else None
        if (not receipt.confirmation or not pending or pending.message_id != message_id
                or time.monotonic() >= pending.expires):
            self.say("This confirmation is unavailable. " + TERMINAL)
            return

        attempted = False

        def commit(args):
            nonlocal attempted
            with self.service.lock:
                if (turn is self.turn_locked(entry, receipt.generation) and turn.confirmation is pending
                        and time.monotonic() < pending.expires):
                    # The paste may have reached tmux even if its acknowledgement is lost.
                    entry.generation += 1
                    entry.turn = None
                    attempted = True
                    return _tmux(entry.origin, args)
            return None

        if send_text(entry, pending.screen, pending.value, commit=commit):
            self.say("Text sent.")
        elif attempted:
            self.say("Input could not be confirmed. Check /screen or the terminal before retrying.")
        else:
            with self.service.lock:
                if turn.confirmation is pending:
                    turn.confirmation = None
            self.say("The preview expired or the pane changed. " + TERMINAL)

    def answer_prompt(self, receipt, value, *, callback=False):
        prompt = receipt.prompt
        if prompt.kind == "native-permission":
            if value not in {"/allow", "/deny"}:
                self.say("Tap Allow or Deny, or reply /allow or /deny to this request.")
                return
            value = value[1:]
        elif prompt.kind == "native-question":
            if not callback:
                self.say("Tap an option on the question to answer Claude.")
                return
            value = prompt.choices[value]
        elif value.lstrip().startswith(("/", "!")) or len(value) > 1000:
            self.say("Reply with a text answer to this question.")
            return
        entry = receipt.entry
        fields = pane_fields(entry)
        with self.service.lock:
            valid = (fields is not None and entry.prompt is prompt
                     and self.current_locked(entry, receipt.generation))
            ok = valid and prompt.finish(value)
            if valid:
                entry.generation += 1
                entry.prompt = None
        self.say("Response sent to Claude." if ok else "Claude's prompt is no longer available. " + TERMINAL)
