"""Synthetic CLI homes only. The fixture binaries record the exact local Funes boundary."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from agent_box import config, funes, mounts, paths, personal_config, project_config, runtime
from agent_box.funes import _install
from agent_box.errors import AgentBoxError, FunesRefreshError
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class MemoryTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "local"
        self.enterContext(mock.patch.multiple(paths, HOST_PRIVATE_STATE_ROOT=self.root / "private", DEFAULT_FUNES_HOME=self.home,
                                              STATE_ROOT=runtime.STATE_ROOT, FUNES_HOME=self.home,
                                              CLAUDE_HOME=runtime.CLAUDE_HOME, CODEX_HOME=runtime.CODEX_HOME))
        self.settings = config.Config()
        self.settings.agents.funes = True
        self.enterContext(mock.patch.object(config, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(funes.platform, "machine", return_value="x86_64"))
        self.enterContext(mock.patch.object(funes, "_install", side_effect=self.fake_asset))
        self.private = paths.funes_root()
        self.reader = self.private / "read"
        self.log = self.root / "calls"

    def fake_asset(self, path, url, digest):
        """Each fake accepts only the interface of the corresponding official program."""
        path.write_text(f"""#!/usr/bin/python3
import json, os, sys
from pathlib import Path
env = dict(os.environ)
args = sys.argv[1:]
home = Path(env["FUNES_HOME"])
name = Path(sys.argv[0]).name
with open({str(self.log)!r}, 'a') as f:
    f.write(json.dumps([name, args, env]) + '\\n')
if name != "funes":
    Path(args[-1]).write_text(Path(args[-2]).read_text())
elif args[0] == "index":
    assert any(Path(args[-1]).glob('*.funes.jsonl'))
    (home / 'memory/chunks.lance').mkdir(exist_ok=True)
    (Path(env["HF_HOME"]) / 'hub').mkdir(parents=True, exist_ok=True)
elif args[0] in ("recall", "get", "sessions"):
    assert args[1:3] == ["--memory", "local"]
    if args[0] == "recall" and args[3:5] == ["--candidates", "1"]:
        (Path(env["HF_HOME"]) / 'hub').mkdir(parents=True, exist_ok=True)
else:
    raise AssertionError()
