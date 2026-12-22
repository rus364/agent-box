"""Host registration and Telegram transport for agent-box sessions."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from enum import Enum, auto
import json
from hashlib import sha256
import os
from pathlib import Path
from queue import Full, Queue
import re
import secrets
import select
import socket
import stat
import subprocess
import sys
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING
import time

from . import host_k3s, host_podman, paths, sessions
from .errors import AgentBoxError

if TYPE_CHECKING:
    from .telegram_control import PendingText

ROUTE_ENV = "AGENT_BOX_NOTIFY_ROUTE"
SOCKET_ENV = "AGENT_BOX_NOTIFY_SOCKET"
ROUTE_KEYS = (ROUTE_ENV, SOCKET_ENV)
SOCKET_NAME = "events.sock"
EVENT_LIMIT = 2 * 1024 * 1024
CONTROL_LIMIT = 16 * 1024
TARGET_PROBE_GRACE = 60
PROMPT_TIMEOUT = 35
# The reaper can first see a closed socket after the deadline. Only a normal
# Claude timeout leaves this byte behind, so a cancelled hook cannot gain menu access.
HOOK_TIMED_OUT = b"T"
CLAUDE_MENUS = {"native-question", "native-permission"}
TERMINAL_PROMPTS = {
    "native-permission": "terminal-permission",
    "native-input": "terminal-input",
    "native-question": "terminal-question",
}
COMPLETIONS = {"finished", "failed", "oversized", "stopped"}
CODEX_ENDPOINT = "codex-endpoint"
CODEX_TERMINAL = "Respond in the terminal or the ChatGPT app."
SILENT_EVENTS = {"started", "paused", "stopped", "resumed", "unsupported-permission", CODEX_ENDPOINT}
TOKEN = re.compile(r"[0-9a-f]{64}")
INHERITED_ROUTE_SUFFIX = ":inherited"
AGENTS = {"claude": "Claude", "codex": "Codex", "mcode": "MiniMax", "agy": "Antigravity", "freehand": "Freehand"}


@dataclass(frozen=True)
class Origin:
    agent: str
    project: str
    workspace: str
    # Targets are chosen by the host launcher. A direct launch has no pane.
    target: str = ""
    desktop: bool = False
    host_root: str = ""
    container: str = ""
    executable: str = ""
    provider_remote: bool = False


class Turn(Enum):
    UNKNOWN = auto()
    PROBING = auto()
    BUSY = auto()
    PAUSED = auto()  # The prompt is idle while background work continues.
    WAITING = auto()
    DIALOG = auto()


@dataclass
class Registration:
    origin: Origin
    credentials: tuple[str, str] = field(repr=False)
    owner: dict | None
    proxy: str = field(default="", repr=False)
    unverified_since: float | None = None
    event_socket: Path | None = None
    control_user: int | None = None
    control_marker: str = ""
    generation: int = 0
    turn: Turn = Turn.UNKNOWN
    last_completion: int | None = None
    queued: PendingText | None = field(default=None, repr=False)
    prompt: Prompt | None = field(default=None, repr=False)
    prompt_overlap: bool = False
    codex_endpoint: str = ""
    watcher: socket.socket | None = field(default=None, repr=False)

    def watch(self, peer):
        if not self.owner:
            return
        if self.watcher is not None:
            # A lost acknowledgement can leave a dead peer. A duplicate must
            # never displace the launcher that is still watching this grant.
            if not _readable(self.watcher):
                return
            self.watcher.close()
        self.watcher = peer.dup()

    def close_watch(self, *, retired):
        if self.watcher is not None:
            with self.watcher, suppress(OSError):
                if retired:
                    self.watcher.sendall(b"retired")
            self.watcher = None

    @property
    def pane_only(self):
        # Freehand has no turn-start hook. Even a recent completion cannot prove idleness.
        return self.origin.agent == "freehand"


@dataclass
class Prompt:
    peer: socket.socket
    kind: str
    deadline: float
    queued: bool = True
    choices: dict[str, str] = field(default_factory=dict, repr=False)
    message_id: int | None = None
    resolved: bool = False
    cancelled: bool = False
    # Only Claude menus with a verified original pane can outlive their hook.
    pane: tuple | None = field(default=None, repr=False)
    question: str = field(default="", repr=False)
    permission_detail: str = field(default="", repr=False)
    prior_question: Prompt | None = field(default=None, repr=False)

    def menu_ready(self):
        return self.pane is not None and not self.cancelled and time.monotonic() >= self.deadline

    def answerable(self):
        return self.pending() or self.menu_ready()

    def covers(self, kind):
        if kind == "permission" and self.kind == "native-question":
            return self.menu_ready()
        return ((kind, self.kind) in {("permission", "native-permission"), ("input", "native-input")}
                and (self.queued or self.answerable()))

    def pending(self):
        if self.cancelled or self.peer.fileno() < 0:
            return False
        try:
            self.peer.setblocking(False)
            marker = self.peer.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return time.monotonic() < self.deadline
        except OSError:
            marker = b""
        self.cancelled = marker != HOOK_TIMED_OUT or time.monotonic() < self.deadline
        return False

    def finish(self, response=None):
        with self.peer, suppress(OSError):
            if response is not None and self.pending():
                self.peer.settimeout(0.1)
                self.peer.sendall(json.dumps(response).encode() + b"\n")
                return True
        return False


class TargetState(Enum):
    # Only LIVE confirms a pane for input.
    LIVE = auto()
    CLOSED = auto()
    PAUSED = auto()
    UNKNOWN = auto()


def route_environment(environment, *, inherited=False):
    token = environment.get(ROUTE_ENV, "")
    path = environment.get(SOCKET_ENV, "")
    if TOKEN.fullmatch(token.removesuffix(INHERITED_ROUTE_SUFFIX)) and os.path.isabs(path):
        if inherited and not token.endswith(INHERITED_ROUTE_SUFFIX):
            token += INHERITED_ROUTE_SUFFIX
        return {ROUTE_ENV: token, SOCKET_ENV: path}
    return {}


def submit(route, agent, kind, detail, *, display_project="") -> bool:
    project = [display_project] if display_project else []
    message = [route[ROUTE_ENV], agent, kind, detail, *project]
    try:
        wire = json.dumps(message, ensure_ascii=False).encode("utf-8", errors="replace")
        if len(wire) >= EVENT_LIMIT:
            wire = json.dumps([*message[:2], "oversized", "", *project]).encode()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(0.5)
            client.connect(route[SOCKET_ENV])
            client.sendall(wire + b"\n")
            # Acceptance precedes hook exit, even when the provider exits next.
            return client.recv(1) == b"1"
    except (OSError, ValueError):
        return False


def submit_prompt(route, kind, detail, *, agent="claude", client=None):
    """A subscriber can shut down the prompt socket if another client answers first."""
    try:
        with (client or socket.socket(socket.AF_UNIX)) as client:
            client.settimeout(0.5)
            client.connect(route[SOCKET_ENV])
            client.sendall(json.dumps([route[ROUTE_ENV], agent, kind, detail]).encode() + b"\n")
            if client.recv(1) == b"1":
                client.settimeout(PROMPT_TIMEOUT)
                with client.makefile("rb") as stream:
                    try:
                        result = json.loads(stream.readline(CONTROL_LIMIT))
                    except TimeoutError:
                        if agent == "claude" and kind in CLAUDE_MENUS:
                            client.sendall(HOOK_TIMED_OUT)
                        return None
                    return result if isinstance(result, str) else None
    except (OSError, ValueError, RecursionError):
        pass
    return None


def pane_marker(token):
    return sha256(token.encode("ascii")).hexdigest()


def mark_pane(command, session, credentials, grant):
    if credentials and len(credentials) == 3 and (token := grant.get(ROUTE_ENV)):
        from .telegram_control import PANE_MARKER

        # Mark the original pane only. A window split or respawn must not
        # inherit a session-wide control grant.
        marker = pane_marker(token) + ":#{pane_pid}:#{pid}"
        command.extend([";", "set-option", "-pF", "-t", "=" + session + ":", PANE_MARKER, marker])


def _check_event_directory(directory):
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise AgentBoxError(f"unsafe notification event directory: {directory}")


def prepare_event_directory():
    from .runtime import host_coordination_lock

    directory = paths.notify_events_root()
    with host_coordination_lock(paths.HOST_LOCK_ROOT / "notify-events.lock", timeout=2):
        directory.mkdir(mode=0o700, exist_ok=True)
        _check_event_directory(directory)


def prepare_workspace_event_directory(directory):
    """Prepare a fresh box's bind after the previous box is confirmed gone."""
    try:
        directory.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        _check_event_directory(directory)
    else:
        return
    event_socket = directory / SOCKET_NAME
    try:
        event_socket.lstat()
    except FileNotFoundError:
        return
    # The launcher holds the workspace transition lock. Retire old requests
    # before reusing the bind, even if the service hasn't observed the exit yet.
    try:
        if not _control(paths.HOST_LOCK_ROOT, ["retire-workspace", str(directory)]):
            raise AgentBoxError("host notification service could not retire the previous workspace box")
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    event_socket.unlink(missing_ok=True)


