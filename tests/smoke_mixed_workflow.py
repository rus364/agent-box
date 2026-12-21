"""Opt-in real CLI smoke with disposable Git, tracker, forge and model fixtures."""
import argparse
from collections import Counter
from contextlib import contextmanager, nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parent.parent
PROVIDERS = ("agy", "claude", "codex", "mcode")
PUBLIC_LAUNCH = ("agy", "claude")
COORDINATOR_STOP_GRACE = 5
CANCEL_POLL_INTERVAL = 0.1
STAGES = ("claim", "delegate", "validate", "review", "sync", "finish", "land")
TASK = """## Goal

Write the number of pots for a garden with nine blue and five white pots to total.txt.

## Acceptance

- [ ] The file contains only 14 and a newline.
"""
KEY = "synthetic-only"
REFERENCE = "Sample reference: total.txt lists the complete total."
PROMPT = b"Run the seven approved stages of the disposable garden project."
CHECK_CONTENTS = 'from pathlib import Path; assert Path("total.txt").read_bytes() == b"14\\n"'
STAGE_COMMAND = "python3 ../stage.py"


class SmokeError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def fixture_env(home, state, search):
    env = {
        "HOME": str(home), "PATH": search, "LC_ALL": "C.UTF-8",
        "DBUS_SESSION_BUS_ADDRESS": "disabled:",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        "MCODE_OFFLINE": "1", "DISABLE_TELEMETRY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
        "AGENT_BOX_WORKFLOW_STATE": str(state),
    }
    directories = {
        "TMPDIR": "tmp", "XDG_CONFIG_HOME": "conf", "XDG_STATE_HOME": "state",
        "XDG_DATA_HOME": "data", "XDG_CACHE_HOME": "cache", "XDG_RUNTIME_DIR": "run",
        "AGENT_BOX_CONFIG_DIR": "agent-config", "AGENT_BOX_STATE_DIR": "state",
        "AGENT_BOX_AGENTS_DIR": "agents", "CODEX_HOME": "codex",
        "CLAUDE_CONFIG_DIR": "claude", "MINIMAX_DATA_DIR": "minimax",
    }
    for name, relative in directories.items():
        directory = home / relative
        directory.mkdir(mode=0o700, exist_ok=True)
        env[name] = str(directory)
    return env


def isolated_paths(home):
    # Paths for provider scope and routing deliberately ignore HOME in production.
    # Override the passwd lookup before any launcher modules take their snapshots.
    import pwd

    real = pwd.getpwuid
    sys.path[:0] = [str(ROOT), str(SCRIPT.parent), str(SCRIPT.parent / "fixtures")]

    def private_passwd(uid):
        user = real(uid)
        fields = list(user)
        fields[5] = str(home)
        return pwd.struct_passwd(fields)

    with patch.object(pwd, "getpwuid", private_passwd):
        from agent_box import paths
    paths.HOST_LOCK_ROOT = home / "host-locks"
    paths.HOST_RUNTIME_DIR = home / "run"
    require(paths.HOST_HOME == home and paths.CONFIG_FILE.is_relative_to(home),
            "Fixture path override failed")


def launch_script(*args):
    # -I keeps Python module lookup independent of the caller's project or profile.
    return [sys.executable, "-I", "-B", "-S", str(SCRIPT), *map(str, args)]


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def process(args, *, timeout=125, label, check=True, **kwargs):
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise SmokeError(f"{label} timed out after {timeout}s") from None
    if check and out.returncode:
        raise SmokeError(f"{label} exited {out.returncode}")
    return out


@contextmanager
def cancellation_signal():
    # Defer cancellation across process creation and cleanup, even on a second Ctrl+C.
    received = None

    def remember(signum, frame):
        nonlocal received
        received = received or signum

    previous = {sig: signal.signal(sig, remember)
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield lambda: received
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def stop_coordinator(child):
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    # Keep the leader unreaped while nested runners tear down scoped roles.
    try:
        time.sleep(COORDINATOR_STOP_GRACE)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)


def coordinator_process(command, *, input, env, cwd, label, timeout=240):
    # Nested stage helpers share the coordinator's group so they receive SIGTERM.
    with cancellation_signal() as cancelled, subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, env=env, cwd=cwd,
    ) as child:
        deadline = time.monotonic() + timeout
        while not cancelled():
            remaining = max(0, deadline - time.monotonic())
            try:
                child.communicate(input, timeout=min(remaining, CANCEL_POLL_INTERVAL))
            except subprocess.TimeoutExpired:
                input = None
                if time.monotonic() >= deadline:
                    break
            else:
                if signum := cancelled():
                    raise SystemExit(128 + signum)
                require(child.returncode == 0, f"{label} exited {child.returncode}")
                return
        stop_coordinator(child)
        if signum := cancelled():
            raise SystemExit(128 + signum)
        raise SmokeError(f"{label} timed out after {timeout}s")


