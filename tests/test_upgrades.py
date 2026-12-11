"""Package updates reconcile once; old sessions and failed applications cannot mark success."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_box import cli, config, herdr, migrations, runtime, upgrades
from agent_box.errors import AgentBoxError


class AutomaticUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / "package"
        self.package.mkdir()
        (self.package / "__init__.py").write_text('"""release one"""\n')
        self.file = self.root / "config.json"
        self.marker = self.root / "applied-package.json"
        for obj, name, value in ((config, "CONFIG_FILE", self.file),
                                 (upgrades, "APPLIED_PACKAGE", self.marker),
                                 (upgrades, "PACKAGE_APPLY_LOCK", self.root / "apply.lock"),
                                 (upgrades, "PACKAGE_ROOT", self.package),
                                 (migrations, "MIGRATION_STATE", self.root / "backups")):
            patcher = patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.real_in_session = upgrades.in_session
        patcher = patch.object(upgrades, "in_session", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(runtime, "apply_config", return_value=["applied fixture"])
        self.apply = patcher.start()
        self.addCleanup(patcher.stop)
        config.save_config(config.Config())

    def test_changed_package_applies_once_and_keeps_the_saved_config(self):
        """Integration-only releases need reconciliation even without a schema bump."""
        original = self.file.read_bytes()
        self.assertTrue(upgrades.reconcile())
        first_marker = self.marker.read_bytes()
        self.assertEqual(upgrades.reconcile(), [])
        self.assertEqual(self.apply.call_count, 1)
        (self.package / "__init__.py").write_text('"""release two"""\n')
        self.assertTrue(upgrades.reconcile())
        self.assertEqual(self.apply.call_count, 2)
        self.assertNotEqual(self.marker.read_bytes(), first_marker)
        self.assertEqual(self.file.read_bytes(), original)

    def test_failed_apply_retries_without_advancing_the_success_marker(self):
        """A partial integration write must not make the next launch skip recovery."""
        upgrades.reconcile()
        original = self.marker.read_bytes()
        (self.package / "__init__.py").write_text('"""release two"""\n')
        self.apply.side_effect = AgentBoxError("retryable apply failure")
        with self.assertRaises(AgentBoxError):
            upgrades.reconcile()
        self.assertEqual(self.marker.read_bytes(), original)
        self.apply.side_effect = None
        self.assertTrue(upgrades.reconcile())
        self.assertNotEqual(self.marker.read_bytes(), original)

    def test_registered_default_profiles_refresh_independently_without_saving_config(self):
        """Each registration owns its package identity even without a global config file."""
        self.file.unlink()
        first, second = self.root / "first", self.root / "second"
        with patch.object(herdr, "activation_marker", return_value=first):
            self.assertEqual(upgrades.reconcile(), [])
            first.write_text('{"pending": true}')
            self.assertEqual(upgrades.reconcile(), [])
        identity = upgrades.runtime_bundle.identity(self.package)
        for marker in (first, second):
            marker.write_text(json.dumps({"package": identity, "codex_hooks": None}))
        with patch.object(herdr, "activation_marker", return_value=first):
            self.assertEqual(upgrades.reconcile(), [])
        (self.package / "__init__.py").write_text('"""release two"""\n')
        for marker in (first, second):
            def apply(saved, *, desktop_first_use, desktop_only):
                self.assertTrue(desktop_first_use)
                self.assertTrue(desktop_only)
                self.assertTrue(saved.host.herdr_desktop)
                marker.write_text(json.dumps({"package": upgrades.runtime_bundle.identity(self.package),
                                              "codex_hooks": None}))
                return []

            self.apply.side_effect = apply
            with patch.object(herdr, "activation_marker", return_value=marker):
                self.assertTrue(upgrades.reconcile())
                self.assertEqual(upgrades.reconcile(), [])
        self.assertEqual(self.apply.call_count, 2)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.file.exists())

    def test_stale_desktop_profile_refresh_does_not_reapply_current_host_package(self):
        """A different App profile can be stale even after the shared settings have refreshed."""
        upgrades.reconcile()
        original = self.marker.read_bytes()
        profile = self.root / "desktop"
        profile.write_text(json.dumps({"package": "old", "codex_hooks": None}))
        with patch.object(herdr, "activation_marker", return_value=profile):
            self.assertTrue(upgrades.reconcile())
        self.assertTrue(self.apply.call_args.kwargs["desktop_only"])
        self.assertEqual(self.marker.read_bytes(), original)

    def test_package_refresh_does_not_preflight_optional_desktop_state(self):
        """The host writer must run even when optional registration cannot be read."""
        from agent_box.errors import HerdrApplyError
        upgrades.reconcile()
        original = self.marker.read_bytes()
        (self.package / "__init__.py").write_text('"""release two"""\n')
        self.apply.reset_mock()
        self.apply.side_effect = HerdrApplyError("optional Desktop state unavailable")
        with patch.object(herdr, "registration_exists", side_effect=AssertionError("preflight read optional state")):
            for force in (False, True):
                with self.subTest(force=force), self.assertRaisesRegex(HerdrApplyError, "optional Desktop state"):
                    upgrades.reconcile(force=force)
        self.assertEqual(self.apply.call_count, 2)
        self.assertTrue(all(not call.kwargs for call in self.apply.call_args_list))
        self.assertEqual(self.marker.read_bytes(), original)

    def test_optional_desktop_failure_preserves_standalone_launch_and_retries_refresh(self):
        """A malformed programs registry cannot prevent an ordinary launch or acknowledge a partial update."""
        from agent_box.errors import HerdrApplyError
        self.apply.side_effect = HerdrApplyError("preserved broken programs.json")
        with patch("sys.stderr"):
            upgrades.before_launch()
        self.assertFalse(self.marker.exists())
        with self.assertRaises(HerdrApplyError):
            upgrades.reconcile(force=True)
        self.apply.side_effect = None
        upgrades.before_launch()
        self.assertTrue(self.marker.exists())

    def test_unreadable_registration_marker_defers_refresh_until_access_returns(self):
        """An inaccessible profile marker cannot block an ordinary launch or trigger shared writes."""
        from io import StringIO
        from agent_box.errors import HerdrApplyError
        self.file.unlink()
        profile = self.root / "desktop"
        original = b'{"package":"old","codex_hooks":null}'
        profile.write_bytes(original)
        real_open = os.open

        def open_file(path, *args, **kwargs):
            if path == profile:
                raise PermissionError("fixture denied")
            return real_open(path, *args, **kwargs)

        with patch.object(herdr, "activation_marker", return_value=profile):
            with patch.object(os, "open", side_effect=open_file), patch("sys.stderr", new_callable=StringIO) as error:
                with self.assertRaisesRegex(HerdrApplyError, "cannot read registration"):
                    upgrades.reconcile()
                upgrades.before_launch()
                self.assertIn(str(profile), error.getvalue())
                self.assertIn("config apply", error.getvalue())
                self.apply.assert_not_called()
                self.assertEqual(profile.read_bytes(), original)
                self.assertFalse(self.marker.exists())
            self.assertTrue(upgrades.reconcile())
        self.assertTrue(self.apply.call_args.kwargs["desktop_only"])

    def test_optional_profile_refresh_can_retry_when_its_apply_lock_is_unavailable(self):
        """A lock failure is optional when the launch only needs Desktop profile refresh."""
        from io import StringIO
        self.file.unlink()
        profile = self.root / "desktop"
        profile.write_text('{"package":"old"}')
        with patch.object(herdr, "activation_marker", return_value=profile):
            with (patch.object(upgrades, "apply_lock", side_effect=PermissionError("fixture denied")),
                  patch("sys.stderr", new_callable=StringIO) as error):
                upgrades.before_launch()
                self.assertIn("fixture denied", error.getvalue())
                self.apply.assert_not_called()
            self.assertTrue(upgrades.reconcile())
        self.assertTrue(self.apply.call_args.kwargs["desktop_only"])

    def test_explicit_apply_rejects_an_unlisted_final_reviewer_before_writing_integrations(self):
        """Hand-editing the current schema cannot bypass the final reviewer picker."""
        settings = config.Config()
        settings.workflow.review.final_review = True
        settings.workflow.review.final_reviewer = config.model_entry({"provider": "codex", "model": "unlisted"})
        config.save_config(settings)
        before = self.file.read_bytes()
        with self.assertRaisesRegex(AgentBoxError, "global reviewer lists"):
            upgrades.reconcile(force=True)
        self.apply.assert_not_called()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.file.read_bytes(), before)

    def test_concurrent_first_launches_apply_only_once(self):
        """The lock covers migration, integration writes and the success marker together."""
        def apply(saved):
            time.sleep(0.02)
            return []
        self.apply.side_effect = apply
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: upgrades.reconcile(), range(2)))
        self.assertEqual(self.apply.call_count, 1)
        self.assertEqual(sum(bool(value) for value in results), 1)

    def test_no_saved_host_config_or_a_rendered_session_does_not_apply(self):
        """Missing mounted settings are not defaults that can erase host integrations."""
        with patch.object(upgrades, "in_session", return_value=True):
            self.assertEqual(upgrades.reconcile(), [])
        self.file.unlink()
        self.assertEqual(upgrades.reconcile(), [])
        self.apply.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_session_detection_covers_host_sessions_with_a_visible_saved_file(self):
        """An older --host session must not downgrade freshly applied integrations."""
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "/fixture/snapshot"}):
            self.assertTrue(self.real_in_session())
        self.assertTrue(self.file.exists())

    def test_future_config_refuses_application_and_preserves_files(self):
        """Neither credentials nor an applied marker may be written from unknown settings."""
        self.file.write_text('{"version":999,"valuable":"keep"}')
        original = self.file.read_bytes()
        with self.assertRaises(AgentBoxError):
            upgrades.reconcile()
        self.apply.assert_not_called()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.file.read_bytes(), original)

    def test_explicit_apply_reconciles_manual_changes_without_a_package_change(self):
        """Manual config edits keep the explicit apply escape hatch."""
        upgrades.reconcile()
        self.file.write_text(json.dumps({"version": config.VERSION, "agents": {"default": "codex"}}))
        self.assertEqual(upgrades.reconcile(), [])
        upgrades.reconcile(force=True)
        self.assertEqual(self.apply.call_args.args[0].agents.default, "codex")
        self.assertEqual(self.apply.call_count, 2)

    def test_uninstall_invalidation_allows_same_package_to_apply_again(self):
        """An installed-package digest cannot claim integrations removed by uninstall."""
        upgrades.reconcile()
        upgrades.forget()
        upgrades.reconcile()
        self.assertEqual(self.apply.call_count, 2)


class LaunchBoundaryTests(unittest.TestCase):
    def test_read_commands_do_not_apply_and_host_box_external_launches_do(self):
        """Only actual launch dispatches enter the post-upgrade boundary."""
        for args, expected in ((["doctor"], False), (["help"], False),
                               (["claude"], True), (["--host", "codex"], True),
                               (["ext", "fixture", "claude"], True),
                               (["--host", "ext", "fixture", "codex"], True)):
            with self.subTest(args=args), \
                    patch("sys.argv", ["agent-box", *args]), \
                    patch("agent_box.project_config.load", return_value={}), \
                    patch.object(upgrades, "before_launch") as apply, \
                    patch.object(runtime, "runtime_main"), \
                    patch.object(runtime, "host_main", return_value=0), \
                    patch.object(cli, "usage_text"):
                try:
                    cli.main()
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)
                self.assertEqual(apply.call_count, int(expected))