def control_path(root):
    return root / "notify-control.sock"


def _readable(channel, timeout=0):
    poll = select.poll()
    poll.register(channel, select.POLLIN)
    return bool(poll.poll(timeout * 1000))


def _control(root, request, *, watch=False):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(1)
        client.connect(str(control_path(root)))
        client.sendall(json.dumps(request).encode())
        if client.recv(1) != b"1":
            return False
        return client.dup() if watch else True


def _register(request, *, stopped=None):
    from .runtime import host_coordination_lock

    root = paths.HOST_LOCK_ROOT
    with host_coordination_lock(root / "notify-start.lock", timeout=4):
        child = None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if stopped is not None and stopped.is_set():
                return None
            try:
                if channel := _control(root, request, watch=True):
                    return channel
            except TimeoutError:
                pass
            except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError):
                if child is not None and child.poll() is not None:
                    break
                if child is None:
                    bootstrap = (
                        "import sys; sys.path.insert(0, sys.argv[1]); "
                        "from agent_box.notify_service import run; run(sys.argv[2])"
                    )
                    child = subprocess.Popen(
                        [sys.executable, "-I", "-S", "-c", bootstrap, str(paths.PACKAGE_ROOT.parent), str(root)],
                        cwd="/", start_new_session=True,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=paths.anchor_ca_paths({
                            k: v for k, v in host_podman.local_environment().items()
                            if not k.startswith(("AGENT_BOX_", "LD_", "DYLD_"))
                            and not k.lower().endswith("_proxy")
                        }),
                    )
            time.sleep(0.025)
        raise AgentBoxError("host notification service did not accept the session")