""")
        path.chmod(0o700)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def prepare(self):
        with mock.patch.object(shutil, "which", return_value="/usr/bin/jq"):
            return funes.reconcile(True)

    def add(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("тест")
        return path

    def test_disabled_default_and_project_settings_cannot_expose_transcripts(self):
        self.assertFalse(config.Config().agents.funes)
        self.assertFalse(config.Config.from_dict({"agents": {"funes": "true"}}).agents.funes)
        self.assertTrue(config.Config.from_dict(self.settings.to_dict()).agents.funes)
        for validate in (personal_config.validate, project_config.validate):
            with self.assertRaises(AgentBoxError):
                validate({"agents": {"funes": True}}, "test")
        self.settings.agents.funes = False
        self.assertEqual(funes.reconcile(False), [])
        funes.refresh()
        with self.assertRaisesRegex(AgentBoxError, "off"):
            funes.main(["recall", "topic"])
        self.assertFalse(self.private.exists())
        self.assertFalse(self.home.exists())
        funes._install.assert_not_called()

    def test_scoped_tools_protect_the_selected_home_after_the_shell_changes(self):
        from agent_box import role_tools
        project = self.root / "project"
        selected, current, default, rendered = (project / name for name in ("selected", "current", "default", "rendered"))
        with mock.patch.object(paths, "FUNES_HOME", selected):
            self.prepare()
        saved = self.add(selected / "memory/chunks.lance/saved")
        self.settings._private_paths = (str(rendered),)
        with mock.patch.multiple(paths, DEFAULT_FUNES_HOME=default, FUNES_HOME=current):
            for env in ({}, {"FUNES_HOME": str(project / "override")}):
                protected, *_ = role_tools.project_scope(project, env, self.settings, os.defpath, roots=(project,))
                self.assertTrue({str(selected), str(current), str(default), str(rendered), *env.values()} <= set(protected))
                with self.assertRaises(role_tools.ScopeRejection):
                    role_tools.file_tool(project, [], "inspect_path", {"path": str(saved)}, protected=protected)
            # A scope rooted at the home itself must still exclude the index.
            protected, *_ = role_tools.project_scope(selected, {}, self.settings, os.defpath, roots=(selected,))
            with self.assertRaises(role_tools.ScopeRejection):
                role_tools.file_tool(selected, [], "inspect_path", {"path": str(saved)}, protected=protected)
            with (mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(paths, "funes_root", side_effect=AssertionError("host selection in box"))):
                self.assertIn(rendered, role_tools.private_locations({}, self.settings, project))
        self.assertEqual(saved.read_text(), "тест")
        self.assertFalse(current.exists())
        self.assertNotIn(str(selected), (self.reader / "active").read_text())

    def test_wrong_checksum_retains_the_previous_program_and_can_retry(self):
        program = self.add(self.root / "program")
        original = program.read_text()
        body = b"verified"
        digest = hashlib.sha256(body).hexdigest()
        with mock.patch.object(funes.urllib.request, "urlopen", side_effect=[io.BytesIO(b"wrong"), io.BytesIO(body)]) as fetch:
            with self.assertRaisesRegex(AgentBoxError, "checksum"):
                _install(program, "https://example.invalid", digest)
            self.assertEqual(program.read_text(), original)
            _install(program, "https://example.invalid", digest)
            self.assertEqual(program.read_bytes(), body)
            self.assertEqual(program.stat().st_mode & 0o777, 0o700)
            _install(program, "https://example.invalid", digest)
            self.assertEqual(fetch.call_count, 2)

    def test_missing_jq_or_failed_download_can_retry_without_a_partial_mount(self):
        with mock.patch.object(shutil, "which", return_value=None), self.assertRaisesRegex(FunesRefreshError, "jq"):
            funes.reconcile(True)
        with mock.patch.object(funes, "_install", side_effect=OSError("offline")):
            with self.assertRaisesRegex(FunesRefreshError, "offline.*config apply"):
                self.prepare()
        self.assertFalse(funes.mounts())
        self.prepare()
        self.assertEqual(len(funes.mounts()), 2)

    def test_incremental_import_only_from_supported_homes_and_both_antigravity_locations(self):
        self.prepare()
        codex = self.add(paths.CODEX_HOME / "sessions/2026/01/01/rollout-abc.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/c.jsonl")
        agy = paths.agy_state_root(paths.STATE_ROOT, "a" * 16)
        for root in (paths.CONTAINER_AGY_ROOT, agy):
            self.add(root / "antigravity-cli/brain/session/.system_generated/logs/transcript_full.jsonl")
        self.add(paths.FREEHAND_HOME / "sessions/s.jsonl")
        self.add(self.root / ".minimax/sessions/s.jsonl")
        self.add(self.root / "private-role/.gemini/antigravity-cli/brain/b/.system_generated/logs/transcript_full.jsonl")
        outsider = self.add(self.root / "unrelated/rollout-unrelated.jsonl")
        (codex.parent / "rollout-link.jsonl").symlink_to(outsider)
        (codex.parent / "moved").symlink_to(outsider.parent)
        with mock.patch.dict(os.environ, {"HF_TOKEN": "private", "FUNES_MEMORY": "org/data",
                                          "FUNES_HOME": "/wrong", "FUNES_JQ": "/wrong", "HF_HOME": "/wrong"}):
            funes.refresh()
        first = self.calls()
        self.assertCountEqual([row[0] for row in first], ["codex", "claude", "agy", "agy", "funes"])
        for name, args, env in first:
            self.assertNotIn("HF_TOKEN", env)
            self.assertNotIn("FUNES_MEMORY", env)
            self.assertNotIn("FUNES_JQ", env)
            self.assertEqual(env["FUNES_NO_TELEMETRY"], "1")
            self.assertEqual(env["HF_HUB_DISABLE_IMPLICIT_TOKEN"], "1")
            self.assertEqual(env["FUNES_HOME"], str(self.home))
            self.assertEqual(env["HF_HOME"], str(self.reader / "hf"))
            self.assertEqual(env["HOME"], str(self.reader))
            if name == "agy":
                self.assertEqual(args[:2], ["--session-id", "session"])
        self.assertEqual(first[-1][1][:-1], ["index", "--multilingual", "--no-thinking", "--yes"])
        funes.refresh()
        self.assertEqual(self.calls(), first)
        codex.write_text("другой тест")
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()[len(first):]], ["codex", "funes"])
        self.assertNotIn("--multilingual", self.calls()[-1][1])

    def test_failed_index_is_retried_and_disable_keeps_data_but_stops_old_sessions(self):
        self.prepare()
        source = self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        execute = subprocess.run

        def busy(command, **kwargs):
            if command[1] == "index":
                raise subprocess.CalledProcessError(1, command)
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=busy):
            funes.refresh()
        self.assertIn("failed", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "claude", "funes"])
        mounted = funes.mounts()
        self.settings.agents.funes = False
        funes.reconcile(False)
        source.write_text("new session")
        funes.refresh()
        self.assertEqual(len(self.calls()), 3)
        self.assertIn("agent-box stop", " ".join(funes.launch(False, "claude", binds=mounted)))
        self.assertTrue((self.home / "memory/chunks.lance").exists())
        self.assertFalse(funes.mounts())
        self.assertTrue(source.exists())

    def test_a_failed_converter_cannot_import_partial_turns_with_a_healthy_neighbor(self):
        self.prepare()
        bad = self.add(paths.CLAUDE_HOME / "projects/work/bad.jsonl")
        good = self.add(bad.with_name("good.jsonl"))
        good.write_text("healthy")
        imports = []
        execute = subprocess.run

        def convert(command, **kwargs):
            if command[0] == str(self.private / "claude") and command[-2].name == bad.name:
                command[-1].write_text("partial")
                raise subprocess.CalledProcessError(1, command)
            if command[1] == "index":
                imports.extend(path.read_text() for path in command[-1].iterdir())
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=convert):
            funes.refresh()
        self.assertEqual(imports, ["healthy"])
        self.assertIn("claude", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "claude"],
                         [good.name, bad.name])

    def test_unreadable_directories_report_partial_refresh_and_retry_only_missed_transcripts(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/blocked/one.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/open/two.jsonl")
        self.add(paths.CODEX_HOME / "sessions/rollout-missed.jsonl")
        original = os.open

        def deny(path, *args, **kwargs):
            if path in ("blocked", paths.CODEX_HOME.name):
                raise PermissionError("transcript directory")
            return original(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=deny):
            funes.refresh()
        status = (self.reader / "status").read_text()
        self.assertIn("claude, codex", status)
        self.assertIn("file access", status)
        self.assertIn("retries", status)
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        funes.refresh()
        self.assertIn("Refresh complete", (self.reader / "status").read_text())
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"],
                         ["two.jsonl", "rollout-missed.jsonl", "one.jsonl"])

    def test_linked_homes_and_transcript_directories_report_skips_and_import_healthy_neighbors(self):
        self.prepare()
        outside = self.root / "outside"
        self.add(outside / "sessions/rollout-outside.jsonl")
        self.add(outside / "other.jsonl")
        linked = self.root / "linked"
        linked.symlink_to(outside)
        self.add(paths.CLAUDE_HOME / "projects/work/healthy.jsonl")
        redirect = paths.CLAUDE_HOME / "projects/redirect"
        redirect.symlink_to(outside)
        with mock.patch.object(paths, "CODEX_HOME", linked):
            funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        status = (self.reader / "status").read_text()
        self.assertIn("claude, codex", status)
        self.assertIn("Symbolic links", status)
        self.assertNotIn("agy", status)
        redirect.unlink()
        sessions = paths.CODEX_HOME / "sessions"
        self.add(sessions / "rollout-real.jsonl")
        (sessions / "linked").symlink_to(outside)
        funes.refresh()
        self.assertIn("codex", (self.reader / "status").read_text())
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "codex"],
                         ["rollout-real.jsonl"])
        (sessions / "linked").unlink()
        funes.refresh()
        self.assertIn("Refresh complete", (self.reader / "status").read_text())

    def test_revoking_during_index_blocks_more_work_and_store_switch_until_the_writer_exits(self):
        self.add(self.home / "memory/chunks.lance/saved")
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        replacement = self.root / "replacement"
        execute = subprocess.run

        def revoke(command, **kwargs):
            if command[1] == "index":
                with self.assertRaisesRegex(FunesRefreshError, "still running"):
                    funes.reconcile(False)
                self.assertFalse(funes.mounts())
                with mock.patch.object(paths, "FUNES_HOME", replacement):
                    with self.assertRaisesRegex(FunesRefreshError, "still running"):
                        self.prepare()
                self.assertFalse(replacement.exists())
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=revoke):
            funes.refresh()
        # Even a delayed helper with a still-enabled configuration cannot
        # start another import or prime the old store after revocation.
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        self.assertFalse(list(self.private.glob("indexed-*")))
        with mock.patch.object(paths, "FUNES_HOME", replacement):
            self.prepare()
        self.assertEqual(funes._home(self.reader), replacement)
        self.assertFalse((self.reader / "status").exists())

    def test_existing_local_memory_keeps_its_model_and_plugins(self):
        self.add(self.home / "memory/chunks.lance/saved")
        plugin = self.add(self.home / "agents/claude.json")
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        funes.refresh()
        index, = [args for name, args, _ in self.calls() if name == "funes" and args[0] == "index"]
        self.assertNotIn("--multilingual", index)
        self.assertEqual(plugin.read_text(), "тест")
        self.add(self.home / "bound")
        self.assertFalse(funes.mounts())
        with self.assertRaisesRegex(AgentBoxError, "config apply.*host terminal outside agent-box"):
            funes.main(["sessions"])

    def test_bound_and_legacy_homes_remain_untouched(self):
        for filename in ("bound", "store/data"):
            marker = self.add(self.home / filename)
            self.assertIn("separate local memory", " ".join(self.prepare()))
            self.assertEqual(funes._home(self.reader), self.private / "local")
            self.assertEqual(marker.read_text(), "тест")
            self.assertFalse((self.home / "memory").exists())
            marker.unlink()

    def test_existing_store_without_transcripts_primes_the_model_for_offline_boxes(self):
        self.add(self.home / "memory/chunks.lance/existing")
        self.prepare()
        with (self.private / "refresh.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            funes.refresh()
        self.assertEqual(self.calls(), [])
        funes.refresh()
        self.assertEqual(self.calls()[0][1][:3], ["recall", "--memory", "local"])
        self.assertIn("Refresh complete", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual(len(self.calls()), 1)

    def test_restored_dataset_reimports_unchanged_transcripts_and_primes_its_own_model_once(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/work/same.jsonl")
        funes.refresh()
        first = len(self.calls())
        dataset = self.home / "memory/chunks.lance"
        dataset.rename(self.root / "previous")
        self.add(dataset / "restored")
        funes.refresh()
        imported = self.calls()[first:]
        self.assertEqual([name for name, _, _ in imported], ["claude", "funes", "funes"])
        self.assertEqual([args[0] for _, args, _ in imported[1:]], ["index", "recall"])
        self.assertNotIn("--multilingual", imported[1][1])
        funes.refresh()
        self.assertEqual(self.calls()[first:], imported)

    def test_switch_to_existing_store_primes_its_model_even_if_all_imports_are_duplicates(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/work/a.jsonl")
        funes.refresh()
        self.add(self.reader / "hf/hub/other-model")
        existing = self.root / "different"
        self.add(existing / "memory/chunks.lance/existing")
        with mock.patch.object(paths, "FUNES_HOME", existing):
            self.prepare()
        execute = subprocess.run

        def offline(command, **kwargs):
            if command[1] == "recall":
                raise subprocess.CalledProcessError(1, command)
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=offline):
            funes.refresh()
        self.assertIn("retries", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([args[0] for name, args, env in self.calls()
                          if name == "funes" and env["FUNES_HOME"] == str(existing)],
                         ["index", "index", "recall"])
        count = len(self.calls())
        funes.refresh()
        self.assertEqual(len(self.calls()), count)
        # The first store still has its import receipt, but this cache
        # might now hold only the other model.
        self.prepare()
        funes.refresh()
        self.assertEqual([args[0] for _, args, _ in self.calls()[count:]], ["recall"])

    def test_a_rendered_host_environment_cannot_select_a_new_memory(self):
        self.prepare()
        redirected = self.root / "project"
        with (mock.patch.object(paths, "FUNES_HOME", redirected),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "session"})):
            self.prepare()
        self.assertFalse(redirected.exists())
        self.assertEqual(funes._home(self.reader), self.home)
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "session"}):
            funes.reconcile(False)
        self.assertFalse(funes.mounts())

    def test_switch_retires_the_old_selection_before_waiting_for_a_writer(self):
        self.prepare()
        other = self.root / "other"
        with mock.patch.object(paths, "FUNES_HOME", other):
            with (self.private / "refresh.lock").open("r") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                with self.assertRaisesRegex(FunesRefreshError, "still running"):
                    self.prepare()
                self.assertFalse(funes.mounts())
                self.assertFalse(other.exists())
            self.prepare()
        self.assertEqual(funes._home(self.reader), other)

    def test_only_the_read_only_index_and_reader_cross_into_the_box(self):
        self.prepare()
        workspace = Workspace(self.root / "workspace", self.root / "workspace")
        binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
        selected = funes.mounts()
        self.assertEqual(set(selected.values()), {(self.reader, True), (self.home / "memory", True)})
        self.assertTrue(selected.items() <= binds.items())
        self.assertNotIn(self.home, [src for src, mode in binds.values()])
        self.assertNotIn(self.private, [src for src, mode in binds.values()])
        boundaries = dict(protected_sources=(paths.HOST_PRIVATE_STATE_ROOT,), reserved_destinations=())
        mounts.check_mount_boundaries(selected, **boundaries)
        for bad in ({paths.CONTAINER_FUNES: (self.reader, False)}, {paths.CONTAINER_FUNES: (self.private, True)},
                    {paths.CONTAINER_FUNES / "funes": (self.root, False)}):
            with self.assertRaises(mounts.MountError):
                mounts.check_mount_boundaries(selected | bad, **boundaries)
        self.assertIn("agent-box stop", " ".join(funes.launch(True, None, binds={})))
        self.assertFalse(funes.launch(True, None, binds=selected))
        self.settings.agents.funes = False
        self.assertFalse(selected.keys() & runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings).keys())

    def test_provider_homes_keep_their_own_memory_separate_from_the_shared_index(self):
        for provider in ("CODEX_HOME", "CLAUDE_HOME", "FREEHAND_HOME", "CONTAINER_AGY_ROOT"):
            writable = self.root / provider
            personal = writable / "personal"
            original = self.add(personal / "memory/chunks.lance/saved")
            link = self.root / (provider + "-link")
            link.symlink_to(writable)
            with (self.subTest(provider=provider),
                  mock.patch.multiple(paths, FUNES_HOME=personal, **{provider: link})):
                self.assertIn("write access", " ".join(self.prepare()))
                self.assertEqual(funes._home(self.reader), self.private / "local")
                self.assertEqual(original.read_text(), "тест")

    def test_writable_aliases_cannot_bypass_read_only_memory_but_unrelated_mounts_still_work(self):
        self.prepare()
        memory = self.home / "memory"
        dataset = memory / "chunks.lance"
        dataset.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(memory)
        workspace = Workspace(self.root / "project", self.root / "project")
        selected = funes.mounts()
        boundaries = dict(protected_sources=(paths.HOST_PRIVATE_STATE_ROOT,), reserved_destinations=())
        for source in (self.home, memory, dataset, alias):
            with self.subTest(source=source):
                with self.assertRaisesRegex(mounts.MountError, "Writable mount.*Funes"):
                    mounts.check_mount_boundaries(selected | {"/alias": (str(source), False)}, **boundaries)
                with self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes"):
                    runtime.workspace_binds(workspace, [mounts.MountSpec(source, False)], runtime.PACKAGE_ROOT, self.settings)
        with self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes"):
            runtime.workspace_binds(Workspace(self.home, self.home), [], runtime.PACKAGE_ROOT, self.settings)
        with (mock.patch.object(runtime, "CODEX_HOME", alias),
              self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes")):
            runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
        mounts.check_mount_boundaries(selected | {"/alias": (str(alias), True)}, **boundaries)
        mounts.check_mount_boundaries(selected | {"/other": (str(self.root / "local-backup"), False)}, **boundaries)
        self.settings.agents.funes = False
        independent = runtime.workspace_binds(workspace, [mounts.MountSpec(self.home, False)],
                                              runtime.PACKAGE_ROOT, self.settings)
        self.assertEqual(independent[self.home], (self.home, False))
        self.assertFalse(selected.keys() & independent.keys())

    def test_nested_boxes_direct_reads_to_the_outer_workspace_but_host_mode_keeps_its_mounts(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        workspace = Workspace(self.root / "project", self.root / "project")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home)):
            self.assertEqual(funes.launch(True, "codex"), [])
            runtime.sync_tracker_runtime(self.settings, self.root / "host", policy=True, container=False)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "host/config.json")}):
                self.assertEqual(funes.main(["sessions"]), 0)
            binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
            self.assertNotIn(paths.CONTAINER_FUNES, binds)
            self.assertIn("outer workspace", " ".join(funes.launch(True, "claude", binds=binds)))
            runtime.sync_tracker_runtime(self.settings, self.root / "nested", policy=True, container=True)
            with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "nested/config.json")}),
                  self.assertRaisesRegex(AgentBoxError, "Nested boxes.*outer workspace")):
                funes.main(["status"])

    def test_host_and_box_read_commands_never_accept_remote_or_write_options(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        for box in (False, True):
            with (mock.patch.object(runtime, "inside_box", return_value=box),
                  mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home)):
                funes.main(["recall", "прошлое", "решение"])
                funes.main(["get", "session", "--from", "2", "--to", "4"])
                funes.main(["sessions"])
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    funes.main(["status"])
                self.assertIn("Local Funes", output.getvalue())
                self.assertEqual([args[0] for name, args, env in self.calls()[-3:]], ["recall", "get", "sessions"])
                for name, args, env in self.calls():
                    self.assertEqual(args[1:3], ["--memory", "local"])
        with contextlib.redirect_stderr(io.StringIO()):
            for argv in (["push"], ["bind", "org/data"], ["recall", "q", "--memory", "org/data"]):
                with self.assertRaises(SystemExit):
                    funes.main(argv)
        with mock.patch.dict(os.environ, {"AGENT_BOX_MANAGED_ROLE": "worker"}), self.assertRaisesRegex(AgentBoxError, "managed"):
            funes.main(["sessions"])

    def test_old_box_refuses_the_new_status_and_reads_until_its_memory_mount_changes(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        other = self.root / "other"
        self.add(other / "memory/chunks.lance/restored")
        with mock.patch.object(paths, "FUNES_HOME", other):
            self.prepare()
        self.add(self.reader / "status")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home),
              contextlib.redirect_stdout(io.StringIO()) as output):
            for command in (["sessions"], ["status"]):
                with self.assertRaisesRegex(AgentBoxError, "agent-box stop and relaunch"):
                    funes.main(command)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(self.calls(), [])
            # A second spelling of the same mounted directory must still work.
            alias = self.root / "box"
            alias.symlink_to(other)
            with mock.patch.object(paths, "CONTAINER_FUNES_HOME", alias):
                self.assertEqual(funes.main(["sessions"]), 0)
                self.assertEqual(funes.main(["status"]), 0)
        self.assertEqual(list((other / "memory").iterdir()), [other / "memory/chunks.lance"])

    def test_unexecutable_or_missing_reader_reports_how_to_repair_setup(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        reader = self.reader / "funes"
        reader.chmod(0o600)
        with self.assertRaisesRegex(AgentBoxError, "execute permissions.*config apply"):
            funes.main(["sessions"])
        reader.unlink()
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home),
              self.assertRaisesRegex(AgentBoxError, "Cannot run.*config apply")):
            funes.main(["sessions"])

    def test_launch_does_not_wait_for_conversion_or_start_it_from_a_snapshot(self):
        self.prepare()
        with mock.patch.object(subprocess, "Popen") as start:
            self.assertEqual(funes.launch(True, "claude"), [])
            command, = start.call_args.args
            self.assertEqual(command[-1], "_funes-refresh")
            self.assertTrue(start.call_args.kwargs["start_new_session"])
            self.assertEqual(start.call_args.kwargs["env"]["AGENT_BOX_STATE_DIR"], str(paths.STATE_ROOT))
            self.assertNotIn("HF_TOKEN", start.call_args.kwargs["env"])
            start.return_value.wait.assert_not_called()
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "snapshot"}):
                funes.launch(True, "agy")
            with mock.patch.object(runtime, "inside_box", return_value=True):
                funes.launch(True, "codex")
            funes.launch(False, "mcode")
            self.assertEqual(start.call_count, 1)

    def launch_workspace(self):
        project = self.root / "project"
        project.mkdir()
        workspace = Workspace(project, project)
        self.prepare()
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "linked_common_directory", return_value=None))
        self.enterContext(mock.patch.object(runtime, "ensure_refresh_token"))
        self.enterContext(mock.patch.object(runtime, "ensure_state_dirs"))
        self.enterContext(mock.patch.object(runtime.runtime_bundle, "prepare", return_value=runtime.PACKAGE_ROOT))
        self.enterContext(mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: "/bin/" + name))
        return project

    def refresh_with(self, environment):
        """Replay the detached helper's path selection in the isolated fixture."""
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.multiple(paths, CODEX_HOME=paths.env_path("CODEX_HOME", paths.CODEX_HOME, environment),
                                  CLAUDE_HOME=paths.env_path("CLAUDE_CONFIG_DIR", paths.CLAUDE_HOME, environment))):
            funes.refresh()

    def test_host_and_box_launch_overrides_refresh_the_accounts_the_cli_uses(self):
        project = self.launch_workspace()
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "current", return_value=({}, [])))
        self.add(paths.CODEX_HOME / "sessions/rollout-wrong.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/wrong.jsonl")
        for box in (False, True):
            codex, claude = project / f"codex-{box}", project / f"claude-{box}"
            self.add(codex / "sessions/rollout-chosen.jsonl")
            self.add(claude / "projects/work/chosen.jsonl")
            options = runtime.LaunchOptions(env=[("CODEX_HOME", str(codex)), ("CLAUDE_CONFIG_DIR", None),
                                                 ("OTHER_TOKEN", "unrelated")])
            with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude), "HF_TOKEN": "private"}),
                  mock.patch.object(funes, "subprocess", wraps=subprocess) as process,
                  self.assertRaisesRegex(RuntimeError, "refresh started")):
                process.Popen.side_effect = RuntimeError("refresh started")
                if box:
                    runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, options)
                else:
                    runtime.host_main("codex", [], options)
            env = process.Popen.call_args.kwargs["env"]
            self.assertEqual(env["CODEX_HOME"], str(codex))
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(claude))
            self.assertNotIn("OTHER_TOKEN", env)
            self.assertNotIn("HF_TOKEN", env)
            self.refresh_with(env)
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"],
                         ["rollout-chosen.jsonl", "chosen.jsonl"] * 2)

    def test_unmapped_or_shadowed_box_history_never_falls_back_to_a_host_account(self):
        self.prepare()
        other = self.root / "other"
        self.add(other / "sessions/rollout-private.jsonl")
        self.add(paths.CODEX_HOME / "sessions/rollout-wrong.jsonl")
        self.add(self.root / "backing/claude/projects/work/real.jsonl")
        box = self.root / "box"
        binds = funes.mounts() | {box: (self.root / "backing", False)}
        for profile, extra in ((other, {}), (box / "../other", {}), (box / "local", {box / "local": (None, False)}),
                               (box / "account", {box / "account/sessions": (other, False)})):
            profiles = {"CODEX_HOME": profile, "CLAUDE_CONFIG_DIR": box / "claude"}
            with mock.patch.object(subprocess, "Popen") as start:
                report = funes.launch(True, "codex", binds=binds | extra, profiles=profiles)
            self.assertIn("skipped CODEX_HOME", " ".join(report))
            self.assertNotIn("CLAUDE_CONFIG_DIR", " ".join(report))
            self.refresh_with(start.call_args.kwargs["env"])
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"], ["real.jsonl"])

    def test_all_five_ordinary_launchers_request_refresh_with_normal_or_named_apis(self):
        """Stop before executing the model. Every path should reach the same host helper."""
        from agent_box import external_launch
        self.launch_workspace()
        self.settings.box.tools.groups["freehand"] = True
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=self.settings))
        self.enterContext(mock.patch.object(runtime, "freehand_arguments", return_value=[]))
        self.enterContext(mock.patch.object(runtime.agy, "executable", return_value="agy"))
        self.enterContext(mock.patch.object(external_launch, "selected_model"))
        start = self.enterContext(mock.patch.object(funes, "launch", side_effect=AgentBoxError("memory hook")))
        for agent in config.LAUNCH_AGENTS:
            for name in ("", "lab"):
                with self.subTest(agent=agent, connection=name):
                    with self.assertRaisesRegex(AgentBoxError, "memory hook"):
                        runtime.host_main(agent, [], api_provider=name)
                    self.assertEqual(start.call_args.args, (True, agent))
                    with self.assertRaisesRegex(AgentBoxError, "memory hook"):
                        runtime.runtime_main([agent], runtime.PACKAGE_ROOT, api_provider=name)
                    self.assertEqual(start.call_args.args, (True, agent))

    def test_sessions_get_the_switch_and_no_host_memory_path_or_token(self):
        self.prepare()
        for box in (True, False):
            directory = self.root / str(box)
            runtime.sync_tracker_runtime(self.settings, directory, policy=True, container=box)
            snapshot = directory / "config.json"
            self.assertNotIn(str(self.home), snapshot.read_text())
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                self.assertTrue(config.effective_config(include_project=False).agents.funes)
