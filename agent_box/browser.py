"""Host-owned Playwright containers; workspace clients forward only MCP bytes."""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from . import browser_profiles, host_podman, runtime_bundle, personal_browser
from .atomicio import atomic_write_json
from .errors import AgentBoxError
from .mounts import MountSpec, plan_mounts
from .paths import PACKAGE_ROOT, STATE_ROOT


IMAGE = "mcr.microsoft.com/playwright/mcp@sha256:e2b408bd18452f9fcdbdda0d00c8377c430aaa6525cdc647e06557e4ec240fd3"
LABEL = "io.agent-box.browser"
SERVER = "agent_box_browser"
FREEHAND_SOCKET = "AGENT_BOX_FREEHAND_BROWSER_SOCKET"
CONTAINER_REMOVE_TIMEOUT = 20
# Allow the opener and Podman to finish, with time for the worker itself to exit.
SHUTDOWN_TIMEOUT = personal_browser.OPENER_SHUTDOWN_TIMEOUT + CONTAINER_REMOVE_TIMEOUT + 5


def ensure_image():
    host_podman.require()
    result = subprocess.run(["podman", "image", "exists", IMAGE], capture_output=True, text=True)
    if result.returncode == 0:
        return
    if result.returncode != 1:
        raise AgentBoxError("cannot inspect the browser image: " + result.stderr.strip())
    print("agent-box: downloading the Playwright browser image (first use)...", file=sys.stderr)
    result = subprocess.run(["podman", "pull", IMAGE], stdout=sys.stderr)
    if result.returncode:
        raise AgentBoxError("browser image download failed; retry online or disable browsing with --no-browser / --no-personal-browser")


def container_command(directory, project, cwd, mounts, *, container="", workspace="", personal=False, output_dir=None):
    """A sibling browser must not inherit the workspace's other host access."""
    name = "agent-box-browser-" + uuid.uuid4().hex[:20]
    argv = ["podman", "run", "--rm", "-i", "--pull=never", "--name", name,
            "--label", f"{LABEL}=true", "--label", f"io.agent-box.browser.workspace={workspace}",
            "--label", f"io.agent-box.browser.mode={'workspace' if container else 'host'}",
            "--network=" + (f"container:{container}" if container and not personal else "host"),
            "--userns=keep-id:uid=1000,gid=1000", "--user=1000:1000",
            "--cap-drop=all", "--security-opt=no-new-privileges", "--shm-size=256m",
            "--workdir", str(cwd)]
    output_dir = Path(directory) / "output" if output_dir is None else output_dir
    selected = plan_mounts([MountSpec(Path(project), False, "project"), *mounts,
                            MountSpec(output_dir, False, "browser output")])
    from . import runtime
    runtime.protect_mounts({mount.path: (mount.path, mount.read_only) for mount in selected})
    for mount in selected:
        if "," in str(mount.path):
            raise AgentBoxError("browser bind paths containing commas are unsupported")
        argv += ["--mount", f"type=bind,src={mount.path},dst={mount.path},ro={'true' if mount.read_only else 'false'}"]
    # MCP roots only describe the client's cwd; the container's bind set is
    # the boundary that also admits explicitly selected upload directories.
    mode = (["--extension", "--browser", "chromium", "--executable-path", "/agent-box-opener/open"]
            if personal else ["--isolated"])
    argv += [IMAGE, *mode, "--allow-unrestricted-file-access",
             "--output-dir", str(output_dir)]
    return argv


def remove_container(argv):
    name = argv[argv.index("--name") + 1]
    subprocess.run(["podman", "rm", "--force", "--ignore", name],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=CONTAINER_REMOVE_TIMEOUT)


