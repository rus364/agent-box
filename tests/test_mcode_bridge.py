"""MiniMax reads a profile-wide registry even for simultaneous launches."""
import contextlib
import fcntl
import io
from itertools import chain, repeat
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

from unittest import mock

from test_notify_service import fixture_route

from agent_box import cli, herdr_identity, mcode, mcode_bridge as bridge, notify, personal_browser, pidfd, runtime

ISOLATED = runtime.BROWSER_MCP_SERVER_NAME
PERSONAL = personal_browser.SERVER

# Exercise the registered command as a child of the actual exec target.
PROVIDER = """
import json, os, subprocess, sys
from pathlib import Path
print("ready", flush=True)
for line in sys.stdin:
    servers = json.loads((Path(os.environ["MINIMAX_DATA_DIR"]) / "mcp.json").read_text())["mcpServers"]
    server = servers[line.strip()]
    query = json.dumps({"id":1, "method":"tools/list"}) + chr(10)
    response = subprocess.run([server["command"], *server["args"]], input=query, text=True,
                              capture_output=True, timeout=6, check=True)
    print(json.loads(response.stdout)["result"]["tools"], flush=True)
"""


class MiniMaxBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.wait_for_observers)
        self.registry = self.root / "mcp.json"
        self.original = {"untouched": 1, "mcpServers": {"local": {"command": "mine"}}}
        self.registry.write_text(json.dumps(self.original))

    def observers(self):
        """Detached observers that still have this test's profile open."""
        found = []
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                if (b"_mcode-watch" in (process / "cmdline").read_bytes().split(b"\0")
                        and any(Path(os.readlink(fd)).is_relative_to(self.root) for fd in (process / "fd").iterdir())):
                    found.append(process.name)
        return found

    def wait_for_observers(self):
        """An observer outlives its provider and still writes the profile, which breaks removing the directory."""
        deadline = time.monotonic() + 10
        while observers := self.observers():
            self.assertLess(time.monotonic(), deadline, f"observers still running: {observers}")
            time.sleep(0.01)

    def provider(self, name=None):
        routes = {} if not name else {name: [sys.executable, "-c", "import sys; sys.stdin.readline(); "
                                             f"print('{{\"result\":{{\"tools\":[\"{name}\"]}}}}')"]}
        command = bridge.command([sys.executable, "-c", PROVIDER], routes)
        child = self.enterContext(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                  text=True, env={"MINIMAX_DATA_DIR": str(self.root)}))
        self.addCleanup(child.terminate)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        return child

    def test_plain_provider_keeps_database_admission_without_an_observer(self):
        """A plain sibling must neither need a socket nor prolong another client's registrations."""
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
              mock.patch.object(bridge, "start_observer") as observer,
              mock.patch.object(bridge, "claim_byte", wraps=bridge.claim_byte) as claims,
              mock.patch.object(os, "execvp", side_effect=SystemExit),
              self.assertRaises(SystemExit)):
            bridge.start(json.dumps({"browsers": {}, "notifications": False}), ["mcode", "exec", "prompt"])
        observer.assert_not_called()
        self.assertEqual(claims.call_count, 2)
        with bridge.registrations(self.root, {ISOLATED}):
            plain = self.provider()
            self.assertIn(ISOLATED, json.loads(self.registry.read_bytes())["mcpServers"])
        self.assertIsNone(plain.poll())
        self.assertEqual(json.loads(self.registry.read_bytes()), self.original)

    def test_saved_scout_profile_exists_only_during_a_matching_cli_launch(self):
        """A stale CLI or external session must never inherit another launch's native route."""
        from agent_box.config import Config
        from agent_box.external_launch import BASELINE_ENV
        config = Config()
        config.workflow.enabled = True
        config.workflow.scout.models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low",
                                               speed="inherit", api_provider="")]
        snapshot = self.root / "snapshot"
        runtime.sync_tracker_runtime(config, directory=snapshot, container=False)
        profile = self.root / "agents/ab-scout/agent.md"
        for version, code, external, expected in (
            ("0.8.8", 0, False, True),
            ("0.8.9", 0, False, True),
            ("0.8.10", 0, False, True),
            ("0.8.5", 0, False, False),
            ("0.9.0", 0, False, True),
            ("1.0.0", 0, False, True),
            ("unknown", 0, False, False),
            ("0.8.9", 1, False, False),
            ("0.8.9", 0, True, False),
        ):

            def launched(*args):
                self.assertEqual(profile.exists(), expected)
                self.assertEqual(os.environ.get(mcode.SCOUT_PID), str(os.getpid()) if expected else None)
                raise SystemExit

            env = {mcode.DATA_ENV: str(self.root), mcode.SCOUT_PID: "stale",
                   "AGENT_BOX_RUNTIME_CONFIG": str(snapshot / "config.json")}
            if external:
                env[BASELINE_ENV] = "external"
            with (self.subTest(version=version, code=code, external=external),
                  mock.patch.dict(os.environ, env), mock.patch.object(runtime, "warn") as warn,
                  mock.patch.object(bridge, "start_observer") as observer,
                  mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, version.encode())),
                  mock.patch.object(os, "execvp", side_effect=launched), self.assertRaises(SystemExit)):
                options = json.dumps({"browsers": {}, "notifications": False})
                bridge.start(options, ["/local/mcode", "exec", "prompt"])
            self.assertEqual(observer.call_count, int(expected))
            if not (expected or external):
                self.assertIn("Native scout unavailable", str(warn.call_args_list))
                self.assertIn("@minimax-ai/code", str(warn.call_args_list))
            else:
                self.assertNotIn("Native scout unavailable", str(warn.call_args_list))
            self.assertFalse(profile.exists())

    def test_scout_observer_failure_keeps_admission_without_prolonging_a_sibling(self):
        """A missing optional observer must neither block managed use nor retire another session's role."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low", speed="inherit", api_provider="")]
        profile = self.root / "agents/ab-scout/agent.md"
        options = json.dumps({"browsers": {}, "notifications": False})
        for sibling in (False, True):
            for error in (bridge.AgentBoxError("timeout"), OSError("no process")):
                def launched(*args):
                    self.assertNotIn(mcode.SCOUT_PID, os.environ)
                    self.assertEqual(profile.exists(), sibling)
                    with bridge.profile_lock(self.root, create=True) as (_, lock):
                        self.assertEqual(bridge.idle(lock), not sibling)
                    raise SystemExit(0)

                with (self.subTest(sibling=sibling, error=error),
                      bridge.registrations(self.root, {}, scout=models) if sibling else contextlib.nullcontext(),
                      mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
                      mock.patch.object(bridge, "scout_models", return_value=models),
                      mock.patch.object(bridge, "start_observer", side_effect=error),
                      mock.patch.object(runtime, "warn") as warn,
                      mock.patch.object(bridge, "claim_byte", wraps=bridge.claim_byte) as claims,
                      mock.patch.object(os, "execvp", side_effect=launched) as launch, self.assertRaises(SystemExit)):
                    bridge.start(options, ["mcode", "exec", "prompt"])
                launch.assert_called_once()
                self.assertEqual(claims.call_count, 2)
                self.assertIn("managed", str(warn.call_args))
                self.assertFalse(profile.exists())

    def test_required_observer_failure_cannot_be_downgraded_by_a_scout(self):
        """A failed browser observer cannot silently remove a requested integration."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low", speed="inherit", api_provider="")]
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
              mock.patch.object(bridge, "scout_models", return_value=models),
              mock.patch.object(bridge, "start_observer", side_effect=bridge.AgentBoxError("timeout")),
              mock.patch.object(os, "execvp") as launch, self.assertRaisesRegex(SystemExit, "timeout")):
            options = json.dumps({"browsers": {ISOLATED: ["fixture"]}, "notifications": False})
            bridge.start(options, ["mcode", "exec", "prompt"])
        launch.assert_not_called()
        self.assertFalse((self.root / "agents/ab-scout/agent.md").exists())
        self.assertEqual(json.loads(self.registry.read_bytes()), self.original)

    def test_missing_browser_executable_reports_an_error_to_the_registered_client(self):
        """An enabled browser that failed to start should not look like an empty tool set."""
        probe = PROVIDER.replace("check=True", "check=False").replace(
            'print(json.loads(response.stdout)["result"]["tools"], flush=True)',
            'print(response.returncode, response.stderr.strip(), flush=True)')
        cmd = bridge.command([sys.executable, "-c", probe], {ISOLATED: [str(self.root / "missing")]})
        result = subprocess.run(cmd, input=ISOLATED + "\n", text=True, capture_output=True,
                                env={"MINIMAX_DATA_DIR": str(self.root)}, timeout=12, check=True)
        self.assertIn("1 agent-box browser unavailable", result.stdout)

    def test_permission_is_per_process_even_in_one_profile(self):
        """A disabled sibling must see no tools. Each active sibling gets only its own browser."""
        with bridge.registrations(self.root, {ISOLATED, PERSONAL}):
            for provider, allowed in ((self.provider(ISOLATED), ISOLATED), (self.provider(PERSONAL), PERSONAL),
                                      (self.provider(), None)):
                for name in (ISOLATED, PERSONAL):
                    provider.stdin.write(name + "\n")
                    provider.stdin.flush()
                    self.assertEqual(provider.stdout.readline().strip(), str([name] if name == allowed else []))

    def test_guard_follows_the_effective_database_on_nested_and_server_launches(self):
        """The inherited alias can name a different account than the CLI will open."""
        env = {"MINIMAX_DATA_DIR": str(self.root), "__MAVIS_RUNTIME_MANAGED": "1"}
        directory = bridge.mcode_account.profile_directory
        with mock.patch.object(runtime, "inside_box", return_value=False):
            self.assertEqual(directory(env, ["--profile=work"]), bridge.paths.mcode_profile_home("work"))
            self.assertEqual(directory(env, ["exec", "--", "--profile=work"]), self.root)
        for args in (["--data-dir", "server"], ["--data-dir=server"]):
            self.assertEqual(directory(env, ["app-server", *args]), Path.cwd() / "server")
            self.assertEqual(directory(env, ["app-server", *args, "daemon", "version"]), self.root)
            self.assertEqual(directory(env, ["app-server", "daemon", *args, "version"]), Path.cwd() / "server")
        self.assertEqual(directory(env, ["exec", "--", "app-server", "--data-dir=prompt"]), self.root)

    def test_busy_foreign_namespace_never_reaches_the_provider_even_without_integrations(self):
        """A conflict on either side of our namespace byte must protect the first turn."""
        namespace = os.stat("/proc/self/ns/pid").st_ino
        command = bridge.command([sys.executable, "-c", "print('entered')"], {})

        def run(directory):
            return subprocess.run(command, env={"MINIMAX_DATA_DIR": str(directory)},
                                  capture_output=True, text=True, timeout=10)

        with (self.root / bridge.LOCK).open("w+") as lock:
            for owner in (namespace - 1, namespace + 1, namespace):
                fcntl.lockf(lock, fcntl.LOCK_SH, 1, owner)
                result = run(self.root)
                self.assertEqual(result.returncode == 0, owner == namespace, result.stderr)
                self.assertEqual("entered" in result.stdout, owner == namespace)
                self.assertEqual("another PID namespace" in result.stderr, owner != namespace)
                if owner < namespace:
                    self.assertEqual(run(self.root / "other").stdout, "entered\n")
                fcntl.lockf(lock, fcntl.LOCK_UN, 1, owner)
        self.assertEqual(run(self.root).stdout, "entered\n")

    def test_retargeted_profile_never_reaches_exec(self):
        """A login or a session must not open an account other than the locked one."""
        alias, other = self.root / "alias", self.root / "other"
        other.mkdir()
        settings = json.dumps({"browsers": {}, "notifications": False})
        unlock = fcntl.flock

        def swap():
            alias.unlink()
            alias.symlink_to(other)

        def release(fd, mode):
            unlock(fd, mode)
            if mode == fcntl.LOCK_UN:
                swap()

        for args in (["exec"], ["provider", "list"]):
            alias.symlink_to(self.root)
            with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(alias)),
                  mock.patch.object(fcntl, "flock", release),
                  mock.patch.object(os, "execvp") as launch,
                  self.assertRaisesRegex(SystemExit, "directory changed")):
                bridge.start(settings, ["mcode", *args])
            launch.assert_not_called()
            self.assertFalse(list(other.iterdir()))
            alias.unlink()

    def test_replaced_lock_during_admission_rejects_management_command(self):
        """An open descriptor stops guarding the profile if the lock name now points elsewhere."""
        lock = self.root / bridge.LOCK
        flock = fcntl.flock

        def replace(fd, mode):
            flock(fd, mode)
            if mode == fcntl.LOCK_EX:
                lock.unlink()
                lock.touch()

        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
              mock.patch.object(fcntl, "flock", replace), mock.patch.object(os, "execvp") as launch,
              self.assertRaisesRegex(SystemExit, "directory changed")):
            bridge.start(json.dumps({"browsers": {}, "notifications": False}), ["mcode", "login"])
        launch.assert_not_called()

    def test_only_a_different_skill_tree_conflicts_in_one_profile(self):
        """Aliases of either directory must preserve admission and the first session’s skills."""
        alias = self.root / "account"
        alias.symlink_to(self.root, target_is_directory=True)
        first, second = (self.root / name for name in ("first", "second"))
        for source in (first, second):
            (source / "same").mkdir(parents=True)
            (source / "same" / "SKILL.md").write_text(source.name)
        with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(alias)):
            self.assertEqual(bridge.check_profile()[0], self.root.resolve())
            with (mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(runtime, "KEEPER_PATH", Path(__file__))):
                self.assertEqual(bridge.check_profile()[0], self.root.resolve())
                private = self.root / "private"
                private.mkdir()
                (private / ".minimax-work").symlink_to(self.root)
                with (mock.patch.object(bridge.paths, "MCODE_PROFILES_HOME", private),
                      mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(private / ".minimax-work")),
                      self.assertRaisesRegex(bridge.AgentBoxError, "regular profile")):
                    bridge.check_profile()

        def launch(skills, *, directory=alias, conflict=False):
            probe = """import os
from pathlib import Path
print([p.read_text() for p in Path(os.environ['MINIMAX_DATA_DIR']).glob('skills/*/SKILL.md')])
"""
            command = bridge.command([sys.executable, "-c", probe], {}, skills=skills)
            result = subprocess.run(command, env={"MINIMAX_DATA_DIR": str(directory)},
                                    capture_output=True, text=True, timeout=10)
            if conflict:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("different shared skills directory", result.stderr)
                self.assertFalse(result.stdout)
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

        with bridge.registrations(self.root, {}, skills=str(first)):
            self.assertEqual(launch(str(first)), "['first']")
            linked = self.root / "linked"
            linked.symlink_to(first)
            self.assertEqual(launch(str(linked)), "['first']")
            launch(str(second), conflict=True)
            launch(None, conflict=True)
            self.assertEqual(launch(str(second), directory=self.root / "other"), "['second']")
            self.assertEqual([p.read_text() for p in self.root.glob("skills/*/SKILL.md")], ["first"])
        with bridge.registrations(self.root, {}):
            launch(str(second), conflict=True)
            self.assertEqual(launch(None), "[]")
            self.assertFalse(list(self.root.glob("skills/*/SKILL.md")))
        self.assertEqual(launch(str(second)), "['second']")
        self.assertTrue(alias.is_symlink())

    def test_skill_registration_enumerates_the_admitted_tree(self):
        """Switching a shared directory alias after admission must not misdirect discovery."""
        for name in ("first", "second"):
            skill = self.root / name / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(name)
        alias = self.root / "current"
        alias.symlink_to(self.root / "first")
        apply = bridge.apply_profile

        def swap(*args, **kwargs):
            if alias.resolve() == self.root / "first":
                alias.unlink()
                alias.symlink_to(self.root / "second")
            return apply(*args, **kwargs)

        with (mock.patch.object(bridge, "apply_profile", side_effect=swap),
              bridge.registrations(self.root, {}, skills=str(alias))):
            self.assertEqual([p.read_text() for p in self.root.glob("skills/*/SKILL.md")], ["first"])
        with bridge.registrations(self.root, {}, skills=str(alias)):
            self.assertEqual([p.read_text() for p in self.root.glob("skills/*/SKILL.md")], ["second"])

    def test_nested_launch_inherits_this_profiles_skill_root(self):
        """The box creator's tree must not replace the current profile's selection."""
        custom = self.root / "custom"
        (custom / "skills").mkdir(parents=True)
        probe = "import os;print(os.getenv('AGENT_BOX_AGENTS_DIR', 'default'))"
        env = {"MINIMAX_DATA_DIR": str(self.root), "AGENT_BOX_AGENTS_DIR": str(self.root / "old")}
        for root in (custom, bridge.paths.DEFAULT_AGENTS_DIR):
            with (self.subTest(root=root), mock.patch.object(runtime, "BOX_HELPER", runtime.helper()),
                  mock.patch.object(bridge.paths, "AGENT_SKILLS_DIR", root / "skills")):
                command = bridge.command([sys.executable, "-c", probe], {}, container=True, skills=bridge.shared_skills())
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(custom) if root == custom else "default")

    def test_box_checks_native_default_skills_without_linking_them(self):
        """Returning to native discovery must not silently use a stale mount from another client."""
        default = self.root / "default"
        source = default / "skills"
        (source / "native").mkdir(parents=True)
        (source / "native/SKILL.md").write_text("native")
        with (mock.patch.object(bridge.paths, "DEFAULT_AGENTS_DIR", default),
              mock.patch.object(bridge.paths, "AGENT_SKILLS_DIR", source)):
            command = bridge.command(["mcode"], {}, container=True, skills=bridge.shared_skills())
            options = json.loads(command[command.index("_mcode-start") + 1])
            self.assertNotIn("skills", options)
            with bridge.registrations(self.root, {}, launch=options):
                self.assertFalse(list(self.root.glob("skills/*")))
            source.rename(default / "old")
            for stale in (False, True):
                if stale:
                    source.mkdir()
                with (self.subTest(stale=stale), self.assertRaisesRegex(bridge.AgentBoxError, "--mount"),
                      bridge.registrations(self.root, {}, launch=options)):
                    self.fail("admitted a different native skill directory")

    def test_box_requires_the_selected_skill_tree_even_when_the_path_exists(self):
        """A reused box can have no mount or a stale mount at the same path."""
        source = self.root / "external"
        source.mkdir()
        command = bridge.command(["mcode"], {}, container=True, skills=str(source))
        settings = json.loads(command[command.index("_mcode-start") + 1])
        source.rename(self.root / "original")
        for replaced in (False, True):
            if replaced:
                source.mkdir()
            with (self.subTest(replaced=replaced), self.assertRaisesRegex(bridge.AgentBoxError, "--mount"),
                  bridge.registrations(self.root, {}, skills=str(source), launch=settings)):
                self.fail("provider admitted without its selected skills")
        alias = self.root / "alias"
        alias.symlink_to(self.root / "original")
        with bridge.registrations(self.root, {}, skills=str(alias), launch=settings) as report:
            self.assertFalse(report)

    def test_unavailable_skill_directory_does_not_disable_an_ordinary_session(self):
        """Deleting the custom tree or limiting open files cannot block account access."""
        with bridge.registrations(self.root, {}, skills=str(self.root / "missing")) as report:
            self.assertIn("cannot open shared skills", str(report))
        with mock.patch.object(bridge.resource, "getrlimit", return_value=(64, 64)):
            with bridge.registrations(self.root, {}) as report:
                self.assertFalse(report)
            with bridge.registrations(self.root, {}, skills=str(self.root)) as report:
                self.assertIn("file descriptor limit", str(report))

    def test_management_commands_share_only_the_namespace_constraint(self):
        """An account query loads no skills and must not prolong another session's registrations."""
        custom = self.root / "custom"
        (custom / "same").mkdir(parents=True)
        (custom / "same/SKILL.md").write_text("custom")
        command = bridge.command(["/bin/echo", "provider", "list"], {})
        with bridge.registrations(self.root, {}, skills=str(custom)):
            result = subprocess.run(command, env={"MINIMAX_DATA_DIR": str(self.root)},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.stdout, "provider list\n", result.stderr)
            self.assertEqual(len(list(self.root.glob("skills/*/SKILL.md"))), 1)
        with (self.root / bridge.LOCK).open("r+") as lock:
            fcntl.lockf(lock, fcntl.LOCK_SH, 1, os.stat("/proc/self/ns/pid").st_ino - 1)
            result = subprocess.run(command, env={"MINIMAX_DATA_DIR": str(self.root)},
                                    capture_output=True, text=True, timeout=10)
            self.assertIn("another PID namespace", result.stderr)

    def test_cleanup_distinguishes_a_missing_lock_from_an_unusable_one(self):
        """An incomplete check must preserve state during uninstall without creating a lock."""
        lock = self.root / bridge.LOCK
        self.assertEqual(bridge.cleanup_profile(self.root), [])
        self.assertFalse(lock.exists())
        lock.symlink_to("missing")
        self.assertTrue(bridge.cleanup_profile(self.root))
        self.assertTrue(lock.is_symlink())
        self.assertEqual(json.loads(self.registry.read_bytes()), self.original)

    def test_cleanup_follows_the_locked_directory_after_profile_replacement(self):
        """An idle account's lock grants no right to retire a replacement session."""
        idle = self.root / "idle"
        busy = self.root / "busy"
        old = self.root / "old"
        shared = self.root / "shared"
        (shared / "skill").mkdir(parents=True)
        (shared / "skill/SKILL.md").write_text("shared")
        idle.mkdir()
        (idle / bridge.LOCK).touch()
        runtime.apply_config(None, mcode_session=(idle, {ISOLATED}, ["Stop"], True, str(shared)))
        is_idle = bridge.idle

        def replace(lock):
            idle.rename(old)
            idle.symlink_to(busy, target_is_directory=True)
            return is_idle(lock)

        def entries(profile):
            return sorted(str(p.relative_to(profile)) for p in profile.rglob("*") if p.is_symlink()), [
                (profile / name).read_bytes() for name in ("hooks.json", "mcp.json")]

        with bridge.registrations(busy, {PERSONAL}, ["Stop"], str(shared)):
            expected = entries(busy)
            with mock.patch.object(bridge, "idle", side_effect=replace):
                self.assertEqual(bridge.cleanup_profile(idle), [])
            self.assertEqual(entries(busy), expected)
            links, (hooks, servers) = entries(old)
            self.assertFalse(links)
            self.assertNotIn(b"_mcode-event", hooks)
            self.assertNotIn(ISOLATED.encode(), servers)

    def test_last_exit_preserves_user_edits_and_other_sessions(self):
        """Exiting out of order must not break discovery or remove a user's modified command."""
        with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
            first.enter_context(bridge.registrations(self.root, {PERSONAL}))
            second.enter_context(bridge.registrations(self.root, {ISOLATED}))
            first.close()
            doc = json.loads(self.registry.read_text())
            self.assertIn(ISOLATED, doc["mcpServers"])
            doc["mcpServers"][PERSONAL]["enabled"] = False
            self.registry.write_text(json.dumps(doc))
        del doc["mcpServers"][ISOLATED]
        self.assertEqual(json.loads(self.registry.read_text()), doc)

    def test_delayed_observer_exit_cannot_extend_a_database_claim(self):
        """A stopped observer must not delay a new PID namespace after the provider returns."""
        import signal
        provider = """
import os, signal
from pathlib import Path
pid, = Path('/proc/thread-self/children').read_text().split()
assert b'_mcode-watch' in Path('/proc', pid, 'cmdline').read_bytes().split(b'\\0')
os.kill(int(pid), signal.SIGSTOP)
print(pid, flush=True)
input()
"""
        cmd = bridge.command([sys.executable, "-c", provider], {ISOLATED: ["unused"]})
        with subprocess.Popen(cmd, env={"MINIMAX_DATA_DIR": str(self.root)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            pid = int(child.stdout.readline())
            try:
                child.communicate("finish\n", timeout=5)
                self.assertEqual(child.returncode, 0)
                with (self.root / bridge.LOCK).open("r+") as lock:
                    fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.kill(pid, signal.SIGCONT)

    def test_provider_retains_database_lock_after_observer_loss(self):
        """The provider must retain its own namespace claim until the outstanding turn finishes."""
        provider = """
import os, signal
from pathlib import Path
pid, = Path('/proc/thread-self/children').read_text().split()
assert b'_mcode-watch' in Path('/proc', pid, 'cmdline').read_bytes().split(b'\\0')
os.kill(int(pid), signal.SIGKILL)
os.waitpid(int(pid), 0)
print('alone', flush=True)
input()
"""
        cmd = bridge.command([sys.executable, "-c", provider], {ISOLATED: ["unused"]})
        with subprocess.Popen(cmd, env={"MINIMAX_DATA_DIR": str(self.root)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline(), "alone\n")
                with (self.root / bridge.LOCK).open("r+") as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(bridge.cleanup_profile(self.root), [])
                self.assertIn(ISOLATED, self.registry.read_text())
            finally:
                child.communicate("finish\n", timeout=5)
        self.assertEqual(child.returncode, 0)
        with (self.root / bridge.LOCK).open("r+") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(bridge.cleanup_profile(self.root), [])
        self.assertEqual(json.loads(self.registry.read_text()), self.original)

    def test_a_live_provider_without_its_observer_keeps_the_current_scout(self):
        """Losing the observer drops its directory descriptor but the provider still holds the session lock."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        profile = self.root / "agents/ab-scout/agent.md"
        with bridge.profile_lock(self.root, create=True) as (folder, lock):
            bridge.apply_profile(self.root, folder, scout=models)
            fcntl.flock(lock, fcntl.LOCK_SH)
            fcntl.flock(folder, fcntl.LOCK_UN)
            with bridge.registrations(self.root, (), scout=models):
                self.assertTrue(profile.is_file())
            self.assertTrue(profile.is_file())
        self.assertEqual(bridge.cleanup_profile(self.root), [])
        self.assertFalse(profile.exists())

    def test_empty_user_event_lists_survive_overlap_and_abandoned_hook_cleanup(self):
        """The original empty key matters both to the user and to the Herdr policy digest."""
        path = self.root / "hooks.json"
        original = {"enabled": True, "hooks": {"Stop": [], "SessionStart": []}}
        path.write_text(json.dumps(original))
        policy = bridge.mcode_account.user_settings(self.root, "hooks.json")
        with mock.patch.object(bridge, "CLIENT", bridge.CLIENT + "\n# changed build"):
            runtime.apply_config(None, mcode_session=(self.root, {}, bridge.HOOK_EVENTS))
        with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS):
            with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as notices:
                self.assertFalse(notices)
                self.assertEqual(bridge.mcode_account.user_settings(self.root, "hooks.json"), policy)
                self.assertEqual(len(json.loads(path.read_text())["hooks"]["Stop"]), 1)
        self.assertEqual(json.loads(path.read_text()), original)

    def test_host_launch_reclaims_only_abandoned_box_entries(self):
        """A killed workspace observer cannot leave a broken hook or block a host browser."""
        hooks = self.root / "hooks.json"
        original = {"enabled": True, "hooks": {"Stop": [{"hooks": [{"command": "another tool", "type": "command"}]}]}}
        hooks.write_text(json.dumps(original))
        with mock.patch.object(runtime, "helper", return_value=runtime.BOX_HELPER):
            runtime.apply_config(None, mcode_session=(self.root, {ISOLATED}, bridge.NOTICE_EVENTS))
        with bridge.registrations(self.root, {ISOLATED}, bridge.NOTICE_EVENTS):
            self.assertEqual(json.loads(self.registry.read_text())["mcpServers"][ISOLATED], bridge.server_entry(ISOLATED))
            self.assertEqual(json.loads(hooks.read_text())["hooks"]["PermissionRequest"], [bridge.hook_entry()])
            self.assertEqual(bridge.cleanup_profile(self.root), [])
            self.assertIn(ISOLATED, self.registry.read_text())
        self.assertEqual(json.loads(hooks.read_text()), original)
        self.assertEqual(json.loads(self.registry.read_text()), self.original)

    def test_client_uses_the_running_interpreter_without_a_system_python_dependency(self):
        """A uv installation can have Python only in a path containing spaces."""
        python = self.root / "isolated python"
        python.symlink_to(sys.executable)
        with mock.patch.object(sys, "executable", str(python)):
            with bridge.registrations(self.root, {ISOLATED}, ["Stop"]) as notices:
                self.assertFalse(notices)
                server = json.loads(self.registry.read_text())["mcpServers"][ISOLATED]
                self.assertEqual(server["command"], str(python))
                event = bridge.hook_entry()["hooks"][0]["command"]
                self.assertEqual(shlex.split(event)[1], str(python))
                query = '{"id":1,"method":"tools/list"}\n'
                reply = subprocess.run([server["command"], *server["args"]], text=True, input=query,
                                       capture_output=True, check=True)
                self.assertEqual(json.loads(reply.stdout)["result"]["tools"], [])
                subprocess.run(["/bin/sh", "-c", event], input=b"{}", check=True)
            python.unlink()
            with bridge.registrations(self.root, {ISOLATED}, ["Stop"]) as notices:
                self.assertIn("interpreter", str(notices))
                self.assertEqual(json.loads(self.registry.read_text()), self.original)
                self.assertFalse(json.loads((self.root / "hooks.json").read_text())["hooks"])

    def test_client_update_reclaims_unchanged_registrations_only(self):
        """Idle registrations must survive source edits by users but retire after package changes."""
        hooks = self.root / "hooks.json"
        with mock.patch.object(bridge, "CLIENT", bridge.CLIENT + "\n# another package build"):
            runtime.apply_config(None, mcode_session=(self.root, {ISOLATED, PERSONAL}, bridge.NOTICE_EVENTS))
        doc = json.loads(self.registry.read_text())
        changed = doc["mcpServers"][PERSONAL]
        changed["args"][3] += "\n# user change"
        self.registry.write_text(json.dumps(doc))
        doc = json.loads(hooks.read_text())
        customized = doc["hooks"]["Stop"][0]
        customized["hooks"][0]["command"] += " --custom"
        hooks.write_text(json.dumps(doc))
        with bridge.registrations(self.root, {ISOLATED}, ["PermissionRequest"]) as notices:
            self.assertFalse(notices)
            self.assertEqual(json.loads(self.registry.read_text())["mcpServers"][ISOLATED], bridge.server_entry(ISOLATED))
            self.assertEqual(json.loads(hooks.read_text())["hooks"]["PermissionRequest"], [bridge.hook_entry()])
        self.assertEqual(json.loads(self.registry.read_text())["mcpServers"][PERSONAL], changed)
        self.assertEqual(json.loads(hooks.read_text())["hooks"], {"Stop": [customized]})

    def test_customized_old_hook_never_gets_a_second_notification_handler(self):
        """A user timeout preserves the entire group across a package update and cleanup."""
        path = self.root / "hooks.json"
        with mock.patch.object(bridge, "CLIENT", bridge.CLIENT + "\n# different build"):
            item = bridge.hook_entry()
        item["hooks"][0]["timeout"] = 10
        original = json.dumps({"enabled": True, "hooks": {"Stop": [item]}})
        path.write_text(original)
        with bridge.registrations(self.root, {}, ["Stop"]) as notices:
            self.assertIn("customized Stop", str(notices))
            self.assertEqual(path.read_text(), original)
        self.assertEqual(path.read_text(), original)

    def test_check_reports_the_same_pending_marker_conflicts_without_writing(self):
        """A regular file or redirected marker must stop publication without hiding the cause."""
        hooks = self.root / "hooks.json"
        hook_marker = bridge.pending_registration(hooks)
        server_marker = bridge.pending_registration(self.registry)
        hook_marker.write_text("mine")
        server_marker.symlink_to("another-registry")
        original = self.registry.read_bytes()
        with mock.patch.object(bridge, "selected_directory", return_value=self.root):
            before = set(self.root.iterdir())
            _, check = bridge.check_profile()
            self.assertEqual(set(self.root.iterdir()), before)
            with bridge.registrations(self.root, {ISOLATED}, ["Stop"]) as launch:
                for marker in (hook_marker, server_marker):
                    self.assertIn(str(marker), str(check))
                    self.assertIn(str(marker), str(launch))
                self.assertEqual(self.registry.read_bytes(), original)
                self.assertFalse(hooks.exists())
            self.assertEqual(hook_marker.read_text(), "mine")
            self.assertEqual(os.readlink(server_marker), "another-registry")
            hook_marker.unlink()
            server_marker.unlink()
            server_marker.symlink_to(self.registry.name)
            self.assertEqual(bridge.check_profile()[1], [])
            self.assertFalse(hook_marker.is_symlink())
            bridge.reconcile(self.root, {ISOLATED, PERSONAL}, bridge.HOOK_EVENTS)
            hook_marker.unlink()
            hook_marker.write_text("after a crash")
            published = hooks.read_bytes()
            self.assertIn(str(hook_marker), str(bridge.check_profile()[1]))
            self.assertEqual(hooks.read_bytes(), published)

    def test_a_save_during_check_or_plain_launch_retries_without_registering_a_browser(self):
        """A launch can read both files even when it requests no hooks or browsers."""
        before = self.registry.read_bytes()
        for check in (True, False):
            saving = bridge.SharedFileConflict("saving")
            with (self.subTest(check=check), mock.patch.object(bridge, "selected_directory", return_value=self.root),
                  mock.patch.object(bridge.atomicio, "read_shared_file", wraps=bridge.atomicio.read_shared_file,
                                    side_effect=chain([saving, mock.DEFAULT, saving], repeat(mock.DEFAULT))),
                  mock.patch("time.sleep") as pause):
                if check:
                    self.assertEqual(bridge.check_profile(), (self.root, []))
                else:
                    with bridge.registrations(self.root, (), launch={}) as report:
                        self.assertEqual(report, [])
                self.assertEqual(pause.call_count, 2)
                self.assertEqual(self.registry.read_bytes(), before)

    def test_a_late_hook_save_keeps_the_registry_error_for_the_same_account(self):
        """Cleanup may discover a broken registration before a second file interrupts retirement."""
        self.registry.write_text("[")
        bridge.pending_registration(self.registry).symlink_to(self.registry.name)
        with (mock.patch("time.sleep"),
              mock.patch.object(bridge, "reconcile_hooks", side_effect=bridge.SharedFileConflict("hook save")),
              self.assertRaises(bridge.SharedFileConflict) as failure):
            runtime.apply_config(None, mcode_session=(self.root, (), (), True))
        self.assertIn("hook save", str(failure.exception))
        self.assertIn(str(self.registry), str(failure.exception))

    def test_a_save_before_publication_keeps_the_latest_servers_and_hooks(self):
        """Each registry must merge a late edit once and still retire only the temporary entries."""
        hooks = self.root / "hooks.json"
        self.original["mcpServers"][PERSONAL] = {"command": "mine"}
        self.registry.write_text(json.dumps(self.original))
        hooks.write_text('{"enabled":true,"hooks":{}}')
        write = bridge.atomicio.write_shared_json
        pending = {self.registry.name, hooks.name}

        def save(path, *args, **kwargs):
            if path.name in pending:
                pending.remove(path.name)
                path.write_text(json.dumps({**json.loads(path.read_bytes()), "editor": True}))
            write(path, *args, **kwargs)

        with (mock.patch.object(bridge.atomicio, "write_shared_json", save), mock.patch("time.sleep"),
              contextlib.redirect_stderr(io.StringIO()) as warnings,
              bridge.registrations(self.root, {ISOLATED, PERSONAL}, ["Stop"]) as report):
            self.assertEqual(sum(PERSONAL in line for line in report), 1)
            self.assertIn(ISOLATED, json.loads(self.registry.read_bytes())["mcpServers"])
            self.assertIn("Stop", json.loads(hooks.read_bytes())["hooks"])
            for path in (self.registry, hooks):
                self.assertTrue(bridge.pending_registration(path).is_symlink())
                self.assertIn(str(path), warnings.getvalue())
            self.assertNotIn("/proc/self/fd/", warnings.getvalue())
        self.assertEqual(json.loads(self.registry.read_bytes()), {**self.original, "editor": True})
        self.assertEqual(json.loads(hooks.read_bytes()), {"enabled": True, "hooks": {}, "editor": True})

    def test_check_uses_the_saved_account_before_inspecting_registration_conflicts(self):
        """A clean shell profile cannot prove browser availability in the launch profile."""
        from agent_box.config import Config
        config = Config()
        config.box.env.set = {"MAVIS_DATA_DIR": str(self.root)}
        shell = self.root / "shell"
        self.registry.write_text(json.dumps({"mcpServers": {PERSONAL: {"command": "mine"}}}))
        with (mock.patch.object(runtime, "runtime_config_base", return_value=config),
              mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(shell))):
            directory, report = bridge.check_profile()
            self.assertEqual(directory, self.root)
            self.assertIn(PERSONAL, str(report))
            with mock.patch.dict(os.environ, AGENT_BOX_ENV_MINIMAX_DATA_DIR=str(shell)):
                self.assertEqual(bridge.check_profile(), (shell, []))
        self.assertFalse(shell.exists())

    def test_check_reports_idle_owned_scout_or_marker_only_after_the_observer_exits(self):
        """A writer can block retirement without leaving a recovery directory or a terminal warning."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        profile = self.root / "agents/ab-scout/agent.md"
        for target in (profile, profile.with_name("agent.md.agent-box")):
            with self.subTest(target=target), mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)):
                with contextlib.ExitStack() as editor:
                    with bridge.registrations(self.root, (), scout=models):
                        self.assertNotIn("ab-scout", str(bridge.check_profile()[1]))
                        editor.enter_context(target.open("r+b"))
                    self.assertTrue(target.is_file())
                    self.assertIn("ab-scout", str(bridge.check_profile()[1]))
                    self.assertTrue(target.is_file())
                self.assertEqual(bridge.cleanup_profile(self.root), [])
                self.assertFalse(target.exists())
                self.assertNotIn("ab-scout", str(bridge.check_profile()[1]))

    def test_observer_retires_the_original_scout_if_its_directory_moves_before_or_after_startup(self):
        """A fresh lookup during handoff or on exit could miss the published role."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        for timing in ("startup", "active"):
            with self.subTest(timing=timing):
                root = self.root / timing
                root.mkdir()
                source = root / "agents/ab-scout"
                moved = root / "moved"

                def move():
                    source.rename(moved)
                    source.mkdir()
                    (source / "agent.md").write_text("personal")

                def observe(directory, launch):
                    fd = launch["scout_fd"]
                    self.assertFalse(os.get_inheritable(fd))
                    self.assertTrue(os.path.samestat(os.fstat(fd), source.stat()))
                    request = dict(launch, directory=str(root), pid=os.getppid(), scout_fd=os.dup(fd))
                    if timing == "startup":
                        move()
                    with (mock.patch("sys.stdin", io.StringIO(json.dumps(request))),
                          mock.patch.object(bridge, "serve", side_effect=lambda *a: move() if timing == "active" else None),
                          mock.patch.object(bridge, "idle", return_value=True),
                          contextlib.redirect_stdout(io.StringIO()) as ack):
                        bridge.watch()
                    self.assertEqual(json.loads(ack.getvalue()), [])
                    self.assertFalse(list(moved.iterdir()))

                launch = dict(browsers={}, notifications=False)
                with (mock.patch.dict(os.environ),
                      bridge.registrations(root, (), scout=models, launch=launch, observer=observe)):
                    self.assertEqual((source / "agent.md").read_text(), "personal")

    def test_moved_edits_and_recovery_copies_stay_discoverable_after_normal_exit(self):
        """The observer cannot deliver even a successful preservation notice after its client exits."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        for name in ("agent.md", "agent.md.agent-box", ".agent-box-edit-12345678/copy"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with bridge.registrations(root, (), scout=models):
                    moved = (root / "agents/ab-scout").rename(root / "moved")
                    (moved / name).parent.mkdir(exist_ok=True)
                    (moved / name).write_text("personal")
                notes = root / ".agent-box-scout-recovery"
                self.assertIn(str(notes), str(bridge.cleanup_profile(root)))
                note, = notes.iterdir()
                self.assertEqual(json.loads(note.read_text()), str(moved))
                self.assertEqual((moved / name).read_text(), "personal")

    def test_crash_leftovers_on_a_lease_free_mount_cannot_enable_native_scouting(self):
        """An unchanged role can match its digest even when unattended retirement is impossible."""
        from agent_box import agent_profiles
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        self.assertEqual(agent_profiles.sync_mcode(self.root, models), [])
        real = fcntl.fcntl

        def no_leases(fd, operation, *args):
            if operation == fcntl.F_SETLEASE:
                raise PermissionError("leases disabled")
            return real(fd, operation, *args)

        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(fcntl, "fcntl", no_leases):
            with bridge.registrations(self.root, (), scout=models, observer=mock.Mock()) as report:
                self.assertNotIn(mcode.SCOUT_PID, os.environ)
                self.assertIn("managed", str(report))
        self.assertEqual(bridge.cleanup_profile(self.root), [])
        self.assertFalse((self.root / "agents/ab-scout/agent.md").exists())

    def test_an_open_writer_in_a_moved_role_leaves_a_location_for_manual_recovery(self):
        """After exit the observer is the only process that knows where the editor is saving."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        source = self.root / "agents/ab-scout"
        moved = self.root / "renamed"
        with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)):
            with contextlib.ExitStack() as editor:
                with bridge.registrations(self.root, (), scout=models):
                    source.rename(moved)
                    editor.enter_context((moved / "agent.md").open("r+b"))
            notes = self.root / ".agent-box-scout-recovery"
            self.assertIn(str(notes), str(bridge.check_profile()[1]))
            note, = notes.iterdir()
            self.assertEqual(json.loads(note.read_text()), str(moved))
            self.assertIn(str(notes), str(bridge.cleanup_profile(self.root)))
            self.assertTrue((moved / "agent.md").exists())
            moved.rename(source)
            note.unlink()
            notes.rmdir()
            self.assertEqual(bridge.cleanup_profile(self.root), [])
            self.assertFalse(list(source.iterdir()))

    def test_recovery_never_follows_a_link_or_replaces_a_user_note(self):
        """Recovery is advisory even if the account owner supplied a different location."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        notes, other = self.root / ".agent-box-scout-recovery", self.root / "other"
        other.mkdir()
        notes.symlink_to(other)
        for linked in (True, False):
            with self.subTest(linked=linked), contextlib.ExitStack() as editor:
                with bridge.registrations(self.root, (), scout=models):
                    moved = (self.root / "agents/ab-scout").rename(self.root / str(linked))
                    editor.enter_context((moved / "agent.md").open("r+b"))
            self.assertFalse(list(other.iterdir()))
            if linked:
                notes.unlink()
                notes.mkdir(mode=0o700)
                (notes / "user").write_text("mine")
        self.assertEqual((notes / "user").read_text(), "mine")
        self.assertEqual([json.loads(p.read_text()) for p in notes.glob("*.json")], [str(moved)])

    def test_detached_observer_recovery_is_visible_after_it_exits(self):
        """The launch acknowledgement precedes cleanup, so a later check must find displaced edits."""
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        with bridge.profile_lock(self.root, create=True) as held:
            account = bridge.profile_identity(*held)
            bridge.apply_profile(self.root, held[0], scout=models)
        profile = self.root / "agents/ab-scout/agent.md"
        first = self.root / "first"
        first.write_text("first edit")
        rename = os.rename

        def save(source, target):
            if Path(source).name == profile.name:
                first.replace(profile)
                rename(source, target)
                profile.write_text("later edit")
            else:
                rename(source, target)

        request = dict(account=account, pid=os.getppid(), directory=str(self.root), browsers={}, notifications=False)
        with (mock.patch("sys.stdin", io.StringIO(json.dumps(request))), mock.patch.object(bridge, "serve"),
              mock.patch.object(os, "rename", save), contextlib.redirect_stdout(io.StringIO()) as ack):
            bridge.watch()
        self.assertEqual(json.loads(ack.getvalue()), [])
        saved, = profile.parent.glob(".agent-box-retire-*/agent.md")
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
              contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit)):
            cli.config_command(["check", "mcode"])
        self.assertIn(str(saved.parent), errors.getvalue())
        self.assertIn(str(saved.parent), str(bridge.cleanup_profile(self.root)))
        self.assertEqual((profile.read_text(), saved.read_text()), ("later edit", "first edit"))

    def test_observer_can_track_its_parent_without_pidfd_support(self):
        """Kernel restrictions on pidfd must not prevent launch or leave registrations live."""
        with bridge.profile_lock(self.root, create=True) as held:
            account = bridge.profile_identity(*held)
        request = {"account": account, "pid": os.getppid(), "directory": str(self.root), "browsers": {ISOLATED: ["unused"]},
                   "notifications": False}
        with (mock.patch.object(pidfd, "open_process", side_effect=PermissionError),
              mock.patch("sys.stdin", io.StringIO(json.dumps(request))),
              mock.patch("os.getppid", side_effect=[request["pid"]] * 3 + [1]),
              mock.patch.object(bridge.select, "select", return_value=([], [], [])) as wait,
              contextlib.redirect_stdout(io.StringIO()) as out):
            bridge.watch()
        self.assertEqual(json.loads(out.getvalue()), [])
        self.assertIsNotNone(wait.call_args.args[3])
        self.assertEqual(json.loads(self.registry.read_bytes()), self.original)

    def test_check_distinguishes_relocated_skills_from_native_discovery(self):
        """A custom shared tree does not authorize rewriting MiniMax's native sources."""
        default = self.root / ".agents"
        selected = self.root / "custom/skills"
        for folder in (default / "skills", selected):
            folder.mkdir(parents=True)
            (folder / "sample").mkdir()
            (folder / "sample/SKILL.md").write_text(folder.parent.name)
        with (mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)),
              mock.patch.object(bridge.paths, "DEFAULT_AGENTS_DIR", default),
              mock.patch.object(bridge.paths, "AGENT_SKILLS_DIR", selected),
              contextlib.redirect_stdout(io.StringIO()) as out):
            cli.config_command(["check", "mcode"])
        self.assertIn(str(selected), out.getvalue())
        self.assertIn("user-agents", out.getvalue())
        self.assertFalse((self.root / "config.yaml").exists())
        self.assertFalse((self.root / "skills").exists())

    def test_check_reports_conflicts_without_credentials_or_edits(self):
        """A diagnostic run cannot enable disabled hooks, create a lock or evaluate a user's command."""
        path = self.root / "hooks.json"
        path.write_text('{"enabled":false,"hooks":{}}')
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        with (mock.patch.dict("os.environ", {"MINIMAX_DATA_DIR": str(self.root)}),
              contextlib.redirect_stderr(io.StringIO()) as err,
              mock.patch.object(bridge.mcode_account, "login", side_effect=AssertionError),
              self.assertRaises(SystemExit)):
            cli.config_command(["check", "mcode"])
        self.assertIn("disabled", err.getvalue())
        self.assertEqual({p: p.read_bytes() for p in self.root.iterdir()}, before)

    def test_malformed_and_implicitly_disabled_hooks_are_never_published(self):
        """A clean diagnostic must not promise events that the runtime will discard."""
        path = self.root / "hooks.json"
        good = {"type": "command", "command": "true"}
        for handler in (None, "invalid", {}, dict(good, type="prompt"), dict(good, command=" "),
                        dict(good, timeout=11), dict(good, enabled=1), dict(good, **{"async": True}), good):
            with self.subTest(handler=handler), mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)):
                doc = {"hooks": {"Stop": [{"hooks": [handler]}]}}
                if handler != good:
                    doc["enabled"] = True
                original = json.dumps(doc)
                path.write_text(original)
                self.assertTrue(bridge.check_profile()[1])
                with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as report:
                    self.assertTrue(report)
                    self.assertEqual(path.read_text(), original)
                self.assertEqual(path.read_text(), original)

    def test_oversized_hooks_cannot_be_activated_by_reformatting(self):
        """Whitespace counts toward MiniMax's read limit even if a new write would fit."""
        path = self.root / "hooks.json"
        original = '{"enabled":true,"hooks":{}}' + " " * (256 * 1024)
        path.write_text(original)
        with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as report:
            self.assertIn("256 KiB", str(report))
            self.assertEqual(path.read_text(), original)
        self.assertEqual(path.read_text(), original)

    def test_mixed_host_and_box_profiles_have_one_portable_client(self):
        """Neither the first launcher path nor its lifetime can constrain the shared profile."""
        for launchers in ([runtime.helper(), runtime.BOX_HELPER], [runtime.BOX_HELPER, runtime.helper()]):
            for reverse in (False, True):
                with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
                    for stack, command in zip((first, second), launchers):
                        with mock.patch.object(runtime, "helper", return_value=command):
                            notices = stack.enter_context(bridge.registrations(self.root, {ISOLATED}, ["Stop"]))
                            self.assertFalse(notices)
                    (second if reverse else first).close()
                    server = json.loads(self.registry.read_text())["mcpServers"][ISOLATED]
                    self.assertEqual(server, bridge.server_entry(ISOLATED))
                    self.assertEqual(bridge.mcode_account.user_settings(self.root, "hooks.json"), {})
                    self.assertEqual(len(json.loads((self.root / "hooks.json").read_text())["hooks"]["Stop"]), 1)
                self.assertEqual(json.loads(self.registry.read_text()), self.original)
                self.assertEqual(json.loads((self.root / "hooks.json").read_text())["hooks"], {})

    def test_hook_byte_limit_matches_the_published_unicode_registry(self):
        """Count actual UTF-8 bytes, including the final newline, in both check and launch."""
        path = self.root / "hooks.json"
        limit = 256 * 1024
        handler = {"type": "command", "command": "true # " + "я" * 900}
        original = {"enabled": True, "hooks": {"PreToolUse": [{"hooks": [handler] * 45}]}, "note": ""}
        path.write_text(json.dumps(original, ensure_ascii=False))
        with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as report:
            self.assertFalse(report)
            published = json.loads(path.read_bytes())
            room = limit - len(json.dumps(published, ensure_ascii=False, separators=(",", ":")).encode()) - 1
        self.assertGreater(room, 0)
        for extra in (0, 1):
            original["note"] = "x" * (room + extra)
            before = json.dumps(original, ensure_ascii=False, separators=(",", ":")).encode()
            path.write_bytes(before)
            with mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.root)):
                self.assertEqual("256 KiB" in str(bridge.check_profile()[1]), bool(extra))
            self.assertEqual(path.read_bytes(), before)
            with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as report:
                self.assertEqual("256 KiB" in str(report), bool(extra))
                if extra:
                    self.assertEqual(path.read_bytes(), before)
                else:
                    self.assertEqual(path.stat().st_size, limit)
                    self.assertIn("Stop", json.loads(path.read_bytes())["hooks"])
            self.assertEqual(json.loads(path.read_bytes()), original)

    def test_compact_user_edit_survives_hook_retirement_and_relaunch(self):
        """Indentation on last exit or uninstall must not disable the user's remaining hooks."""
        path = self.root / "hooks.json"
        limit = 256 * 1024
        group = {"hooks": [{"type": "command", "command": "true"}]}
        with bridge.registrations(self.root, {}, ["Stop"]):
            doc = json.loads(path.read_bytes())
            doc["hooks"]["PreToolUse"] = [group] * 63
            doc["note"] = ""
            doc["note"] = "x" * (limit - len(json.dumps(doc, separators=(",", ":"))) - 1)
            compact = json.dumps(doc, separators=(",", ":")).encode() + b"\n"
            path.write_bytes(compact)
        del doc["hooks"]["Stop"]
        self.assertLessEqual(path.stat().st_size, limit)
        self.assertEqual(json.loads(path.read_bytes()), doc)
        with bridge.registrations(self.root, {}, ["Stop"]) as report:
            self.assertFalse(report)
            self.assertEqual(path.stat().st_size, limit)
        path.write_bytes(compact)
        self.assertFalse(bridge.cleanup_profile(self.root))
        self.assertLessEqual(path.stat().st_size, limit)
        self.assertEqual(json.loads(path.read_bytes()), doc)

    def test_hook_capacity_is_shared_across_groups_and_events(self):
        """The diagnostic and launch must agree before publishing even one excess handler."""
        path = self.root / "hooks.json"
        handler = {"type": "command", "command": "true"}
        for count in (60, 61, 64):
            original = {"enabled": True, "hooks": {"PreToolUse": [{"hooks": [handler] * (count - 1)}],
                                                   "PostToolUse": [{"hooks": [handler]}]}}
            path.write_text(json.dumps(original))
            with mock.patch.dict("os.environ", {"MINIMAX_DATA_DIR": str(self.root)}):
                self.assertEqual("64 handlers" in str(bridge.check_profile()[1]), count > 60)
            self.assertEqual(json.loads(path.read_text()), original)
            with bridge.registrations(self.root, {}, bridge.HOOK_EVENTS) as report:
                self.assertEqual("64 handlers" in str(report), count > 60)
                self.assertEqual("Stop" in json.loads(path.read_text())["hooks"], count == 60)
            self.assertEqual(json.loads(path.read_text()), original)

    def test_relocated_skills_are_profile_scoped_and_only_intact_links_retire(self):
        """Never shadow an existing skill or remove a link the owner has redirected."""
        shared = self.root / "shared" / "skills"
        target = self.root / "skills"
        for skill in ("edited", "shared", "mine"):
            (shared / skill).mkdir(parents=True)
            (shared / skill / "SKILL.md").write_text(skill)
        (target / "mine").mkdir(parents=True)
        (target / "mine" / "SKILL.md").write_text("user")
        with mock.patch.object(bridge.paths, "AGENT_SKILLS_DIR", shared):
            with bridge.registrations(self.root, {}, skills=bridge.shared_skills()) as report:
                self.assertIn("mine", str(report))
                links = {link.resolve().name: link for link in target.iterdir() if link.is_symlink()}
                self.assertEqual(set(links), {"shared", "edited"})
                with bridge.registrations(self.root, {}, skills=bridge.shared_skills()):
                    self.assertEqual(len(list(target.iterdir())), 3)
                self.assertEqual((links["shared"] / "SKILL.md").read_text(), "shared")
                links["edited"].unlink()
                links["edited"].symlink_to(target / "mine")
        self.assertTrue(links["edited"].is_symlink())
        self.assertFalse(links["shared"].is_symlink())
        self.assertEqual((target / "mine" / "SKILL.md").read_text(), "user")

    def test_skill_and_marker_cleanup_restore_a_replacement_during_retirement(self):
        """An editor can replace a checked link immediately before the launcher claims it."""
        skills = self.root / "skills"
        skills.mkdir()
        destination = bridge.SKILLS_VIEW / "demo"
        link = skills / bridge.skill_link_name(destination)
        link.symlink_to(destination)
        marker = bridge.pending_registration(self.root / "hooks.json")
        marker.symlink_to("hooks.json")
        rename = os.rename

        def replace(source, target):
            source.unlink()
            source.write_text("edit")
            rename(source, target)

        with mock.patch.object(os, "rename", side_effect=replace):
            self.assertEqual(bridge.reconcile(self.root, (), retiring=True), [])
        for path in (link, marker):
            self.assertEqual(path.read_text(), "edit")
            self.assertFalse(list(path.parent.glob(".agent-box-retire-*")))

    def test_second_save_keeps_both_edits_and_reports_a_durable_recovery_path(self):
        """A second rename can fill the live name before the first save is restored."""
        skills = self.root / "skills"
        skills.mkdir()
        destination = bridge.SKILLS_VIEW / "demo"
        link = skills / bridge.skill_link_name(destination)
        link.symlink_to(destination)
        rename = os.rename

        def replace(source, target):
            source.unlink()
            source.symlink_to("first")
            rename(source, target)
            source.symlink_to("second")

        with mock.patch.object(os, "rename", side_effect=replace), self.assertRaises(bridge.SharedFileConflict) as error:
            bridge.reconcile_skills(self.root, None, True, False)
        self.assertEqual(os.readlink(link), "second")
        # Python 3.11 skips dangling symlinks in a literal final glob component.
        directory, = skills.glob(".agent-box-retire-*")
        saved = directory / link.name
        self.assertEqual(os.readlink(saved), "first")
        self.assertIn(str(saved), str(error.exception))

    def test_registry_or_skill_conflicts_cannot_strand_a_displaced_role(self):
        """Account repairs can retry later, but the observer is about to lose the moved directory."""
        self.enterContext(mock.patch("time.sleep"))
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]
        write = bridge.atomicio.write_shared_json
        rename = os.rename

        def save(path, *args, **kwargs):
            if moved.exists() and path.name == filename:
                # Keep the registration so every retry still has a removal to attempt.
                edits.append(json.dumps({**json.loads(path.read_bytes()), "editor": len(edits)}))
                path.write_text(edits[-1])
            write(path, *args, **kwargs)

        def replace(source, target):
            if source.name != link.name:
                return rename(source, target)
            source.unlink()
            source.symlink_to("first")
            rename(source, target)
            source.symlink_to("second")

        for filename in ("mcp.json", "hooks.json", "skills"):
            with self.subTest(filename=filename):
                root = self.root / filename.split(".")[0]
                edits = []
                moved = root / "moved"
                dest = bridge.SKILLS_VIEW / "demo"
                link = root / "skills" / bridge.skill_link_name(dest)
                with (self.assertRaises(bridge.SharedFileConflict),
                      mock.patch.object(bridge.atomicio, "write_shared_json", save),
                      mock.patch.object(os, "rename", replace),
                      bridge.registrations(root, {ISOLATED}, ("Stop",), scout=models)):
                    (root / "agents/ab-scout").rename(moved)
                    self.assertTrue((moved / "agent.md").exists())
                    if filename == "skills":
                        link.parent.mkdir()
                        link.symlink_to(dest)
                if filename == "skills":
                    self.assertEqual(os.readlink(link), "second")
                else:
                    self.assertEqual((root / filename).read_text(), edits[-1])
                self.assertFalse(list(moved.iterdir()))

    def test_conflicting_hook_write_retracts_only_this_launches_new_servers(self):
        """Rollback must preserve a sibling's server and any settings edited after publication."""
        self.enterContext(mock.patch("time.sleep"))
        path = self.root / "hooks.json"
        write = bridge.atomicio.write_shared_json
        models = [dict(provider="mcode", model="minimax/MiniMax-M4", effort="low")]

        def save(target, *args, **kwargs):
            if target.name == path.name:
                path.write_text('{"enabled":true,"hooks":{},"owner":true}')
                if edited:
                    doc = json.loads(self.registry.read_bytes())
                    doc["mcpServers"][PERSONAL]["enabled"] = False
                    self.registry.write_text(json.dumps(doc))
                raise bridge.SharedFileConflict("concurrent save")
            write(target, *args, **kwargs)

        edited = False
        with (mock.patch.object(bridge.atomicio, "write_shared_json", save),
              self.assertRaises(bridge.SharedFileConflict),
              bridge.registrations(self.root, {ISOLATED}, ["Stop"], scout=models)):
            self.fail("published a role after a startup conflict")
        self.assertFalse((self.root / "agents/ab-scout").exists())
        self.assertEqual(json.loads(self.registry.read_bytes()), self.original)

        with bridge.registrations(self.root, {ISOLATED}):
            for edited in (False, True):
                with (mock.patch.object(bridge.atomicio, "write_shared_json", side_effect=save),
                      self.assertRaises(bridge.SharedFileConflict),
                      bridge.registrations(self.root, {ISOLATED, PERSONAL}, ["Stop"])):
                    self.fail("startup continued after an editor conflict")
                servers = json.loads(self.registry.read_bytes())["mcpServers"]
                self.assertEqual(servers[ISOLATED], bridge.server_entry(ISOLATED))
                self.assertEqual(PERSONAL in servers, edited)
                self.assertEqual(path.read_bytes(), b'{"enabled":true,"hooks":{},"owner":true}')

    def test_a_save_during_browser_rollback_keeps_the_edit_and_the_hook_failure(self):
        """An editor racing rollback cannot strand an unobserved server or hide a recovery path."""
        write = bridge.atomicio.write_shared_json

        def save(path, doc, *args, **kwargs):
            if path.name == "hooks.json":
                raise bridge.SharedFileConflict("hooks still busy")
            if ISOLATED not in doc["mcpServers"] and "editor" not in doc:
                path.write_text(json.dumps({**json.loads(path.read_bytes()), "editor": True}))
                raise bridge.SharedFileConflict(f"concurrent files preserved in {path.parent}/saved")
            write(path, doc, *args, **kwargs)

        with (mock.patch.object(bridge.atomicio, "write_shared_json", save), mock.patch("time.sleep"),
              contextlib.redirect_stderr(io.StringIO()) as warnings,
              self.assertRaisesRegex(bridge.SharedFileConflict, "hooks still busy"),
              bridge.registrations(self.root, {ISOLATED}, ["Stop"])):
            self.fail("started without a working registration")
        self.assertIn(str(self.root / "saved"), warnings.getvalue())
        self.assertEqual(json.loads(self.registry.read_bytes()), {**self.original, "editor": True})

    def test_next_launch_names_a_hook_edit_left_by_an_observer(self):
        """Detached retirement must leave the saved hook file discoverable to a plain launch."""
        saved = Path(tempfile.mkdtemp(prefix=".agent-box-retire-", dir=self.root)) / "hooks.json"
        saved.write_text("editor's copy")
        with contextlib.redirect_stderr(io.StringIO()) as warnings, bridge.registrations(self.root, (), launch={}):
            self.assertIn(str(saved.parent), warnings.getvalue())
        self.assertEqual(saved.read_text(), "editor's copy")

    def test_hook_lifetime_respects_disablement_and_edits(self):
        """Never enable another hook, restore a deleted one or remove customized actions."""
        path = self.root / "hooks.json"
        original = {"enabled": False, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
        path.write_text(json.dumps(original))
        with bridge.registrations(self.root, {}, bridge.NOTICE_EVENTS) as report:
            self.assertIn("disabled", str(report))
        self.assertEqual(json.loads(path.read_text()), original)
        original["enabled"] = True
        path.write_text(json.dumps(original))
        with bridge.registrations(self.root, {}, bridge.NOTICE_EVENTS):
            doc = json.loads(path.read_text())
            self.assertEqual(len(doc["hooks"]["Stop"]), 2)
            doc["hooks"]["Stop"][-1]["hooks"][0]["timeout"] = 7
            path.write_text(json.dumps(doc))
        del doc["hooks"]["PermissionRequest"]
        self.assertEqual(doc["hooks"].pop("UserPromptSubmit"), [bridge.hook_entry()])
        self.assertEqual(json.loads(path.read_text()), doc)

    def test_provider_does_not_receive_observer_secrets(self):
        """Even failed registration must leave no bot credentials in the provider environment."""
        probe = [sys.executable, "-c", "import os;print(sorted(os.environ))"]
        for invalid in (False, True):
            if invalid:
                (self.root / "hooks.json").write_text("broken")
            args = bridge.command(probe, {}, notifications=True)
            env = {"MINIMAX_DATA_DIR": str(self.root), **dict.fromkeys(notify.BOT_KEYS, "test-only"), **fixture_route()}
            result = subprocess.run(args, env=env, text=True, capture_output=True, timeout=10, check=True)
            self.assertNotIn("test-only", result.stderr)
            self.assertEqual("hooks.json" in result.stderr, invalid)
            for key in notify.PRIVATE_KEYS:
                self.assertNotIn(key, result.stdout)

    def test_event_forwards_the_effective_project_and_only_assistant_text(self):
        """An exec event can have its own working directory and tool inputs stay local."""
        from agent_box import browser_client
        session = "mvs_" + "1" * 32
        payload = {"hook_event_name": "Stop", "cwd": "/private/другой проект",
                   "session_id": session, "turn_id": "turn", "tool_input": {"command": "private"},
                   "last_assistant_message": "Finished <b>work</b>"}
        with (mock.patch.object(sys, "stdin", buffer=io.BytesIO(json.dumps(payload).encode())),
              mock.patch.object(browser_client, "parent_pid", return_value=os.getppid()),
              mock.patch.object(browser_client, "peer_pid", return_value=1),
              mock.patch.object(browser_client.socket, "socket") as connect):
            browser_client.event()
            peer = connect.return_value.__enter__.return_value
            message = peer.sendall.call_args.args[0]
            peer.sendall.reset_mock()
            payload["agent_id"] = "child"
            sys.stdin.buffer = io.BytesIO(json.dumps(payload).encode())
            browser_client.event()
            peer.sendall.assert_not_called()
        self.assertNotIn(b"private", message)
        server, peer = mock.Mock(), mock.MagicMock()
        server.accept.return_value = peer, None
        peer.makefile.return_value = io.BytesIO(message)
        with (mock.patch.object(bridge, "peer_pid", return_value=1),
              mock.patch.object(herdr_identity, "parent_pid", return_value=os.getppid()),
              mock.patch.object(bridge.select, "select", side_effect=[([server], [], []), ([9], [], [])]),
              mock.patch.object(notify, "notify_mcode") as send):
            bridge.serve(os.getppid(), 9, server, {}, bridge.NOTICE_EVENTS)
        send.assert_called_once_with("Stop", "другой проект", "Finished <b>work</b>")

    def test_prompt_observer_works_with_and_without_desktop(self):
        """One root hook must invalidate Telegram input even when it also records Desktop identity."""
        route = fixture_route()
        session = "mvs_" + "1" * 32
        message = f'UserPromptSubmit {session} ["project", ""]\n'.encode()
        for desktop in (False, True):
            env = dict(route)
            if desktop:
                env.update({bridge.herdr.RUN_ENV: "mcode/" + "a" * 32, bridge.herdr.ROOT_PID_ENV: str(os.getpid())})
            server, peer = mock.Mock(), mock.MagicMock()
            server.accept.return_value = peer, None
            peer.makefile.return_value = io.BytesIO(message)
            with (self.subTest(desktop=desktop), mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(bridge, "peer_pid", return_value=1),
                  mock.patch.object(herdr_identity, "parent_pid", return_value=os.getppid()),
                  mock.patch.object(bridge.select, "select", side_effect=[([server], [], []), ([9], [], [])]),
                  mock.patch.object(bridge.herdr, "save_conversation") as identity,
                  mock.patch.object(notify.notify_service, "submit") as submit):
                settings = {"desktop": desktop, "interactive": True, "notifications": True}
                events = bridge.session_events(settings, os.getpid())
                self.assertEqual(events.count("UserPromptSubmit"), 1)
                bridge.serve(os.getppid(), 9, server, {}, events)
                submit.assert_called_once_with(route, "mcode", "started", "")
                self.assertEqual(identity.called, desktop)

    def test_minimax_sanitizes_assistant_text_and_keeps_permission_notices_generic(self):
        """A foreground permission is actionable and raw assistant markup is unsafe."""
        with (mock.patch.dict(os.environ, {}, clear=True),
              mock.patch.object(notify, "telegram_send") as send,
              mock.patch.object(notify, "_telegram_post", return_value=True) as post):
            notify.notify_mcode("PermissionRequest", "work<&>", "private")
            notify.notify_mcode("Stop", "work<&>", "Finished <tg-button>work</tg-button>")
            notify.notify_mcode("SessionStart", "work<&>")
        send.assert_called_once()
        self.assertIn("Permission required in the terminal", send.call_args.args[0])
        self.assertIn("work&lt;&amp;&gt;", send.call_args.args[0])
        self.assertNotIn("private", send.call_args.args[0])
        post.assert_called_once()
        self.assertNotIn("<tg-button>", post.call_args.args[1]["rich_message"]["markdown"])

    def test_headless_permissions_are_never_registered_with_the_session_observer(self):
        """MiniMax exec can continue immediately after requesting permission."""
        settings = {"notifications": True}
        grants = fixture_route()
        with mock.patch.dict(os.environ, grants, clear=True):
            self.assertEqual(bridge.session_events(settings, os.getpid()), ("Stop",))
            settings["interactive"] = True
            self.assertEqual(bridge.session_events(settings, os.getpid()), bridge.NOTICE_EVENTS)
            os.environ[notify.NOTIFY_OFF_ENV] = "1"
            self.assertEqual(bridge.session_events(settings, os.getpid()), ())

    def test_disabled_or_conflicting_server_is_not_replaced(self):
        """An existing server name is not authorization to start an agent-box browser."""
        self.original["mcpServers"][PERSONAL] = {"command": "owner", "enabled": False}
        self.registry.write_text(json.dumps(self.original))
        with bridge.registrations(self.root, {PERSONAL}) as notices:
            self.assertIn(PERSONAL, str(notices))
        self.assertEqual(json.loads(self.registry.read_text()), self.original)

    def test_malformed_and_linked_settings_stay_untouched(self):
        """A symlink or duplicate key cannot safely carry a temporary registration."""
        bad = '{"a": 1, "a": 2}'
        self.registry.write_text(bad)
        with bridge.registrations(self.root, {ISOLATED}) as report:
            self.assertIn("duplicate", str(report))
        self.assertEqual(self.registry.read_text(), bad)
        target = self.registry.rename(self.root / "mine")
        self.registry.symlink_to(target)
        with bridge.registrations(self.root, {ISOLATED}) as report:
            self.assertIn("non-regular", str(report))
        self.assertTrue(self.registry.is_symlink())
        self.assertEqual(target.read_text(), bad)
