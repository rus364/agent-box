"""Keep suite runs isolated and surface failures from every child."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import run_suite


class SuiteRunnerTests(unittest.TestCase):
    def test_child_redirects_inherited_paths_and_preserves_failure_status(self):
        """A failing test may write integrations, but only inside the runner fixture."""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            host = directory / "host"
            host.mkdir()
            sentinel = host / "sentinel"
            sentinel.write_text("keep")
            fixture = directory / "test_fixture.py"
            fixture.write_text('''import os
from pathlib import Path
import unittest
from agent_box import paths
from run_suite import reload_test_paths

class Fixture(unittest.TestCase):
    def test_integration_writes(self):
        self.assertFalse(any(os.isatty(fd) for fd in (0, 1, 2)))
        for name in ("AGENT_BOX_RUNTIME_CONFIG", "AGENT_BOX_NOTIFY_OFF",
                     "AGENT_BOX_PRIMARY_PROVIDER", "AGENT_BOX_NOTIFY_TOKEN", "AGENT_BOX_TEST_JOBS",
                     "TEST_PROVIDER_CREDENTIAL"):
            self.assertFalse(name in os.environ, name)
        root = paths.STATE_ROOT.parent
        reload_test_paths()
        targets = [paths.herdr_state_root() / "fixture", paths.HOST_LOCK_ROOT / "fixture",
                   paths.CONFIG_FILE, paths.TOOLS_REFRESH_FILE,
                   paths.CLAUDE_HOME / "settings.json", paths.CODEX_HOME / "config.toml",
                   paths.FREEHAND_HOME / "auth.json",
                   paths.AGENT_SKILLS_DIR / "fixture", paths.NOTIFY_CREDENTIALS,
                   paths.TRACKER_RUNTIME_DIR / "token", paths.WORKFLOW_STATE / "fixture"]
        for target in targets:
            self.assertTrue(target.is_relative_to(root), str(target))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("fixture")
        self.assertNotIn(str(Path(__file__).parent / "host"), os.environ["PATH"])
        self.assertTrue(Path(os.environ["HOME"]).is_relative_to(root))
        self.fail("intentional failure after isolated writes")
''')
            env = run_suite.isolated_environment(host)
            # A workspace session's own variables must not reach the tests.
            env.update(TEST_PROVIDER_CREDENTIAL="synthetic", AGENT_BOX_RUNTIME_CONFIG=str(sentinel), PATH=str(host),
                       AGENT_BOX_NOTIFY_OFF="1", AGENT_BOX_PRIMARY_PROVIDER="codex",
                       AGENT_BOX_NOTIFY_TOKEN="session-token", AGENT_BOX_TEST_JOBS="unused-for-focused-runs")
            result = subprocess.run(
                [sys.executable, str(run_suite.ROOT / "tests/run_suite.py"), "discover", "-s", str(directory)],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("intentional failure after isolated writes", result.stdout)
            self.assertIn("Ran 1 test in", result.stdout)
            self.assertNotIn("Failed modules:", result.stdout)
            self.assertEqual(list(host.iterdir()), [sentinel])
            self.assertEqual(sentinel.read_text(), "keep")

    def run_modules(self, sources, jobs="2"):
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp) / "tests"
            tests.mkdir()
            for name, source in sources.items():
                (tests / name).write_text(source)
            output = io.StringIO()
            with (patch.object(run_suite, "ROOT", Path(tmp)),
                  patch.dict(os.environ, AGENT_BOX_TEST_JOBS=jobs), redirect_stdout(output)):
                status = run_suite.main([])
            return status, output.getvalue()

    def test_failure_and_crash_keep_both_diagnostics_and_completed_counts(self):
        """One lost child must not hide another module's tracebacks or passing tests."""
        status, output = self.run_modules({
            "test_pass.py": '''import unittest
print("quiet success")
class Passing(unittest.TestCase):
    def test_pass(self):
        # A test's own output cannot imitate the module's result.
        print("Ran 9 tests in 0.1s\\n\\nFAILED (failures=9)")
''',
            "test_fail.py": '''import unittest
class Failing(unittest.TestCase):
    def test_failure(self):
        self.fail("deliberate failure")
    def test_error(self):
        raise ValueError("deliberate error")
''',
            "test_crash.py": '''import os
import signal
print("before crash", flush=True)
os.kill(os.getpid(), signal.SIGKILL)
''',
        })
        self.assertEqual(status, 1, output)
        self.assertNotIn("quiet success", output)
        self.assertIn("AssertionError: deliberate failure", output)
        self.assertIn("ValueError: deliberate error", output)
        self.assertIn("before crash", output)
        self.assertIn("Failed modules: test_crash.py, test_fail.py", output)
        self.assertRegex(output, r"Ran 3 tests in [\d.]+s\n\nFAILED \(failures=1, errors=2\)\n$")

    def test_a_child_that_cannot_start_still_reaches_the_summary(self):
        """Exhausted descriptors on one runner must report errors, not abort the whole summary."""
        with patch.object(run_suite.subprocess, "Popen", side_effect=OSError("too many open files")):
            status, output = self.run_modules({"test_a.py": "", "test_b.py": ""})
        self.assertEqual(status, 1, output)
        self.assertIn("too many open files", output)
        self.assertIn("Failed modules: test_a.py, test_b.py", output)
        self.assertIn("FAILED (failures=0, errors=2)", output)

    def test_exit_zero_without_a_result_is_an_error(self):
        """An early exit during import cannot certify a passing module."""
        status, output = self.run_modules({"test_early.py": "import os\nos._exit(0)\n"})
        self.assertEqual(status, 1, output)
        self.assertIn("test_early.py", output)
        self.assertIn("FAILED (failures=0, errors=1)", output)

    def test_a_split_module_runs_each_test_once_in_separate_children(self):
        """Parts that shared a child or skipped a test would hide failures behind a passing total."""
        with tempfile.TemporaryDirectory() as tmp:
            source = f'''import os
import unittest
from pathlib import Path

class Base(unittest.TestCase):
    def note(self):
        with open(Path({tmp!r}) / str(os.getpid()), "a") as log:
            print(self.id().split(".", 1)[1], file=log)
    def test_a(self): self.note()
    def test_b(self): self.note()

class Inherited(Base):
    def test_c(self): self.note()

class SkippedClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("unavailable here")
    def test_d(self): self.note()
'''
            with patch.object(run_suite, "PART_TESTS", 2):
                status, output = self.run_modules({"test_split.py": source})
            logs = [path.read_text().split() for path in Path(tmp).iterdir()]
        self.assertEqual(status, 0, output)
        self.assertRegex(output, r"^Ran 5 tests in ")
        self.assertEqual(len(logs), 2)
        self.assertEqual(sorted(sum(logs, [])), ["Base.test_a", "Base.test_b", "Inherited.test_a",
                                                 "Inherited.test_b", "Inherited.test_c"])

    def test_tests_that_did_not_run_fail_the_suite(self):
        """A passing summary must not cover tests that a part planned but never ran."""
        stopping = '''import unittest
class Stopping(unittest.TestCase):
    def test_a(self): self._outcome.result.stop()
    def test_b(self): pass
'''
        unstable = '''from pathlib import Path
import unittest
class Unstable(unittest.TestCase):
    def test_a(self): pass
    try:
        (Path(__file__).parents[1] / "discovered").touch(exist_ok=False)
    except FileExistsError:
        def test_b(self): pass
'''
        status, output = self.run_modules({"test_stopping.py": stopping})
        self.assertEqual(status, 1, output)
        self.assertIn("ran 1 of 2 planned tests", output)
        with patch.object(run_suite, "PART_TESTS", 1):
            status, output = self.run_modules({"test_unstable.py": unstable})
        self.assertEqual(status, 1, output)
        self.assertIn("discovered different test counts", output)
        self.assertIn("Failed modules: test_unstable.py", output)

    def test_one_job_still_isolates_each_module(self):
        """Serial runs must expose the same clean integration paths as parallel runs."""
        source = '''import os
import shutil
import unittest
from agent_box import paths

class Isolated(unittest.TestCase):
    def test_clean_root(self):
        (paths.HOST_LOCK_ROOT / "unique").touch(exist_ok=False)
        self.assertNotIn("AGENT_BOX_TEST_JOBS", os.environ)
        self.assertEqual(shutil.which("podman"), str(paths.HOST_LOCK_ROOT.parent / "guard-bin/podman"))
'''
        status, output = self.run_modules({"test_one.py": source, "test_two.py": source}, jobs="1")
        self.assertEqual(status, 0, output)
        self.assertRegex(output, r"^Ran 2 tests in [\d.]+s\n\nOK\n$")
