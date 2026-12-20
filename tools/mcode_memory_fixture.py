"""Compare the memory policies of a synthetic MiniMax conversation and its foreground child."""
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = request.get("model")
        if model not in ("parent", "child") or not request.get("messages"):
            self.send_error(404)
            return
        child_done = any(item["role"] == "tool" for item in request["messages"])
        if model == "parent" and not child_done:
            args = dict(agent_name="sample", description="Policy check", prompt="Reply OK.", run_in_background=False)
            call = dict(index=0, id="call_0", type="function", function=dict(name="task", arguments=json.dumps(args)))
            delta, reason = dict(role="assistant", tool_calls=[call]), "tool_calls"
        else:
            delta, reason = dict(role="assistant", content="OK"), "stop"

        def event(data, finish):
            choice = dict(index=0, delta=data, finish_reason=finish)
            response = dict(id="fixture", model=model, object="chat.completion.chunk", choices=[choice])
            return "data: " + json.dumps(response) + "\n\n"

        body = (event(delta, None) + event({}, reason) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run(root, port):
    # Use the checkout's admission policy even when invoked as python3 tools/mcode_memory_fixture.py.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from agent_box import mcode
    from agent_box.errors import AgentBoxError

    home = root / "data"
    role = home / "agents/sample"
    role.mkdir(parents=True)
    (role / "agent.md").write_text("""---
name: sample
description: Memory policy check
model: "custom_provider:fixture/child"
tools: [read, glob, grep]
mcpServers: []
features:
  delegation: false
---
Reply OK.
""")
    options = dict(baseURL=f"http://127.0.0.1:{port}/v1", apiKey="${EXAMPLE_KEY}", authMode="api-key")
    provider = dict(name="fixture", kind="custom", enabled=True, api="openai-completions",
                    options=options, models={"parent": {}, "child": {}})
    config = dict(defaultModel="custom_provider:fixture/parent", dataContribution={"enabled": False},
                  custom_provider={"fixture": provider})
    (home / "config.yaml").write_text(json.dumps(config))
    env = dict(PATH=os.environ["PATH"], HOME=str(root), MINIMAX_DATA_DIR=str(home), MCODE_OFFLINE="1",
               LC_ALL="C.UTF-8", EXAMPLE_KEY="local-example")
    try:
        mcode.probe_version("mcode", cwd=root, env=env, workspace=mcode.managed_binary("mcode") == mcode.BINARY)
    except AgentBoxError as exc:
        raise SystemExit(f"{exc} Put mcode and Node on PATH without home-dependent shims.") from None
    subprocess.run(["mcode", "exec", "--no-ptc", "--advisor", "off", "--permission", "smart",
                    "--max-steps", "3", "--output-format", "stream-json", "Run the policy check."],
                   cwd=root, env=env, timeout=45, stdout=subprocess.DEVNULL, check=True)
    database = home / "v2/sqlite/runtime-state.sqlite"
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        row, = db.execute("""
            SELECT p.extra_data_json, c.extra_data_json FROM local_runtime_sessions p
            JOIN local_runtime_sessions c ON c.parent_session_id=p.session_id
            WHERE p.session_kind='conversation' AND c.session_kind='task'
              AND c.agent_name='sample' AND p.session_id<>c.session_id
              AND c.status='idle' AND c.error_code IS NULL
        """)
    parent, child = (json.loads(raw)["memoryPolicy"] for raw in row)
    print("Distinct parent and child IDs. Matching memory policy =", parent == child)
    for field in ("recallEnabled", "writeEnabled", "recallLocked", "recallLockedAtMs"):
        print(field, "parent", parent[field], "child", child[field])


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run(Path(tmp), server.server_port)
        finally:
            server.shutdown()