@contextmanager
def launch(origin, credentials, *, proxy=""):
    """Hand the pane only its event capability after the host has admitted it."""
    from .runtime import STATE_ROOT, inside_box, warn

    if not credentials or inside_box():
        yield {}
        return
    token = secrets.token_hex(32)
    try:
        prepare_event_directory()
        directory = paths.workspace_notify_events_root(STATE_ROOT, origin.workspace) if origin.container else ""
        request = ["register", token, asdict(origin), credentials, host_k3s.identity(), proxy, str(directory)]
        channel = _register(request)
    except (AgentBoxError, OSError, ValueError):
        warn("Telegram notification service could not start; continuing without notices")
        yield {}
        return

    stopped = Event()

    def watch():
        nonlocal channel
        codex_endpoint = ""
        delay = 1
        while not stopped.is_set():
            connected = time.monotonic()
            # EOF means the service vanished. Explicit retirement must survive
            # even if the old launcher is still unwinding a workspace launch.
            with channel, suppress(OSError):
                channel.settimeout(None)
                while not stopped.is_set() and (message := channel.recv(CONTROL_LIMIT)):
                    if message == b"retired":
                        return
                    codex_endpoint = os.fsdecode(message)

            # A service that accepts and immediately disconnects must also back off.
            if time.monotonic() - connected >= 1:
                delay = 1
            while not stopped.wait(delay):
                delay = min(delay * 2, 30)
                try:
                    replacement = _register(request, stopped=stopped)
                except (AgentBoxError, OSError, ValueError):
                    continue
                if replacement is None:
                    return
                channel = replacement
                if codex_endpoint:
                    route = {ROUTE_ENV: token, SOCKET_ENV: str(paths.notify_events_root() / SOCKET_NAME)}
                    # A busy event listener can miss the replay. An endpoint
                    # echo or disconnect on the control channel ends the retry.
                    while not stopped.is_set() and not submit(route, "codex", CODEX_ENDPOINT, codex_endpoint):
                        if _readable(channel, delay):
                            break
                        delay = min(delay * 2, 30)
                break

    watcher = Thread(target=watch, daemon=True)
    endpoint = paths.CONTAINER_NOTIFY_EVENTS if origin.container else paths.notify_events_root()
    try:
        with suppress(RuntimeError):
            watcher.start()
        yield {ROUTE_ENV: token, SOCKET_ENV: str(endpoint / SOCKET_NAME)}
    finally:
        stopped.set()
        with suppress(OSError):
            channel.shutdown(socket.SHUT_RDWR)
        if watcher.ident is not None:
            watcher.join()
        channel.close()
        with suppress(OSError, ValueError):
            _control(paths.HOST_LOCK_ROOT, ["release", token])


