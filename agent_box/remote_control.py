"""Opt-in session supervision; unsupported launches retain the native CLI."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from threading import Event, Thread
from pathlib import Path

from .errors import AgentBoxError
from . import agy, agy_bridge, host_k3s
from .external_config import toml_string
from .paths import CODEX_REMOTE_LOCK, SESSION_TEMP_ROOT, expand_user, state_roots

START_TIMEOUT = 10
CONNECT_TIMEOUT = 30
INITIAL_CONNECT_WAIT = 0.5
INITIAL_POLL_INTERVAL = 0.1
CONVERSATION_POLL_INTERVAL = 1.0
CONNECT_HELP = ("check network/VPN access to ChatGPT or disable Remote Control on the native Codex daemon "
                "(codex app-server daemon disable-remote-control)")
RPC_TIMEOUT_MESSAGE = "Codex app-server did not answer in time"
PAIRING_HELP = ("run agent-box --remote-control codex (or agent-box --host --remote-control codex) "
                "to wait for a pairing code")
HANDOFF_HELP = "For workflow handoff writes with checkout --add-dir grants, launch with --no-remote-control."
MAX_REPLY = 8 * 1024 * 1024
TURN_TIMEOUT = 3
TURN_UNCONFIRMED = 3  # Internal command exit status when a write may have run.


class Unavailable(Exception):
    """A public, static reason to keep the original local launch."""


class RpcRejected(Unavailable):
    """A server rejection is distinguishable from a lost reply."""

    def __init__(self, error: dict):
        super().__init__("installed Codex does not support the required app-server request")
        self.code = error.get("code")
        self.message = error["message"]


class Interrupted(BaseException):
    def __init__(self, signum: int):
        self.signum = signum


def notice(reason: str) -> None:
    print(f"agent-box: automatic Remote Control skipped: {reason}; using the ordinary launch", file=sys.stderr)


def options(command: list[str]) -> tuple[list[str], list[str]]:
    args = command[1:]
    boundary = args.index("--") if "--" in args else len(args)
    return args[:boundary], args[boundary:]


def claude_command(command: list[str]) -> list[str]:
    """Leave settings and variadic integration arguments in the native parser."""
    args, tail = options(command)
    if any(arg.split("=", 1)[0] in {"--remote-control", "--rc"} for arg in args):
        return command
    if any(arg.split("=", 1)[0] in {"--resume", "-r", "--continue", "-c", "--fork-session"} for arg in args):
        raise Unavailable("resumed Claude sessions retain native Remote Control behavior")
    if any(arg.split("=", 1)[0] == "--settings" for arg in args):
        raise Unavailable("explicit Claude settings retain native launch behavior")
    if (os.environ.get("ANTHROPIC_BASE_URL", "").rstrip("/") not in {"", "https://api.anthropic.com"}
            or any(os.environ.get(key) for key in (
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"))):
        raise Unavailable("Claude endpoint/authentication is not eligible")
    # The trailing optional-name flag cannot consume the user's prompt, and it
    # terminates native variadic options without reordering their contents.
    return [command[0], *args, "--remote-control", *tail]


def claude_preflight(executable: str) -> None:
    env = host_k3s.probe_environment()
    help_result = subprocess.run([executable, "--help"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=5, env=env)
    if help_result.returncode or b"--remote-control" not in help_result.stdout:
        raise Unavailable("installed Claude does not advertise --remote-control")
    result = subprocess.run([executable, "auth", "status", "--json"], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=5, env=env)
    account = json.loads(result.stdout)
    if (result.returncode or not isinstance(account, dict) or not account.get("loggedIn")
            or account.get("authMethod") != "claude.ai" or account.get("apiProvider") != "firstParty"):
        raise Unavailable("Claude Remote Control requires first-party claude.ai login")


def agy_command(command: list[str]) -> list[str]:
    prefix, provider = agy_bridge.split_command(command)
    args, tail = options(provider)
    flags = {name for name, _ in agy.native_options(args)}
    if "remote-control" in flags:
        return command
    if flags & {"conversation", "resume", "r", "continue", "c", "remote-agent", "settings"}:
        raise Unavailable("Antigravity resume, remote agents and explicit settings use native launch behavior")
    if agy.api_key_billing():
        raise Unavailable("Antigravity Remote Control requires Google OAuth")
    return [*prefix, provider[0], *args, "--remote-control", *tail]


def agy_preflight(executable: str) -> None:
    env = host_k3s.probe_environment()
    # Antigravity 1.5.30 writes help to stderr.
    help_result = subprocess.run([executable, "--help"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                 stderr=subprocess.STDOUT, timeout=5, env=env)
    if help_result.returncode or b"--remote-control" not in help_result.stdout:
        raise Unavailable("installed Antigravity does not advertise --remote-control")
    result = subprocess.run([executable, "login", "--status"], stdout=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, env=env)
    if result.returncode:
        raise Unavailable("Antigravity Remote Control requires agy login")


def _run_agy(command, *, automatic_remote):
    from .clipboard import TerminalProxy
    from .herdr import ROOT_PID_ENV
    from .notify import AgyStatusWatcher, event_granted
    from .sessions import shell_status

    if automatic_remote:
        try:
            candidate = agy_command(command)
            if candidate != command:
                agy_preflight(agy_bridge.split_command(command)[1][0])
            command = candidate
        except (Unavailable, AgentBoxError, OSError, subprocess.TimeoutExpired) as exc:
            notice(str(exc) if isinstance(exc, Unavailable) else "Antigravity capability check failed")
    if os.environ.get(ROOT_PID_ENV) == str(os.getpid()):
        # The Herdr PTY already relays status and owns the native hook PID.
        host_k3s.register_provider(command)
        os.execvp(command[0], command)
    granted = event_granted(os.environ)
    if not (granted and sys.stdin.isatty() and sys.stdout.isatty()):
        return shell_status(wait_for_client(command))

    if host_k3s.CHILD_ENV in os.environ:
        # The actual PTY child must retain any host cluster reservation.
        from .runtime import helper
        command = [*helper(False), "_session", "agy", "--provider", *command]
    proxy = TerminalProxy("", output_filter=AgyStatusWatcher().feed)
    try:
        proxy.start(command, env=os.environ | {"TERM_PROGRAM": "ghostty"})
        return shell_status(proxy.wait())
    finally:
        proxy.close()


def reconcile_native_daemon(codex_home: Path) -> list[str]:
    """Release the shared Remote Control slot before private sessions enroll."""
    executable = shutil.which("codex")
    if executable is None:
        return []
    try:
        # A file, not a pipe: a daemon that inherited it could hold a pipe open.
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen([executable, "app-server", "daemon", "disable-remote-control"],
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                       start_new_session=True,
                                       env={**host_k3s.probe_environment(), "CODEX_HOME": str(codex_home)})
            try:
                returncode = process.wait(timeout=10)
            finally:
                stop(process, group=True)
            output.seek(0)
            reply = output.read(65536)
    except (OSError, subprocess.TimeoutExpired):
        pass
    else:
        if returncode == 0:
            try:
                status = json.loads(reply).get("status")
            except (ValueError, AttributeError):
                status = None
            if status == "alreadyDisabled":
                return []
            return ["disabled native Codex daemon Remote Control "
                    "(re-enable outside agent-box with: codex app-server daemon enable-remote-control)"]
    return ["warning: could not disable native Codex daemon Remote Control. "
            "If Remote Control conflicts, run codex app-server daemon disable-remote-control"]


def codex_commands(command: list[str]) -> tuple[list[str], list[str], Path]:
    """Give server-owned integrations every -c; preserve native flag precedence."""
    args, tail = options(command)
    client, config, typed = [], [], []
    cwd = Path.cwd()
    takes_value = {"-c", "--config", "-m", "--model", "-C", "--cd", "-s", "--sandbox",
                   "-a", "--ask-for-approval", "-i", "--image", "--enable", "--disable"}
    switches = {"--search", "--full-auto", "--dangerously-bypass-approvals-and-sandbox",
                "--no-alt-screen"}
    incompatible = {"-p", "--profile", "--remote", "--remote-auth-token-env", "--oss",
                    "--local-provider", "--worktree", "-w", "--add-dir"}
    index = 0
    while index < len(args):
        arg = args[index]
        key, equal, value = arg.partition("=")
        if key in incompatible or any(arg.startswith(short) and arg != short for short in ("-p", "-w")):
            raise Unavailable("this Codex profile/provider/remote/workspace option needs the native launcher")
        if not arg.startswith("-"):
            if arg in {"resume", "fork"}:
                raise Unavailable("resumed/forked Codex sessions retain native launch behavior")
            client.append(arg)
            index += 1
            continue
        if key not in takes_value and key not in switches:
            raise Unavailable("a Codex option is not supported by the Remote Control launcher")
        consumed = [arg]
        if key in takes_value and not equal:
            index += 1
            if index == len(args):
                raise Unavailable("incomplete Codex option")
            value = args[index]
            consumed.append(value)
        if key in {"-C", "--cd"}:
            cwd = expand_user(value)
            if not cwd.is_absolute():
                cwd = Path.cwd() / cwd
        else:
            # Remote thread/start sends TUI permissions over server defaults.
            # Dropping these flags would silently change new-thread permissions.
            client.extend(consumed)
        if key in {"-c", "--config"}:
            config += ["-c", value]
        elif key in {"--enable", "--disable"}:
            config += ["-c", f"features.{toml_string(value)}={'true' if key == '--enable' else 'false'}"]
        elif key in {"-m", "--model", "-s", "--sandbox", "-a", "--ask-for-approval"}:
            setting = {"-m": "model", "--model": "model", "-s": "sandbox_mode", "--sandbox": "sandbox_mode",
                       "-a": "approval_policy", "--ask-for-approval": "approval_policy"}[key]
            typed += ["-c", f"{setting}={toml_string(value)}"]
        elif key == "--dangerously-bypass-approvals-and-sandbox":
            typed += ["-c", 'sandbox_mode="danger-full-access"', "-c", 'approval_policy="never"']
        elif key == "--full-auto":
            typed += ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="on-request"']
        elif key == "--search":
            typed += ["-c", 'web_search="live"']
        index += 1
    if not cwd.is_dir():
        raise Unavailable("Codex working directory is unavailable")
    return [command[0], *config, *typed, "app-server"], [command[0], *client, "--cd", str(cwd), *tail], cwd


@contextlib.contextmanager
def codex_slot():
    """Never unlink a flock inode: another box may already have it open."""
    fd = os.open(CODEX_REMOTE_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise Unavailable("Codex Remote Control lock is not an owned regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Unavailable("another agent-box Codex Remote Control session is active") from None
        yield fd
    finally:
        os.close(fd)


def stop(process: subprocess.Popen, *, group: bool = False) -> None:
    try:
        if group:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
        if process.poll() is None:
            process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if not group:
            process.kill()
    finally:
        # npm's launcher can die before its Rust child. Group cleanup requires
        # a private session so signals stay away from the TUI and other daemons.
        if group:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if process.poll() is None:
            process.wait()


def reply_time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Unavailable(RPC_TIMEOUT_MESSAGE)
    return remaining


class Rpc:
    """Bounded JSON-line requests over the provider's local transport."""
    def __init__(self, reader, write):
        self.reader, self.write = reader, write
        self.buffer = b""
        self.sequence = 0

    def call(self, method: str, params: dict, *, timeout: float | None = None,
             on_message: Callable[[dict], None] | None = None) -> dict:
        deadline = time.monotonic() + (START_TIMEOUT if timeout is None else timeout)
        self.sequence += 1
        request = json.dumps({"id": self.sequence, "method": method, "params": params}) + "\n"
        try:
            self.write(request.encode(), deadline)
            while True:
                reply = self.read_message(deadline)
                if not isinstance(reply, dict):
                    raise Unavailable("Codex app-server returned an invalid message")
                # Server requests have an independent ID space, even during thread/resume.
                if "method" in reply or reply.get("id") != self.sequence:
                    if on_message is not None:
                        on_message(reply)
                    reply_time_left(deadline)
                    continue
                if "error" in reply:
                    error = reply["error"]
                    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
                        raise Unavailable("Codex app-server returned an invalid error")
                    raise RpcRejected(error)
                if not isinstance(reply.get("result"), dict):
                    raise Unavailable("Codex app-server returned an invalid result")
                return reply["result"]
        except TimeoutError:
            raise Unavailable(RPC_TIMEOUT_MESSAGE) from None

    def read_message(self, deadline: float) -> dict:
        while b"\n" not in self.buffer:
            if not select.select([self.reader], [], [], reply_time_left(deadline))[0]:
                raise Unavailable(RPC_TIMEOUT_MESSAGE)
            chunk = os.read(self.reader.fileno(), 65536)
            if not chunk:
                raise Unavailable("Codex app-server closed its connection")
            self.buffer += chunk
            if len(self.buffer) > MAX_REPLY:
                raise Unavailable("Codex app-server reply exceeded the local limit")
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def initialize(self, *, timeout: float = START_TIMEOUT) -> None:
        deadline = time.monotonic() + timeout
        self.call("initialize", {"clientInfo": {"name": "agent_box", "version": "1"},
                                 "capabilities": {"experimentalApi": True}}, timeout=timeout)
        self.write(b'{"method":"initialized","params":{}}\n', deadline)


