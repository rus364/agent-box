import json
import tempfile
import unittest
from pathlib import Path

from agent_box import codex_settings, herdr
from agent_box.errors import AgentBoxError


class CodexNotificationsTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.home / "config.toml"
        self.hooks = self.home / "hooks.json"

    def test_retirement_removes_only_the_exact_prefix(self):
        """Leave the user's TOML byte-for-byte intact, including line endings."""
        config = b'# comment\r\nmodel = "example"\r\n'
        self.config.write_bytes(codex_settings.NOTIFY_BLOCK.encode() + config)
        self.config.chmod(0o640)
        self.assertIn("removed", codex_settings.retire_notify(self.config)[0])
        self.assertEqual(self.config.read_bytes(), config)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(codex_settings.retire_notify(self.config), [])

    def test_custom_notify_and_disabled_hooks_setting_are_preserved(self):
        """A moved or edited block and user-supplied commands belong to the user."""
        for text in ('notify = ["my-hook"]\n[features]\nhooks = false\n',
                     '# user preface\n' + codex_settings.NOTIFY_BLOCK,
                     codex_settings.NOTIFY_BLOCK.replace('"notify"', '"different"')):
            with self.subTest(text=text):
                self.config.write_text(text)
                self.assertIn("preserved", codex_settings.retire_notify(self.config)[0])
                self.assertEqual(self.config.read_text(), text)

    def test_invalid_config_and_symlink_are_preserved(self):
        """An unsafe target must never be overwritten to remove a callback."""
        self.config.write_text("broken = [")
        with self.assertRaisesRegex(AgentBoxError, "Cannot parse Codex config"):
            codex_settings.retire_notify(self.config)
        self.assertEqual(self.config.read_text(), "broken = [")
        self.config.unlink()
        other = self.home / "owner.toml"
        other.write_text(codex_settings.NOTIFY_BLOCK)
        self.config.symlink_to(other)
        self.assertIn("preserved", codex_settings.retire_notify(self.config)[0])
        self.assertEqual(other.read_text(), codex_settings.NOTIFY_BLOCK)
        self.assertTrue(self.config.is_symlink())

    def test_turn_hooks_and_desktop_hooks_reconcile_independently(self):
        """Toggling either integration leaves the other and personal turn hooks usable."""
        user = {"hooks": [{"type": "command", "command": "user-command"}]}
        self.hooks.write_text(json.dumps({"hooks": {"Stop": [user], "UserPromptSubmit": [user]}}))
        report, _ = herdr.reconcile_codex_hooks(True, self.home, notifications=True)
        self.assertTrue(any("/hooks" in message for message in report))
        installed = json.loads(self.hooks.read_bytes())["hooks"]
        self.assertEqual(installed["Stop"], [user, codex_settings.NOTIFY_HOOK])
        self.assertTrue(set(herdr.EVENTS).issubset(installed))
        inode = self.hooks.stat().st_ino
        herdr.reconcile_codex_hooks(True, self.home, notifications=True)
        self.assertEqual(self.hooks.stat().st_ino, inode)
        herdr.reconcile_codex_hooks(False, self.home, notifications=True)
        self.assertEqual(json.loads(self.hooks.read_bytes())["hooks"], {
            "Stop": installed["Stop"], "UserPromptSubmit": [user, codex_settings.NOTIFY_HOOK],
        })
        herdr.reconcile_codex_hooks(True, self.home, notifications=False)
        remaining = json.loads(self.hooks.read_bytes())["hooks"]
        self.assertEqual(remaining["Stop"], [user])
        self.assertTrue(set(herdr.EVENTS).issubset(remaining))
        self.assertEqual(remaining["UserPromptSubmit"], [user, *remaining["SessionStart"]])
        herdr.reconcile_codex_hooks(False, self.home, notifications=False)
        self.assertEqual(json.loads(self.hooks.read_bytes())["hooks"], {"Stop": [user], "UserPromptSubmit": [user]})

    def test_customized_stop_and_non_regular_hook_files_are_preserved(self):
        """Cleanup leaves a customized handler and never follows a user's link."""
        handler, = codex_settings.NOTIFY_HOOK["hooks"]
        custom = {"hooks": {"Stop": [{"hooks": [{**handler, "timeout": 7}, handler]}]}}
        self.hooks.write_text(json.dumps(custom))
        herdr.reconcile_codex_hooks(False, self.home, notifications=False)
        self.assertEqual(json.loads(self.hooks.read_bytes()), {
            "hooks": {"Stop": [{"hooks": [{**handler, "timeout": 7}]}]},
        })
        self.hooks.unlink()
        target = self.home / "owned.json"
        target.write_text(json.dumps(custom))
        self.hooks.symlink_to(target)
        report, blocked = herdr.reconcile_codex_hooks(None, self.home, notifications=True)
        self.assertTrue(blocked)
        self.assertIn("non-regular", report[0])
        self.assertEqual(json.loads(target.read_bytes()), custom)
