"""Run unittest discovery with disposable integration paths and pipe-backed stdio."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parent.parent


def isolated_environment(directory):
    # Assertion failures may render the entire child environment. Provider
    # credentials have arbitrary names, so only pass fixture settings.
    env = {"LC_ALL": "C.UTF-8", "HOME": str(directory)}
    for name, child in {
        "XDG_CONFIG_HOME": "xdg-config", "XDG_DATA_HOME": "xdg-data",
        "XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "xdg-state",
        "AGENT_BOX_STATE_DIR": "state", "AGENT_BOX_CONFIG_DIR": "config",
        "AGENT_BOX_WORKFLOW_STATE": "workflow", "AGENT_BOX_AGENTS_DIR": "agents",
        "HERDR_APP_HOME": "herdr-app", "CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex",
        "MINIMAX_DATA_DIR": "minimax",
        "CODEX_AUTH_PATH": "codex/auth.json",
        "CLAUDE_CREDENTIALS_PATH": "claude/.credentials.json",
    }.items():
        env[name] = str(directory / child)
    # Keep subprocess discovery independent of developer-installed commands; the
    # guard directory shadows the host's podman.
    env["PATH"] = os.pathsep.join((str(directory / "guard-bin"), str(directory / "bin"), os.defpath))
    env["PYTHONPATH"] = str(ROOT)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def reload_test_paths():
    """Recompute environment-derived paths while retaining the runner's fixed roots."""
    from agent_box import paths

    private_root, lock_root = paths.HOST_PRIVATE_STATE_ROOT, paths.HOST_LOCK_ROOT
    profiles_home = paths.MCODE_PROFILES_HOME
    agy_root = paths.CONTAINER_AGY_ROOT
    freehand_home = paths.FREEHAND_HOME
    runtime_dir = paths.HOST_RUNTIME_DIR
    try:
        return importlib.reload(paths)
    finally:
        paths.HOST_PRIVATE_STATE_ROOT = private_root
        paths.HOST_LOCK_ROOT = lock_root
        paths.MCODE_PROFILES_HOME = profiles_home
        paths.CONTAINER_AGY_ROOT = agy_root
        paths.FREEHAND_HOME = freehand_home
        paths.HOST_RUNTIME_DIR = runtime_dir


def isolate_fixed_paths():
    from agent_box import links, paths, sessions

    # These defaults deliberately use passwd home in production, not env paths.
    directory = Path(os.environ["AGENT_BOX_STATE_DIR"]).parent
    links.LINKS_RUNTIME_DIR = directory / "links"
    paths.HOST_PRIVATE_STATE_ROOT = directory / "private-host-state"
    paths.HOST_LOCK_ROOT = directory / "host-locks"
    paths.MCODE_PROFILES_HOME = directory
    paths.CONTAINER_AGY_ROOT = directory / ".gemini"
    paths.FREEHAND_HOME = directory / ".freehand"
    # The desktop bus lives here: a fixture launch must never read the real keyring.
    paths.HOST_RUNTIME_DIR = directory / "run"
    # tmux keeps a socket file per server name after the server exits, and
    # fixture roots give every run new names: keep them out of the real /tmp/tmux-UID.
    sessions.HOST_TMUX_TMPDIR = os.environ.get("TMUX_TMPDIR")
    # Fixtures may create a handoff before running the launcher's first admission.
    paths.HOST_LOCK_ROOT.mkdir(mode=0o700, exist_ok=True)


def hide_own_task_worktree():
    """Fixtures treat the suite's checkout as a plain clone, even inside a managed task worktree.

    Validation of a task runs in its worktree, where managed-checkout detection
    would otherwise route mocked provider launches through real Git inventory.
    Fixture worktrees elsewhere keep the real detection.
    """
    from agent_box import workflow_state

    detect = workflow_state._in_worktree_directory
    workflow_state._in_worktree_directory = lambda path: detect(path) and not Path(path).resolve().is_relative_to(ROOT)


def run_child(arguments):
    import json
    import unittest

    sys.path.insert(0, str(ROOT))
    isolate_fixed_paths()
    hide_own_task_worktree()
    report = None
    if arguments[:1] == ["--result"]:
        report, arguments = Path(arguments[1]), arguments[2:]
    program = unittest.main(module=None, argv=[sys.argv[0], *arguments], exit=report is None)
    # Counts travel outside stdout, where a test's own output could imitate a summary.
    result = program.result
    report.write_text(json.dumps({"run": result.testsRun, "errors": len(result.errors),
                                  "failures": len(result.failures) + len(result.unexpectedSuccesses)}))
    sys.exit(not result.wasSuccessful())