def fixture_process(home, env, cancelled):
    # The terminal signals the public command. Keep the supervisor alive to
    # finish teardown before the public command releases the fixture directory.
    with subprocess.Popen(launch_script("_fixture"), env=env, cwd=home,
                          start_new_session=True) as supervisor:
        while not cancelled():
            try:
                return supervisor.wait(timeout=CANCEL_POLL_INTERVAL)
            except subprocess.TimeoutExpired:
                pass
        with suppress(ProcessLookupError):
            os.killpg(supervisor.pid, signal.SIGTERM)
        return supervisor.wait()


def git(repo, *args, env=None):
    return process(["git", *args], cwd=repo, env=env, label=f"Git {args[0]}").stdout.strip()


def fixture_home(home=None):
    home = home if home is not None else Path(os.environ.get("HOME", "/"))
    require(home.is_absolute() and home.name.startswith("ab-flow-")
            and home.resolve() == home and home.stat().st_uid == os.getuid()
            and not home.stat().st_mode & 0o077
            and (home / "smoke.json").is_file(), "Internal helper requires a private smoke directory")
    return home


def fixture_cli(home, args):
    require(Path.cwd() == home / "repo", "Workflow CLI must run in the fixture checkout")
    isolated_paths(home)
    from agent_box import agy, cli, external_launch, git_workflow, github_workflow, runtime
    from agent_box.tracker.github import GitHubAdapter

    def local_gh(repo, *command, json_output=False, stdin=None):
        require(repo == home / "repo", "Unexpected forge checkout")
        if command[0] == "api":
            return [] if command[1] == "graphql" else [[]]
        kind = command[1]
        path = home / "pr.json"
        info = read_json(path) if path.exists() else None

        def value(flag):
            return command[command.index(flag) + 1]

        if kind == "list":
            return [info] if info else []
        if kind == "create":
            require(info is None, "Fixture pull request already exists")
            require(value("--body-file") == "-" and stdin == (home / "pr.md").read_text(),
                    "Fixture PR must receive the complete body on stdin")
            head = git_workflow.head_sha(repo)
            branch = value("--head")
            require(git(repo, "rev-parse", f"origin/{branch}") == head,
                    "The pushed task head differs from the fixture PR")
            info = dict(number=11, url="https://example.invalid/octo/app/pull/11",
                        state="OPEN", isDraft=False, headRefName=branch, headRefOid=head,
                        baseRefName="main", mergeStateStatus="CLEAN", mergeable="MERGEABLE",
                        reviewDecision="", statusCheckRollup=[], mergeCommit=None,
                        mergedAt=None, body=stdin)
            write_json(path, info)
            return info["url"]
        if kind == "merge":
            require(info is not None and value("--match-head-commit")
                    == info["headRefOid"] == git_workflow.head_sha(repo),
                    "Merge must pin the fixture PR's reviewed head")
            git(repo, "--git-dir", str(home / "origin.git"), "update-ref", "refs/heads/main",
                info["headRefOid"], git(repo, "rev-parse", "origin/main"))
            info.update(state="MERGED", mergedAt="2026-12-14T00:00:10Z",
                        mergeCommit={"oid": info["headRefOid"]})
            write_json(path, info)
            return ""
        if kind == "view":
            return info
        raise SmokeError("Unexpected fixture forge command")

    external_settings = agy.external_settings

    def fixture_agy_settings(model):
        # The bundled CLI reads the command grant from the external overlay.
        return external_settings(model) | {"permissions": {"allow": [f"command({STAGE_COMMAND})"]}}

    fixture_permissions = (patch.object(agy, "external_settings", fixture_agy_settings)
                           if args[:3] == ["_external", "fixture", "agy"] else nullcontext())
    with (
        fixture_permissions,
        patch.object(GitHubAdapter, "repository", lambda self: "octo/app"),
        patch.object(git_workflow, "github_origin", lambda repo: "octo/app"),
        patch.object(github_workflow, "gh", local_gh),
        patch.object(runtime, "helper", lambda container=None: launch_script("_cli")),
        patch.object(external_launch, "SESSION_TEMP_ROOT", home / "tmp"),
    ):
        sys.argv[1:] = args
        return cli.main()