class UnixRpc(Rpc):
    """Codex Unix sockets carry WebSocket frames, unlike its stdio transport."""
    def __init__(self, connection: socket.socket, *, deadline: float):
        super().__init__(connection, self.send_text)
        key = base64.b64encode(os.urandom(16)).decode()
        connection.settimeout(reply_time_left(deadline))
        connection.sendall((f"GET /rpc HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                            f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                            f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
        header = b""
        while b"\r\n\r\n" not in header:
            header += self.read_exact(1, deadline)
            if len(header) > 8192:
                raise Unavailable("Codex WebSocket handshake exceeded the local limit")
        lines = header.decode("ascii").split("\r\n")
        headers = dict(line.lower().split(":", 1) for line in lines[1:] if ":" in line)
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        # Header names are case insensitive; the accept value is not.
        accept = next((line.split(":", 1)[1].strip() for line in lines[1:]
                       if line.lower().startswith("sec-websocket-accept:")), "")
        if (not lines[0].startswith("HTTP/1.1 101 ") or accept != expected
                or headers.get("upgrade", "").strip() != "websocket"):
            raise Unavailable("Codex app-server WebSocket handshake failed")

    def read_exact(self, size: int, deadline: float) -> bytes:
        data = b""
        while len(data) < size:
            self.reader.settimeout(reply_time_left(deadline))
            chunk = self.reader.recv(size - len(data))
            if not chunk:
                raise Unavailable("Codex app-server closed its connection")
            data += chunk
        return data

    def send_frame(self, data: bytes, opcode: int) -> None:
        mask = os.urandom(4)
        size = len(data)
        length = bytes([size | 128]) if size < 126 else (
            bytes([126 | 128]) + size.to_bytes(2, "big") if size < 65536 else
            bytes([127 | 128]) + size.to_bytes(8, "big"))
        self.reader.sendall(bytes([128 | opcode]) + length + mask
                            + bytes(byte ^ mask[index % 4] for index, byte in enumerate(data)))

    def send_text(self, data: bytes, deadline: float) -> None:
        self.reader.settimeout(reply_time_left(deadline))
        self.send_frame(data, 1)

    def read_message(self, deadline: float) -> dict:
        message = bytearray()
        started = False
        while True:
            first, second = self.read_exact(2, deadline)
            opcode, size = first & 15, second & 127
            if first & 112 or second & 128:
                raise Unavailable("unsupported Codex WebSocket frame")
            if size in (126, 127):
                size = int.from_bytes(self.read_exact(2 if size == 126 else 8, deadline), "big")
            if size + len(message) > MAX_REPLY:
                raise Unavailable("Codex app-server reply exceeded the local limit")
            payload = self.read_exact(size, deadline)
            if opcode in (9, 10):
                if size > 125 or not first & 128:
                    raise Unavailable("invalid Codex WebSocket control frame")
                if opcode == 9:
                    self.reader.settimeout(reply_time_left(deadline))
                    self.send_frame(payload, 10)
                if not started:
                    return {}
                continue
            if opcode not in (0, 1) or (opcode == 0) != started:
                raise Unavailable("Codex app-server closed or changed its WebSocket protocol")
            started = True
            message.extend(payload)
            if first & 128:
                return json.loads(message)


def connect_unix_rpc(connection: socket.socket, endpoint: Path, deadline: float) -> UnixRpc:
    connection.settimeout(reply_time_left(deadline))
    connection.connect(str(endpoint))
    rpc = UnixRpc(connection, deadline=deadline)
    rpc.initialize(timeout=reply_time_left(deadline))
    return rpc


def _conversation(rpc: UnixRpc, deadline: float, *, on_message=None) -> tuple[str, dict] | None:
    loaded = rpc.call("thread/loaded/list", {}, timeout=reply_time_left(deadline), on_message=on_message)
    threads = loaded.get("data")
    if (not isinstance(threads, list) or not 0 < len(threads) <= 8 or loaded.get("nextCursor") is not None
            or not all(isinstance(item, str) and item for item in threads)):
        return None
    # After its first turn Codex keeps an ephemeral title thread loaded beside the conversation.
    conversations = []
    for item in threads:
        try:
            thread = rpc.call("thread/read", {"threadId": item}, timeout=reply_time_left(deadline),
                              on_message=on_message).get("thread")
        except RpcRejected:
            # The TUI can unload a thread between list and read.
            return None
        if not isinstance(thread, dict) or thread.get("id", item) != item:
            return None
        if thread.get("ephemeral") is not True and thread.get("threadSource") in (None, "user"):
            conversations.append((item, thread))
    return conversations[0] if len(conversations) == 1 else None


def codex_turn(endpoint: Path, text: str) -> str | None:
    """Send only to the single loaded user conversation, pinning any active turn."""
    deadline = time.monotonic() + TURN_TIMEOUT
    writing, thread_id = False, None
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            rpc = connect_unix_rpc(connection, endpoint, deadline)
            for turn_ended in (False, True):
                conversation = _conversation(rpc, deadline)
                if conversation is None:
                    return "unavailable"
                identifier, thread = conversation
                if thread_id is not None and thread_id != identifier:
                    return "unavailable"
                thread_id = identifier
                status = thread.get("status")
                if not isinstance(status, dict) or not isinstance(flags := status.get("activeFlags", []), list):
                    return "unavailable"
                if "waitingOnApproval" in flags or "waitingOnUserInput" in flags:
                    return "dialog"
                if flags:
                    return "unavailable"

                target = {"threadId": identifier}
                params = {**target, "input": [{"type": "text", "text": text}]}
                if status.get("type") == "idle":
                    timeout = reply_time_left(deadline)
                    writing = True
                    result = rpc.call("turn/start", params, timeout=timeout).get("turn")
                    return "sent" if isinstance(result, dict) and result.get("id") else None
                if turn_ended or status.get("type") != "active":
                    return "unavailable"

                turns = rpc.call("thread/turns/list", {**target, "limit": 1, "itemsView": "notLoaded"},
                                 timeout=reply_time_left(deadline)).get("data")
                if not isinstance(turns, list) or len(turns) != 1 or not isinstance(turns[0], dict):
                    return "unavailable"
                active = turns[0]
                turn_id = active.get("id")
                if active.get("status") != "inProgress":
                    continue  # It ended after the read above.
                if not isinstance(turn_id, str) or not turn_id:
                    return "unavailable"
                timeout = reply_time_left(deadline)
                writing = True
                try:
                    result = rpc.call("turn/steer", {**params, "expectedTurnId": turn_id}, timeout=timeout)
                except RpcRejected as error:
                    if error.code != -32600 or not (error.message == "no active turn to steer"
                                                   or error.message.startswith("expected active turn id ")):
                        raise
                    # A definite rejection can race the end of a turn. Retry
                    # only if the same conversation now reports idle.
                    writing = False
                else:
                    return "sent" if result.get("turnId") == turn_id else None
    except RpcRejected:
        return "unavailable"
    except (Unavailable, OSError, ValueError, RecursionError):
        return None if writing else "unavailable"


def _file_paths(changes):
    if not isinstance(changes, list):
        return []
    return [change["path"] for change in changes if isinstance(change, dict)
            and isinstance(change.get("path"), str)]


def _approval_detail(method, params, files):
    if method == "item/commandExecution/requestApproval":
        command = params.get("command")
        if not isinstance(command, str) or not command.strip():
            return ""
        detail = "Command " + json.dumps(command, ensure_ascii=False)
        cwd = params.get("cwd")
        if isinstance(cwd, str) and cwd:
            detail += "\nIn " + json.dumps(cwd, ensure_ascii=False)
    elif method == "item/fileChange/requestApproval":
        names = _file_paths(params.get("changes")) or files
        detail = "File changes"
        if names:
            detail += " " + json.dumps(names, ensure_ascii=False)
        elif isinstance(params.get("grantRoot"), str):
            detail += " under " + json.dumps(params["grantRoot"], ensure_ascii=False)
        else:
            detail += " (tap Screen for paths)"
    else:
        return ""
    reason = params.get("reason")
    if isinstance(reason, str) and reason.strip():
        detail += "\n" + reason.strip()
    return detail


def _watch_approvals(rpc: UnixRpc, route, thread_id: str, deadline: float, stopped: Event):
    from . import notify_service
    from .notify import NOTICE_DETAIL_LIMIT, questions_detail

    pending = {}
    files = {}

    def retire(keys):
        for key in keys:
            del pending[key]
        if keys and not pending:
            notify_service.submit(route, "codex", "resumed", "")

    def receive(message):
        method, params = message.get("method"), message.get("params")
        if not isinstance(params, dict) or params.get("threadId") != thread_id:
            return
        turn, item = params.get("turnId"), params.get("itemId")
        if method == "item/started":
            data = params.get("item")
            if (isinstance(data, dict) and data.get("type") == "fileChange"
                    and isinstance(data.get("id"), str) and isinstance(turn, str)):
                files[turn, data["id"]] = _file_paths(data.get("changes"))
            return
        if method == "item/completed":
            data = params.get("item")
            if isinstance(data, dict):
                item = data.get("id")
            if isinstance(turn, str) and isinstance(item, str):
                files.pop((turn, item), None)
            resolved = [key for key, (request_turn, request_item, _) in pending.items()
                        if request_item == item and turn in (None, request_turn)]
        elif method == "turn/completed":
            data = params.get("turn")
            if isinstance(data, dict):
                turn = data.get("id")
            for key in list(files):
                if key[0] == turn:
                    del files[key]
            resolved = [key for key, (request_turn, _, _) in pending.items() if request_turn == turn]
        elif method == "serverRequest/resolved":
            resolved = [key for key in pending if key == params.get("requestId")]
        elif method == "thread/status/changed":
            status = params.get("status")
            if not isinstance(status, dict):
                return
            flags = status.get("activeFlags", [])
            if not isinstance(flags, list):
                return
            resolved = [key for key, (_, _, flag) in pending.items() if flag not in flags]
        else:
            key = message.get("id")
            if type(key) not in (int, str) or key in pending or not isinstance(method, str):
                return
            if method.endswith("/requestApproval"):
                kind, flag = "terminal-permission", "waitingOnApproval"
                paths = files.get((turn, item)) if isinstance(turn, str) and isinstance(item, str) else None
                detail = _approval_detail(method, params, paths)
            elif method in ("item/tool/requestUserInput", "mcpServer/elicitation/request"):
                flag = "waitingOnUserInput"
                if method == "item/tool/requestUserInput":
                    kind, detail = "terminal-question", questions_detail(params)
                else:
                    kind, detail = "terminal-input", params.get("message")
            else:
                return
            # The terminal owns the answer. Track requests only to deduplicate
            # notices and observe when the thread has resumed.
            pending[key] = (turn, item, flag)
            notify_service.submit(route, "codex", kind, detail[:NOTICE_DETAIL_LIMIT] if isinstance(detail, str) else "")
            return
        retire(resolved)

    try:
        # Discovery and resume share the subscription socket. Preserve intervening
        # requests and local resolutions without nesting RPCs in a reply handler.
        messages = []
        rpc.call("thread/resume", {"threadId": thread_id, "excludeTurns": True},
                 timeout=reply_time_left(deadline), on_message=messages.append)
        recheck = time.monotonic() + CONVERSATION_POLL_INTERVAL
        while not stopped.is_set():
            timeout = max(0, recheck - time.monotonic())
            if not messages and select.select([rpc.reader], [], [], timeout)[0]:
                message = rpc.read_message(time.monotonic() + START_TIMEOUT)
                if not isinstance(message, dict):
                    raise Unavailable("Codex app-server returned an invalid message")
                messages.append(message)
            if (time.monotonic() >= recheck
                    or any("id" in msg or msg.get("method") == "thread/started" for msg in messages)):
                current = _conversation(rpc, time.monotonic() + START_TIMEOUT, on_message=messages.append)
                if not current or current[0] != thread_id:
                    return
                recheck = time.monotonic() + CONVERSATION_POLL_INTERVAL
            for message in messages:
                receive(message)
            messages.clear()
    finally:
        retire(list(pending))


def _subscribe_approvals(route, endpoint: Path, process: subprocess.Popen, stopped: Event):
    startup = time.monotonic() + CONNECT_TIMEOUT
    backoff = 1
    while not stopped.is_set() and process.poll() is None:
        try:
            # Disconnect on a switch so our subscription cannot keep the old thread loaded.
            with socket.socket(socket.AF_UNIX) as connection:
                rpc = connect_unix_rpc(connection, endpoint, time.monotonic() + START_TIMEOUT)
                while not (conversation := _conversation(rpc, time.monotonic() + START_TIMEOUT)):
                    interval = INITIAL_POLL_INTERVAL if time.monotonic() < startup else CONVERSATION_POLL_INTERVAL
                    if stopped.wait(interval) or process.poll() is not None:
                        return
                _watch_approvals(rpc, route, conversation[0], time.monotonic() + START_TIMEOUT, stopped)
                backoff = 1
        except (Unavailable, OSError):
            if process.poll() is not None or stopped.wait(backoff):
                return
            backoff = min(backoff * 2, 30)
        except (ValueError, RecursionError, RuntimeError):
            return


def preflight(server: list[str], cwd: Path) -> None:
    """Ask Codex for effective layered config/auth without enrolling in RC."""
    env = dict(os.environ, CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED="1")
    process = host_k3s.popen([*server, "--stdio"], cwd=cwd, env=env,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        def write(data, _deadline):
            process.stdin.write(data)
            process.stdin.flush()
        rpc = Rpc(process.stdout, write)
        rpc.initialize()
        config = rpc.call("config/read", {"includeLayers": False})["config"]
        if not isinstance(config, dict):
            raise Unavailable("Codex app-server returned invalid configuration")
        if config.get("model_provider", "openai") not in (None, "openai"):
            raise Unavailable("custom Codex providers run without automatic Remote Control")
        providers = config.get("model_providers") or {}
        if not isinstance(providers, dict):
            raise Unavailable("Codex app-server returned invalid provider configuration")
        openai = providers.get("openai") or {}
        if not isinstance(openai, dict):
            raise Unavailable("Codex app-server returned invalid provider configuration")
        if openai.get("base_url") or os.environ.get("OPENAI_BASE_URL"):
            raise Unavailable("custom Codex endpoints run without automatic Remote Control")
        account = rpc.call("account/read", {"refreshToken": False}).get("account")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            raise Unavailable("Codex Remote Control requires ChatGPT login")
    finally:
        stop(process, group=True)
        process.stdin.close()
        process.stdout.close()


def wait_for_client(command: list[str], server: subprocess.Popen | None = None, *, env=None,
                    on_client_start: Callable[[], None] | None = None) -> int:
    # Only the foreground client owns Ctrl-C; startup remains cancellable.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    process = None
    try:
        if server is not None and server.poll() is not None:
            raise Unavailable("Codex Remote Control server exited before the terminal started")
        process = host_k3s.popen(command, env=env)
        if on_client_start is not None:
            on_client_start()
        if server is None:
            return process.wait()
        while process.poll() is None:
            if server is not None and server.poll() is not None:
                print("agent-box: Codex app-server stopped; ending its terminal session", file=sys.stderr)
                return 1
            try:
                return process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        return process.returncode
    finally:
        try:
            if process is not None:
                stop(process)
        finally:
            signal.signal(signal.SIGINT, previous)


def connected_status(rpc: Rpc, *, timeout=CONNECT_TIMEOUT, deadline: float | None = None,
                     interval=0.5, raise_on_timeout=True, stop_event: Event | None = None) -> dict | None:
    """Enrollment retries can recover from errored; pairing needs a live transport."""
    if deadline is None:
        deadline = time.monotonic() + timeout
    announced = False
    while (remaining := deadline - time.monotonic()) > 0:
        if stop_event is not None and stop_event.is_set():
            return None
        try:
            status = rpc.call("remoteControl/status/read", {}, timeout=remaining)
        except Unavailable as exc:
            if str(exc) != RPC_TIMEOUT_MESSAGE:
                raise
            break
        if status.get("status") == "connected":
            return status
        if status.get("status") not in ("connecting", "errored"):
            raise Unavailable("Codex Remote Control is unavailable for this account/configuration")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if raise_on_timeout and not announced:
            print("agent-box: waiting for Codex Remote Control to connect", file=sys.stderr)
            announced = True
        delay = min(interval, remaining)
        if stop_event is None:
            time.sleep(delay)
        elif stop_event.wait(delay):
            return None
    if raise_on_timeout:
        raise Unavailable(f"Codex Remote Control did not connect; phone access is unavailable; {CONNECT_HELP}. "
                          "Retry in a new session.")
    return None


def paired_client(rpc: Rpc, status: dict, *, deadline: float | None = None) -> bool | None:
    environment = status.get("environmentId")
    if not isinstance(environment, str) or not environment:
        return None
    try:
        timeout = reply_time_left(deadline) if deadline is not None else None
        clients = rpc.call("remoteControl/client/list", {"environmentId": environment, "limit": 1},
                           timeout=timeout).get("data")
    except Unavailable as exc:
        if str(exc) == RPC_TIMEOUT_MESSAGE:
            raise
        return None
    if not isinstance(clients, list):
        return None
    return any(isinstance(client, dict) and isinstance(client.get("clientId"), str)
               and bool(client["clientId"]) for client in clients)


def pairing_notice(rpc: Rpc, status: dict, *, deadline: float | None = None) -> bool:
    try:
        paired = paired_client(rpc, status, deadline=deadline)
    except Unavailable as exc:
        if deadline is not None and str(exc) == RPC_TIMEOUT_MESSAGE:
            # Keep the session available to a phone that may already be paired.
            return False
        raise
    if paired is True:
        print("agent-box: Codex Remote Control has a paired device; open this conversation in the app", file=sys.stderr)
        return True
    timeout = reply_time_left(deadline) if deadline is not None else None
    pairing = rpc.call("remoteControl/pairing/start", {"manualCode": True}, timeout=timeout)
    code = pairing.get("manualPairingCode")
    if not isinstance(code, str) or not code or len(code) > 256 or not code.isprintable():
        raise Unavailable("Codex did not provide a manual pairing code")
    print("\n--- Codex Remote Control ---\n"
          f"Pairing code: {code}\n"
          "Use this code in the app if this device needs pairing.\n"
          "Keep this session running while pairing.\n"
          "----------------------------\n", file=sys.stderr)
    return True


def wait_for_connecting_client(client: list[str], server: subprocess.Popen, endpoint: Path,
                               deadline: float, *, checkout_grants: bool,
                               on_client_start: Callable[[], None]) -> int:
    """Keep the private server under the live TUI while phone access catches up."""
    stop_event = Event()
    timeout_notice = ("Codex Remote Control connection could not be confirmed within the retry window. "
                      f"Phone access may be unavailable. To retry, {CONNECT_HELP}.")
    if checkout_grants:
        timeout_notice += f" {HANDOFF_HELP}"
    notice_after_exit = None

    with socket.socket(socket.AF_UNIX) as connection:
        def monitor_connection() -> None:
            nonlocal notice_after_exit
            try:
                if time.monotonic() >= deadline:
                    notice_after_exit = timeout_notice
                    return
                rpc = connect_unix_rpc(connection, endpoint, deadline)
                status = connected_status(rpc, deadline=deadline, raise_on_timeout=False, stop_event=stop_event)
                if status is None:
                    if not stop_event.is_set():
                        notice_after_exit = timeout_notice
                    return
                if stop_event.is_set():
                    return
                try:
                    paired = paired_client(rpc, status)
                except Unavailable:
                    paired = None
                if paired is False:
                    notice_after_exit = ("Codex Remote Control connected during this session, but no paired device "
                                         f"was registered. To pair this device, {PAIRING_HELP}.")
                elif paired is None:
                    notice_after_exit = ("Codex Remote Control connected during this session, but paired device status "
                                         f"could not be confirmed. If this device still needs pairing, {PAIRING_HELP}.")
            except Unavailable as exc:
                if not stop_event.is_set():
                    notice_after_exit = timeout_notice if str(exc) == RPC_TIMEOUT_MESSAGE else str(exc)
            except TimeoutError:
                if not stop_event.is_set():
                    notice_after_exit = timeout_notice
            except (OSError, ValueError, KeyError):
                if not stop_event.is_set():
                    notice_after_exit = "Could not check Codex Remote Control. Phone access is unconfirmed."

        monitor = Thread(target=monitor_connection, daemon=True)
        try:
            try:
                monitor.start()
            except RuntimeError:
                raise Unavailable("could not start Codex Remote Control monitor") from None
            print("agent-box: Codex Remote Control setup is still in progress. Starting Codex now "
                  f"(an already paired device will attach if it connects; to pair a new device, {PAIRING_HELP})",
                  file=sys.stderr)
            if checkout_grants:
                print(f"agent-box: {HANDOFF_HELP}", file=sys.stderr)
            result = wait_for_client(client, server, on_client_start=on_client_start)
        finally:
            stop_event.set()
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()
            if monitor.ident is not None:
                monitor.join(timeout=2)
    if result >= 0 and server.poll() is None and notice_after_exit:
        print(f"agent-box: {notice_after_exit}", file=sys.stderr)
    return result


def report_endpoint(endpoint):
    """Tell the notification service where this session's own client takes input."""
    from . import notify_service

    route = notify_service.route_environment(os.environ)
    if (route and not route[notify_service.ROUTE_ENV].endswith(notify_service.INHERITED_ROUTE_SUFFIX)
            and notify_service.submit(route, "codex", notify_service.CODEX_ENDPOINT, endpoint)):
        return route
    return None


def run_codex(command: list[str], fallback_roots=(), *, no_daemon_fallback=False, wait_for_connection: bool = False) -> int:
    client_started = False
    stopped = Event()
    subscriber = None

    def mark_client_started() -> None:
        nonlocal client_started, subscriber
        client_started = True
        # Only a live private client identifies the endpoint. Startup may still fall back before this.
        if route := report_endpoint(str(endpoint)):
            with contextlib.suppress(RuntimeError):
                subscriber = Thread(target=_subscribe_approvals, args=(route, endpoint, process, stopped), daemon=True)
                subscriber.start()

    try:
        server, client, cwd = codex_commands(command)
        with codex_slot() as lock, tempfile.TemporaryDirectory(prefix="ab-rc-", dir=SESSION_TEMP_ROOT) as temp:
            directory = Path(temp)
            # Provider diagnostics may contain authenticated proxy URLs.
            preflight(server, cwd)
            endpoint = directory / "server.sock"
            process = host_k3s.popen([*server, "--listen", f"unix://{endpoint}", "--remote-control"],
                                       cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL,
                                       start_new_session=True, pass_fds=(lock,))
            try:
                deadline = time.monotonic() + START_TIMEOUT
                while not endpoint.exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise Unavailable("Codex Remote Control server could not start")
                    time.sleep(0.05)
                args, tail = options(client)
                client = [client[0], *args, "--remote", f"unix://{endpoint}", *tail]
                with socket.socket(socket.AF_UNIX) as connection:
                    rpc = connect_unix_rpc(connection, endpoint, time.monotonic() + START_TIMEOUT)
                    deadline = time.monotonic() + CONNECT_TIMEOUT
                    if wait_for_connection:
                        probe_deadline = None
                        status = connected_status(rpc, timeout=CONNECT_TIMEOUT)
                    else:
                        probe_deadline = time.monotonic() + INITIAL_CONNECT_WAIT
                        status = connected_status(rpc, deadline=probe_deadline,
                                                  interval=INITIAL_POLL_INTERVAL, raise_on_timeout=False)
                    pairing_checked = status is not None and pairing_notice(rpc, status, deadline=probe_deadline)
                if not pairing_checked:
                    # A timed-out RPC may have left a partial frame on the probe socket.
                    return wait_for_connecting_client(client, process, endpoint, deadline,
                                                      checkout_grants=bool(fallback_roots),
                                                      on_client_start=mark_client_started)
                print("agent-box: send the first message in the TUI, then open the same conversation in the app", file=sys.stderr)
                return wait_for_client(client, process, on_client_start=mark_client_started)
            finally:
                stopped.set()
                stop(process, group=True)
                if subscriber is not None and subscriber.ident is not None:
                    subscriber.join(timeout=2)
    except (Unavailable, OSError, ValueError, KeyError) as exc:
        if client_started:
            raise
        notice(str(exc) if isinstance(exc, Unavailable) else "Codex Remote Control startup failed")
    if no_daemon_fallback:
        from .herdr import codex_args
        from .notify_service import CODEX_LOCAL
        from .runtime import codex_launch_tokens
        command = codex_args(command)
        # A second session, a resumed one or an unsupported option lands here.
        # Without the shared daemon the pane is as controllable as any local one.
        if "--no-daemon" in codex_launch_tokens(command[1:]):
            report_endpoint(CODEX_LOCAL)
    if fallback_roots:
        from .workflow_state import HANDOFF_DIR_ENV
        args = [arg for path in fallback_roots for arg in ("--add-dir", str(path))]
        state = os.path.commonpath(fallback_roots)
        if state == str(fallback_roots[-1]):
            # A managed task worktree's handoffs nest inside STATE/families/KEY.
            state = os.path.dirname(os.path.dirname(state))
        env = {**os.environ, HANDOFF_DIR_ENV: str(fallback_roots[0])}
        derived = state_roots(env)[2]
        if Path("/run/.containerenv").is_file() or not derived.is_absolute() or str(derived.resolve()) != state:
            # Elsewhere commands derive it, and an export would win over the next project's directories.
            env["AGENT_BOX_WORKFLOW_STATE"] = state
        return wait_for_client([command[0], *args, *command[1:]], env=env)
    return wait_for_client(command)


def main(arguments: list[str]) -> int:
    if len(arguments) < 2 or arguments[0] not in {"claude", "codex", "agy"}:
        raise AgentBoxError("Internal session launcher requires PROVIDER COMMAND [ARGS]")
    provider, command = arguments[0], arguments[1:]
    if provider == "agy" and command[0] in {"--provider", "--login-links"}:
        mode, *command = command
        if not command:
            raise AgentBoxError("Missing Antigravity command")
        if mode == "--login-links":
            os.execvpe(command[0], command, agy.login_environment(command[1:], os.environ))
        else:
            host_k3s.register_provider(command)
            os.execvp(command[0], command)
    previous = {}
    try:
        def interrupted(number, frame):
            raise Interrupted(number)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, interrupted)
        if provider == "codex":
            no_daemon = command[:1] == ["--no-daemon-fallback"]
            if no_daemon:
                command = command[1:]
            wait = command[:1] == ["--wait-for-connection"]
            if wait:
                command = command[1:]
            roots = ()
            if command[:1] == ["--local-handoffs"] and len(command) >= 4:
                roots, command = command[1:3], command[3:]
            return run_codex(command, roots, no_daemon_fallback=no_daemon, wait_for_connection=wait)
        if provider == "agy":
            notify_only = command[:1] == ["--notify-only"]
            if notify_only:
                command = command[1:]
            if not command:
                raise AgentBoxError("Missing Antigravity command")
            return _run_agy(command, automatic_remote=not notify_only)
        try:
            candidate = claude_command(command)
            if candidate != command:
                claude_preflight(command[0])
            command = candidate
        except (Unavailable, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            notice(str(exc) if isinstance(exc, Unavailable) else "Claude capability check failed")
        return wait_for_client(command)
    except Interrupted as exc:
        return 128 + exc.signum
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
