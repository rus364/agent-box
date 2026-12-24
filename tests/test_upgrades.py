"""Package updates reconcile once; old sessions and failed applications cannot mark success."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_box import agent_profiles, atomicio, cli, config, herdr, migrations, paths, runtime, upgrades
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
                                 (runtime, "CONFIG_ROOT", self.root / "config"),
                                 (runtime, "CODEX_HOME", self.root / "codex"),
                                 (runtime, "CLAUDE_HOME", self.root / "claude"),
                                 (runtime, "PACKAGE_ROOT", self.package),
                                 (paths, "PACKAGE_ROOT", self.package),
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

    def register_profile(self, name, **state):
        directory = self.root / name
        marker = herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=directory)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"app_dir": str(directory), **state}))
        return marker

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

    def test_personal_settings_alone_also_refresh_integrations(self):
        """Enabling workflow for one project installs shared skills without a global file."""
        self.file.unlink()
        self.assertEqual(upgrades.reconcile(), [])
        (self.root / "projects").mkdir()
        self.assertTrue(upgrades.reconcile())
        self.assertEqual(upgrades.reconcile(), [])
        self.assertEqual(self.apply.call_count, 1)
        self.assertFalse(self.file.exists())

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

    def test_profiles_without_hard_links_use_exclusive_rename_or_defer_only_the_failed_role(self):
        """A host launch must survive optional storage limits without claiming a complete apply."""
        self.apply.side_effect = lambda settings: agent_profiles.sync(settings, runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        settings = config.Config()
        settings.workflow.enabled = True
        settings.workflow.scout.models = [config.model_entry(dict(provider=p, model="sample", effort="high"))
                                           for p in ("codex", "claude")]
        config.save_config(settings)
        profile = runtime.CODEX_HOME / "agents/ab-scout.toml"
        rename = atomicio._rename_shared_file

        def restricted(source, path, *, exchange):
            if path.resolve() == profile:
                raise PermissionError("exclusive rename unavailable")
            return rename(source, path, exchange=exchange)

        with patch.object(os, "link", side_effect=PermissionError("no hard links")):
            with patch.object(atomicio, "_rename_shared_file", restricted), contextlib.redirect_stderr(io.StringIO()) as err:
                upgrades.before_launch()
                self.assertIn(str(profile), err.getvalue())
                self.assertFalse(profile.exists())
                self.assertFalse(self.marker.exists())
                self.assertIn("sample", (runtime.CLAUDE_HOME / "agents/ab-scout.md").read_text())
                self.assertFalse(list(profile.parent.glob(".agent-box-edit-*")))
                with self.assertRaises(AgentBoxError):
                    upgrades.reconcile(force=True)
            self.assertTrue(upgrades.reconcile())
            self.assertIn("sample", profile.read_text())
            self.assertEqual(upgrades.reconcile(), [])

    def test_open_profile_defers_refresh_without_blocking_launch_or_other_providers(self):
        """Only the automatic path can continue while an editor holds a stale role."""
        def configure(model):
            settings = config.Config()
            settings.workflow.enabled = True
            settings.workflow.scout.models = [config.model_entry(dict(provider=p, model=model, effort="high"))
                                               for p in ("codex", "claude")]
            config.save_config(settings)

        self.apply.side_effect = lambda settings: agent_profiles.sync(settings, runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        configure("first")
        upgrades.reconcile()
        first = self.marker.read_bytes()
        profile = runtime.CODEX_HOME / "agents/ab-scout.toml"
        configure("second")
        (self.package / "__init__.py").write_text('"""release two"""\n')
        with profile.open("r+b"), contextlib.redirect_stderr(io.StringIO()) as err:
            upgrades.before_launch()
            self.assertIn(str(profile), err.getvalue())
            self.assertIn("first", profile.read_text())
            self.assertIn("second", (runtime.CLAUDE_HOME / "agents/ab-scout.md").read_text())
            self.assertEqual(self.marker.read_bytes(), first)
            with self.assertRaises(AgentBoxError):
                upgrades.reconcile(force=True)
        upgrades.before_launch()
        self.assertIn("second", profile.read_text())
        self.assertNotEqual(self.marker.read_bytes(), first)

    def test_removal_during_profile_retirement_keeps_the_launch_and_retry_available(self):
        """An editor can unlink either file between the ownership read and the attribute snapshot."""
        self.apply.side_effect = lambda settings: agent_profiles.sync(settings, runtime.CODEX_HOME, runtime.CLAUDE_HOME)
        attributes = atomicio._shared_attributes
        for name in ("ab-scout.toml", "ab-scout.toml.agent-box"):
            profile = runtime.CODEX_HOME / "agents" / name
            settings = config.Config()
            settings.workflow.enabled = True
            settings.workflow.scout.models = [config.model_entry(dict(provider="codex", model="sample", effort="high"))]
            agent_profiles.sync(settings, runtime.CODEX_HOME, runtime.CLAUDE_HOME)
            (self.package / "__init__.py").write_text(repr(name))

            def remove(path):
                if path.resolve() == profile:
                    profile.unlink()
                return attributes(path)

            with self.subTest(name=name), patch.object(atomicio, "_shared_attributes", remove):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    upgrades.before_launch()
                self.assertIn(str(profile), err.getvalue())
                self.assertTrue(upgrades.reconcile())
                self.assertFalse(upgrades.reconcile())

    def test_registered_profiles_refresh_together_without_saving_config(self):
        """The Desktop-only refresh discovers every profile without relying on an environment hint."""
        self.file.unlink()
        self.assertEqual(upgrades.reconcile(), [])
        self.register_profile("first", pending=True)
        self.assertEqual(upgrades.reconcile(), [])
        identity = upgrades.runtime_bundle.identity(self.package)
        markers = [self.register_profile(name, package=identity, codex_hooks=None) for name in ("first", "second")]
        self.assertEqual(upgrades.reconcile(), [])
        (self.package / "__init__.py").write_text('"""release two"""\n')
        self.apply.side_effect = lambda saved, *, desktop_only: runtime.apply_desktop_settings(saved, hooks_only=desktop_only)
        self.assertTrue(upgrades.reconcile())
        self.assertEqual(upgrades.reconcile(), [])
        self.assertEqual(self.apply.call_count, 1)
        self.assertTrue(self.apply.call_args.kwargs["desktop_only"])
        self.assertTrue(all(herdr.registration_state(marker)["package"] == upgrades.runtime_bundle.identity(self.package)
                            for marker in markers))
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.file.exists())

    def test_package_refresh_retries_each_remembered_app_without_registering_the_default(self):
        """Shared hooks and an unregistered default must not hide stale App menus."""
        from agent_box.errors import HerdrApplyError

        settings = config.Config()
        directories = [self.root / name for name in ("desktop-one", "desktop-two")]
        menus = [paths.herdr_programs(directory) for directory in directories]
        markers = [herdr.activation_marker(runtime.CODEX_HOME, runtime.CLAUDE_HOME, app_dir=directory)
                   for directory in directories]
        personal = {"name": "unrelated", "run": ["mine"]}
        untouched = json.dumps({"programs": {"user": personal}})
        self.apply.side_effect = runtime.apply_desktop_settings
        with patch.dict(os.environ, {"HERDR_APP_HOME": ""}), patch.object(paths, "XDG_CONFIG_HOME", self.root / "xdg"):
            default = paths.herdr_programs()
            default.parent.mkdir(parents=True)
            default.write_text(untouched)
            for directory in directories:
                runtime.apply_desktop_settings(settings, first_use=True, app_dir=directory)
            upgrades.reconcile()
            previous = self.marker.read_bytes()
            old_package = herdr.registration_state(markers[1])["package"]
            (self.package / "__init__.py").write_text('"""release two"""\n')
            menus[0].write_text(untouched)
            menus[1].write_text("{")
            self.assertFalse(herdr.profile_ready(markers[0], runtime.CODEX_HOME, runtime.CLAUDE_HOME))
            with self.assertRaisesRegex(HerdrApplyError, "desktop-two"):
                upgrades.reconcile()
            self.assertEqual(self.marker.read_bytes(), previous)
            self.assertEqual(herdr.registration_state(markers[1])["package"], old_package)
            self.assertTrue(herdr.profile_ready(markers[0], runtime.CODEX_HOME, runtime.CLAUDE_HOME))
            menus[1].write_text(untouched)
            self.assertTrue(upgrades.reconcile())
            self.assertNotEqual(self.marker.read_bytes(), previous)
            self.assertTrue(all(herdr.profile_ready(marker, runtime.CODEX_HOME, runtime.CLAUDE_HOME) for marker in markers))
            menus[0].write_text(untouched)
            self.assertEqual(upgrades.reconcile(), [])
            self.assertEqual(menus[0].read_text(), untouched)
            upgrades.reconcile(force=True)
            self.assertEqual(default.read_text(), untouched)
        expected = {**dict(herdr._programs()), "user": personal}
        for menu in menus:
            self.assertEqual(json.loads(menu.read_bytes())["programs"], expected)

    def test_stale_desktop_profile_refresh_does_not_reapply_current_host_package(self):
        """A different App profile can be stale even after the shared settings have refreshed."""
        upgrades.reconcile()
        original = self.marker.read_bytes()
        self.register_profile("desktop", package="old", codex_hooks=None)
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
        with patch.object(herdr, "remembered_registrations", side_effect=AssertionError("preflight read optional state")):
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
        profile = self.register_profile("desktop", package="old", codex_hooks=None)
        original = profile.read_bytes()
        real_open = os.open

        def open_file(path, *args, **kwargs):
            if path == profile:
                raise PermissionError("fixture denied")
            return real_open(path, *args, **kwargs)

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
        self.register_profile("desktop", package="old")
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
                               (["claude", "--help"], False), (["codex", "--version"], False),
                               (["--host", "claude", "--version"], False),
                               (["claude"], True), (["--host", "codex"], True),
                               (["ext", "fixture", "claude"], True),
                               (["--host", "ext", "fixture", "codex"], True)):
            with self.subTest(args=args), \
                    patch("sys.argv", ["agent-box", *args]), \
                    patch("agent_box.project_config.load", return_value={}), \
                    patch.object(upgrades, "before_launch") as apply, \
                    patch.object(runtime, "runtime_main") as box, \
                    patch.object(runtime, "host_main", return_value=0) as host, \
                    patch.object(cli, "usage_text"):
                try:
                    cli.main()
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)
                # Both modes check the launch first and then run the hook themselves.
                apply.assert_not_called()
                self.assertEqual(box.called or host.called, args != ["help"])
                for launch in (box, host):
                    if launch.called:
                        self.assertIs(launch.call_args.kwargs["before_launch"], apply if expected else None)