def stage_environment(home, settings):
    from agent_box.external_launch import BASELINE_ENV
    from agent_box.sessions import SESSION_MARKERS

    env = fixture_env(home, Path(settings["state"]), settings["search"])
    env.update({name: os.environ[name] for name in SESSION_MARKERS.values() if os.environ.get(name)})
    if settings["coordinator"] in PUBLIC_LAUNCH:
        # Require the child CLI's launcher handoffs. The seed and saved settings
        # would let workflow commands appear to work after a dropped snapshot.
        for name, directory in (("AGENT_BOX_RUNTIME_CONFIG", home / "state/runtime/tracker/sessions"),
                                (BASELINE_ENV, home / "tmp")):
            value = os.environ.get(name, "")
            path = Path(value)
            require(path.is_file() and path.resolve().is_relative_to(directory),
                    f"Coordinator stage did not inherit the fixture {name}")
            env[name] = value
    return env


def stage_step(home, stage):
    repo = home / "repo"
    settings = read_json(home / "smoke.json")
    env = stage_environment(home, settings)
    stages = home / "stages"
    prior = stages.read_text().split() if stages.exists() else []
    require(prior + [stage] == list(STAGES[:len(prior) + 1]), "Unexpected stage order")

    def command(group, action, *args):
        out = process(launch_script("_cli", group, action, "1", *args), cwd=repo, env=env,
                      label=f"{group} {action}", check=False)
        if out.returncode:
            detail = command_failure(out.stdout)
            raise SmokeError(f"{group} {action} exited {out.returncode}{detail}")
        try:
            return json.loads(out.stderr.strip().splitlines()[-1] if action == "delegate" else out.stdout)
        except (IndexError, ValueError):
            raise SmokeError(f"{group} {action} returned no fixture result") from None

    def wf(action, *args):
        return command("workflow", action, *args)

    def tracker(action, *args):
        return command("tracker", action, *args)

    def check_file():
        require((repo / "total.txt").read_bytes() == b"14\n", "Unexpected worker output")

    if stage == "claim":
        require(tracker("get", "--no-comments")["state"] == "Ready", "Fixture task was not Ready")
        wf("begin")
        require(tracker("get", "--no-comments")["state"] == "In progress", "Claim did not apply")
        report = wf("inspect", "--author", "fixture")
        if settings["coordinator"] in PUBLIC_LAUNCH:
            provider = report["session_provider"]
            require(provider == settings["coordinator"],
                    "Workflow inspect did not detect the coordinator's native CLI session")
            require(report["configuration"]["source"] == {
                "kind": "runtime", "path": env["AGENT_BOX_RUNTIME_CONFIG"],
            }, "Workflow inspect did not use the launcher snapshot")
            backend = report["execution"]["worker"].get("for_this_session")
            require(backend == "managed", "Workflow inspect did not select a managed worker")
            session = {"provider": provider, "configuration": "runtime", "worker": backend}
            if provider == "agy" and settings["mode"] == "box":
                from agent_box.sessions import SESSION_MARKERS

                session["conversation"] = env[SESSION_MARKERS["agy"]]
            write_json(home / "session.json", session)
    elif stage == "delegate":
        result = wf("delegate", "--role", "worker", "--brief", str(home / "task.md"), "--write-path",
                    "total.txt", "--output", "reference")
        route = result.get("route", {})
        require(route.get("provider") == ("claude" if settings["coordinator"] == "agy" else "agy")
                and route.get("api_provider") == "fixture" and route.get("model") == "worker"
                and result.get("failures") == [] and "response_path" in result,
                "Delegate did not complete the configured managed worker without fallback")
        check_file()
    elif stage == "validate":
        check_file()
        require(git(repo, "status", "--porcelain", env=env) == "?? total.txt", "Worker changed unexpected files")
        checklist = tracker("checklist")
        checked = tracker("check", str(checklist["items"][0]["index"]), "--revision", checklist["revision"])
        write_json(home / "checked.json", checked)
        git(repo, "add", "total.txt", env=env)
        git(repo, "commit", "-m", "Record garden total", "--only", "total.txt", env=env)
        wf("validate", "--", "python3", "-c", CHECK_CONTENTS)
    elif stage == "review":
        result = wf("review", "--author", "fixture", "--brief", str(home / "brief.md"))
        require(result["reconciliation"]["status"] == "applied" and result["verdict"] == "PASS",
                "Fixture review did not apply PASS")
        write_json(home / "review.json",
                   {"head": git(repo, "rev-parse", "HEAD", env=env), "verdict": result["verdict"]})
    elif stage == "sync":
        require(wf("sync", "--output", "reference")["status"] == "UPDATED", "Sync did not report UPDATED")
    elif stage == "finish":
        require(wf("finish")["state"] == "In review", "Finish did not advance the task")
        if settings["landing"] == "github":
            wf("pr", "--title", "Record sample garden total", "--body-file", str(home / "pr.md"))
    elif stage == "land":
        require(not wf("land", "inspect")["blockers"], "Landing inspection reported blockers")
        require(wf("land", "merge")["state"] == "Done", "Landing did not advance the task")
        require(tracker("get", "--no-comments")["state"] == "Done", "Tracker task is not Done")

    with stages.open("a") as log:
        print(stage, file=log)
    print("STAGE OK", stage)


