"""Host registration and outbound notice delivery for agent-box sessions."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
from queue import Full, Queue
import re
import secrets
import socket
import stat
import subprocess
import sys
from threading import Event, Lock, Thread
import time

from . import host_k3s, host_podman, paths, sessions
from .errors import AgentBoxError

ROUTE_ENV = "AGENT_BOX_NOTIFY_ROUTE"
SOCKET_ENV = "AGENT_BOX_NOTIFY_SOCKET"
ROUTE_KEYS = (ROUTE_ENV, SOCKET_ENV)
SOCKET_NAME = "events.sock"
EVENT_LIMIT = 2 * 1024 * 1024
CONTROL_LIMIT = 16 * 1024
TOKEN = re.compile(r"[0-9a-f]{64}")
AGENTS = {"claude": "Claude", "codex": "Codex", "mcode": "MiniMax", "agy": "Antigravity"}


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


@dataclass
class Registration:
    origin: Origin
    credentials: tuple[str, str]
    owner: dict | None


def route_environment(environment):
    token = environment.get(ROUTE_ENV, "")
    path = environment.get(SOCKET_ENV, "")
    if TOKEN.fullmatch(token) and os.path.isabs(path):
        return {ROUTE_ENV: token, SOCKET_ENV: path}
    return {}


def submit(route, agent, kind, detail):
    message = [route[ROUTE_ENV], agent, kind, detail]
    try:
        wire = json.dumps(message, ensure_ascii=False).encode("utf-8", errors="replace")
        if len(wire) >= EVENT_LIMIT:
            wire = json.dumps([*message[:2], "oversized", ""]).encode()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(0.5)
            client.connect(route[SOCKET_ENV])
            client.sendall(wire + b"\n")
            # Acceptance precedes hook exit, even when the provider exits next.
            client.recv(1)
    except (OSError, ValueError):
        pass


def prepare_event_directory():
    from .runtime import host_coordination_lock

    directory = paths.notify_events_root()
    with host_coordination_lock(paths.HOST_LOCK_ROOT / "notify-events.lock", timeout=2):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise AgentBoxError(f"unsafe notification event directory: {directory}")


def control_path(root):
    return root / "notify-control.sock"


def _control(root, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(1)
        client.connect(str(control_path(root)))
        client.sendall(json.dumps(request).encode())
        return client.recv(1) == b"1"


def _register(request):
    from .runtime import host_coordination_lock

    root = paths.HOST_LOCK_ROOT
    with host_coordination_lock(root / "notify-start.lock", timeout=4):
        child = None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                if _control(root, request):
                    return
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
                        env={k: v for k, v in host_podman.local_environment().items()
                             if not k.startswith(("AGENT_BOX_", "LD_", "DYLD_"))},
                    )
            time.sleep(0.025)
        raise AgentBoxError("host notification service did not accept the session")


@contextmanager
def launch(origin, credentials):
    """Hand the pane only its event capability after the host has admitted it."""
    from .runtime import inside_box, warn

    if not credentials or inside_box():
        yield {}
        return
    token = secrets.token_hex(32)
    try:
        prepare_event_directory()
        _register(["register", token, asdict(origin), credentials, host_k3s.identity()])
    except (AgentBoxError, OSError, ValueError):
        warn("Telegram notification service could not start; continuing without notices")
        yield {}
        return
    endpoint = paths.CONTAINER_NOTIFY_EVENTS if origin.container else paths.notify_events_root()
    try:
        yield {ROUTE_ENV: token, SOCKET_ENV: str(endpoint / SOCKET_NAME)}
    finally:
        with suppress(OSError, ValueError):
            _control(paths.HOST_LOCK_ROOT, ["release", token])


def _target_live(origin, cache):
    root = Path(origin.host_root) if origin.host_root else None
    key = (origin.container, root, origin.desktop, origin.executable)
    if key not in cache:
        try:
            cache[key] = sessions.tmux_sessions(
                origin.container or None, host_root=root, desktop=origin.desktop,
                executable=origin.executable, local=True,
            )
        except AgentBoxError:
            cache[key] = ()
            if origin.container and origin.executable:
                # A paused container still owns its detached sessions.
                with suppress(OSError, subprocess.SubprocessError):
                    result = subprocess.run(
                        [origin.executable, "--remote=false", "inspect", "--format", "{{.State.Status}}", origin.container],
                        capture_output=True, timeout=2,
                    )
                    if result.returncode == 0 and result.stdout.strip() in (b"paused", b"pausing"):
                        cache[key] = None
    return cache[key] is None or origin.target in cache[key]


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

    def receive_events(self, listener):
        from .notify import NOTICE_KINDS

        while not self.stopped.is_set():
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            with peer, suppress(OSError, ValueError, RecursionError, Full):
                event = _read_event(peer)
                if not (isinstance(event, list) and len(event) == 4 and all(isinstance(item, str) for item in event)):
                    continue
                token, agent, kind, detail = event
                if agent not in AGENTS or kind not in NOTICE_KINDS:
                    continue
                with self.lock:
                    entry = self.registrations.get(token)
                    if entry:
                        self.deliveries.put_nowait((entry, agent, kind, detail))
                if entry:
                    peer.sendall(b"1")

    def send_events(self):
        while True:
            job = self.deliveries.get()
            if job is None:
                return
            entry, agent, kind, detail = job
            # A nested CLI can report through its parent route. The reporter label
            # is event content. The registered origin remains the outer session.
            try:
                with suppress(OSError, ValueError, RecursionError):
                    self.deliver(entry.origin, AGENTS[agent], kind, detail, entry.credentials)
            finally:
                self.deliveries.task_done()

    def retire_closed(self):
        while not self.stopped.wait(1):
            with self.lock:
                registrations = list(self.registrations.items())
            cache = {}
            for token, entry in registrations:
                if entry.owner and host_k3s.alive(entry.owner):
                    continue
                if entry.origin.target and _target_live(entry.origin, cache):
                    continue
                with self.lock:
                    if self.registrations.get(token) is entry:
                        self.registrations.pop(token)

    def handle_control(self, peer):
        peer.settimeout(0.25)
        action, token, *args = json.loads(peer.recv(CONTROL_LIMIT))
        if not TOKEN.fullmatch(token):
            return
        with self.lock:
            if action == "register":
                origin_data, credentials, owner = args
                origin = Origin(**origin_data)
                self.registrations[token] = Registration(origin, tuple(credentials), owner)
            elif action == "release" and not args:
                entry = self.registrations.get(token)
                if entry and entry.origin.target:
                    entry.owner = None
                else:
                    self.registrations.pop(token, None)
            else:
                return
        peer.sendall(b"1")

    def serve(self, control, events):
        receiver = Thread(target=self.receive_events, args=(events,), daemon=True)
        sender = Thread(target=self.send_events, daemon=True)
        reaper = Thread(target=self.retire_closed, daemon=True)
        receiver.start()
        sender.start()
        reaper.start()
        idle_since = time.monotonic()
        try:
            while True:
                try:
                    peer, _ = control.accept()
                except TimeoutError:
                    pass
                else:
                    with peer, suppress(OSError, ValueError, TypeError, RecursionError):
                        self.handle_control(peer)
                with self.lock:
                    if self.registrations or self.deliveries.unfinished_tasks:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= 1:
                        return
        finally:
            self.stopped.set()
            receiver.join()
            self.deliveries.put(None)
            sender.join()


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