def retire_host_target(origin):
    """Drop the previous grant before Herdr reuses the name of a lost host pane."""
    with suppress(OSError, ValueError):
        _control(paths.HOST_LOCK_ROOT, ["retire-host-target", origin.host_root, origin.target])


def _container_target_state(origin):
    if origin.container and origin.executable:
        command = [origin.executable, "--remote=false", "container"]
        options = {"capture_output": True, "timeout": 2, "env": host_podman.local_environment()}
        with suppress(OSError, subprocess.SubprocessError):
            result = subprocess.run([*command, "inspect", "--format", "{{.State.Status}}", origin.container], **options)
            if result.returncode == 0:
                status = result.stdout.strip()
                if status in (b"paused", b"pausing"):
                    return TargetState.PAUSED
                if status in (b"configured", b"created", b"initialized", b"stopped", b"exited", b"dead", b"removing"):
                    return TargetState.CLOSED
            # Podman reserves exit 1 from "container exists" for absence.
            elif subprocess.run([*command, "exists", origin.container], **options).returncode == 1:
                return TargetState.CLOSED
    return TargetState.UNKNOWN


def _target_live(origin, cache) -> TargetState:
    root = Path(origin.host_root) if origin.host_root else None
    key = (origin.container, root, origin.desktop, origin.executable)
    if key not in cache:
        try:
            cache[key] = sessions.tmux_sessions(
                origin.container or None, host_root=root, desktop=origin.desktop, strict=True,
                executable=origin.executable, local=True,
            )
        except AgentBoxError:
            cache[key] = _container_target_state(origin)
    targets = cache[key]
    if isinstance(targets, TargetState):
        return targets
    return TargetState.LIVE if origin.target in targets else TargetState.CLOSED


