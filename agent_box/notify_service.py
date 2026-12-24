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
    from .telegram_control import PendingText, Picture

ROUTE_ENV = "AGENT_BOX_NOTIFY_ROUTE"
SOCKET_ENV = "AGENT_BOX_NOTIFY_SOCKET"
ROUTE_KEYS = (ROUTE_ENV, SOCKET_ENV)
SOCKET_NAME = "events.sock"
EVENT_LIMIT = 2 * 1024 * 1024
CONTROL_LIMIT = 16 * 1024
TARGET_PROBE_GRACE = 60
LOCAL_PERMISSION = "local-permission"
LOCAL_QUESTION = "local-question"
CLAUDE_PERMISSION = "claude-permission"
CLAUDE_QUESTION = "claude-question"
POSSIBLE_DIALOGS = {
    LOCAL_PERMISSION: "terminal-permission",
    LOCAL_QUESTION: "terminal-question",
    CLAUDE_PERMISSION: "terminal-permission",
    CLAUDE_QUESTION: "terminal-question",
}
PERMISSION_NOTICES = {"permission", "terminal-permission"}
PICTURE_NOTICES = PERMISSION_NOTICES | {"terminal-question", "terminal-input", "input"}
MAX_DIALOG_QUEUE = 4
DIALOG_WATCH_INTERVAL = 1
COMPLETIONS = {"finished", "failed", "oversized", "stopped"}
CODEX_ENDPOINT = "codex-endpoint"
CODEX_LOCAL = "local"  # Sent as the endpoint when Remote Control fell back to an isolated local client.
SILENT_EVENTS = {"started", "paused", "stopped", "resumed", CODEX_ENDPOINT}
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
    dialog_notice: DialogNotice | None = field(default=None, repr=False)
    dialog_picture: Picture | None = field(default=None, repr=False)
    dialog_request: DialogNotice | None = field(default=None, repr=False)
    dialog_queue: list[DialogNotice] = field(default_factory=list, repr=False)
    dialog_watcher: Thread | None = field(default=None, repr=False)
    dialog_input: bool = field(default=False, repr=False)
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

    def clear_dialog(self):
        self.dialog_notice = None
        self.dialog_picture = None
        self.dialog_request = None
        self.dialog_queue.clear()

    @property
    def pane_only(self):
        # Freehand has no turn-start hook. Even a recent completion cannot prove idleness.
        return self.origin.agent == "freehand"

    @property
    def session_id(self):
        return self.control_marker[:12] if self.origin.target else ""


