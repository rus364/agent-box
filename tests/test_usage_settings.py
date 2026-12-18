"""Usage settings must persist only validated global display choices."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli, project_config, runtime, usage, usage_display, usage_panel
from agent_box.config import Config, load_config, save_config
from agent_box.errors import AgentBoxError
from agent_box.usage_config import STORAGE, Layout


class UsageSettingsTests(unittest.TestCase):
    def test_moves_keep_disabled_slots_and_membership_cleanup_preserves_other_rows(self):
        """Re-enabling an indicator resumes its saved position at either level."""
        layout = Layout({"enabled": ["claude", "mcode", "agy", "agy-third-party"]})
        command = layout.add_command("Builds", "printf '12 left'")
        layout.regroup("agy", "Models")
        layout.regroup(command, "Models")
        layout.regroup("agy-third-party", "Models")
        group = "group:Models"
        self.assertFalse(layout.move("claude", -1))
        self.assertTrue(layout.move(group, -1))
        self.assertEqual(layout.rows(), ["claude", "codex", group, "mcode"])
        self.assertTrue(layout.move("agy-third-party", -1, "Models"))
        self.assertEqual(layout.groups["Models"], ["agy-third-party", command, "agy"])
        for enabled in (True, False, True):
            layout.toggle(command)
            self.assertEqual(layout.enabled(command), enabled)
            self.assertEqual(layout.groups["Models"], ["agy-third-party", command, "agy"])
        layout.regroup("agy-third-party", "")
        self.assertEqual(layout.rows(), ["claude", "codex", group, "agy-third-party", "mcode"])
        layout.remove_command(command)
        self.assertEqual(layout.groups["Models"], ["agy"])
        layout.regroup("agy", "")
        self.assertEqual(layout.rows(), ["claude", "codex", "agy", "agy-third-party", "mcode"])
        self.assertNotIn(command, json.dumps(layout.to_dict()))

    def test_new_command_colors_respect_existing_defaults_and_hex_overrides(self):
        """Each new command uses a free palette slot, including when older commands are disabled."""
        commands = {
            "command:default": {"name": "Default", "command": "echo 1"},
            "command:override": {"name": "Override", "command": "echo 2", "enabled": False},
        }
        layout = Layout({"commands": commands, "colors": {"command:override": "#C44453"}})
        palette = usage_display.CUSTOM
        available = [name for name in palette if name not in {"magenta", "red"}]
        for number, color in enumerate(available, 3):
            key = layout.add_command(f"Command {number}", f"echo {number}")
            self.assertEqual(layout.color(key), palette[color])
        layout = Layout(layout.to_dict())
        self.assertEqual(len({layout.color(key) for key in layout.commands}), 9)
        self.assertNotIn("command:default", layout.colors)
        self.assertEqual(layout.colors["command:override"], "#C44453")

    def test_colored_usage_stays_label_free_with_matching_overrides(self):
        """Manually matching colors must keep the compact terminal and panel output."""
        layout = Layout({})
        builds = layout.add_command("Builds", "echo 12")
        reports = layout.add_command("Reports", "echo 8")
        for key in (builds, reports):
            layout.colors[key] = "green"
            layout.toggle(key)
        with (mock.patch.object(usage, "configured_usage_layout", return_value=layout),
              mock.patch.object(usage, "_command_usage", side_effect=lambda _, cmd, *a, **kw: (cmd.split()[-1], False)),
              mock.patch.dict(os.environ, {}, clear=True)):
            color = usage_display.CUSTOM["green"]
            ansi = usage_display.ansi_color(color)
            terminal = usage.join_segments(*(f"\x1b[{ansi}m{value}{usage_display.COLOR_OFF}" for value in ("12", "8")))
            panel = usage.join_segments(*(f'<font color="{color}">{value}</font>' for value in ("12", "8")))
            self.assertEqual(usage_panel.render(panel=False), (terminal, []))
            self.assertEqual(usage_panel.render(), (panel, []))

    def test_sparse_saved_defaults_and_rendered_settings_round_trip(self):
        """The host and a launched session agree on the global layout and disabled defaults."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saved = root / "config.json"
            config = Config()
            save_config(config, saved)
            self.assertNotIn("usage", json.loads(saved.read_text()))
            self.assertEqual(load_config(saved).usage, {})

            config.agents.claude.statusline.enabled = False
            config.usage = {
                "enabled": ["codex"],
                "commands": {"command:builds": {"name": "Builds", "command": "echo private-value"}},
                "groups": {"Work": ["codex", "command:builds"]},
                "order": ["group:Work"],
                "colors": {"codex": "#2468AB", "command:builds": "green"},
            }
            save_config(config, saved)
            self.assertEqual(load_config(saved), config)
            runtime.sync_tracker_runtime(config, root / "session", policy=True)
            snapshot = root / "session/config.json"
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}, clear=True):
                rendered = usage.configured_usage_layout()
                self.assertEqual(rendered.to_dict(), config.usage)
                self.assertTrue(rendered.enabled("codex"))
                self.assertFalse(rendered.enabled("command:builds"))
            self.assertNotIn("statusline", json.loads(snapshot.read_text())["agents"]["claude"])

    def test_sparse_group_order_matches_the_rendered_session(self):
        """Snapshot key sorting preserves fallback positions, explicit positions and member order."""
        config = Config()
        groups = {"Zulu": ["codex", "claude"], "Alpha": ["agy-third-party", "agy"]}
        cases = (
            ([], ["mcode", "group:Alpha", "group:Zulu"]),
            (["group:Zulu", "group:Alpha"], ["group:Zulu", "group:Alpha", "mcode"]),
        )
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "session"
            for order, expected in cases:
                with self.subTest(order=order):
                    config.usage = {"groups": groups, **({"order": order} if order else {})}
                    self.assertEqual(Layout(config.usage).rows(), expected)
                    runtime.sync_tracker_runtime(config, directory, policy=True)
                    with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(directory / "config.json")}, clear=True):
                        rendered = usage.configured_usage_layout()
                    self.assertEqual(rendered.rows(), expected)
                    self.assertEqual(rendered.groups, groups)

    def test_invalid_settings_fail_before_a_save_and_omit_shell_text(self):
        """Malformed references and commands cannot silently change existing display choices."""
        command = {"name": "Builds", "command": "echo private-value", "enabled": False}
        base = {"commands": {"command:builds": command}}
        invalid = [
            {"commands": {"claude": command}},
            {"commands": {"command:builds": command, "command:copy": {**command, "name": "bUiLdS"}}},
            {"commands": {"command:builds": {**command, "enabled": "true"}}},
            {"commands": {"command:builds": {**command, "command": "echo private-value\necho more"}}},
            {"colors": {"codex": '"><b>'}},
            {"colors": {"removed": "red"}},
            {"disabled_pools": ["codex"]},
            {"enabled": ["codex", "codex"]},
            {"enabled": ["custom"]},
            {"commands": {"command:builds": {**command, "output": "unknown"}}},
            {"commands": {"command:builds": {**command, "output": "multi"}},
             "groups": {"one": ["command:builds"]}},
            {"order": ["claude", "claude"]},
            {"order": ["command:removed"]},
            {"groups": {"one": ["codex"], "two": ["codex"]}},
            {"groups": {"one": ["custom"]}},
            {"groups": {"one": ["codex"]}, "order": ["codex"]},
            {"commands": {
                f"command:job-{index}": {**command, "name": f"Job {index}"}
                for index in range(10)
            }},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config = Config()
            config.usage = base
            save_config(config, path)
            before = path.read_bytes()
            for layout in invalid:
                with self.subTest(layout=layout):
                    edited = copy.deepcopy(config)
                    edited.usage = layout
                    with self.assertRaises(AgentBoxError) as error:
                        save_config(edited, path)
                    self.assertNotIn("private-value", str(error.exception))
                    self.assertEqual(path.read_bytes(), before)
            on_disk = json.loads(before)
            on_disk["usage"] = invalid[-1]
            malformed = json.dumps(on_disk)
            path.write_text(malformed)
            with self.assertRaises(AgentBoxError):
                load_config(path)
            with self.assertRaisesRegex(AgentBoxError, "Back up config.json"):
                save_config(Config(), path)
            self.assertEqual(path.read_text(), malformed)

    def test_generic_proposals_and_project_settings_cannot_take_command_ownership(self):
        """Only the global editor or file may carry executable Usage definitions."""
        config = Config()
        settings = {"commands": {"command:builds": {"name": "Builds", "command": "echo private-value"}}}
        config.usage = settings
        baseline = config.to_dict()
        dotted = ".".join(STORAGE)
        for path, item in ((dotted, settings), (f"{dotted}.commands.command:builds.command", "echo fixture"),
                           (f"{dotted}.enabled", ["claude"])):
            for proposal in ({"set": {path: item}, "reset": []}, {"set": {}, "reset": [path]}):
                with self.subTest(path=path, reset=bool(proposal["reset"])):
                    with self.assertRaisesRegex(AgentBoxError, "agent-box config") as error:
                        cli._checked_global(baseline, proposal)
                    self.assertNotIn("echo fixture", str(error.exception))
        with self.assertRaises(AgentBoxError):
            project_config.validate({"usage": settings},
                                    Path(".agent-box.json"))
        rows = str(list(cli._show_rows(baseline)))
        for private in ("private-value", "Builds", "command:builds"):
            self.assertNotIn(private, rows)

    def test_invalid_current_usage_refuses_load_and_overwrite_without_echoing_data(self):
        """Even a direct save must preserve a current file carrying invalid display choices."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for invalid in (
                {"agents": {"claude": {"statusline": {"command": "echo private-value", "custom_usage": True}}}},
                {"agents": {"claude": {"statusline": {"agy_usage": True, "usage_layout": {"disabled_pools": ["agy"]}}}}},
                {"usage": []},
                {"usage": {"commands": {"command:builds": {
                    "name": "Builds", "command": "echo private-value", "output": "unsupported",
                }}}},
            ):
                original = json.dumps({"version": Config().to_dict()["version"], **invalid})
                path.write_text(original)
                for action in (lambda: load_config(path), lambda: save_config(Config(), path)):
                    with self.assertRaisesRegex(AgentBoxError, "Back up config.json") as error:
                        action()
                    self.assertNotIn("private-value", str(error.exception))
                    self.assertEqual(path.read_text(), original)

    def test_obsolete_rendered_usage_requires_a_new_session(self):
        """The live configuration reader must not recover old script data from a launch snapshot."""
        from agent_box.config import effective_config

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            original = json.dumps({"agents": {"claude": {"statusline": {
                "custom_usage": True, "command": "echo private-value",
            }}}})
            path.write_text(original)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(path)}, clear=True):
                with self.assertRaisesRegex(AgentBoxError, "Restart the agent-box session") as error:
                    effective_config(include_project=False)
                self.assertNotIn("private-value", str(error.exception))
                self.assertEqual(usage.configured_usage_layout().to_dict(), {})
            self.assertEqual(path.read_text(), original)