def command_failure(output):
    try:
        result = json.loads(output)
    except ValueError:
        return ""
    if not isinstance(result, dict):
        return ""
    records = [result, result.get("reconciliation"), *result.get("failures", [])]
    labels = []
    for record in records:
        if not isinstance(record, dict):
            continue
        for field in ("category", "stage", "status", "reason"):
            value = record.get(field)
            if isinstance(value, str) and re.fullmatch(r"[a-z][a-z_-]{0,39}", value):
                labels.append(value)
    return " (" + ", ".join(dict.fromkeys(labels)) + ")" if labels else ""


def stage_server(home):
    # Native Codex and MiniMax shell access is unnecessary for ordered stages.
    settings = read_json(home / "smoke.json")
    env = stage_environment(home, settings)
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        if method == "initialize":
            result = dict(protocolVersion=request["params"]["protocolVersion"],
                          capabilities={"tools": {}}, serverInfo=dict(name="scope", version="1"))
        elif method == "tools/list":
            result = {"tools": [dict(
                name="stage", description="Execute the next verified step in this disposable fixture.",
                inputSchema=dict(type="object", required=["step"],
                                 properties={"step": {"type": "string", "enum": STAGES}}),
            )]}
        elif method == "tools/call":
            step = request["params"]["arguments"]["step"]
            require(request["params"]["name"] == "stage" and step in STAGES, "Unknown stage tool call")
            try:
                process(launch_script("_stage", home, step), label=f"stage {step}", timeout=150,
                        env=env, cwd=home / "repo")
            except SmokeError as error:
                result = dict(content=[dict(type="text", text=str(error))], isError=True)
            else:
                result = dict(content=[dict(type="text", text="Stage complete")], isError=False)
        else:
            result = {}
        print(json.dumps(dict(jsonrpc="2.0", id=request["id"], result=result)), flush=True)