def _read_event(peer):
    deadline = time.monotonic() + 0.5
    data = bytearray()
    while len(data) <= EVENT_LIMIT:
        peer.settimeout(max(0, deadline - time.monotonic()))
        chunk = peer.recv(min(65536, EVENT_LIMIT + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b"\n") and len(data) <= EVENT_LIMIT:
            return json.loads(data)
    return None


class Service:
    def __init__(self, *, deliver=None):
        from .notify import deliver_event

        self.deliver = deliver or deliver_event
        self.registrations: dict[str, Registration] = {}
        self.lock = Lock()
        self.stopped = Event()
        self.deliveries = Queue(maxsize=32)
        self.bots = {}
        # A blocked notice upload must not hold up cancellation or the next paste.
        self.text_jobs = Queue()

    def send_texts(self):
        while (job := self.text_jobs.get()) is not None:
            try:
                with suppress(OSError, ValueError, RecursionError):
                    job()
            finally:
                self.text_jobs.task_done()

    def advance_locked(self, entry, kind):
        """Record boundaries on receipt. Sending a delayed notice must never rewind a turn."""
        from .telegram_control import DIALOG, TURN_CHANGED

        if kind == "resumed":
            # A local answer continues the same turn. A delayed report must not undo Stop.
            if entry.turn is Turn.DIALOG:
                if entry.prompt and entry.prompt.menu_ready():
                    entry.prompt.finish()
                    entry.prompt = None
                entry.turn = Turn.BUSY
            return
        # PreInvocation also runs between model calls and when background results arrive.
        if kind == "started" and entry.origin.agent == "agy" and entry.turn in (Turn.BUSY, Turn.PAUSED):
            entry.turn = Turn.BUSY
            return
        paused = kind == "paused"
        completed = kind in COMPLETIONS
        if not paused:
            entry.generation += 1
        if completed:
            entry.last_completion = entry.generation
        bot = self.bots.get(entry.credentials[0])
        if entry.pane_only:
            entry.turn = Turn.UNKNOWN
            if bot:
                bot.drop_locked(entry, TURN_CHANGED)
            return
        if completed or paused:
            entry.prompt_overlap = False
            if bot and entry.turn is Turn.BUSY and entry.queued and entry.queued.message_id:
                bot.schedule_locked(entry)
            entry.turn = Turn.PAUSED if paused else Turn.WAITING
        elif kind == "started":
            entry.turn = Turn.BUSY
            entry.prompt_overlap = False
            if bot:
                bot.drop_locked(entry, "A newer local turn started.")
        else:
            entry.turn = Turn.DIALOG
            if bot:
                bot.drop_locked(entry, DIALOG)

    def receive_events(self, listener):
        from .notify import ASK_PERMISSION, NOTICE_KINDS, question_notice

        while not self.stopped.is_set():
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            with peer, suppress(OSError, ValueError, RecursionError, Full):
                event = _read_event(peer)
                if not (isinstance(event, list) and len(event) in (4, 5)
                        and all(isinstance(item, str) for item in event[:3] + event[4:])):
                    continue
                token, agent, kind, detail, *project = event
                if agent not in AGENTS or (kind not in SILENT_EVENTS and kind not in NOTICE_KINDS):
                    continue
                if kind == "paused" and agent not in ("claude", "agy"):
                    continue
                choices = {}
                question = ""
                if kind == "native-question":
                    if not isinstance(detail, dict):
                        continue
                    question = detail.get("question")
                    detail, options = question_notice(detail)
                    choices = {f"choice:{i}": label for i, label in enumerate(options)}
                elif agent == "codex" and kind == "native-permission" and isinstance(detail, dict):
                    action, detail = detail.get("action"), detail.get("detail")
                    if action not in ("allow", "deny") or not isinstance(detail, str):
                        continue
                    choices = {action: action.title()}
                elif not isinstance(detail, str):
                    continue
                registered_token = token.removesuffix(INHERITED_ROUTE_SUFFIX)
                with self.lock:
                    entry = self.registrations.get(registered_token)
                    if entry:
                        inherited = token != registered_token
                        if kind == CODEX_ENDPOINT:
                            # A nested client must never redirect its parent's input.
                            if (inherited or entry.control_user is None
                                    or agent != "codex" or entry.origin.agent != agent
                                    or not entry.origin.provider_remote or entry.codex_endpoint
                                    or not os.path.isabs(detail) or not detail.isprintable()
                                    or len(os.fsencode(detail)) >= 108):
                                continue
                            # Only the private Codex client learns this path at
                            # startup. Keep its accepted endpoint with the launcher.
                            if entry.watcher is not None:
                                with suppress(OSError):
                                    entry.watcher.sendall(os.fsencode(detail))
                            entry.codex_endpoint = detail
                            self.activate_control_locked(token, entry)
                            peer.sendall(b"1")
                            continue
                        if inherited or agent != entry.origin.agent:
                            entry = replace(entry, origin=replace(entry.origin, target=""))
                        # MiniMax exec can select a different cwd within the registered session.
                        display_project = ""
                        if project and agent == "mcode" and (entry.origin.agent == agent or inherited):
                            label = project[0]
                            if len(label) <= 255 and label.isprintable() and "/" not in label:
                                display_project = label
                        native = kind in TERMINAL_PROMPTS
                        controlled = entry.control_marker and entry.origin.target
                        private_codex = agent == "codex" and entry.codex_endpoint
                        permission = private_codex and kind == "native-permission"
                        if native and not (controlled and (agent == "claude" or permission)):
                            continue
                        if kind == "resumed" and agent != "agy":
                            if not (controlled and private_codex):
                                continue
                            entry.prompt_overlap = False
                        # A companion has no request ID. Suppress the duplicate notice,
                        # but any later menu answer still needs the original request on screen.
                        if controlled and entry.prompt and entry.prompt.covers(kind):
                            peer.sendall(b"1")
                            continue
                        prompt = None
                        # Claude may ask for permission between a timed-out question
                        # and its menu. Only that exact question shares the generation.
                        prior = None
                        if (controlled and kind == "native-permission" and entry.prompt
                                and entry.prompt.kind == "native-question" and time.monotonic() >= entry.prompt.deadline
                                and detail == entry.prompt.permission_detail):
                            prior = entry.prompt
                        if controlled and not prior:
                            self.advance_locked(entry, kind)
                        if controlled and entry.prompt:
                            # The Stop hook can beat the subscriber's resolution notice.
                            if private_codex and (kind == "resumed" or kind in COMPLETIONS):
                                entry.prompt.resolved = True
                                if bot := self.bots.get(entry.credentials[0]):
                                    bot.resolved_locked(entry, entry.prompt)
                            overlap = native and entry.prompt.pending()
                            entry.prompt.finish()
                            entry.prompt = None
                            # Concurrent native requests have no unique dialog.
                            if overlap:
                                entry.prompt_overlap = True
                        if kind in SILENT_EVENTS:
                            peer.sendall(b"1")
                            continue
                        # Terminal notices close the hook socket without promising a decision.
                        if native:
                            bot = self.bots.get(entry.credentials[0])
                            if (entry.prompt_overlap or not bot or not bot.connected
                                    or not bot.current_locked(entry, entry.generation)):
                                # Claude's permission and input dialogs have companion notices;
                                # a question has none, so say it waits in the terminal.
                                if permission:
                                    kind, detail = TERMINAL_PROMPTS[kind], CODEX_TERMINAL
                                elif kind == "native-question":
                                    kind = "terminal-question"
                                else:
                                    continue
                            elif kind == "native-question" and not choices:
                                kind = "terminal-question"
                            else:
                                deadline = time.monotonic() + PROMPT_TIMEOUT
                                peer.sendall(b"1")
                                prompt = Prompt(peer.dup(), kind, deadline, choices=choices, prior_question=prior)
                                if question:
                                    prompt.question = question
                                    prompt.permission_detail = ASK_PERMISSION + detail
                                elif agent == "claude" and kind == "native-permission":
                                    prompt.permission_detail = detail
                        try:
                            self.deliveries.put_nowait(
                                (entry, agent, kind, detail, display_project, entry.generation, prompt)
                            )
                        except Full:
                            if prompt:
                                prompt.finish()
                            continue
                        if controlled:
                            entry.prompt = prompt
                if entry and not native:
                    peer.sendall(b"1")

    def send_events(self):
        from .telegram_control import capture, menu_keys

        while True:
            job = self.deliveries.get()
            if job is None:
                return
            entry, agent, kind, detail, display_project, *control = job
            prompt = control[1] if control else None
            try:
                with suppress(OSError, ValueError, RecursionError):
                    can_reply = control and entry.control_marker and entry.origin.target
                    if prompt and (prior := prompt.prior_question) and menu_keys(prior, *capture(entry)):
                        with self.lock:
                            bot = self.bots.get(entry.credentials[0])
                            if entry.prompt is prompt and bot and bot.remembers_prompt_locked(entry, prior):
                                prompt.finish()
                                entry.prompt = prior
                                continue
                    receipt = self.notice_receipt(entry, kind, *control) if can_reply else None
                    if prompt and prompt.resolved:
                        continue
                    if kind in TERMINAL_PROMPTS and receipt is None:
                        kind = TERMINAL_PROMPTS[kind]
                        if can_reply:
                            receipt = self.notice_receipt(entry, kind, control[0], None)
                    self.deliver(entry.origin, AGENTS[agent], kind, detail, entry.credentials,
                                 proxy=entry.proxy, display_project=display_project,
                                 **({"receipt": receipt} if receipt else {}),
                                 **({"choices": prompt.choices} if kind in TERMINAL_PROMPTS and prompt.choices else {}))
            finally:
                if prompt is not None:
                    with self.lock:
                        prompt.queued = False
                        if entry.prompt is prompt:
                            bot = self.bots.get(entry.credentials[0])
                            if not (prompt.answerable() and bot and bot.remembers_prompt_locked(entry, prompt)):
                                prompt.finish()
                                entry.prompt = prompt.prior_question
                self.deliveries.task_done()

    def notice_receipt(self, entry, kind, generation, prompt):
        from .telegram_control import Receipt, pane_fields, pane_identity

        if kind in TERMINAL_PROMPTS:
            if prompt is None:
                return None
            fields = pane_fields(entry) if entry.origin.target else None
            with self.lock:
                bot = self.bots.get(entry.credentials[0])
                receipt = Receipt(entry, generation, prompt=prompt)
                if (fields and bot and bot.connected and bot.has_entry_locked(entry) and receipt.current_prompt()):
                    if (entry.origin.agent == "claude" and entry.turn is Turn.DIALOG
                            and kind in CLAUDE_MENUS):
                        prompt.pane = pane_identity(fields)
                    if prompt.answerable():
                        return lambda message_id: bot.remember(message_id, receipt, notice=True)
                if entry.prompt is prompt:
                    prompt.finish()
            return None

        with self.lock:
            bot = self.bots.get(entry.credentials[0])
            if not entry.origin.target or not bot or not bot.has_entry_locked(entry):
                return None
        receipt = Receipt(entry, generation, text=kind in COMPLETIONS)
        return lambda message_id: bot.remember(message_id, receipt, notice=True)

    def retire_closed(self):
        while not self.stopped.wait(1):
            with self.lock:
                registrations = list(self.registrations.items())
                for _, entry in registrations:
                    prompt = entry.prompt
                    if not prompt or prompt.peer.fileno() < 0:
                        continue
                    # Codex reports local resolutions separately. Claude can cancel
                    # while its notice is still queued and has no assigned pane.
                    if entry.origin.agent != "claude" and time.monotonic() < prompt.deadline:
                        continue
                    if not prompt.pending():
                        prompt.finish()
                        if prompt.cancelled or (not prompt.menu_ready() and not prompt.queued):
                            entry.prompt = None
            cache = {}
            for token, entry in registrations:
                if entry.owner and host_k3s.alive(entry.owner):
                    continue
                if entry.origin.target:
                    state = _target_live(entry.origin, cache)
                    if state in (TargetState.LIVE, TargetState.PAUSED):
                        entry.unverified_since = None
                        continue
                    if state is TargetState.UNKNOWN:
                        now = time.monotonic()
                        if entry.unverified_since is None:
                            entry.unverified_since = now
                        if now - entry.unverified_since < TARGET_PROBE_GRACE:
                            continue
                with self.lock:
                    if self.registrations.get(token) is entry:
                        self._drop_registration(token)

    def _drop_registration(self, token):
        entry = self.registrations.pop(token, None)
        if not entry:
            return
        entry.close_watch(retired=not self.stopped.is_set())
        entry.codex_endpoint = ""
        if bot := self.bots.get(entry.credentials[0]):
            bot.drop_locked(entry, "The session closed.")
        if entry.prompt:
            entry.prompt.finish()
            entry.prompt = None
        if entry.event_socket and not any(
                other.event_socket == entry.event_socket for other in self.registrations.values()):
            with suppress(OSError):
                entry.event_socket.unlink(missing_ok=True)

    def handle_control(self, peer, listener_path):
        peer.settimeout(0.25)
        action, token, *args = json.loads(peer.recv(CONTROL_LIMIT))
        with self.lock:
            if action == "retire-host-target" and len(args) == 1 and token and args[0]:
                root, target = token, args[0]
                for key, entry in list(self.registrations.items()):
                    if not entry.origin.container and entry.origin.host_root == root and entry.origin.target == target:
                        self._drop_registration(key)
            elif action == "retire-workspace" and not args:
                directory = Path(token)
                if not paths.is_workspace_private_root(directory, directory.resolve(), paths.CONTAINER_NOTIFY_EVENTS):
                    return
                for key, entry in list(self.registrations.items()):
                    if entry.event_socket == directory / SOCKET_NAME:
                        self._drop_registration(key)
            elif not TOKEN.fullmatch(token):
                return
            elif action == "register" and token in self.registrations:
                self.registrations[token].watch(peer)
            elif action == "register":
                origin_data, credentials, owner, proxy, workspace_events = args
                origin = Origin(**origin_data)
                if (not isinstance(credentials, list) or len(credentials) not in (2, 3)
                        or any(not isinstance(value, str) or not value for value in credentials[:2])):
                    return
                entry = Registration(origin, tuple(credentials[:2]), owner, proxy)
                if len(credentials) == 3 and origin.target:
                    from .config import telegram_id

                    user = credentials[2]
                    if (type(user) is int and telegram_id(str(user))
                            and telegram_id(entry.credentials[1], chat=True)):
                        entry.control_user = user
                if origin.container:
                    directory = Path(workspace_events)
                    if (directory.name != origin.workspace or not paths.is_workspace_private_root(
                            directory, directory.resolve(), paths.CONTAINER_NOTIFY_EVENTS)):
                        return
                    _check_event_directory(directory)
                    event_socket = directory / SOCKET_NAME
                    existing = [entry for entry in self.registrations.values() if entry.event_socket == event_socket]
                    if any(entry.origin.container != origin.container for entry in existing):
                        return
                    if not existing:
                        # A crashed service can leave a dead socket name behind.
                        event_socket.unlink(missing_ok=True)
                        os.link(listener_path, event_socket)
                    entry.event_socket = event_socket
                elif workspace_events:
                    return
                self.registrations[token] = entry
                self.activate_control_locked(token, entry)
                entry.watch(peer)
            elif action == "release" and not args:
                entry = self.registrations.get(token)
                if entry and entry.origin.target:
                    entry.close_watch(retired=True)
                    entry.owner = None
                else:
                    self._drop_registration(token)
            else:
                return
            peer.sendall(b"1")

    def activate_control_locked(self, token, entry):
        if entry.control_user is None:
            return
        # Before the private client starts, Codex can still fall back to the shared daemon.
        if entry.origin.agent == "codex" and entry.origin.provider_remote and not entry.codex_endpoint:
            return
        entry.control_marker = pane_marker(token)
        self.start_bot(entry)

    def start_bot(self, entry):
        from .telegram_control import Bot

        token, chat = entry.credentials
        if token not in self.bots:
            bot = Bot(self, token, int(chat), entry.control_user, entry.proxy)
            self.bots[token] = bot
            bot.start()
        elif not self.bots[token].entries_locked():
            bot = self.bots[token]
            bot.connected = False
            for item in bot.registrations_locked():
                bot.drop_locked(item, "Session control permissions changed.")

    def serve(self, control, events):
        receiver = Thread(target=self.receive_events, args=(events,), daemon=True)
        sender = Thread(target=self.send_events, daemon=True)
        reaper = Thread(target=self.retire_closed, daemon=True)
        texts = Thread(target=self.send_texts, daemon=True)
        texts.start()
        receiver.start()
        sender.start()
        reaper.start()
        idle_since = time.monotonic()
        listener_path = Path(events.getsockname())
        try:
            while True:
                try:
                    peer, _ = control.accept()
                except TimeoutError:
                    pass
                else:
                    with peer, suppress(AgentBoxError, OSError, ValueError, TypeError, RuntimeError):
                        self.handle_control(peer, listener_path)
                with self.lock:
                    # A daemon poller may still be answering and confirming its final batch.
                    if (self.registrations or self.bots or self.deliveries.unfinished_tasks
                            or self.text_jobs.unfinished_tasks):
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= 1:
                        return
        finally:
            self.stopped.set()
            with self.lock:
                for token in list(self.registrations):
                    self._drop_registration(token)
            receiver.join()
            self.deliveries.put(None)
            sender.join()
            self.text_jobs.put(None)
            texts.join()


@contextmanager
def _listener(path, kind):
    with socket.socket(socket.AF_UNIX, kind) as listener:
        path.unlink(missing_ok=True)
        listener.bind(str(path))
        try:
            path.chmod(0o600)
            listener.listen(32)
            listener.settimeout(0.25)
            yield listener
        finally:
            path.unlink(missing_ok=True)


def run(root):
    from .runtime import host_coordination_lock, inside_box

    if inside_box():
        return
    root = Path(root)
    try:
        with (
            host_coordination_lock(root / "notify-service.lock", timeout=1),
            _listener(paths.notify_events_root(root) / SOCKET_NAME, socket.SOCK_STREAM) as events,
            _listener(control_path(root), socket.SOCK_SEQPACKET) as control,
        ):
            Service().serve(control, events)
    except (AgentBoxError, OSError):
        pass