def create_container(argv):
    """Make the final checked binds visible to host-state admission before starting MCP."""
    from . import runtime
    from .mounts import MountError, podman_bind_mounts
    try:
        binds = podman_bind_mounts(argv)
    except MountError as exc:
        raise AgentBoxError(str(exc)) from exc
    with runtime.mount_admission_lock():
        runtime.protect_mounts(binds)
        result = subprocess.run(["podman", "create", *argv[2:]], stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if result.returncode:
            raise AgentBoxError(f"could not create browser container: {result.stderr.strip()}")
    return ["podman", "start", "--attach", "--interactive", argv[argv.index("--name") + 1]]


def stop(workspace, mode):
    """Explicit workspace stop also recovers containers from a killed supervisor."""
    result = subprocess.run(["podman", "ps", "-aq", "--filter", f"label={LABEL}=true",
                             "--filter", f"label=io.agent-box.browser.workspace={workspace}",
                             "--filter", f"label=io.agent-box.browser.mode={mode}"],
                            capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise AgentBoxError("could not inspect browser containers: " + result.stderr.strip())
    ids = result.stdout.split()
    if ids:
        result = subprocess.run(["podman", "rm", "--force", "--ignore", *ids],
                                capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise AgentBoxError("could not stop browser containers: " + result.stderr.strip())


def process_identity(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def owner_alive(owner):
    if owner["identity"] and process_identity(owner["pid"]) == owner["identity"]:
        return True
    if owner["session"]:
        from .runtime import tmux_session_exists
        if root := owner.get("host_root"):
            return tmux_session_exists(None, owner["session"], host_root=Path(root))
        return tmux_session_exists(owner["container"], owner["session"])
    return False


def renamed(argv):
    """Overlapping containers from one prepared command must not share the name that cleanup removes."""
    argv = list(argv)
    argv[argv.index("--name") + 1] = "agent-box-browser-" + uuid.uuid4().hex[:20]
    return argv


def browser_tools(argv, client, started=lambda _process: None, *, cleanup=None):
    """The pinned image's tools, read once without starting any profile's connection."""
    cache = STATE_ROOT / "runtime" / "browser-tools" / f"{IMAGE.rsplit(':', 1)[1]}.json"
    with suppress(OSError, ValueError):
        tools = json.loads(cache.read_text())
        if isinstance(tools, list) and tools:
            return tools
    argv = renamed(argv)
    process = timer = None
    try:
        process = subprocess.Popen(create_container(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        started(process)
        timer = threading.Timer(browser_profiles.START_TIMEOUT, process.kill)
        timer.start()
        for message in ({"id": 1, "method": "initialize", "params": client}, {"method": "notifications/initialized"},
                        {"id": 2, "method": "tools/list", "params": {}}):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        process.stdin.flush()
        for line in process.stdout:
            reply = json.loads(line)
            if reply.get("id") == 2:
                tools = reply["result"]["tools"]
                cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                atomic_write_json(cache, tools, 0o600)
                return tools
        raise ValueError("the browser container ended before listing its tools")
    except KeyError:
        raise ValueError("the browser container returned no tool list") from None
    finally:
        if timer is not None:
            timer.cancel()
        if process is not None:
            browser_profiles.end_process(process)
        (cleanup or remove_container)(argv)


def relay(argv, desktop, source, sink):
    """One connection over several profiles, each with its own container and opener."""
    profiles = {profile["id"]: profile for profile in desktop["profiles"]}
    asked, left = set(), []

    def remove_or_retry(own):
        try:
            remove_container(own)
        except subprocess.TimeoutExpired:
            # The relay can keep answering while cleanup waits for the session to end.
            left.append(own)

    def start(ident):
        personal_browser.require_extension(profiles[ident], asked)
        own = renamed(argv)
        opening = personal_browser.opener(own, profiles[ident])
        actual = opening.__enter__()

        def release():
            opening.__exit__(None, None, None)
            remove_or_retry(own)

        try:
            return subprocess.Popen(create_container(actual), stdin=subprocess.PIPE, stdout=subprocess.PIPE), release
        except BaseException:
            release()
            raise

    def finished():
        for own in left:
            try:
                remove_container(own)
            except subprocess.TimeoutExpired:
                print("agent-box: a personal browser container could not be removed in time", file=sys.stderr)

    def tools(client):
        def started(process):
            session.probe = process
            if session.stopping:
                process.kill()

        return browser_tools(argv, client, started, cleanup=remove_or_retry)

    session = browser_profiles.Relay(source, sink, [(ident, profile["label"]) for ident, profile in profiles.items()],
                                  start, tools, desktop["note"],
                                     lambda ident: personal_browser.NOT_READY.get(personal_browser.readiness(profiles[ident])))
    session.finished = finished
    return session


def several(desktop):
    return bool(desktop) and len(desktop["profiles"]) > 1


def single(desktop):
    return desktop["profiles"][0] if desktop else None


def pump_output(source, send, profile):
    for line in source:
        if personal_browser.TOKEN_TIMEOUT.encode() in line:
            with suppress(ValueError):
                message = json.loads(line)
                if personal_browser.explain_timeout(message, profile["id"], profile["label"]):
                    line = json.dumps(message).encode() + b"\n"
        send(line)


def serve_single(connection, command, owner, profile):
    process = subprocess.Popen(command, stdin=connection, stdout=subprocess.PIPE if profile else connection)
    work = None

    def output():
        with process.stdout, suppress(OSError):
            pump_output(process.stdout, connection.sendall, profile)

    try:
        if profile:
            work = threading.Thread(target=output, daemon=True)
            work.start()
        while process.poll() is None and owner_alive(owner):
            time.sleep(.5)
        while work is not None and work.is_alive() and owner_alive(owner):
            work.join(.5)
    finally:
        if work is not None:
            # If the owner left, a blocked socket write must not hold up cleanup.
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        browser_profiles.stop_process(process)
        if work is not None and work.ident is not None:
            work.join(1)


def serve(directory, argv, owner, desktop=None):
    """Fixed launch policy is received at spawn, never from a workspace-writable file."""
    directory = Path(directory)
    os.chdir(directory)

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind("mcp.sock")
            os.chmod("mcp.sock", 0o600)
            listener.listen(1)
            listener.settimeout(1)
            while owner_alive(owner):
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                if several(desktop):
                    serve_relay(connection, argv, desktop, owner)
                    continue
                profile = single(desktop)
                with connection, personal_browser.opener(argv, profile) as actual:
                    try:
                        command = create_container(actual)
                    except AgentBoxError as exc:
                        print(f"agent-box: {exc}", file=sys.stderr)
                        continue
                    serve_single(connection, command, owner, profile if personal_browser.TOKEN_ARGUMENT in actual else None)
                    remove_container(argv)
    finally:
        remove_container(argv)
        (directory / "mcp.sock").unlink(missing_ok=True)


def serve_relay(connection, argv, desktop, owner):
    with connection, connection.makefile("rb") as source, connection.makefile("wb") as sink:
        session = relay(argv, desktop, source, sink)
        work = threading.Thread(target=session.run, daemon=True)
        work.start()
        try:
            while work.is_alive() and owner_alive(owner):
                work.join(.5)
        finally:
            session.abandon()
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            work.join(SHUTDOWN_TIMEOUT)


def box_client(directory):
    """Resolve the relay independently of the provider's PATH and Python startup hooks."""
    return ["/usr/bin/python3", "-I", "-S", str(directory / "client.py"), str(directory / "mcp.sock")]


def prepare(directory, project, cwd, mounts=(), *, container="", workspace="", session="", desktop=None, output_dir=None,
            host_root=None):
    """Prepare one invocation; host stdio naturally follows the agent/tmux lifetime."""
    ensure_image()
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    output_dir = directory / "output" if output_dir is None else output_dir
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = container_command(directory, project, cwd, list(mounts), container=container, workspace=workspace,
                             personal=bool(desktop), output_dir=output_dir)
    bundle = runtime_bundle.prepare(PACKAGE_ROOT, STATE_ROOT / "runtime/launcher", managed=True)
    # Keep the immutable package visible in argv after the broker changes cwd.
    # The same bundle can be mounted as the box's verified Herdr runtime.
    launcher = [str(Path(sys.executable).resolve()), "-B", "-I", "-S", str(bundle / "__main__.py"), "_browser"]
    # Freehand's shared registration needs a session socket in both modes.
    if not container and host_root is None:
        # The absolute package runner survives an installer replacing its old tree.
        command = [*launcher, "run", json.dumps(argv), json.dumps(desktop)]
    else:
        client = directory / "client.py"
        shutil.copyfile(PACKAGE_ROOT / "browser_client.py", client)
        command = box_client(directory)
        owner = {"pid": os.getpid(), "identity": process_identity(os.getpid()),
                 "container": container, "session": session}
        if host_root is not None:
            owner["host_root"] = str(host_root)
        with (directory / "broker.log").open("ab") as log:
            child = subprocess.Popen([*launcher, "serve", str(directory), json.dumps(argv), json.dumps(owner), json.dumps(desktop)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, cwd=bundle.parent)
        deadline = time.monotonic() + 5
        while not (directory / "mcp.sock").exists():
            if child.poll() is not None or time.monotonic() >= deadline:
                child.terminate()
                raise AgentBoxError(f"browser broker failed; see {directory / 'broker.log'}")
            time.sleep(.05)
    return command


def run(argv, desktop=None):
    # Codex may reuse one MCP command across overlapping resumed threads.
    # Identity and cleanup must belong to this process, not the prepared command.
    argv = renamed(argv)
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(0)

    def finish():
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    try:
        if several(desktop):
            session = relay(argv, desktop, sys.stdin.buffer, sys.stdout.buffer)
            session.finishing = finish
            session.run()
            return 0
        profile = single(desktop)
        with personal_browser.opener(argv, profile) as actual:
            process = None
            try:
                command = create_container(actual)
                if personal_browser.TOKEN_ARGUMENT not in actual:
                    return subprocess.call(command)

                def send(line):
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()

                process = subprocess.Popen(command, stdout=subprocess.PIPE)
                pump_output(process.stdout, send, profile)
                return process.wait()
            finally:
                # EOF can start cleanup just before the observer sends SIGTERM.
                finish()
                if process is not None:
                    browser_profiles.end_process(process)
    except AgentBoxError as exc:
        print(f"agent-box: {exc}", file=sys.stderr)
        return 1
    finally:
        remove_container(argv)


def diagnose():
    """An offline real Chromium launch; diagnostics never download an image."""
    script = """const {chromium}=require(require.resolve('playwright',{paths:['/app']}));
const timer=setTimeout(()=>process.exit(2),20000);
(async()=>{const b=await chromium.launch({headless:true,executablePath:chromium.executablePath(),args:['--no-sandbox']});
try {const p=await b.newPage();await p.goto('data:text/html,<h1>agent-box</h1>');
if(await p.textContent('h1')!=='agent-box')throw Error('unexpected page');
console.log(b.version());}finally {await b.close();clearTimeout(timer);}})()
.catch(e=>{console.error(e.message);process.exit(1)});"""
    name = "agent-box-browser-check-" + uuid.uuid4().hex[:12]
    argv = ["podman", "run", "--rm", "--pull=never", "--name", name,
            "--label", f"{LABEL}=true", "--network=none",
            "--userns=keep-id:uid=1000,gid=1000", "--cap-drop=all",
            "--security-opt=no-new-privileges", "--entrypoint=node", IMAGE, "-e", script]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if result.returncode:
            return "browser: FAILED (" + result.stderr.strip()[-700:] + "; enable browser and launch once to fetch its image)"
        return "browser: OK (isolated container, Chromium " + result.stdout.strip() + ")"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "browser: FAILED (" + str(exc) + ")"
    finally:
        try:
            remove_container(argv)
        except (OSError, subprocess.SubprocessError):
            pass


def main(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("freehand")
    direct = sub.add_parser("run")
    direct.add_argument("command")
    direct.add_argument("desktop", nargs="?", default="null")
    broker = sub.add_parser("serve")
    broker.add_argument("directory")
    broker.add_argument("command")
    broker.add_argument("owner")
    broker.add_argument("desktop", nargs="?", default="null")
    options = parser.parse_args(args)
    if options.action == "freehand":
        from . import browser_client
        if os.path.isabs(endpoint := os.environ.get(FREEHAND_SOCKET, "")):
            return browser_client.connect(Path(endpoint))
        return browser_client.empty_server()
    if options.action == "run":
        return run(json.loads(options.command), json.loads(options.desktop))
    serve(options.directory, json.loads(options.command), json.loads(options.owner), json.loads(options.desktop))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