class ModelFixture:
    def __init__(self, home, state, coordinator, roles, tracker):
        self.home = home
        self.state = state
        self.coordinator = coordinator
        self.roles = roles
        self.tracker = tracker
        self.turns = Counter()
        self.completed = set()
        self.errors = []

    def script(self, model, index, content):
        if model == "actor":
            if index:
                progress = self.home / "stages"
                failure = self.home / "stage-error.txt"
                require(progress.exists() and progress.read_text().split() == list(STAGES[:index]),
                        f"Coordinator did not complete stage {STAGES[index - 1]}"
                        + (f": {failure.read_text()}" if failure.exists() else ""))
                print("STAGE OK", STAGES[index - 1], flush=True)
            return [
                ("Bash", {"command": f"{STAGE_COMMAND} {stage}"})
                if self.coordinator in ("agy", "claude") else ("stage", {"step": stage})
                for stage in STAGES
            ], "Steps finished."
        if model == "worker":
            return [
                ("save_file", dict(entry="total.txt", text="9 + 5\n")),
                ("edit_file", dict(entry="total.txt", old="9 + 5", new="14")),
            ], (
                "## Done\nWrote the total.\n## Evidence\n9 + 5 = 14.\n## Limitations\nGarden example only."
            )
        if model == "sync":
            get = ("tracker", dict(action="get", task="1", canonical_id=True))
            if index == 0:
                return [get], ""
            checked = read_json(self.home / "checked.json")
            change = checked.get("description", TASK.replace("[ ]", "[x]")) + f"\n{REFERENCE}\n"
            require("[x]" in change, "Fixture sync did not preserve the checked item")
            return [
                get,
                ("tracker", dict(action="update", task="1", revision=checked["revision"], text=change)),
                get,
                ("tracker", dict(action="comment", task="1",
                                 text="Added the output reference for the disposable garden sample.")),
            ], "Added and verified the reference, then journaled it.\nSync: UPDATED"
        if model == "reviewer":
            inputs = [
                path.parent for path in self.state.rglob("manifest.json")
                if path.with_name("full.diff").is_file()
            ]
            require(len(inputs) == 1, "Fixture reviewer expected one review input")
            evidence = inputs[0]
            pages = sorted(evidence.glob("page-*.txt"))
            require(pages, "Fixture review evidence has no pages")
            files = [*pages, evidence / "changed-paths.txt", evidence / "full.diff"]
            calls = [("inspect_path", dict(entry=str(path))) for path in files]
            if index == len(calls):
                require(f"END OF TEXT {evidence.name}" in content and "+14" in content,
                        "Review request did not include the assignment end marker and diff addition")
            return calls, "Verdict: PASS\nThe single changed line records the requested total."
        raise SmokeError("Fixture requested an unexpected role")

    def handler(self):
        fixture = self
        from mixed_workflow_protocol import agy_response, claude_response, codex_response, mcode_response

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                # The method, request body and credentials are intentionally absent from logs.
                pass

            def respond(self, body, content_type="text/event-stream"):
                raw = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                try:
                    require(self.path.startswith("/"), "Only local HTTP requests are accepted")
                    length = int(self.headers["Content-Length"])
                    require(0 < length <= 16 * 1024 * 1024, "Unexpected fixture body size")
                    request = json.loads(self.rfile.read(length))
                    if self.path == "/api/graphql":
                        response = fixture.tracker.graphql(request["query"], request.get("variables"))
                        self.respond(json.dumps({"data": response}), "application/json")
                        return
                    self.model_turn(request)
                except SmokeError as exc:
                    fixture.errors.append(str(exc))
                    self.send_error(400)
                except (ValueError, OSError, AssertionError, KeyError, TypeError):
                    fixture.errors.append("Unexpected fixture HTTP request or response")
                    self.send_error(400)

            def model_turn(self, request):
                if ("count_tokens" in self.path or "tokenize" in self.path
                        or self.path.endswith("/input_tokens")):
                    self.respond('{"input_tokens":100}', "application/json")
                    return
                gemini = re.search(r"/models/([^/:]+):streamGenerateContent", self.path)
                if gemini:
                    protocol, model = "agy", gemini[1]
                    require(self.headers.get("x-goog-api-key") == KEY, "Antigravity key mismatch")
                else:
                    model = request["model"]
                    protocol = ("codex" if "responses" in self.path else
                                "claude" if "messages" in self.path else "mcode")
                actor = model == "actor"
                require(protocol == (fixture.coordinator if actor else fixture.roles.get(model)),
                        "Fixture model or CLI route mismatch")
                if protocol == "mcode" and not request.get("tools"):
                    self.respond(mcode_response(model, 0, None, "Garden example"))
                    return
                index = fixture.turns[model]
                require(index <= 64, "Too many fixture model turns")
                fixture.turns[model] += 1
                content = json.dumps(request.get("input", request.get("messages", request.get("contents"))))
                calls, answer = fixture.script(model, index, content)
                call = calls[index] if index < len(calls) else None
                if not call:
                    fixture.completed.add(model)
                encoders = {"claude": claude_response, "codex": codex_response, "mcode": mcode_response}
                response = agy_response(actor, call, answer) if gemini else encoders[protocol](model, index, call, answer)
                self.respond(response)

        return Handler