@contextmanager
def child_process(arguments, *, report=False):
    # The runner owns the socket root so it disappears even when a child dies.
    # A long inherited TMPDIR would push socket paths past the 107-byte limit.
    with (tempfile.TemporaryDirectory(prefix="agent-box-tests-") as tmp,
          tempfile.TemporaryDirectory(prefix="abt-", dir="/tmp") as tmux):
        if report:
            arguments = ["--result", str(Path(tmp) / "result.json"), *arguments]
        # A test that reaches the real podman passes only where Podman happens
        # to work, as launch tests did until CI ran on a host without it.
        podman = Path(tmp) / "guard-bin" / "podman"
        podman.parent.mkdir()
        podman.write_text("#!/bin/sh\necho 'a test reached the real podman; patch it out' >&2\nexit 127\n")
        podman.chmod(0o755)
        command = [sys.executable, str(Path(__file__).resolve()), "--child", *arguments]
        # Pipes keep the suite noninteractive even when this wrapper has a PTY;
        # individual terminal tests create their own PTYs.
        with subprocess.Popen(command, cwd=ROOT, env={**isolated_environment(Path(tmp)), "TMUX_TMPDIR": tmux},
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            try:
                yield process, Path(tmp) / "result.json"
            except KeyboardInterrupt:
                process.kill()
                raise


def run_module(name, stopped):
    if stopped.is_set():
        return
    with child_process(["discover", "-s", "tests", "-p", name], report=True) as (process, report):
        # Only the main thread receives Ctrl-C. Bound the wait so workers can
        # stop their children before the executor joins them.
        while not stopped.is_set():
            try:
                output, _ = process.communicate(timeout=0.5)
                return process.returncode, output.decode("utf-8", errors="replace"), read_report(report)
            except subprocess.TimeoutExpired:
                continue
        process.kill()


def read_report(path):
    import json

    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def module_counts(returncode, report):
    """A child without its result file crashed or exited early, so it counts as an error."""
    if not isinstance(report, dict):
        return 0, 0, 1
    count, failures, errors = (report.get(key, 0) for key in ("run", "failures", "errors"))
    if returncode and not (failures or errors):
        errors = 1
    return count, failures, errors


def run_modules(jobs):
    start = time.monotonic()
    modules = sorted((ROOT / "tests").glob("test_*.py"), key=lambda path: path.stat().st_size, reverse=True)
    total = failures = errors = 0
    failed = []
    stopped = threading.Event()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        try:
            pending = {pool.submit(run_module, path.name, stopped): path.name for path in modules}
            for future in as_completed(pending):
                name = pending.pop(future)
                try:
                    returncode, output, report = future.result()
                except OSError as exc:
                    # A child that cannot start is one module's error, not the end of the summary.
                    returncode, output, report = None, f"cannot start the module's child: {exc}\n", None
                count, module_failures, module_errors = module_counts(returncode, report)
                total += count
                failures += module_failures
                errors += module_errors
                if module_failures or module_errors:
                    failed.append(name)
                    print(f"--- {name} (exit {returncode}) ---\n{output}", flush=True)
        except KeyboardInterrupt:
            return 130
        finally:
            stopped.set()

    if failed:
        print("Failed modules:", ", ".join(sorted(failed)))
    print(f"Ran {total} tests in {time.monotonic() - start:.3f}s\n")
    if failed:
        print(f"FAILED (failures={failures}, errors={errors})")
        return 1
    print("OK")
    return 0


def main(arguments):
    if arguments:
        with child_process(arguments) as (process, _):
            for line in process.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return process.wait()

    try:
        jobs = int(os.environ.get("AGENT_BOX_TEST_JOBS", os.cpu_count() or 1))
    except ValueError:
        print("AGENT_BOX_TEST_JOBS must be an integer", file=sys.stderr)
        return 2
    return run_modules(max(1, jobs))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        run_child(sys.argv[2:])
    else:
        raise SystemExit(main(sys.argv[1:]))
