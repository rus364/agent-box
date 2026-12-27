"""Setup agents rely on `config describe` to match the menu without revealing secrets."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import cli, config as config_module, config_menu, project_config, runtime
from agent_box.config import Config, TrackerConnection, save_config
from agent_box.errors import AgentBoxError
from agent_box.usage_config import STORAGE
from test_external_models import rich_config


class ConfigDescribeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.global_file = self.root / "config.json"
        self.project_file = self.root / ".agent-box.json"
        for patcher in (patch.dict(os.environ, {}, clear=True),
                        patch.object(config_module, "CONFIG_FILE", self.global_file),
                        patch.object(project_config, "project_path", return_value=self.project_file)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def describe(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_command(["describe", *args])
        document = json.loads(output.getvalue())
        self.document = document
        return output.getvalue(), {field["path"]: field for field in document["fields"]}

    def in_session(self, config, launch=None, *, policy=False):
        """Describe from inside a box whose snapshot was rendered from ``config``."""
        config._launch = launch or {}
        runtime.sync_tracker_runtime(config, self.root / "rendered", policy=policy)
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "rendered" / "config.json")}):
            return self.describe()

    def test_every_schema_setting_is_described_with_the_menus_own_help(self):
        """An agent explaining a setting differently from the menu, or missing one, would mislead the user.

        The default configuration has no external provider, so a configured one
        is walked too; otherwise that whole schema would escape the check.
        """
        def check(value, path=()):
            for key in config_menu.menu_keys(value, path, include_storage=True):
                full = (*path, key)
                self.assertEqual(fields[".".join(full)]["help"], config_menu.help_for(full))
                if isinstance(value[key], dict) and not config_menu.json_field(full):
                    check(value[key], full)

        for config in (Config(), rich_config()):
            save_config(config, self.global_file)
            _, fields = self.describe()
            for name, provider in config.agents.external_apis.items():
                api = f"agents.external_apis.{name}"
                catalog = api + ".models"
                for path in (api, catalog, *(f"{catalog}.{model}" for model in provider.models)):
                    _, detail = self.describe(path)
                    fields.update(detail)
            data = config.to_dict()
            data.pop("version")
            check(data)
            self.assertTrue(all(field["help"] for field in fields.values()))
        self.assertIn("agents.external_apis.deepseek.models.v4-pro.codex.metadata", fields)
        self.assertIn("host.claude_skill_links", fields)
        self.assertNotIn("host.clipboard_images", fields)
        self.assertEqual(fields["tracker.project"]["help"], config_menu.help_for(("tracker", "project")))
        # Only names the user chooses share generic help; a new fixed field needs its own.
        with self.assertRaises(KeyError):
            config_menu.help_for(("agents", "external_apis", "deepseek", "models", "v4-pro", "new_field"))
        with self.assertRaises(KeyError):
            config_menu.help_for(("agents", "external_apis", "deepseek", "new_field"))

    def test_setup_maps_every_configuration_section_to_user_goals(self):
        """A new top-level section needs a goal in setup before agents can recommend its settings."""
        skill = (runtime.PACKAGE_ROOT / "skills/ab-setup/SKILL.md").read_text()
        goals = re.findall(r"^\| `([\w]+)` \| .+ \|$", skill, re.MULTILINE)
        self.assertCountEqual(goals, set(Config().to_dict()) - {"version"})

    def test_browser_confirmation_is_an_owner_setting(self):
        """The CLI guides the owner to personal settings instead of suggesting a repository override."""
        _, fields = self.describe("host.personal_browser")
        setting = fields["host.personal_browser.auto_connect"]
        self.assertFalse(setting["global"])
        self.assertFalse(setting["project_allowed"])
        self.assertTrue(setting["personal_allowed"])

    def test_overview_size_does_not_depend_on_external_model_catalogs(self):
        """Setup can discover the available API paths without reading every model in each connection."""
        config = rich_config()
        config.agents.external_apis["another"] = config.agents.external_apis["deepseek"]
        save_config(config, self.global_file)
        paths = [f"agents.external_apis.{name}" for name in config.agents.external_apis]
        for output, fields in (self.describe(), self.in_session(config, policy=True)):
            self.assertCountEqual((path for path in fields if path.startswith("agents.external_apis.")), paths)
            for path in paths:
                self.assertIn(f"agent-box config describe {path}", fields[path]["help"])
            self.assertNotIn(config.agents.external_apis["deepseek"].api_key, output)

    def test_external_api_drill_down_only_expands_the_requested_level(self):
        """Catalog entries and model settings must stay out of the API view as the catalog grows."""
        api = "agents.external_apis.deepseek"
        catalog = api + ".models"
        scopes = ("agents.external_apis", api)
        data = rich_config().to_dict()
        models = data["agents"]["external_apis"]["deepseek"]["models"]
        save_config(Config.from_dict(data), self.global_file)
        before = {scope: self.describe(scope)[1] for scope in scopes}

        model_id = "vendor/v4.1"
        models[model_id] = {"context_window": 32768}
        models["v4-pro"]["display_name"] = "Updated model name"
        save_config(Config.from_dict(data), self.global_file)
        for scope in scopes:
            with self.subTest(scope=scope):
                _, fields = self.describe(scope)
                self.assertIn(api + ".enabled", fields)
                self.assertIn(api + ".model_defaults.effort", fields)
                self.assertIn(f"{len(models)} models", fields[catalog]["help"])
                self.assertIn(f"agent-box config describe {catalog}`", fields[catalog]["help"])
                self.assertEqual([path for path in fields if path.startswith(catalog + ".")], [])
                self.assertEqual({path: field for path, field in fields.items() if path != catalog},
                                 {path: field for path, field in before[scope].items() if path != catalog})

        _, fields = self.describe(catalog)
        self.assertCountEqual([field["path"] for field in self.document["fields"]],
                              [catalog, *(f"{catalog}.{name}" for name in models)])
        for name in models:
            path = f"{catalog}.{name}"
            self.assertEqual(set(fields[path]), {"path", "type", "help"})
            self.assertEqual(fields[path]["type"], "section")
            self.assertIn(f"agent-box config describe {path}`", fields[path]["help"])

        model = f"{catalog}.{model_id}"
        setting = model + ".context_window"
        for scope in (model, setting):
            _, fields = self.describe(scope)
            self.assertEqual(fields[setting]["effective"], 32768)
            self.assertTrue(all(path == scope or path.startswith(scope + ".") for path in fields))

    def test_inherited_model_limits_show_their_effective_type_value_and_source(self):
        """A null override is editable as its effective type and never hides the published or fallback limit."""
        config = rich_config().to_dict()
        provider = config['agents']['external_apis']['deepseek']
        provider['model_defaults']['max_output_tokens'] = 4096
        provider['models']['v4-pro'].update(context_window=None, max_output_tokens=None,
                                            supported_efforts=None, effort='high',
                                            discovered={'context_window': 1000000, 'supported_efforts': ['low']})
        parsed = Config.from_dict(config)
        save_config(parsed, self.global_file)
        path = 'agents.external_apis.deepseek.models.v4-pro'
        _, fields = self.describe(path)
        for name, expected, source in [('context_window', 1000000, 'model list'),
                                       ('max_output_tokens', 4096, 'model defaults')]:
            field = fields[path + '.' + name]
            self.assertEqual((field['type'], field['effective'], field['source']), ('integer', expected, source))
        shown = {'.'.join(at): value for _, _, value, at in cli._show_rows(parsed.to_dict())}
        self.assertEqual(shown[path + '.context_window'], '1000000 [API]')
        self.assertEqual(shown[path + '.max_output_tokens'], '4096 [inherited]')
        self.assertEqual(fields[path + '.supported_efforts']['source'], 'effort settings')
        self.assertEqual(fields[path + '.supported_efforts']['effective'], ['low', 'high'])

    def test_a_published_restriction_explains_why_the_connection_effort_was_dropped(self):
        """A user seeing default on a high-effort connection needs the actual source of the adjustment."""
        config = rich_config().to_dict()
        p = config['agents']['external_apis']['deepseek']
        p['model_defaults']['effort'] = 'high'
        model = p['models']['v4-pro']
        model.update(effort=None, supported_efforts=None)
        path = 'agents.external_apis.deepseek.models.v4-pro.effort'
        for levels in (['low'], []):
            model['discovered'] = {'supported_efforts': levels}
            parsed = Config.from_dict(config)
            save_config(parsed, self.global_file)
            _, fields = self.describe(path)
            self.assertEqual((fields[path]['effective'], fields[path]['source']), ('default', 'model list limits'))
            rows = {'.'.join(at): value for _, _, value, at in cli._show_rows(parsed.to_dict())}
            self.assertEqual(rows[path], 'default [API limits]')

    def test_global_proposals_can_pin_and_release_typed_fields_for_a_dotted_model_id(self):
        """The same setting described as an integer must accept a number and reset to discovery."""
        data = rich_config().to_dict()
        provider = data['agents']['external_apis']['deepseek']
        provider['models']['vendor/v4.1'] = {'discovered': {'max_output_tokens': 8192}}
        baseline = Config.from_dict(data).to_dict()
        field = 'agents.external_apis.deepseek.models.vendor/v4.1.max_output_tokens'
        pinned = cli._checked_global(baseline, {'set': {field: 4096}, 'reset': []}).to_dict()
        self.assertEqual(cli._change_lines(baseline, pinned, {'set': {field: 4096}, 'reset': []}),
                         [f'- {field} = null', f'+ {field} = 4096'])
        for proposal in ({'set': {field: None}, 'reset': []}, {'set': {}, 'reset': [field]}):
            result = cli._checked_global(pinned, proposal).agents.external_apis['deepseek']
            self.assertIsNone(result.models['vendor/v4.1']['max_output_tokens'])
            self.assertEqual(result.claude.models['vendor/v4.1']['max_output_tokens'], 8192)
        with self.assertRaisesRegex(AgentBoxError, 'invalid type'):
            cli._checked_global(baseline, {'set': {field: '4096'}, 'reset': []})

    def test_an_id_ending_in_codex_does_not_hide_another_models_client_settings(self):
        """Resolve both the model ID and all remaining setting names before selecting the edit target."""
        baseline = rich_config().to_dict()
        models = baseline['agents']['external_apis']['deepseek']['models']
        models.update({'m': {}, 'm.codex': {}})
        path = 'agents.external_apis.deepseek.models.m.codex.'
        proposal = {'set': {path + 'auto_compact_token_limit': 123, path + 'context_window': 456}, 'reset': []}
        result = cli._checked_global(Config.from_dict(baseline).to_dict(), proposal).agents.external_apis['deepseek']
        self.assertEqual(result.codex.models['m']['auto_compact_token_limit'], 123)
        self.assertEqual(result.codex.models['m.codex']['context_window'], 456)

    def test_layers_sources_and_project_eligibility_follow_the_project_loader(self):
        """The agent must know which value wins, where it comes from, and whether a project may change it."""
        config = Config()
        config.workflow.review.max_files = Config().workflow.review.max_files + 2
        save_config(config, self.global_file)
        self.project_file.write_text(json.dumps({"version": 2, "workflow": {"review": {"max_lines": 10}}}))
        _, fields = self.describe()
        self.assertEqual({key: fields["workflow.review.max_files"][key] for key in ("default", "global", "source", "effective")},
                         {"default": config.workflow.review.max_files - 2, "global": config.workflow.review.max_files,
                          "source": "global", "effective": config.workflow.review.max_files})
        self.assertEqual((fields["workflow.review.max_lines"]["project"], fields["workflow.review.max_lines"]["source"],
                          fields["workflow.review.max_lines"]["effective"]), (10, "project", 10))
        self.assertEqual(fields["box.browser.enabled"]["source"], "default")
        self.assertTrue(fields["workflow.review.sensitive_paths"]["project_allowed"])
        self.assertFalse(fields["box.audio"]["project_allowed"])
        self.assertEqual(fields["workflow.merge_mode"]["choices"], ["github", "local"])
        self.assertEqual(fields["workflow.worker.tiers.1"]["type"], "list")
        self.assertIn("opus", fields["workflow.worker.tiers.1"]["suggestions"]["claude"])
        self.assertIn("gpt-5.6-luna", fields["workflow.scout.models"]["suggestions"]["codex"])
        self.assertTrue(fields["workflow.scout.models"]["project_allowed"])
        self.assertEqual(fields["tracker.project"]["source"], "unset")

    def test_tracker_choices_describe_no_default_and_only_planned_providers(self):
        """Setup guidance must expose the empty selection and omit unplanned connection editors."""
        _, fields = self.describe("tracker")
        provider = fields["tracker.provider"]
        self.assertEqual(provider["default"], "")
        self.assertEqual(provider["choices"], ["", "vikunja", "jira", "github"])
        self.assertFalse(any(path.startswith("tracker.connections.linear") for path in fields))

    def test_reserve_is_described_as_a_global_integer(self):
        """Configuration agents must offer whole percentages and never propose a per-project reserve."""
        save_config(Config.from_dict({"workflow": {"reserve_percent": 8}}), self.global_file)
        _, fields = self.describe("workflow.reserve_percent")
        field = fields["workflow.reserve_percent"]
        self.assertEqual((field["type"], field["default"], field["effective"], field["project_allowed"]),
                         ("integer", 5, 8, False))

    def test_choices_are_the_menus_for_external_api_settings(self):
        """A value the configured API model rejects must not be offered as allowed."""
        config = rich_config()
        save_config(config, self.global_file)
        api = "agents.external_apis.deepseek"
        for path, choices in ((api + ".models.v4-pro.effort", ["default", "low", "high", "max"]),
                              (api + ".claude.default_model", ["", "v4-flash", "v4-pro"])):
            output, fields = self.describe(path)
            self.assertEqual(fields[path]["choices"], choices)
            self.assertNotIn(config.agents.external_apis["deepseek"].api_key, output)

    def test_external_provider_objects_keep_the_same_show_and_describe_redaction(self):
        """Provider options and environment objects hide values while session settings stay visible."""
        config = rich_config()
        codex = config.agents.external_apis["deepseek"].codex
        codex.provider_options = {"http_headers": {"X-Site": "private-header-value"}}
        codex.config = {"web_search": "live"}
        save_config(config, self.global_file)
        output, fields = self.describe("agents.external_apis.deepseek")
        prefix = "agents.external_apis.deepseek.codex."
        self.assertEqual(fields[prefix + "provider_options"]["effective"], {"http_headers": "<redacted>"})
        self.assertEqual(fields[prefix + "env"]["effective"]["ENDPOINT_ONLY"], "<redacted>")
        self.assertEqual(fields[prefix + "config"]["effective"], {"web_search": "live"})
        self.assertNotIn(config.agents.external_apis["deepseek"].api_key, output)
        self.assertNotIn("private-header-value", output)

        with (patch.object(runtime, "k3s_warnings", return_value=[]),
              patch.object(cli, "_show_notes", return_value={}),
              contextlib.redirect_stdout(io.StringIO()) as shown):
            cli.config_command(["show"])
        self.assertIn('web_search="live"', shown.getvalue())
        self.assertNotIn("private-header-value", shown.getvalue())
        self.assertNotIn("private-value", shown.getvalue())

    def test_jira_cloud_username_is_discoverable_empty_and_configured(self):
        """Cloud setup needs a discoverable account email while the token stays masked."""
        _, fields = self.describe("tracker.connections.jira.username")
        self.assertEqual(fields["tracker.connections.jira.username"]["default"], "")
        config = Config()
        config.tracker.connections["jira"] = TrackerConnection("https://jira.example", "jira-secret", "me@example.com")
        save_config(config, self.global_file)
        output, fields = self.describe("tracker.connections.jira")
        username = fields["tracker.connections.jira.username"]
        self.assertEqual((username["global"], username["effective"]), ("me@example.com", "me@example.com"))
        self.assertFalse(username["project_allowed"])
        self.assertNotIn("jira-secret", output)

    def test_secrets_are_reported_as_set_without_their_values(self):
        """Describe output lands in an agent transcript, so a credential must never appear in it."""
        config = Config()
        config.host.notifications.telegram_token = "tg-secret-value"
        config.tracker.connections["vikunja"] = TrackerConnection("https://tracker.example", "tracker-secret-value")
        config.box.env.set = {"LITERAL": "env-secret-value"}
        config.box.env.forward = ["FORWARDED_NAME"]
        config.usage = {"commands": {"command:quota": {
            "name": "Quota", "command": "curl -H 'Authorization: command-secret-value'",
        }}}
        config.credentials.github.token = True
        save_config(config, self.global_file)
        output, fields = self.describe()
        for secret in ("tg-secret-value", "tracker-secret-value", "env-secret-value", "command-secret-value"):
            self.assertNotIn(secret, output)
        self.assertEqual(fields["host.notifications.telegram_token"]["effective"], "<redacted>")
        self.assertEqual(fields["tracker.connections.vikunja.token"]["global"], "<redacted>")
        self.assertEqual({key: fields["tracker.connections.jira.token"][key] for key in ("default", "source", "effective")},
                         {"default": "", "source": "default", "effective": ""})
        self.assertEqual(fields["box.env.set"]["global"], {"LITERAL": "<redacted>"})
        self.assertEqual(fields["usage"]["global"], "<redacted>")
        self.assertEqual(fields["box.env.forward"]["global"], ["FORWARDED_NAME"])
        # A token-named switch stores no credential; masking it would hide the setting itself.
        self.assertIs(fields["credentials.github.token"]["effective"], True)

    def test_usage_layout_is_one_fully_redacted_schema_field_on_host_and_in_session(self):
        """Discovery exposes menu help and configuration state without exposing the layout's contents."""
        path = ".".join(STORAGE)
        _, fields = self.describe(path)
        self.assertEqual(fields[path]["effective"], {})
        self.assertEqual(fields[path]["source"], "default")

        config = Config()
        config.workflow.enabled = True
        key = "command:private-reports"
        config.usage = {
            "commands": {key: {"name": "Private reports", "command": "echo named-command-secret-value"}},
            "groups": {"Private group": ["codex", key]},
            "order": ["group:Private group"],
            "colors": {key: "#2468BC"},
        }
        save_config(config, self.global_file)
        for output, fields in (self.describe(), self.in_session(config)):
            self.assertEqual([field for field in fields if field.startswith(path)], [path])
            self.assertEqual(fields[path], {
                "path": path, "type": "object", "project_allowed": False, "personal_allowed": False, "default": {},
                "global": "<redacted>", "effective": "<redacted>", "source": "global",
                "help": config_menu.help_for(STORAGE),
            })
            for private in (key, "Private reports", "named-command-secret-value", "Private group", "#2468BC"):
                self.assertNotIn(private, output)
        with self.assertRaisesRegex(AgentBoxError, "no setting"):
            self.describe(f"{path}.commands")

    def test_antigravity_settings_are_described_as_opt_in_global_settings(self):
        """Setup needs to surface permission opt-ins in the user's own settings."""
        _, fields = self.describe()
        for path in ("agents.agy.remote_control", "agents.agy.bypass_permissions",
                     "agents.agy.workflow_permissions", "agents.agy.statusline"):
            self.assertEqual(fields[path]["source"], "default")
            self.assertFalse(fields[path]["default"])
            self.assertFalse(fields[path]["project_allowed"])

    def test_host_permission_grants_are_global_and_unknown_inside_a_box(self):
        """Neither project layer may grant host access or infer a choice from box settings."""
        config = Config()
        for agent in ("claude", "codex", "agy", "mcode"):
            getattr(config.agents, agent).host_bypass_permissions = True
        save_config(config, self.global_file)
        _, saved = self.describe()
        _, boxed = self.in_session(config, policy=True)
        for agent in ("claude", "codex", "agy", "mcode"):
            path = f"agents.{agent}.host_bypass_permissions"
            self.assertFalse(saved[path]["default"])
            self.assertTrue(saved[path]["effective"])
            self.assertFalse(saved[path]["project_allowed"])
            self.assertFalse(saved[path]["personal_allowed"])
            self.assertEqual(boxed[path]["source"], "host-only")
            self.assertNotIn("effective", boxed[path])
        self.assertFalse(saved["agents.mcode.bypass_permissions"]["personal_allowed"])
        self.assertFalse(saved["agents.mcode.bypass_permissions"]["project_allowed"])
        self.assertFalse(boxed["agents.mcode.bypass_permissions"]["effective"])

    def test_a_session_snapshot_claims_no_global_value_for_host_only_settings(self):
        """A box can propose grant changes but cannot infer the host's omitted status line or link settings."""
        config = Config()
        config.tracker.enabled = True
        config.agents.claude.statusline.enabled = False
        config.workflow.delegation_grant = True
        _, fields = self.in_session(config)
        grant = fields["workflow.delegation_grant"]
        self.assertEqual(grant["source"], "global")
        self.assertFalse(grant["project_allowed"])
        self.assertIs(grant["global"], True)
        self.assertIs(grant["effective"], True)
        statusline = fields["agents.claude.statusline.enabled"]
        self.assertEqual(statusline["source"], "host-only")
        self.assertNotIn("global", statusline)
        self.assertNotIn("effective", statusline)
        self.assertEqual(fields["host.claude_skill_links"]["source"], "host-only")
        self.assertEqual(fields["tracker.enabled"]["effective"], True)

    def test_a_snapshot_without_tracker_accounts_keeps_global_urls_and_an_unknown_token(self):
        """With the tracker off the box still knows global URLs; a token it cannot see is unknown, not unset."""
        config = Config()
        config.workflow.enabled = True
        config.tracker.connections["vikunja"] = TrackerConnection("https://tracker.example", "tracker-secret-value")
        output, fields = self.in_session(config)
        url, token = fields["tracker.connections.vikunja.url"], fields["tracker.connections.vikunja.token"]
        self.assertEqual((url["global"], url["effective"], url["source"]), ("https://tracker.example", "https://tracker.example", "global"))
        self.assertEqual(token["source"], "host-only")
        self.assertNotIn("effective", token)
        self.assertEqual(fields["tracker.connections.jira.url"]["source"], "default")
        self.assertNotIn("tracker-secret-value", output)

    def test_session_flags_win_over_project_and_global_values(self):
        """Launch flags apply last; reporting the project or global value would misstate what the session uses."""
        config = Config()
        config.tracker.enabled = config.workflow.enabled = True
        config.tracker.connections["vikunja"] = TrackerConnection("https://session.example", "session-token-value")
        config._global_tracker_urls = {"vikunja": "https://global.example"}
        self.project_file.write_text(json.dumps({"version": 2, "workflow": {"review": {"policy": "always"}}, "tracker": {"project": "7"}}))
        output, fields = self.in_session(config, {"review": "off", "project": "12"})
        policy = fields["workflow.review.policy"]
        self.assertEqual((policy["project"], policy["effective"], policy["source"]), ("always", "off", "session"))
        project = fields["tracker.project"]
        self.assertEqual((project["project"], project["effective"], project["source"]), ("7", "12", "session"))
        url = fields["tracker.connections.vikunja.url"]
        self.assertEqual((url["global"], url["effective"], url["source"]),
                         ("https://global.example", "https://session.example", "session"))
        token = fields["tracker.connections.vikunja.token"]
        self.assertEqual((token["effective"], token["source"]), ("<redacted>", "session"))
        self.assertNotIn("global", token, "the snapshot does not carry the host token, so its presence is unknown")
        self.assertNotIn("session-token-value", output)
        self.assertIn("--review", self.document["session_options"])

    def test_a_normalized_project_value_is_not_attributed_to_a_session(self):
        """Without launch flags nothing can come from a session, even when loading trims a value."""
        self.project_file.write_text(json.dumps({"version": 2, "workflow": {"review": {"label": "ab:review "}},
                                                 "tracker": {"connections": {"vikunja": {"url": "https://tracker.example "}}}}))
        _, fields = self.describe()
        label = fields["workflow.review.label"]
        self.assertEqual((label["project"], label["effective"], label["source"]), ("ab:review ", "ab:review", "project"))
        url = fields["tracker.connections.vikunja.url"]
        self.assertEqual((url["effective"], url["source"]), ("https://tracker.example", "project"))
        self.assertNotIn("session_options", self.document)
        self.assertNotIn("session", {field.get("source") for field in fields.values()})

    def test_a_path_narrows_the_output_and_an_unknown_path_is_an_error(self):
        """An agent reads one section at a time; a typo must fail instead of printing nothing."""
        _, fields = self.describe("workflow.review")
        self.assertIn("workflow.review", fields)
        self.assertIn("workflow.review.sensitive_paths", fields)
        self.assertTrue(all(path.startswith("workflow.review") for path in fields))
        with self.assertRaises(AgentBoxError):
            self.describe("workflow.revie")

    def test_an_invalid_project_file_fails_before_any_output(self):
        """Partial JSON from a rejected project file would look like a valid description."""
        self.project_file.write_text(json.dumps({"version": 2, "audio": {"enabled": True}}))
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(AgentBoxError):
            cli.config_command(["describe"])
        self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