def setup(home, env, roles, landing, url):
    from agent_box import agy, config, external_config, runtime, text_delivery
    from agent_box.errors import AgentBoxError
    from agent_box.launch_options import parse_spec

    settings = config.Config()
    settings.workflow.enabled = True
    settings.workflow.merge_mode = landing
    settings.workflow.review.policy = "always"
    settings.workflow.review.github_provider = "local"
    settings.workflow.sync.policy = "always"
    settings.workflow.sync.events = ["plan"]
    settings.workflow.timeout_seconds = 65
    settings.credentials.github.token = True
    api = f"{url}/api/v3"
    settings.tracker = config.TrackerConfig(True, "github", {"github": config.TrackerConnection(api, KEY)})
    settings.agents.external_apis = external_config.parse_connections({"fixture": dict(
        enabled=True, api_key=KEY, models={
            model: {"context_window": 131072, "max_output_tokens": 2048} for model in ("actor", *roles)
        },
        codex=dict(url=f"{url}/v1", default_model="actor"),
        claude=dict(url=url, default_model="actor"),
        mcode=dict(url=f"{url}/v1", api_format="openai-completions", default_model="actor"),
        agy=dict(url=url, default_model="actor"),
    )})
    for role, provider in roles.items():
        settings.workflow.role(role).models = parse_spec(f"--{role}", f"{provider}@fixture:{role}:default")
    require(not settings.workflow.validate(settings.agents.external_apis), "Invalid workflow settings")
    try:
        text_delivery.require_store(settings)
    except AgentBoxError as exc:
        raise SmokeError(str(exc)) from None
    options = read_json(home / "smoke.json")
    if options["coordinator"] in PUBLIC_LAUNCH:
        container = options["mode"] == "box"
        if container and options["coordinator"] == "agy":
            require(runtime.KEEPER_PATH.is_file(), "Box Antigravity launch requires the mounted launcher checkout")
            require(agy.state_mounted(), "Box Antigravity launch requires a private writable .gemini bind mount")
            settings._agy_state_mounted = True
        # The fixture endpoints live inside the current namespace in both modes.
        settings.box.network.mode = "host"
        runtime.sync_tracker_runtime(settings, home / "seed", policy=True, container=container)
    else:
        config.save_config(settings)

    repo = home / "repo"
    repo.mkdir()
    write_json(repo / ".agent-box.json", dict(
        version=2, tracker=dict(provider="github", connections=dict(github=dict(url=api)),
                                project="octo/2", recursive=False),
    ))
    (home / "task.md").write_text("Write the requested garden total in total.txt only. Do not commit.")
    (home / "brief.md").write_text(
        "Changes and reasons: total.txt holds the requested sum.\n"
        "Technical risks: format or arithmetic error.\n"
        "Validation: exact bytes verified with Python.\n"
    )
    (home / "pr.md").write_text("The sample garden has fourteen pots.")
    entry = home / "stage.py"
    entry.write_text(f"import os, sys\nfrom pathlib import Path\ncommand = {launch_script('_stage')!r}\n"
                     "os.execv(command[0], [*command, str(Path(__file__).resolve().parent), *sys.argv[1:]])\n")

    git(repo, "init", "-q", "-b", "main", env=env)
    git(repo, "config", "user.name", "Demo", env=env)
    git(repo, "config", "user.email", "demo@example.invalid", env=env)
    git(repo, "add", ".agent-box.json", env=env)
    git(repo, "commit", "-qm", "Create the fixture", env=env)
    git(repo, "init", "--bare", "-q", "-b", "main", str(home / "origin.git"), env=env)
    git(repo, "remote", "add", "origin", str(home / "origin.git"), env=env)
    git(repo, "push", "-qu", "origin", "main", env=env)
    git(repo, "remote", "set-head", "origin", "main", env=env)
    return settings


def launch_coordinator(home, env, provider, executable, settings):
    from agent_box import external_launch

    if provider == "agy":
        args = ["--output-format", "json", "-p", PROMPT.decode()]
    elif provider == "claude":
        args = ["-p", "--model", "actor", "--output-format", "json", "--no-session-persistence",
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--permission-mode",
                "dontAsk", "--safe-mode", "--tools", "Bash", "--allowedTools", f"Bash({STAGE_COMMAND}:*)"]
    elif provider == "codex":
        server = launch_script("_mcp", home)
        args = ["exec", "--json", "--ephemeral", "--sandbox", "read-only", "--disable", "shell_tool",
                "-c", 'mcp_servers.scope.tools.stage.approval_mode="approve"',
                "-c", "mcp_servers.scope.command=" + json.dumps(server[0]),
                "-c", "mcp_servers.scope.args=" + json.dumps(server[1:]), "-"]
    else:
        args = ["exec", "--permission", "smart", "--no-ptc", "--input", "-", "--output-format", "json"]

    if provider in PUBLIC_LAUNCH:
        command = launch_script("_cli", "--host", "--no-tmux", "ext", "fixture", provider, *args)
        environment = env | {"AGENT_BOX_RUNTIME_CONFIG": str(home / "seed/config.json")}
        coordinator_process(command, input="" if provider == "agy" else PROMPT.decode(), env=environment,
                            cwd=home / "repo", label=f"{provider} agent-box launch")
        return

    private = home / "coordinator"
    private.mkdir()
    command, environment = external_launch.prepare([executable, *args], "fixture", provider, settings, private, env)
    if provider == "mcode":
        server = launch_script("_mcp", home)
        write_json(private / "profile/mcp.json",
                   {"mcpServers": {"scope": dict(command=server[0], args=server[1:], enabled=True)}})
    coordinator_process(command, input=PROMPT.decode(), env=environment,
                        cwd=home / "repo", label=f"{provider} coordinator")


