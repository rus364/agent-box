"""Setup agents write through `config set`; invalid edits must never reach the file."""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import cli, completion, config_proposal, project_config, runtime
from agent_box.config import Config, save_config
from agent_box.errors import AgentBoxError


class ConfigSetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / ".agent-box.json"
        self.binding = {"tracker": {"provider": "vikunja", "project": "12", "recursive": True,
                                    "connections": {"vikunja": {"url": "https://tracker.example"}}}}
        self.file.write_text(json.dumps({"version": project_config.migrations.PROJECT_CONFIG.version,
                                         **self.binding}, indent=2) + "\n")

        def die(message):
            raise AgentBoxError(message)

        for patcher in (patch.dict(os.environ, {}, clear=True),
                        patch.object(project_config, "project_path", return_value=self.file),
                        patch("agent_box.config.CONFIG_FILE", self.file.with_name("config.json")),
                        patch.object(cli, "die", side_effect=die)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_set(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_command(["set", *args])
        return output.getvalue()

    def saved(self):
        return json.loads(self.file.read_text())

    def test_worktree_describes_and_edits_the_inherited_binding_locally(self):
        """Creating a worktree override must preserve the binding without editing main."""
        main = self.file
        local = main.parent / "task" / main.name
        local.parent.mkdir()
        original = main.read_bytes()
        with (patch.object(project_config, "project_path", return_value=local),
              patch("agent_box.workflow_state.managed_main_checkout", return_value=main.parent)):
            description = cli.config_description("tracker.project")
            self.assertEqual(description["project_file"], str(main))
            field, = description["fields"]
            self.assertEqual((field["source"], field["project"]), ("project", "12"))
            self.run_set("--project", "--dry-run", "workflow.auto_push=false")
            self.assertFalse(local.exists())
            self.run_set("--project", "workflow.auto_push=false")
            self.assertEqual(project_config.load(local), {**self.binding, "workflow": {"auto_push": False}})
            self.assertEqual(cli.config_description()["project_file"], str(local))
        self.assertEqual(main.read_bytes(), original)

    def test_project_ports_must_fit_the_hosts_network_before_preview_or_save(self):
        """A valid loopback publication cannot be used with the inherited host network."""
        config = Config()
        config.box.network.mode = "host"
        save_config(config)
        original = self.file.read_bytes()
        for flags in (["--dry-run"], []):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "host network"):
                self.run_set("--project", *flags, 'box.network.ports=["8080:80"]')
            self.assertEqual(self.file.read_bytes(), original)

    def test_a_save_inside_a_session_names_the_settings_it_was_checked_against(self):
        """A joined box can hide a saved host setting, so the save must not promise the next launch."""
        self.assertNotIn("this session", self.run_set("--project", "workflow.auto_push=false"))
        with patch("agent_box.config.effective_config_source", return_value={"kind": "runtime"}):
            self.assertIn("this session's settings", self.run_set("--project", "workflow.auto_push=true"))

    def test_set_writes_nested_values_after_showing_the_diff_and_keeps_the_binding(self):
        """The agent shows the user this diff; the file must then hold exactly that change."""
        with patch.object(runtime, "apply_config", side_effect=AssertionError("apply reached")):
            output = self.run_set("--project", "workflow.review.max_files=5", 'workflow.review.sensitive_paths=["src/auth/**"]')
        self.assertIn('+      "max_files": 5', output)
        self.assertIn("Saved project configuration", output)
        self.assertEqual(self.saved(), {"version": 2, **self.binding, "workflow": {"review": {"max_files": 5, "sensitive_paths": ["src/auth/**"]}}})

    def test_dry_run_prints_the_same_diff_and_writes_nothing(self):
        """Previewing is how the agent asks for consent, so it must not already have changed the file."""
        before = self.file.read_text()
        output = self.run_set("--project", "--dry-run", "box.browser.enabled=true")
        self.assertIn('+      "enabled": true', output)
        self.assertIn("Dry run: nothing written", output)
        self.assertEqual(self.file.read_text(), before)

    def test_explicit_false_empty_and_list_values_are_choices_not_removals(self):
        """false and an empty list override inheritance; dropping them would inherit again."""
        self.run_set("--project", "workflow.auto_push=false", 'workflow.worker.tiers.1=[]',
                     "workflow.review.ignored_paths=[]")
        workflow = self.saved()["workflow"]
        self.assertIs(workflow["auto_push"], False)
        self.assertEqual(workflow["worker"]["tiers"]["1"], [])
        self.assertEqual(workflow["review"]["ignored_paths"], [])

    def test_reset_removes_the_override_and_empty_sections_so_the_path_inherits(self):
        self.run_set("--project", "workflow.review.max_files=5", "box.browser.enabled=false")
        output = self.run_set("--project", "--reset", "workflow.review.max_files")
        self.assertIn('-      "max_files": 5', output)
        self.assertEqual(self.saved(), {"version": 2, **self.binding, "box": {"browser": {"enabled": False}}})
        self.assertIn("No changes", self.run_set("--project", "--reset", "workflow.review.max_lines"))

    def test_invalid_changes_leave_the_file_untouched_and_never_echo_the_value(self):
        """A refused change must not half-apply, and a secret typed into it must not reach the transcript.

        `PATH VALUE` as two words is the usual slip; it gets its own hint instead of the bare usage line.
        """
        before = self.file.read_text()
        refused = {
            ("audio.enabled=true",): "is not a project field",
            ("workflow.review.max_files=\"five\"",): "invalid type",
            ('workflow.balance.mode="weighted"',): "is not a project field",
            ('workflow.balance.weights={"codex": 1}',): "is not a project field",
            ('tracker.connections.vikunja.token="token-secret-value"',): "PROJECT_CREDENTIALS_FORBIDDEN",
            ("statusline.command=curl-secret-value",): "must be JSON",
            ("workflow.review.policy=\"sometimes\"",): "",
            ("--reset",): "expected",
            ("workflow.language", "secret-value"): "one PATH=JSON argument",
            ("box.browser.enabled=true", "box.browser.enabled=false"): "once",
            ('workflow.review={"max_files": 5}', "workflow.review.max_lines=3"): "containing",
            ("--reset", "workflow.review", "workflow.review.max_lines=3"): "containing",
        }
        for args, message in refused.items():
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(AgentBoxError) as error:
                    cli.config_command(["set", "--project", *args])
                self.assertIn(message, str(error.exception))
                self.assertNotIn("secret-value", str(error.exception) + output.getvalue())
                if "PROJECT" in message or "field" in message:
                    # Blaming the file on disk would send the user hunting for a secret that is not there.
                    self.assertIn("proposed change; file unchanged", str(error.exception))
                self.assertEqual(self.file.read_text(), before)

    def test_project_tracker_cannot_redirect_the_selected_host_account(self):
        """Saving a new URL should report the same server conflict as the next launch."""
        config = Config.from_dict({"tracker": {"enabled": True, "connections": {
            "vikunja": {"url": "https://tracker.example", "token": "private-marker"}}}})
        save_config(config)
        before = self.file.read_bytes()
        with self.assertRaisesRegex(AgentBoxError, "different tracker server"):
            self.run_set("--project", 'tracker.connections.vikunja.url="https://other.example"')
        self.assertEqual(self.file.read_bytes(), before)

    def test_project_models_must_support_the_effort_on_a_known_connection(self):
        """A valid effort for the CLI can still conflict with this host's model catalog."""
        config = Config.from_dict({"agents": {"external_apis": {"lab": {
            "models": {"demo": {"supported_efforts": ["low"]}},
            "claude": {"url": "https://api.example"},
        }}}})
        save_config(config)
        candidate = dict(provider="claude", api_provider="lab", model="demo", effort="high")
        before = self.file.read_bytes()
        with self.assertRaisesRegex(AgentBoxError, "workflow.worker.models.0.*effort"):
            self.run_set("--project", "workflow.worker.models=" + json.dumps([candidate]))
        self.assertEqual(self.file.read_bytes(), before)

    def test_project_set_rejects_slash_ids_for_known_gemini_but_allows_unresolved_connections(self):
        """A saved project must still load with the current connections while remaining portable to other hosts."""
        config = Config.from_dict({"agents": {"external_apis": {"lab": {
            "enabled": True, "api_key": "fixture", "agy": {"url": "https://gemini.invalid"},
        }}}})
        save_config(config)
        candidate = dict(provider="agy", api_provider="lab", model="openrouter/free")
        before = self.file.read_bytes()
        for flags in ([], ["--dry-run"]):
            with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "plain model ID"):
                self.run_set("--project", *flags, "workflow.scout.models=" + json.dumps([candidate]))
            self.assertEqual(self.file.read_bytes(), before)
        candidate["api_provider"] = "unknown"
        self.run_set("--project", "workflow.scout.models=" + json.dumps([candidate]))
        self.assertEqual(self.saved()["workflow"]["scout"]["models"], [candidate])

    def test_global_set_and_reset_refuse_descendants_of_protected_objects(self):
        """Proposals inherit the redaction of whole provider and environment maps."""
        config = Config.from_dict({"agents": {"external_apis": {"demo": {
            "codex": {
                "provider_options": {"http_headers": {"X-Site": "old-private"}},
                "env": {"SITE": "old-private"},
                "config": {"web_search": "live"},
            },
            "models": {"example": {"codex": {"env": {"SITE": "old-private"}}}},
        }}}})
        prefix = "agents.external_apis.demo."
        # The menu keeps all native Codex options: any of them may start a command or carry a header.
        protected = ("codex.provider_options.http_headers.X-Site", "codex.env.SITE", "codex.config.web_search",
                     "models.example.codex.env.SITE")
        with (patch.object(cli, "effective_config", return_value=config),
              patch.object(cli, "effective_config_source", return_value={"kind": "host"}),
              patch.object(config_proposal, "proposal_path", return_value=self.file.with_name("proposal.json")),
              patch.object(config_proposal, "save") as save):
            for field in protected:
                path = prefix + field
                for args in ((f'{path}="new-private"',), ("--reset", path)):
                    with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output:
                        with self.assertRaisesRegex(AgentBoxError, "is a credential, environment"):
                            cli.config_command(["set", "--global", *args])
                        self.assertEqual(output.getvalue(), "")
        save.assert_not_called()

    def test_global_change_lines_redact_protected_descendants(self):
        """Rendering a change directly cannot expose either version of a protected value."""
        before = {"agents": {"external_apis": {"demo": {"codex": {
            "provider_options": {"http_headers": {"X-Site": "old-private"}, "native_list": ["old-private"]},
        }}}}}
        after = copy.deepcopy(before)
        options = after["agents"]["external_apis"]["demo"]["codex"]["provider_options"]
        options.update(http_headers={"X-Site": "new-private"}, native_list=["new-private"])
        header = "agents.external_apis.demo.codex.provider_options.http_headers.X-Site"
        native_list = "agents.external_apis.demo.codex.provider_options.native_list"
        proposal = {"reset": [header], "set": {native_list: ["new-private"]}}
        self.assertEqual(cli._change_lines(before, after, proposal),
                         [f'{sign} {path} = "<redacted>"' for path in (header, native_list) for sign in "-+"])

    def test_the_project_scope_is_required_and_the_command_is_documented(self):
        """Global writes arrive separately; a missing scope must not guess one."""
        with self.assertRaises(AgentBoxError):
            self.run_set("tools.browser=true")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_text()
        self.assertIn("config set --project", output.getvalue())
        self.assertIn(("set", ""), completion.COMMANDS["config"]([""])[1])

    def test_retired_setup_subcommand_is_unknown(self):
        """Setup belongs to the installed skill, so the old entry point can't start a session."""
        with patch.object(runtime, "runtime_main") as launch, self.assertRaisesRegex(AgentBoxError, "expected: agent-box config"):
            cli.config_command(["ai"])
        launch.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.usage_text()
        self.assertNotIn(" ai ", output.getvalue())
        self.assertNotIn(("ai", ""), completion.COMMANDS["config"]([""])[1])


if __name__ == "__main__":
    unittest.main()
