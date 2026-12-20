"""Run unittest discovery with disposable integration paths and pipe-backed stdio."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import importlib
import os
from pathlib import Path
import re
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
    try:
        return importlib.reload(paths)
    finally:
        paths.HOST_PRIVATE_STATE_ROOT = private_root
        paths.HOST_LOCK_ROOT = lock_root
        paths.MCODE_PROFILES_HOME = profiles_home
        paths.CONTAINER_AGY_ROOT = agy_root


def isolate_fixed_paths():
    from agent_box import links, paths

    # These defaults deliberately use passwd home in production, not env paths.
    directory = Path(os.environ["AGENT_BOX_STATE_DIR"]).parent
    links.LINKS_RUNTIME_DIR = directory / "links"
    paths.HOST_PRIVATE_STATE_ROOT = directory / "private-host-state"
    paths.HOST_LOCK_ROOT = directory / "host-locks"
    paths.MCODE_PROFILES_HOME = directory
    paths.CONTAINER_AGY_ROOT = directory / ".gemini"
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
    import unittest

    sys.path.insert(0, str(ROOT))
    isolate_fixed_paths()
    hide_own_task_worktree()
    unittest.main(module=None, argv=[sys.argv[0], *arguments])


@contextmanager
def child_process(arguments):
    with tempfile.TemporaryDirectory(prefix="agent-box-tests-") as tmp:
        # A test that reaches the real podman passes only where Podman happens
        # to work, as launch tests did until CI ran on a host without it.
        podman = Path(tmp) / "guard-bin" / "podman"
        podman.parent.mkdir()
        podman.write_text("#!/bin/sh\necho 'a test reached the real podman; patch it out' >&2\nexit 127\n")
        podman.chmod(0o755)
        command = [sys.executable, str(Path(__file__).resolve()), "--child", *arguments]
        # Pipes keep the suite noninteractive even when this wrapper has a PTY;
        # individual terminal tests create their own PTYs.
        with subprocess.Popen(command, cwd=ROOT, env=isolated_environment(Path(tmp)),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            try:
                yield process
            except KeyboardInterrupt:
                process.kill()
                raise


def run_module(name, stopped):
    if stopped.is_set():
        return
    with child_process(["discover", "-s", "tests", "-p", name]) as process:
        # Only the main thread receives Ctrl-C. Bound the wait so workers can
        # stop their children before the executor joins them.
        while not stopped.is_set():
            try:
                output, _ = process.communicate(timeout=0.5)
                return process.returncode, output.decode("utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                continue
        process.kill()


def module_counts(returncode, output):
    # Buffered test output may follow unittest's report on the combined pipe.
    results = re.findall(r"^Ran (\d+) tests? in \d+(?:\.\d+)?s\n\n(OK|FAILED)(?: \((.*)\))?$",
                         output, re.MULTILINE)
    if not results:
        return 0, 0, 1
    count, status, details = results[-1]
    counts = {key: int(value) for key, value in re.findall(r"([a-z][a-z ]*)=(\d+)", details)}
    failures = counts.get("failures", 0) + counts.get("unexpected successes", 0)
    errors = counts.get("errors", 0)
    if (returncode or status == "FAILED") and not (failures or errors):
        errors = 1
    return int(count), failures, errors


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
                returncode, output = future.result()
                count, module_failures, module_errors = module_counts(returncode, output)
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
        with child_process(arguments) as process:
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