@dataclass
class DialogNotice:
    kind: str
    detail: str
    possible: bool
    project: str
    behind: int = 0  # Requests already waiting behind the previous dialog.
    saw_no_dialog: bool = False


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
            entry.clear_dialog()
            if entry.turn is Turn.DIALOG:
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
            entry.clear_dialog()
            if bot and entry.turn is Turn.BUSY and entry.queued and entry.queued.message_id:
                bot.schedule_locked(entry)
            entry.turn = Turn.PAUSED if paused else Turn.WAITING
        elif kind == "started":
            entry.turn = Turn.BUSY
            entry.clear_dialog()
            if bot:
                bot.drop_locked(entry, "A newer local turn started.")
        else:
            entry.turn = Turn.DIALOG
            if bot:
                bot.drop_locked(entry, DIALOG)

    def receive_events(self, listener):
        from .notify import NOTICE_KINDS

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
                if (not isinstance(detail, str) or agent not in AGENTS
                        or kind not in SILENT_EVENTS | NOTICE_KINDS.keys() | POSSIBLE_DIALOGS.keys()
                        or kind == "paused" and agent not in ("claude", "agy")):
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
                                    or detail != CODEX_LOCAL and not os.path.isabs(detail) or not detail.isprintable()
                                    or len(os.fsencode(detail)) >= 108):
                                continue
                            # Only the private Codex client learns this path at
                            # startup. Keep its accepted endpoint with the launcher.
                            if entry.watcher is not None:
                                with suppress(OSError):
                                    entry.watcher.sendall(os.fsencode(detail))
                            if detail == CODEX_LOCAL:
                                entry.origin = replace(entry.origin, provider_remote=False)
                            else:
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
                        controlled = bool(entry.control_marker and entry.origin.target)
                        private_codex = agent == "codex" and entry.codex_endpoint
                        possible = kind in POSSIBLE_DIALOGS
                        # Standalone Claude already emits its own notification for forms.
                        if not controlled and agent == "claude" and kind == "terminal-input":
                            continue
                        if possible:
                            expected = "codex" if kind in {LOCAL_PERMISSION, LOCAL_QUESTION} else "claude"
                            if not controlled or agent != expected or private_codex:
                                continue
                        if kind == "resumed" and agent != "agy" and not (controlled and private_codex):
                            continue
                        if controlled and (possible or kind in PICTURE_NOTICES):
                            self.queue_dialog_locked(entry, agent, kind, detail, display_project)
                            peer.sendall(b"1")
                            continue
                        if controlled:
                            self.advance_locked(entry, kind)
                        if kind not in SILENT_EVENTS:
                            self.deliveries.put_nowait((entry, agent, kind, detail, display_project, entry.generation))
                if entry:
                    peer.sendall(b"1")

    def queue_dialog_locked(self, entry, agent, kind, detail, display_project=""):
        possible = kind in POSSIBLE_DIALOGS or (agent == "mcode" and kind == "terminal-permission")
        notice = DialogNotice(POSSIBLE_DIALOGS.get(kind, kind), detail, possible, display_project)
        # A companion can arrive on either side of the redraw. A distinct
        # request must wait for its own frame before it can label a picture.
        # An open dialog cannot decide that here: a local answer leaves no event,
        # so only the next frame tells whether the new request replaced it.
        if pending := entry.dialog_notice:
            if detail and pending.detail and detail != pending.detail:
                self.hold_dialog_locked(entry, notice)
                return
            if detail and not pending.detail:
                pending.detail = detail
                pending.kind = notice.kind
                pending.project = display_project
            pending.possible &= possible
            if not pending.possible and entry.turn is not Turn.DIALOG:
                self.advance_locked(entry, pending.kind)
            return
        if not possible and entry.turn is not Turn.DIALOG:
            self.advance_locked(entry, kind)
        notice.behind = len(entry.dialog_queue)
        self.probe_dialog_locked(entry, notice)

    def hold_dialog_locked(self, entry, notice):
        if entry.dialog_request and entry.dialog_request.detail == notice.detail:
            return
        if (len(entry.dialog_queue) < MAX_DIALOG_QUEUE
                and all(request.detail != notice.detail for request in entry.dialog_queue)):
            entry.dialog_queue.append(notice)
            self.start_dialog_watch_locked(entry)

    def start_dialog_watch_locked(self, entry):
        if (entry.dialog_watcher is None and entry.dialog_picture and entry.dialog_queue
                and not self.stopped.is_set()):
            watcher = Thread(target=self.watch_dialog, args=(entry,), daemon=True)
            with suppress(RuntimeError):
                watcher.start()
                entry.dialog_watcher = watcher

    def watch_dialog(self, entry):
        from .telegram_control import DIALOG, Picture

        while not self.stopped.wait(DIALOG_WATCH_INTERVAL):
            with self.lock:
                previous = entry.dialog_picture
                bot = self.bots.get(entry.credentials[0])
                if not (previous and entry.dialog_queue and bot and bot.has_entry_locked(entry)):
                    entry.dialog_watcher = None
                    return
                if entry.dialog_notice or entry.dialog_input:
                    continue
            try:
                picture = Picture.capture(entry)
                if picture is None or previous.same_dialog(picture):
                    continue
            except (OSError, ValueError, RecursionError):
                continue
            with self.lock:
                # Telegram may have advanced the queue while capture was outside the lock.
                if (entry.dialog_picture is previous and entry.dialog_queue and not entry.dialog_notice
                        and not entry.dialog_input and not self.stopped.is_set()):
                    if (picture.dialog and picture.screen.identity == previous.screen.identity
                            and picture.screen.size != previous.screen.size):
                        # Line wrapping can change without the current request being answered.
                        entry.dialog_picture = picture
                    else:
                        self.probe_next_dialog_locked(entry, saw_no_dialog=picture.refusal != DIALOG)
        with self.lock:
            entry.dialog_watcher = None

    def probe_dialog_locked(self, entry, notice):
        self.deliveries.put_nowait((entry, entry.origin.agent, notice.kind, notice.detail, notice.project,
                                    entry.generation, notice))
        entry.dialog_notice = notice

    def probe_next_dialog_locked(self, entry, *, saw_no_dialog=False):
        if entry.dialog_queue:
            # The next prompt may appear after the current frame has closed.
            with suppress(Full):
                self.probe_dialog_locked(entry, replace(entry.dialog_queue[0], possible=True, behind=0,
                                                        saw_no_dialog=saw_no_dialog))
                entry.dialog_queue.pop(0)

    def answer_dialog_locked(self, entry, next_picture, *, interrupted):
        pending, answered = entry.dialog_notice, entry.dialog_request
        if pending and (not pending.detail or answered and pending.detail == answered.detail):
            pending = None  # A companion notice of the answered dialog.
        if next_picture is not None:
            entry.dialog_notice = None
            entry.dialog_picture = next_picture
            entry.dialog_request = entry.dialog_queue.pop(0) if entry.dialog_queue else pending
            self.start_dialog_watch_locked(entry)
            return entry.dialog_request
        queued = entry.dialog_queue.copy()
        self.advance_locked(entry, "resumed")
        if interrupted:
            entry.turn = Turn.UNKNOWN
        entry.dialog_queue.extend(queued)
        if pending:
            # The next request is already looking for its own frame.
            pending.behind = 0
            entry.dialog_notice = pending
        else:
            self.probe_next_dialog_locked(entry)
        return None

    def send_events(self):
        while (job := self.deliveries.get()) is not None:
            control = job[-1]
            if isinstance(control, DialogNotice):
                entry, agent, *_ = job
                args = (entry, agent, control)
                # The hook returns before the CLI draws its dialog. Waiting
                # for that redraw must not hold up reports for other sessions.
                worker = Thread(target=self.send_dialog, args=args, daemon=True)
                try:
                    worker.start()
                    continue
                except RuntimeError:
                    self.send_dialog(*args, probe=False)
                    continue
            try:
                with suppress(OSError, ValueError, RecursionError):
                    self.send_event(*job)
            finally:
                self.deliveries.task_done()
        self.deliveries.task_done()

    def send_event(self, entry, agent, kind, detail, display_project, generation=None):
        receipt = self.notice_receipt(entry, kind, generation) if generation is not None else None
        self.deliver(entry.origin, AGENTS[agent], kind, detail, entry.credentials, proxy=entry.proxy,
                     display_project=display_project, session_id=entry.session_id,
                     **({"receipt": receipt} if receipt else {}))

    def send_dialog(self, entry, agent, notice, *, probe=True):
        from .telegram_control import DIALOG, Picture, Receipt, sample_picture

        try:
            picture = None
            saw_capture = notice.saw_no_dialog
            saw_dialog = False
            deadline = time.monotonic() + 5
            while probe and time.monotonic() < deadline:
                with self.lock:
                    bot = self.bots.get(entry.credentials[0])
                    if entry.dialog_notice is not notice or self.stopped.is_set():
                        return
                    if not bot or not bot.has_entry_locked(entry):
                        break
                    possible = notice.possible
                candidate = Picture.capture(entry)
                saw_capture |= candidate is not None
                if candidate and (candidate.refusal == DIALOG if possible else candidate.dialog):
                    saw_dialog = True
                    picture = sample_picture(entry, candidate, deadline=deadline)
                    if picture and (picture.refusal == DIALOG if possible else picture.dialog):
                        break
                    picture = None
                self.stopped.wait(0.1)
            with self.lock:
                bot = self.bots.get(entry.credentials[0])
                if entry.dialog_notice is not notice or self.stopped.is_set():
                    return
                entry.dialog_notice = None
                if not bot or not bot.has_entry_locked(entry):
                    picture = None
                if notice.possible and saw_capture and not saw_dialog:
                    if entry.dialog_picture is None:
                        self.probe_next_dialog_locked(entry)
                    return
                if picture and (previous := entry.dialog_picture):
                    if previous.same_dialog(picture):
                        if entry.dialog_request is None:
                            entry.dialog_request = notice
                        elif notice.detail and entry.dialog_request.detail:
                            self.hold_dialog_locked(entry, notice)
                        # The watcher must tell a resized frame of this dialog from the next request.
                        entry.dialog_picture = picture
                        return
                    # Answered in the terminal: what waited behind that dialog is no longer known.
                    del entry.dialog_queue[:notice.behind]
                if entry.turn is not Turn.DIALOG and (picture or not notice.possible):
                    self.advance_locked(entry, notice.kind)
                generation = entry.generation
                entry.dialog_picture = picture
                entry.dialog_request = notice if picture else None
                self.start_dialog_watch_locked(entry)
            if picture:
                receipt = Receipt(entry, generation, text=False, picture=picture, kind=notice.kind,
                                  detail=notice.detail, project=notice.project, picture_generation=generation)
                if bot.send_picture(receipt, picture, bot.screen_note(entry, picture, generation),
                                    proxy=entry.proxy):
                    return
            self.send_event(entry, agent, notice.kind, notice.detail, notice.project, generation)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            with self.lock:
                if entry.dialog_notice is notice:
                    entry.dialog_notice = None
            self.deliveries.task_done()

    def notice_receipt(self, entry, kind, generation):
        from .telegram_control import Receipt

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
        entry.clear_dialog()
        if bot := self.bots.get(entry.credentials[0]):
            bot.drop_locked(entry, "The session closed.")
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
            self.deliveries.join()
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
