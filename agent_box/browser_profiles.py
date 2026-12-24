"""One MCP server over several desktop browser profiles.

Playwright MCP holds one extension connection, so each profile needs a process
of its own. Registering a server per profile was rejected: it repeats every
tool schema in the agent's context and starts every container with the
session. This relay lives in the per-session process that already starts the
container, adds a ``profile`` argument to each tool and starts a profile's
container on its first call.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading

from .errors import AgentBoxError
from .personal_browser import explain_timeout

ARGUMENT = "profile"
LISTING = "browser_profiles"
START_TIMEOUT = 60
ENDED = "its browser connection ended. Call the tool again to reconnect"


def tool_error(text):
    return {"content": [{"type": "text", "text": text}], "isError": True}


class Profile:
    """One profile's container; its worker keeps this profile's calls in order without holding up others."""

    def __init__(self, relay, ident, label, start):
        self.relay, self.ident, self.label, self.start = relay, ident, label, start
        self.outgoing = queue.SimpleQueue()
        #: Calls without an answer, and which of them the current container may already have acted on.
        self.pending, self.sent = {}, set()
        self.lock = threading.Lock()
        self.process = self.ended = None
        self.release = lambda: None
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def stop(self):
        """Ends a call in progress too: nothing waits for its answer any more."""
        self.outgoing.put(None)
        if (process := self.process) is not None:
            process.terminate()

    def call(self, message):
        with self.lock:
            self.pending[json.dumps(message["id"])] = message["id"]
        self.outgoing.put(message)

    def work(self):
        while (message := self.outgoing.get()) is not None and not self.relay.stopping:
            calls = {json.dumps(message["id"])} if message.get("method") == "tools/call" else set()
            try:
                if self.process is None or self.ended is self.process:
                    if not calls:
                        continue  # A reply or cancellation meant for a container that is gone.
                    self.open()
                if self.relay.stopping:
                    break
                sent = self.sent
                with self.lock:
                    sent |= calls
                self.send(message)
                if self.ended is self.process:
                    self.fail(ENDED, sent)  # It left while this message was on its way.
            except OSError:
                self.close()
                self.fail(ENDED, self.sent | calls)
            except (AgentBoxError, ValueError, RuntimeError) as exc:
                self.close()
                self.fail(str(exc), self.sent | calls)
        self.close()

    def open(self):
        self.close()
        if self.relay.stopping:
            raise RuntimeError("the session ended")
        # Its own set: an earlier container's late end must not fail calls made on this one.
        self.sent = set()
        self.process, self.release = self.start(self.ident)
        if self.relay.stopping:
            raise RuntimeError("the session ended")
        ready = threading.Event()
        threading.Thread(target=self.read, args=(self.process, ready, self.sent), daemon=True).start()
        self.send({"jsonrpc": "2.0", "id": f"{LISTING}:start", "method": "initialize", "params": self.relay.client})
        if not ready.wait(START_TIMEOUT) or self.ended is self.process:
            raise RuntimeError("its browser connection did not start")
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def read(self, process, ready, sent):
        for line in process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "method" in message:
                if "id" in message:
                    # Two containers may number their own requests alike.
                    message["id"] = f"{self.ident}:{json.dumps(message['id'])}"
                self.relay.reply(message)
            elif message.get("id") == f"{LISTING}:start":
                ready.set()
            else:
                with self.lock:
                    key = json.dumps(message.get("id"))
                    sent.discard(key)
                    known = self.pending.pop(key, None)
                if known is not None:
                    explain_timeout(message, self.ident, self.label)
                    self.relay.reply(message)
        # The process may take a moment to exit after closing its output.
        self.ended = process
        ready.set()
        self.fail(ENDED, sent)

    def fail(self, reason, calls):
        """Queued calls stay: reporting them as failed and running them later would repeat an action."""
        with self.lock:
            lost = [self.pending.pop(key) for key in calls if key in self.pending]
            calls.clear()
        for ident in lost:
            self.relay.reply({"jsonrpc": "2.0", "id": ident,
                              "result": tool_error(f"Browser profile {self.ident} ({self.label}): {reason}")})

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            end_process(process)
        release, self.release = self.release, lambda: None
        release()


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def end_process(process):
    stop_process(process)
    for stream in (process.stdin, process.stdout):
        if stream is None:
            continue
        try:
            stream.close()
        except OSError:
            pass  # The peer left with unsent bytes.


class Relay:
    """``profiles`` is ``[(id, label)]``; ``start(id)`` returns a process and its cleanup.

    ``state(id)`` says what a profile lacks right now, or nothing when it can connect.
    """

    def __init__(self, source, sink, profiles, start, tools, note="", state=lambda _ident: None):
        self.source, self.sink, self.labels, self.tools, self.note = source, sink, dict(profiles), tools, note
        self.client, self.state = None, state
        #: The container that lists the tools; the broker ends it when the agent leaves during that wait.
        self.probe, self.stopping = None, False
        self.writing = threading.Lock()
        #: Called before cleanup, which a late signal must not interrupt, and after it.
        self.finishing = self.finished = lambda: None
        self.profiles = {ident: Profile(self, ident, label, start) for ident, label in profiles}

    def abandon(self):
        self.stopping = True
        if self.probe is not None:
            self.probe.kill()

    def reply(self, message):
        try:
            with self.writing:
                self.sink.write(json.dumps(message).encode() + b"\n")
                self.sink.flush()
        except (OSError, ValueError):
            pass  # The agent left; the loop below sees the end of its input.

    def run(self):
        try:
            for line in self.source:
                if self.stopping:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.handle(message)
        finally:
            self.finishing()
            self.stopping = True
            for profile in self.profiles.values():
                profile.stop()
            for profile in self.profiles.values():
                profile.thread.join()
            self.finished()

    def handle(self, message):
        method, ident = message.get("method"), message.get("id")
        if method is None:
            self.answer(message)
        elif ident is None:
            if method == "notifications/cancelled":
                key = json.dumps(message.get("params", {}).get("requestId"))
                for profile in self.profiles.values():
                    if key in profile.pending:
                        profile.outgoing.put(message)
            elif method != "notifications/initialized":
                for profile in self.profiles.values():
                    if profile.process is not None:
                        profile.outgoing.put(message)
        elif method == "initialize":
            self.client = message["params"]
            self.result(ident, {"protocolVersion": self.client["protocolVersion"], "capabilities": {"tools": {}},
                                "serverInfo": {"name": "agent-box-personal-browser", "version": "1"}})
        elif method == "ping":
            self.result(ident, {})
        elif method == "tools/list":
            try:
                self.result(ident, {"tools": self.listed()})
            except (OSError, ValueError, RuntimeError) as exc:
                self.reply({"jsonrpc": "2.0", "id": ident,
                            "error": {"code": -32603, "message": f"Cannot read the browser tools: {exc}"}})
        elif method == "tools/call":
            self.call(message)
        else:
            self.reply({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Unsupported: {method}"}})

    def result(self, ident, value):
        self.reply({"jsonrpc": "2.0", "id": ident, "result": value})

    def answer(self, message):
        """The agent's reply to a container's own request goes back to that container."""
        for ident, profile in self.profiles.items():
            if str(message.get("id")).startswith(ident + ":"):
                profile.outgoing.put({**message, "id": json.loads(message["id"][len(ident) + 1:])})

    def summary(self):
        lines = [f"{ident}: {label}" + (f" ({state}; a call to it tells what the user must do)" if state else "")
                 for ident, label in self.labels.items() for state in [self.state(ident)]]
        return "\n".join([*lines, *([self.note] if self.note else [])])

    def listed(self):
        choice = {"type": "string", "enum": list(self.labels), "description": f"Browser profile; see {LISTING}"}
        tools = [{"name": LISTING, "inputSchema": {"type": "object", "properties": {}},
                  "annotations": {"readOnlyHint": True},
                  "description": "List the user's browser profiles. Every other tool needs one as `profile`; pages, tabs "
                                 "and sign-ins are separate in each.\n" + self.summary()}]
        for tool in self.tools(self.client):
            schema = tool["inputSchema"]
            tools.append({**tool, "inputSchema": {
                **schema, "properties": {ARGUMENT: choice, **schema.get("properties", {})},
                "required": [ARGUMENT, *schema.get("required", [])]}})
        return tools

    def call(self, message):
        params = message.get("params") or {}
        if params.get("name") == LISTING:
            self.result(message["id"], {"content": [{"type": "text", "text": self.summary()}]})
            return
        arguments = dict(params.get("arguments") or {})
        chosen = arguments.pop(ARGUMENT, None)
        if not isinstance(chosen, str) or chosen not in self.labels:
            self.result(message["id"], tool_error(f"Pass `{ARGUMENT}` as one of:\n{self.summary()}"))
            return
        self.profiles[chosen].call({**message, "params": {**params, "arguments": arguments}})
