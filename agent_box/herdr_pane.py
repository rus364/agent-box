"""Carry native program-status reports through a detachable agent-box tmux pane."""
from __future__ import annotations

import os
import re
import subprocess
import sys

from .clipboard import TerminalProxy
from .errors import AgentBoxError


OPEN = b"\x1b]7501;"
END = b"\x1b\\"
CAPABILITIES = OPEN + b"?:states=idle,working,done,blocked,error:kinds=permission,question,auth" + END
STATES = {b"idle", b"working", b"done", b"blocked", b"error", b"clear"}
KINDS = {b"permission", b"question", b"auth"}
OPTION = "@agent-box-herdr-status"


def status(body, agent):
    """Keep structural provider facts. Never re-emit arbitrary PTY payload as passthrough."""
    fields = dict(part.split(b"=", 1) for part in body.split(b":") if b"=" in part)
    state = fields.get(b"state")
    if state not in STATES:
        return None
    parts = [b"state=" + state, b"app=" + (b"claude-code" if agent == "claude" else b"codex")]
    if fields.get(b"kind") in KINDS:
        parts.append(b"kind=" + fields[b"kind"])
    if fields.get(b"id"):
        if not re.fullmatch(rb"[A-Za-z0-9_./-]{1,160}", fields[b"id"]):
            return None
        parts.append(b"id=" + fields[b"id"])
    return b":".join(parts)


def passthrough_frame(report):
    frame = OPEN + report + END
    return b"\x1bPtmux;" + frame.replace(b"\x1b", b"\x1b\x1b") + END


class Reports:
    def __init__(self, agent, remember):
        self.agent = agent
        self.remember = remember
        self.pending = b""
        self.root = None
        self.skipping = False

    def feed(self, chunk, incoming):
        data = self.pending + chunk
        self.pending = b""
        out = bytearray()
        while data:
            if self.skipping:
                end = re.search(rb"\x07|\x1b\\|\x18|\x1a", data)
                if not end:
                    self.pending = b"\x1b" if data.endswith(b"\x1b") else b""
                    break
                self.skipping = False
                data = data[end.end():]
                continue
            start = data.find(OPEN)
            if start < 0:
                # A PTY read can end partway through the OSC introducer.
                cut = next((n for n in range(len(OPEN) - 1, 0, -1) if data.endswith(OPEN[:n])), 0)
                if cut:
                    self.pending = data[-cut:]
                    data = data[:-cut]
                out.extend(data)
                break
            out.extend(data[:start])
            data = data[start:]
            end = re.search(rb"\x07|\x1b\\|\x18|\x1a", data)
            if end is None:
                if len(data) <= 8192:
                    self.pending = data
                else:
                    self.skipping = True
                    self.pending = b"\x1b" if data.endswith(b"\x1b") else b""
                break
            body = data[len(OPEN):end.start()]
            terminator = end.group()
            data = data[end.end():]
            if len(body) > 8192 or terminator not in (b"\x07", END):
                continue
            if body == b"?":
                # Answer in the provider's own PTY before the DA fence can return via tmux.
                incoming.extend(CAPABILITIES)
                continue
            report = status(body, self.agent)
            if report:
                if b":id=" not in report and report != self.root:
                    self.root = report
                    self.remember(report)
                out.extend(passthrough_frame(report))
        return bytes(out)


def run(agent, command):
    if agent not in {"codex", "claude"} or not command:
        raise AgentBoxError("Herdr pane needs a provider command")
    pane = os.environ.get("TMUX_PANE", "")
    if not re.fullmatch(r"%\d+", pane):
        raise AgentBoxError("Herdr pane needs an agent-box tmux pane")
    from . import herdr, runtime
    if not runtime.inside_box():
        marker = os.environ.get(herdr.RUN_ENV, "")
        if not re.fullmatch(agent + "/[0-9a-f]{32}", marker):
            raise AgentBoxError("Herdr host pane needs its registered session")
        key = marker.split("/")[1]
        # Detached admission lets stop serialize with creation. Delay provider
        # output until the initial client can see even a single startup question.
        if subprocess.run(["tmux", "wait-for", "agent-box-ready-" + key]).returncode:
            raise AgentBoxError("Herdr host pane lost its tmux client before startup")
        subprocess.run(["tmux", "set-hook", "-u", "-t", "=" + agent + "-" + key + ":", "client-attached"])
    option = ["tmux", "set-option", "-p", "-t", pane]
    passthrough = subprocess.run([*option, "allow-passthrough", "on"], capture_output=True)
    if passthrough.returncode:
        print("agent-box: tmux cannot relay Herdr status; starting the provider in its ordinary tmux pane",
              file=sys.stderr, flush=True)
        os.execvp(command[0], command)
    def remember(value):
        subprocess.run([*option, OPTION, value.decode("ascii")], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    reports = Reports(agent, remember)
    proxy = TerminalProxy("", output_filter=reports.feed)
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env["TERM_PROGRAM"] = "ghostty"
    try:
        proxy.start(command, env=env)
        rc = proxy.wait()
        return 128 - rc if rc < 0 else rc
    finally:
        proxy.close()
        if reports.root and not reports.root.startswith(b"state=clear:"):
            from contextlib import suppress
            with suppress(OSError):
                os.write(1, passthrough_frame(b"state=clear"))