def verify(fixture, env, repo_id, landing, mode):
    home = fixture.home
    stages = home / "stages"
    require(stages.is_file(), "Coordinator exited without completing any workflow stage")
    require(stages.read_text().split() == list(STAGES), "Incomplete stage sequence")
    task = fixture.tracker.issues[(repo_id, 1)]
    require(task["status"] == "Done" and task["state"] == "CLOSED", "Fixture issue was not closed")
    require(len(task.get("comments", [])) == 1 and REFERENCE in task["body"],
            "Expected one sync description edit and one journal comment")
    require(fixture.tracker.writes.count("UpdateIssue") == 2,
            "Expected one checklist write and one sync description edit")
    require(fixture.completed == {"actor", "worker", "reviewer", "sync"}, "Missing terminal role results")
    review = read_json(home / "review.json")
    repo = home / "repo"
    head = git(repo, "rev-parse", "HEAD", env=env)
    remote = git(repo, "ls-remote", "origin", "refs/heads/main", env=env).split()
    require(bool(remote) and remote[0] == head == review["head"]
            and git(repo, "status", "--porcelain", env=env) == ""
            and git(repo, "show", f"{head}:total.txt", env=env) == "14",
            "Reviewed head or final Git state did not match")
    if landing == "github":
        require(read_json(home / "pr.json")["state"] == "MERGED", "Fixture PR was not merged")
    print("ROUTES", " ".join(f"{key}={value}" for key, value in fixture.roles.items() if key != "scout"),
          f"review={review['verdict']} tracker=Done/CLOSED head={head}", flush=True)
    if fixture.coordinator in PUBLIC_LAUNCH:
        session = read_json(home / "session.json")
        if fixture.coordinator == "agy" and mode == "box":
            conversation = session.pop("conversation")
            require(re.fullmatch(r"[A-Za-z0-9_-]+", conversation), "Invalid Antigravity conversation ID")
            transcript = home / ".gemini/antigravity-cli/brain" / conversation / ".system_generated/logs/transcript.jsonl"
            require(transcript.is_file() and transcript.stat().st_size > 0,
                    "Antigravity did not write its conversation transcript to the fixture .gemini bind")
            session["state"] = "native-transcript"
        require(not (home / "agent-config/config.json").exists(), "Fixture launch wrote a saved host configuration")
        print("LAUNCH", " ".join(f"{key}={value}" for key, value in session.items()), flush=True)
    else:
        print("TRANSPORT", fixture.coordinator, flush=True)


def run_fixture(home):
    isolated_paths(home)
    from agent_box import agy_launch
    from github_fixtures import REPO, WritableGitHub, issue

    options = read_json(home / "smoke.json")
    actor, landing = options["coordinator"], options["landing"]
    roles = {
        "worker": "claude" if actor == "agy" else "agy",
        "reviewer": options["reviewer"],
        "sync": "codex" if actor == "agy" else "agy",
        "scout": "claude" if actor == "agy" else "agy",
    }
    required = set(roles.values()) | {actor, "git", "python3"}
    executables = {name: shutil.which(agy_launch.binary_name() if name == "agy" else name)
                   for name in required}
    missing = sorted(name for name, executable in executables.items() if executable is None)
    require(not missing, f"Missing required executables on PATH: {', '.join(missing)}")

    tracker = WritableGitHub([issue(1, title="Garden total", body=TASK, status="Ready")], login="demo-user")
    fixture = ModelFixture(home, Path(options["state"]), actor, roles, tracker)
    with ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler()) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            settings = setup(home, os.environ, roles, landing, url)
            launch_coordinator(home, os.environ, actor, executables[actor], settings)
            require(not fixture.errors, fixture.errors[0] if fixture.errors else "")
            verify(fixture, os.environ, REPO, landing, options["mode"])
        except (SmokeError, OSError, KeyError, ValueError, IndexError) as exc:
            stages = (home / "stages").read_text().split() if (home / "stages").exists() else []
            message = fixture.errors[0] if fixture.errors else str(exc) if isinstance(exc, SmokeError) else type(exc).__name__
            raise SmokeError(f"{message}. Completed stages: {', '.join(stages) or 'none'}") from None
        finally:
            server.shutdown()
            thread.join()
    print("VERIFIED", options["mode"], landing, actor, flush=True)


