"""Run unittest discovery with disposable integration paths and pipe-backed stdio."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import importlib
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parent.parent
# Small enough that no module's part sets the wall time, large enough that
# starting an interpreter stays cheap beside the tests it runs.
PART_TESTS = 25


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


def part_loader(index, count, plan):
    """A loader that keeps every count-th discovered test, starting at index.

    The child discovers the whole module itself, so inheritance, load_tests and
    class fixtures behave as in one process; a stride spreads a slow class over
    the parts.
    """
    import unittest

    def cases(suite):
        for item in suite:
            yield from cases(item) if isinstance(item, unittest.TestSuite) else (item,)

    class PartLoader(unittest.TestLoader):
        def discover(self, *args, **kwargs):
            found = list(cases(super().discover(*args, **kwargs)))
            part = found[index::count]
            plan.update(total=len(found), planned=len(part))
            return self.suiteClass(part)

    return PartLoader()


def run_child(arguments):
    import json
    import unittest

    sys.path.insert(0, str(ROOT))
    isolate_fixed_paths()
    hide_own_task_worktree()
    report = None
    plan = {}
    loader = unittest.defaultTestLoader
    if arguments[:1] == ["--result"]:
        report, arguments = Path(arguments[1]), arguments[2:]
    if arguments[:1] == ["--part"]:
        loader = part_loader(int(arguments[1]), int(arguments[2]), plan)
        arguments = arguments[3:]
    program = unittest.main(module=None, argv=[sys.argv[0], *arguments], testLoader=loader,
                            exit=report is None)
    # Counts travel outside stdout, where a test's own output could imitate a summary.
    result = program.result
    report.write_text(json.dumps({
        **plan, "run": result.testsRun, "errors": len(result.errors),
        "failures": len(result.failures) + len(result.unexpectedSuccesses),
        # A skipped setUpClass or setUpModule reports one entry instead of running its tests.
        "fixture_skipped": any(not isinstance(test, unittest.TestCase) for test, _ in result.skipped),
    }))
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


def module_parts(modules):
    """One (module, index, count) per child, the largest module's parts first.

    The number of test definitions only decides how many parts a module gets:
    each child discovers the real tests, so an inexact count costs balance, not
    coverage.
    """
    parts = []
    for path in sorted(modules, key=lambda path: path.stat().st_size, reverse=True):
        definitions = len(re.findall(r"^\s*(?:async )?def test", path.read_text(errors="replace"), re.M))
        count = max(1, math.ceil(definitions / PART_TESTS))
        parts.extend((path.name, index, count) for index in range(count))
    return parts


def run_part(name, index, count, stopped):
    if stopped.is_set():
        return
    arguments = ["--part", str(index), str(count), "discover", "-s", "tests", "-p", name]
    with child_process(arguments, report=True) as (process, report):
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


def part_counts(returncode, report):
    """Tests run, failures, errors and why a part that reported none is still an error."""
    if not isinstance(report, dict):
        # A child without its result file crashed or exited early.
        return 0, 0, 1, ""
    count, failures, errors = (report.get(key, 0) for key in ("run", "failures", "errors"))
    reason = ""
    if not (failures or errors):
        if count != report.get("planned") and not report.get("fixture_skipped"):
            reason = f"ran {count} of {report.get('planned')} planned tests\n"
        if returncode or reason:
            errors = 1
    return count, failures, errors, reason


def run_modules(jobs):
    start = time.monotonic()
    total = failures = errors = 0
    failed = set()
    discovered = {}
    stopped = threading.Event()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        try:
            pending = {pool.submit(run_part, *part, stopped): part
                       for part in module_parts((ROOT / "tests").glob("test_*.py"))}
            for future in as_completed(pending):
                name, index, count = pending.pop(future)
                try:
                    returncode, output, report = future.result()
                except OSError as exc:
                    # A child that cannot start is one module's error, not the end of the summary.
                    returncode, output, report = None, f"cannot start the module's child: {exc}\n", None
                ran, part_failures, part_errors, reason = part_counts(returncode, report)
                total += ran
                failures += part_failures
                errors += part_errors
                if isinstance(report, dict):
                    discovered.setdefault(name, set()).add(report.get("total"))
                if part_failures or part_errors:
                    failed.add(name)
                    part = f" part {index + 1}/{count}" if count > 1 else ""
                    print(f"--- {name}{part} (exit {returncode}) ---\n{output}{reason}", flush=True)
        except KeyboardInterrupt:
            return 130
        finally:
            stopped.set()

    # Parts that disagree on what the module holds may have left tests unrun.
    for name, found in sorted(discovered.items()):
        if len(found) > 1:
            errors += 1
            failed.add(name)
            print(f"--- {name} ---\nits parts discovered different test counts: {sorted(found)}")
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
