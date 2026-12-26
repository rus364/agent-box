"""Unsupported formats and failed writes must not destroy saved choices."""
import fcntl
import hashlib
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from agent_box import config, config_proposal, migrations, project_config
from agent_box.errors import AgentBoxError


def move_flag(data):
    data["enabled"] = data.pop("old_flag")
    return data


def nest_flag(data):
    data["feature"] = {"enabled": data.pop("enabled")}
    return data


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "settings.json"
        self.state = self.root / "migration-state"
        patcher = patch.object(migrations, "MIGRATION_STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.schema = migrations.Schema("example", 3, {1: move_flag, 2: nest_flag})

    def test_new_workflow_record_needs_only_its_family_storage(self):
        """A scoped write must work without access to the global migration directory."""
        self.state.write_text("unavailable")
        for schema in (migrations.PLAN_SYNC, migrations.WORKFLOW_EVIDENCE, migrations.REVIEW_BUDGET):
            with self.subTest(schema=schema.name):
                path = self.root / f"{schema.name}.json"
                migrations.write(path, {"n": 1}, schema)
                migrations.write(path, {"n": 2}, schema)
                self.assertEqual(migrations.read(path, schema), {"n": 2})
        self.assertEqual(self.state.read_text(), "unavailable")

    def test_plan_sync_honors_an_existing_format_lock_and_locks_distinct_records_separately(self):
        """Active writers of the same file must share its locks, even across runtime changes."""
        original = self.state / hashlib.sha256(str(self.path.absolute()).encode()).hexdigest() / "write.lock"
        original.parent.mkdir(parents=True)
        original.touch()
        second = self.root / "second.json"
        migrations.write(second, {}, migrations.PLAN_SYNC)
        with migrations._lock(self.path, migrations.PLAN_SYNC):
            for path in (original, self.root / f".{self.path.name}.write.lock"):
                with path.open("rb") as held, self.assertRaises(BlockingIOError):
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (self.root / f".{second.name}.write.lock").open("rb") as independent:
                fcntl.flock(independent, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_plan_sync_can_wait_on_a_readonly_existing_nfs_format_lock(self):
        """The old exclusive writer must be excluded without requesting write access to launcher state."""
        original = self.state / hashlib.sha256(str(self.path.absolute()).encode()).hexdigest() / "write.lock"
        original.parent.mkdir(parents=True)
        original.touch()
        flock = fcntl.flock
        def nfs_lock(fd, operation):
            if (os.path.samestat(original.stat(), os.fstat(fd)) and operation == fcntl.LOCK_EX
                    and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY):
                raise OSError("exclusive NFS lock on read-only descriptor")
            flock(fd, operation)
        with patch.object(fcntl, "flock", side_effect=nfs_lock):
            migrations.write(self.path, {"status": "UPDATED"}, migrations.PLAN_SYNC)
        self.assertEqual(migrations.read(self.path, migrations.PLAN_SYNC)["status"], "UPDATED")

    def test_registered_steps_convert_a_copy_and_keep_false_and_empty_values(self):
        """Future converters must preserve values without mutating their input."""
        old = {"format_version": 1, "old_flag": False, "items": [], "text": ""}
        self.assertEqual(self.schema.prepare(old), {"feature": {"enabled": False},
                         "items": [], "text": "", "format_version": 3})
        self.assertEqual(old, {"format_version": 1, "old_flag": False, "items": [], "text": ""})

    def test_explicit_upgrade_retains_exact_private_original_and_retry_is_a_noop(self):
        """Formatting and secrets in the original remain recoverable after commit."""
        original = b'{ "old_flag": false, "secret": "fixture-secret" }\n'
        self.path.write_bytes(original)
        self.assertTrue(migrations.upgrade(self.path, self.schema))
        backups = list(self.state.rglob("schema-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
        written = self.path.read_bytes()
        self.assertFalse(migrations.upgrade(self.path, self.schema))
        self.assertEqual(self.path.read_bytes(), written)
        self.assertEqual(list(self.state.rglob("schema-*.json")), backups)

    def test_conversion_or_validation_failure_never_replaces_the_original(self):
        """A failed converter/validator cannot leave a partially advanced document."""
        self.path.write_text('{"old_flag": true}')
        original = self.path.read_bytes()
        def broken(data):
            data.clear()
            raise ValueError("fixture-secret")
        for schema, validate in ((migrations.Schema("example", 2, {1: broken}), None),
                                 (self.schema, lambda data: broken(data)),
                                 (migrations.Schema("example", 3, {1: move_flag}), None)):
            with self.subTest(schema=schema), self.assertRaises((AgentBoxError, ValueError)):
                migrations.upgrade(self.path, schema, validate=validate)
            self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaisesRegex(AgentBoxError, "Cannot migrate") as caught:
            migrations.Schema("example", 2, {1: broken}).prepare({})
        self.assertNotIn("fixture-secret", str(caught.exception))

    def test_failed_final_write_keeps_source_and_retry_reuses_backup(self):
        """Interruption after backup is safe: the same migration can simply run again."""
        original = b'{"old_flag":true}'
        self.path.write_bytes(original)
        with patch.object(migrations, "atomic_write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                migrations.upgrade(self.path, self.schema)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertTrue(migrations.upgrade(self.path, self.schema))
        self.assertEqual(len(list(self.state.rglob("schema-*.json"))), 1)

    def test_loading_then_saving_does_not_migrate_the_current_payload_twice(self):
        """Consumer APIs omit envelope metadata; writers still know their current format."""
        self.path.write_text('{"old_flag":false}')
        payload = migrations.read(self.path, self.schema)
        migrations.write(self.path, payload, self.schema)
        self.assertEqual(migrations.read(self.path, self.schema), payload)
        self.assertEqual(json.loads(self.path.read_text())["format_version"], 3)

    def test_future_or_malformed_versions_are_refused_before_read_and_overwrite(self):
        """An older binary must not interpret a future schema as empty defaults."""
        for version in (4, True, 0, -1, "1", 1.0, None):
            with self.subTest(version=version):
                self.path.write_text(json.dumps({"format_version": version}))
                original = self.path.read_bytes()
                with self.assertRaises(AgentBoxError):
                    migrations.read(self.path, self.schema)
                with self.assertRaises(AgentBoxError):
                    migrations.write(self.path, {"format_version": 3}, self.schema)
                self.assertEqual(self.path.read_bytes(), original)

    def test_an_external_edit_between_read_and_commit_is_not_overwritten(self):
        """Advisory locks cannot stop editors, so compare the source before commit."""
        self.path.write_text('{"old_flag":true}')
        original = self.path.read_bytes()
        self.path.write_text('{"old_flag":false}')
        with self.assertRaisesRegex(AgentBoxError, "changed"):
            migrations.write(self.path, json.loads(original), self.schema, expected=original)
        self.assertEqual(json.loads(self.path.read_text()), {"old_flag": False})

    def test_unsupported_stored_formats_are_refused_before_parsing_and_overwrite(self):
        """Removing converters must reject old input rather than save defaults over it."""
        cases = (
            (migrations.GLOBAL_CONFIG, config.load_config,
             lambda p: config.save_config(config.Config(), p)),
            (migrations.PROJECT_CONFIG, project_config.load,
             lambda p: project_config.save(p, {})),
            (migrations.CONFIG_PROPOSAL, config_proposal.load,
             lambda p: config_proposal.save(p, {"set": {}, "reset": []})),
            (migrations.BOX_POLICY, lambda p: config.apply_box_policy(config.Config(), json.loads(p.read_text())),
             lambda p: migrations.write(p, {"workflow_mount": False}, migrations.BOX_POLICY)),
        )
        for schema, load, save in cases:
            for version in (None, *range(1, schema.version), 999):
                with self.subTest(schema=schema.name, version=version):
                    data = {"valuable": "preserve"}
                    if version is not None:
                        data[schema.key] = version
                    self.path.write_text(json.dumps(data))
                    original = self.path.read_bytes()
                    for operation in (load, save):
                        with self.assertRaises(AgentBoxError) as caught:
                            operation(self.path)
                        self.assertNotIn("preserve", str(caught.exception))
                        self.assertEqual(self.path.read_bytes(), original)

    def test_global_config_writes_version_four_and_preserves_version_three(self):
        """Writers must distinguish the new global layout even when old settings look valid."""
        current = config.Config(usage={"enabled": ["codex"]})
        config.save_config(current, self.path)
        self.assertEqual(json.loads(self.path.read_text()), {"version": 4, "usage": current.usage})
        self.assertEqual(config.load_config(self.path), current)

        original = b'{ "version": 3, "usage": {"enabled": ["codex"]} }\n'
        self.path.write_bytes(original)
        for operation in (config.load_config, lambda p: config.save_config(current, p), config.migrate_config):
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(AgentBoxError, "Unsupported global configuration schema 3; expected 4"):
                    operation(self.path)
                self.assertEqual(self.path.read_bytes(), original)

    def test_global_config_migrates_before_parsing_and_only_persists_when_applied(self):
        """Renamed known fields must not disappear through Config.from_dict first."""
        def step(data):
            data["agents"] = {"default": data.pop("chosen_agent")}
            return data
        schema = migrations.Schema("global configuration", 2, {1: step}, key="version")
        self.path.write_text('{"version":1,"chosen_agent":"codex"}')
        original = self.path.read_bytes()
        with patch.object(migrations, "GLOBAL_CONFIG", schema):
            self.assertEqual(config.load_config(self.path).agents.default, "codex")
            self.assertEqual(self.path.read_bytes(), original)
            self.assertTrue(config.migrate_config(self.path))
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)

    def test_project_load_edit_save_converts_only_the_stored_old_format(self):
        """Proposed current overrides must not run an old field rename a second time."""
        def step(data):
            data["workflow"] = {"auto_push": data.pop("push")}
            return data
        schema = migrations.Schema("project configuration", 2, {1: step}, key="version")
        self.path.write_text('{"version":1,"push":false}')
        with patch.object(migrations, "PROJECT_CONFIG", schema):
            data = project_config.load(self.path)
            project_config.validate(data, self.path)
            project_config.save(self.path, data)
            self.assertEqual(project_config.load(self.path), {"workflow": {"auto_push": False}})
            from agent_box import repo_binding
            self.path.rename(self.root / repo_binding.BINDING_FILE)
            binding = repo_binding.Binding("github", "https://github.com", "owner/2")
            bound = repo_binding.binding_document(self.root, binding)
            self.assertEqual(bound["workflow"], {"auto_push": False})
            self.assertEqual(bound["version"], 2)
            self.path = self.root / repo_binding.BINDING_FILE
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)

    def test_current_language_settings_inherit_and_override_through_save_and_load(self):
        """Adding a tracker override must preserve the independent engineering language."""
        self.path.write_text(json.dumps({"version": config.VERSION, "agents": {"default": "codex"},
                                        "workflow": {"language": "Deutsch"}}))
        original = self.path.read_bytes()
        saved = config.load_config(self.path)
        policy = saved.workflow.languages()
        self.assertEqual((policy.tracker, policy.engineering), ("Deutsch", "Deutsch"))
        self.assertEqual(self.path.read_bytes(), original)
        saved.workflow.tracker_language = "Russian"
        config.save_config(saved, self.path)
        reloaded = config.load_config(self.path)
        self.assertEqual(reloaded.workflow.language, "Deutsch")
        self.assertEqual(reloaded.workflow.tracker_language, "Russian")
        self.assertEqual(reloaded.agents.default, saved.agents.default)
        self.assertEqual(reloaded.credentials, saved.credentials)

        project_path = self.root / "project.json"
        project_config.save(project_path, {"workflow": {"auto_push": False}})
        project = project_config.load(project_path)
        project = project_config.changed(project, assignments=[(("workflow", "tracker_language"), "Français")])
        project_config.save(project_path, project)
        merged = project_config.apply(reloaded, project_config.load(project_path))
        self.assertEqual(merged.workflow.languages().tracker, "Français")
        self.assertEqual(merged.workflow.languages().engineering, "Deutsch")
        self.assertFalse(merged.workflow.auto_push)

    def test_durable_recovery_readers_refuse_future_state_instead_of_starting_over(self):
        """Discarding these records could duplicate external writes or reset review budgets."""
        from agent_box import plan_sync, workflow
        from agent_box.tracker import adoption
        from agent_box.tracker.vikunja_api import ImportState
        self.path.write_text('{"format_version":999,"used":4,"source_digest":"fixture"}')
        original = self.path.read_bytes()
        with patch.object(workflow, "evidence_path", return_value=self.path), \
                patch.object(workflow, "review_budget_path", return_value=self.path), \
                patch.object(plan_sync, "record_path", return_value=self.path):
            readers = (lambda: workflow.read_evidence(None, None),
                       lambda: workflow.read_review_state(None, None, None),
                       lambda: plan_sync.last_result(None, SimpleNamespace(id="1"), "scope"),
                       lambda: adoption.load(self.path, self.root),
                       lambda: ImportState(self.path, "fixture"))
            for read in readers:
                with self.subTest(read=read), self.assertRaises(AgentBoxError):
                    read()
                self.assertEqual(self.path.read_bytes(), original)

    def test_a_box_cannot_block_host_cleanup_with_a_special_state_file(self):
        """The box writes this directory. Opening a FIFO would hold the workspace lock through stop and attach."""
        from agent_box import host_k3s, runtime
        for name, read, refused in (("box-current.json", lambda: runtime.last_box_config(
                                         SimpleNamespace(root=self.root), config.Config()), False),
                                    (host_k3s.FILE, lambda: host_k3s.load(self.root), True)):
            path = self.root / name
            for replace in (os.mkfifo, lambda path: path.symlink_to("/dev/zero")):
                replace(path)
                with self.subTest(name=name):
                    if refused:
                        with self.assertRaisesRegex(AgentBoxError, "cannot read host cluster ownership"):
                            read()
                    else:
                        self.assertIsNone(read())
                path.unlink()

    def test_future_workspace_policy_and_skill_markers_cannot_authorize_cleanup(self):
        """Unknown ownership/persistence semantics must retain both skill and volume data."""
        from agent_box import runtime
        (self.root / "box-fixture.json").write_text('{"format_version":999}')
        self.assertIsNone(runtime.last_box_config(SimpleNamespace(root=self.root), config.Config()))
        target = self.root / "skill"
        target.mkdir()
        (target / runtime.MANAGED_SKILL_MARKER).write_text('{"format_version":999,"digest":"x"}')
        content = target / "SKILL.md"
        content.write_text("user content")
        with self.assertRaises(AgentBoxError):
            runtime.managed_skill_digest(target)
        self.assertEqual(content.read_text(), "user content")

    def test_new_owned_markers_and_receipts_do_not_run_historical_converters(self):
        """Fresh producers stamp their current format even after its schema advances."""
        from agent_box import runtime, review_results
        def old_only(data):
            raise AssertionError("a new document is not historical data")
        schema = migrations.Schema("fixture", 2, {1: old_only})
        shipped = self.root / "shipped/fixture"
        shipped.mkdir(parents=True)
        (shipped / "SKILL.md").write_text("# fixture\n")
        installed = self.root / "installed"
        with patch.object(migrations, "SKILL_MARKER", schema), \
                patch.object(runtime, "MANAGED_SKILLS_SOURCE", shipped.parent), \
                patch.object(runtime, "AGENT_SKILLS_DIR", installed):
            runtime.install_managed_skill("fixture")
            self.assertTrue(runtime.managed_skill_digest(installed / "fixture"))
        from agent_box import git_workflow as gw
        repo = self.root / "repo"
        gw.git(self.root, "init", "-q", str(repo))
        with patch.object(migrations, "REVIEW_RECEIPT", schema):
            receipt = review_results.save(self.root / "state", repo,
                {"descriptor": {"binding": "binding", "task": "task", "delegation": "round"}})
            value, _ = review_results.read(self.root / "state", repo, receipt)
            self.assertEqual(value["format_version"], 2)

    def test_current_recovery_records_keep_ids_budgets_and_opaque_fields(self):
        """Saving current durable payloads must not reset external history or budgets."""
        fixtures = Path(__file__).parent / "fixtures" / "state"
        for name, schema in (("review-budget", migrations.REVIEW_BUDGET),
                             ("import-state", migrations.IMPORT_STATE)):
            path = fixtures / (name + ".json")
            original = json.loads(path.read_text())
            payload = migrations.read(path, schema)
            self.assertEqual(payload, {key: value for key, value in original.items() if key != "format_version"})
            migrations.write(self.path, payload, schema)
            self.assertEqual(migrations.read(self.path, schema), payload)


if __name__ == "__main__":
    unittest.main()