def box_agy_home(home):
    import pwd

    def private(directory):
        return (directory.is_dir() and directory.resolve() == directory
                and directory.stat().st_uid == os.getuid() and not directory.stat().st_mode & 0o077)

    gemini = home / ".gemini"
    require(home.parent == Path("/tmp") and home.name.startswith("ab-flow-")
            and private(home) and private(gemini) and set(home.iterdir()) == {gemini}
            and not any(gemini.iterdir()), "--agy-home requires a private fixture directory with only an empty .gemini mount")
    try:
        passwd_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        passwd_home = None
    require(passwd_home == home, "--agy-home must match the current user's passwd home; mount the fixture /etc/passwd")
    return home


def main(argv):
    if argv and argv[0] in ("_fixture", "_cli", "_stage", "_mcp"):
        action, *args = argv
        if action in ("_mcp", "_stage"):
            require(args, "Internal helper requires a fixture directory")
            home = fixture_home(Path(args.pop(0)))
        else:
            home = fixture_home()
        if action == "_fixture":
            return run_fixture(home)
        if action == "_cli":
            return fixture_cli(home, args)
        isolated_paths(home)
        if action == "_stage":
            require(len(args) == 1 and args[0] in STAGES, "Unknown fixture stage")
            try:
                return stage_step(home, args[0])
            except (SmokeError, OSError, KeyError, TypeError) as exc:
                message = str(exc) if isinstance(exc, SmokeError) else type(exc).__name__
                (home / "stage-error.txt").write_text(message, encoding="utf-8")
                raise SmokeError(message) from None
        return stage_server(home)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Opt in to installed CLIs and temporary local services")
    parser.add_argument("--mode", choices=("host", "box"), required=True,
                        help="Run directly on the host, or from an existing disposable rootless box")
    parser.add_argument("--coordinator", choices=PROVIDERS, required=True)
    parser.add_argument("--landing", choices=("local", "github"), required=True,
                        help="Select local Git landing or the simulated GitHub PR path")
    parser.add_argument("--reviewer", choices=("agy", "mcode"),
                        help="Antigravity coordinator only, default agy")
    parser.add_argument("--work-store", type=Path,
                        help="Empty private bind mount for disposable workflow state in box mode")
    parser.add_argument("--agy-home", type=Path,
                        help="Private passwd home with an empty writable .gemini bind for an agy box coordinator")
    args = parser.parse_args(argv)
    if not args.run:
        parser.error("--run is required to execute the smoke")
    if args.reviewer and args.coordinator != "agy":
        parser.error("--reviewer is only configurable for an agy coordinator")
    if (args.mode == "box") != Path("/run/.containerenv").is_file():
        parser.error("--mode box must run inside the disposable Podman box and --mode host outside it")
    if (args.mode == "box") != (args.work_store is not None):
        parser.error("--work-store is required in box mode and uses the empty disposable bind mount")
    if (args.mode == "box" and args.coordinator == "agy") != (args.agy_home is not None):
        parser.error("--agy-home is required for an agy box coordinator")

    # Anchor lookup before changing working directories. Child processes receive only
    # the private fixture inputs, including a PATH chosen by the caller.
    search = os.pathsep.join(str(Path(entry).absolute()) for entry in os.get_exec_path())
    with cancellation_signal() as cancelled:
        home_context = (nullcontext(box_agy_home(args.agy_home)) if args.agy_home else
                        tempfile.TemporaryDirectory(prefix="ab-flow-", dir="/tmp"))
        with home_context as directory:
            home = Path(directory)
            state = home / "workflow"
            if args.work_store is not None:
                import pwd

                store = args.work_store.resolve(strict=True)
                passwd_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
                require(store.is_dir() and store.stat().st_uid == os.getuid() and not store.stat().st_mode & 0o077,
                        "--work-store requires a private directory owned by the current user")
                require(passwd_home == Path("/") or not store.is_relative_to(passwd_home),
                        "--work-store must be outside the account's home")
                require(not any(store.iterdir()), "--work-store must be empty before the smoke starts")
                state = store
            write_json(home / "smoke.json", dict(
                mode=args.mode, landing=args.landing, coordinator=args.coordinator,
                reviewer=args.reviewer or ("agy" if args.coordinator == "agy" else "codex"),
                state=str(state), search=search,
            ))
            env = fixture_env(home, state, search)
            if signum := cancelled():
                return 128 + signum
            result = fixture_process(home, env, cancelled)
        return 128 + signum if (signum := cancelled()) else result


if __name__ == "__main__":
    os.umask(0o077)
    try:
        raise SystemExit(main(sys.argv[1:]))
    except SmokeError as error:
        print(f"Smoke failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    except OSError as error:
        print(f"Smoke failed: {type(error).__name__} (errno {error.errno})", file=sys.stderr)
        raise SystemExit(1) from None
