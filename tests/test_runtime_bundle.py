"""A tool reinstall must not replace Python files bind-mounted by a live box."""
import subprocess
import sys
import tempfile
import unittest
import os
from pathlib import Path
from unittest import mock

from agent_box import runtime_bundle
from agent_box.paths import PACKAGE_ROOT


class RuntimeBundleTests(unittest.TestCase):
    def test_legacy_prepared_but_not_mounted_bundle_is_never_retired(self):
        """Old prepare returns without a lock or timestamp refresh, before argv/mounts expose use."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.mkdir()
            root = Path(tmp) / "runtime/launcher"
            for version in range(4):
                (source / "__init__.py").write_text(str(version))
                bundle = runtime_bundle.prepare(source, root)
                os.utime(bundle.parent, (version, version))
                if version == 0:
                    legacy = bundle
                    (bundle.parent / runtime_bundle.RETENTION_MARKER).unlink()
            # A legacy prepare of version 0 returns this existing path untouched.
            prepared = legacy
            (source / "__init__.py").write_text("new")
            with mock.patch.object(runtime_bundle, "_live_references", return_value=[]):
                runtime_bundle.prepare(source, root, managed=True)
            self.assertEqual((prepared / "__init__.py").read_text(), "0")

    def test_runtime_inventory_recognizes_broker_argv_and_retains_unidentifiable_legacy_brokers(self):
        """A broker changes cwd, so only the explicit bundle runner identifies it afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            process = proc / "123"
            process.mkdir()
            command = process / "cmdline"
            command.write_bytes(b"python\0/bundle/agent_box/__main__.py\0_browser\0serve\0")
            with mock.patch.object(runtime_bundle.subprocess, "run", return_value=mock.Mock(stdout="")):
                self.assertIn("/bundle/agent_box/__main__.py", runtime_bundle._live_references(proc))
                command.write_bytes(b"python\0-m\0agent_box.browser\0serve\0")
                self.assertIsNone(runtime_bundle._live_references(proc))

    def test_live_claude_configuration_protects_a_browser_that_has_not_started_yet(self):
        """Claude names an MCP file in argv and may start its immutable runner much later."""
        import json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            process = proc / "123"
            process.mkdir(parents=True)
            config = root / "mcp.json"
            runner = "/old/bundle/agent_box/__main__.py"
            config.write_text(json.dumps({"mcpServers": {"agent_box_browser": {
                "command": "python", "args": [runner, "_browser", "run"]}}}))
            (process / "cmdline").write_bytes(b"claude\0--mcp-config\0" + os.fsencode(config) + b"\0")
            with mock.patch.object(runtime_bundle.subprocess, "run", return_value=mock.Mock(stdout="")):
                self.assertIn(runner, runtime_bundle._live_references(proc))
                config.unlink()
                self.assertIsNone(runtime_bundle._live_references(proc))

    def test_managed_retention_keeps_live_and_recent_bundles_and_retires_old_unused_copies(self):
        """The current package alone cannot identify runtimes still mounted or executing."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.mkdir()
            root = Path(tmp) / "runtime/launcher"
            bundles = []
            for version in range(4):
                (source / "__init__.py").write_text(str(version))
                bundle = runtime_bundle.prepare(source, root)
                os.utime(bundle.parent, (version, version))
                bundles.append(bundle)
            recent = bundles[-1]
            os.utime(recent.parent, None)
            (source / "__init__.py").write_text("new")
            with mock.patch.object(runtime_bundle, "_live_references", return_value=[str(bundles[0] / "__init__.py")]):
                current = runtime_bundle.prepare(source, root, managed=True)
            self.assertTrue(bundles[0].exists())
            self.assertFalse(bundles[1].exists())
            self.assertFalse(bundles[2].exists())
            self.assertTrue(recent.exists())
            self.assertTrue(current.exists())

    def test_failed_inventory_retains_old_runtimes_but_locked_staging_can_be_retired(self):
        """Missing Podman access is not evidence that no running box needs a bundle."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.mkdir()
            root = Path(tmp) / "runtime/launcher"
            bundles = []
            for version in range(3):
                (source / "__init__.py").write_text(str(version))
                bundle = runtime_bundle.prepare(source, root)
                os.utime(bundle.parent, (version, version))
                bundles.append(bundle)
            stage = root / ".prepare-locked-abcd1234"
            stage.mkdir()
            os.utime(stage, (0, 0))
            legacy = root / ".prepare-old-writer"
            legacy.mkdir()
            os.utime(legacy, (0, 0))
            with mock.patch.object(runtime_bundle, "_live_references", return_value=None):
                runtime_bundle.prepare(source, root, managed=True)
            self.assertTrue(all(bundle.exists() for bundle in bundles))
            self.assertFalse(stage.exists())
            self.assertTrue(legacy.exists())

    def test_reinstall_preserves_old_bytes_and_changes_runtime_identity(self):
        """Reinstalling into the same tool directory must not alter a live bundle."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'installed/agent_box'
            source.mkdir(parents=True)
            (source / '__init__.py').write_text('value = 1\n')
            root = Path(tmp) / 'runtime'
            first = runtime_bundle.prepare(source, root)
            self.assertEqual(runtime_bundle.prepare(source, root), first)
            (source / '__init__.py').write_text('value = 2\n')
            second = runtime_bundle.prepare(source, root)
            self.assertNotEqual(first, second)
            self.assertEqual((first / '__init__.py').read_text(), 'value = 1\n')
            self.assertEqual((second / '__init__.py').read_text(), 'value = 2\n')
            self.assertNotEqual(runtime_bundle.identity(first), runtime_bundle.identity(second))

    def test_bytecode_does_not_change_identity_or_enter_bundle(self):
        """Importing a module must not make a compatible running box look outdated."""
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'installed/agent_box'
            source.mkdir(parents=True)
            (source / '__init__.py').write_text('')
            before = runtime_bundle.identity(source)
            (source / '__pycache__').mkdir()
            (source / '__pycache__/module.cpython-314.pyc').write_bytes(b'cache')
            bundle = runtime_bundle.prepare(source, Path(tmp) / 'runtime')
            self.assertEqual(runtime_bundle.identity(source), before)
            self.assertFalse((bundle / '__pycache__').exists())

    def test_copied_package_runs_without_checkout_or_host_virtualenv(self):
        """Container Python must be able to execute the installed runtime by itself."""
        with tempfile.TemporaryDirectory() as tmp:
            bundle = runtime_bundle.prepare(PACKAGE_ROOT, Path(tmp) / 'runtime')
            import os
            env = {name: value for name, value in os.environ.items()
                   if not name.startswith('AGENT_BOX_') and name != 'PYTHONPATH'}
            env['PYTHONPATH'] = str(bundle.parent)
            result = subprocess.run([sys.executable, '-m', 'agent_box', 'selftest'],
                                    cwd=tmp, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((bundle / 'Containerfile').is_file())
            self.assertTrue((bundle / '.containerignore').is_file())
            self.assertTrue((bundle / 'container-launcher').stat().st_mode & 0o111)

    def test_host_wrappers_ignore_a_workspace_package_with_the_same_name(self):
        """External and Remote Control launches must load the installed runtime."""
        from agent_box import runtime
        from agent_box.config import Config
        with tempfile.TemporaryDirectory() as tmp:
            shadow = Path(tmp) / 'agent_box'
            shadow.mkdir()
            (shadow / '__init__.py').write_text('raise RuntimeError("workspace package imported")\n')
            (shadow / '__main__.py').write_text('raise RuntimeError("workspace entry point imported")\n')
            config = Config()
            config.agents.claude.remote_control = True
            commands = [runtime.external_command(['claude'], 'claude', 'example', container=False),
                        runtime.remote_control_command(['claude'], 'claude', config, container=False)]
            for command in commands:
                with self.subTest(command=command):
                    marker = '_external' if '_external' in command else '_session'
                    result = subprocess.run([*command[:command.index(marker)], 'selftest'],
                                            cwd=tmp, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('self-tests passed', result.stdout)


class BundleVersionTests(unittest.TestCase):
    def test_bundled_launcher_reports_the_release_version_without_distribution_metadata(self):
        """A workspace runs a package copy; its version query must still name the installed release."""
        from importlib import metadata
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(metadata, "version", return_value="9.8.7"):
                bundle = runtime_bundle.prepare(PACKAGE_ROOT, Path(temp) / "bundles")
            with mock.patch.object(metadata, "version", side_effect=metadata.PackageNotFoundError):
                self.assertEqual(runtime_bundle.package_version(bundle), "9.8.7")
                self.assertIsNone(runtime_bundle.package_version(Path(temp)))
            with mock.patch.object(metadata, "version", return_value="9.8.7"):
                # Box reuse and Herdr admission compare these digests.
                self.assertEqual(runtime_bundle.identity(PACKAGE_ROOT), runtime_bundle.identity(bundle))
                self.assertEqual(bundle.parent.name, runtime_bundle.identity(bundle))
            with mock.patch.object(metadata, "version", return_value="0.0.1"):
                # Another installation in the box's Python cannot rename or re-identify the bundle.
                self.assertEqual(runtime_bundle.package_version(bundle), "9.8.7")
                self.assertEqual(bundle.parent.name, runtime_bundle.identity(bundle))

