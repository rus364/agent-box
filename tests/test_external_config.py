"""External connections must be explicit, private and independent across CLIs."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import copy
import io
from pathlib import Path
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import patch

from agent_box import cli, config_menu, external_launch, project_config
from agent_box import external_config as connections
from agent_box.config import AGENT_PROVIDERS, Config, effective_config, load_config, save_config
from agent_box.errors import AgentBoxError
from agent_box.external_config import codex_options, parse_connections, toml_string, validate_connections
from agent_box.sessions import SESSION_ENV
import test_config_menu as menu_tests


def external_config():
    return Config.from_dict({'agents': {'external_apis': {'deepseek': {
        'enabled': True, 'api_key': 'private-api-key', 'models': {'external-small': {}, 'external-large': {}},
        'codex': {'url': 'https://api.example/v1'}, 'claude': {'url': 'https://api.example/anthropic'}}}}})


def agy_config():
    return Config.from_dict({'agents': {'external_apis': {'lab': {
        'enabled': True, 'api_key': 'private-agy-key', 'models': {'actor': {'effort': 'low'}},
        'agy': {'url': 'https://api.example/gateway', 'default_model': 'actor'},
    }}}})


def layered_connections():
    """Settings whose parsed form differs from the written one: defaults, discovery and per-CLI views."""
    return {'lab': {'enabled': True, 'api_key': 'private-api-key', 'model_defaults': {'max_output_tokens': 5},
                    'models': {
                        'vendor/one': {'effort': 'high', 'supported_efforts': ['low', 'high'], 'context_window': 1000},
                        'two': {'discovered': {'supported_efforts': ['low', 'high'], 'reasoning_required': True}},
                        'three': {'claude': {'env': {'CLAUDE_CODE_EFFORT_LEVEL': 'low'}},
                                  'codex': {'metadata': {'nested': [1, {'value': 2}]}}},
                        'four': {'discovered': {'effort': 'max', 'supported_efforts': ['max']}}},
                    'codex': {'url': 'https://api.example/v1', 'default_model': 'vendor/one',
                              'config': {'model_reasoning_effort': 'low'}},
                    'claude': {'url': 'https://api.example'},
                    'mcode': {'url': 'https://api.example/v1', 'api_format': 'openai-responses'}}}


class ConnectionReuseTests(unittest.TestCase):
    def setUp(self):
        cache = patch.dict(connections._PARSED, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

    def test_one_command_parses_equal_connections_once(self):
        """A command builds its configuration several times; parsing hundreds of models each time dominated it."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            save_config(external_config(), path)
            connections._PARSED.clear()
            with patch.object(connections, '_parse_connections', wraps=connections._parse_connections) as parse:
                saved = load_config(path)
                for _ in range(3):
                    effective_config(saved)
                load_config(path)
        # A project file has no connections; its empty section is a separate, trivial input.
        self.assertEqual(sum(1 for call in parse.call_args_list if call.args[0]), 1)

    def test_changing_one_configuration_leaves_every_other_unchanged(self):
        """Callers edit what they loaded, so a shared object would carry one command's edit into another."""
        data = layered_connections()
        expected = parse_connections(data)['lab']
        for change in (parse_connections(data)['lab'], copy.deepcopy(parse_connections(data)['lab'])):
            change.enabled, change.api_key = False, 'other'
            change.models['vendor/one']['supported_efforts'].append('max')
            change.models['three']['codex']['metadata']['nested'].clear()
            change.codex.models['vendor/one']['env']['ADDED'] = '1'
            change.codex.config['model_reasoning_effort'] = 'high'
        written = expected.to_dict()
        written['models'].clear()
        written['codex']['config'].clear()
        self.assertEqual(parse_connections(data)['lab'], expected)
        self.assertEqual(expected.codex.config, {'model_reasoning_effort': 'low'})
        self.assertIn('vendor/one', expected.models)

    def test_concurrent_usage_readers_share_the_first_parse(self):
        """A second provider can load the same settings while the first is still parsing them."""
        first, second = threading.Event(), threading.Event()
        parse, key = connections._parse_connections, connections._input_key
        other = layered_connections()

        def identify(data):
            if data is other:
                second.set()
            return key(data)

        def slow_parse(data):
            first.set()
            self.assertTrue(second.wait(5))
            return parse(data)

        with (patch.object(connections, '_input_key', side_effect=identify),
              patch.object(connections, '_parse_connections', side_effect=slow_parse) as calls,
              ThreadPoolExecutor(2) as pool):
            one = pool.submit(parse_connections, layered_connections())
            self.assertTrue(first.wait(5))
            two = pool.submit(parse_connections, other)
            a, b = one.result()['lab'], two.result()['lab']
        calls.assert_called_once()
        self.assertEqual(a, b)
        self.assertIsNot(a.models, b.models)

    def test_a_written_configuration_parses_to_the_same_connections(self):
        """The cache answers for the written form, so parsing it again must not give anything else."""
        parsed = parse_connections(layered_connections())
        written = {name: spec.to_dict() for name, spec in parsed.items()}
        connections._PARSED.clear()
        self.assertEqual(parse_connections(written), parsed)

    def test_a_refusal_is_repeated_for_the_same_input(self):
        """A failed parse must not leave anything that lets the next one through."""
        data = {'lab': {'api_key': 'k', 'codex': {'url': 'not a url'}}}
        with patch.object(connections, '_parse_connections', wraps=connections._parse_connections) as parse:
            for _ in range(2):
                with self.assertRaisesRegex(AgentBoxError, r'agents\.external_apis\.lab\.codex\.url'):
                    parse_connections(data)
        self.assertEqual(parse.call_count, 2)


class ExternalTomlRenderingTests(unittest.TestCase):
    def test_strings_render_as_toml_a_codex_override_can_carry(self):
        """JSON's escaping is not TOML's, and Codex parses -c values as TOML.

        json.dumps writes a non-BMP character as a surrogate pair, which TOML
        rejects, and leaves DEL literal when told not to escape non-ASCII,
        which a basic string forbids. Either one is a value Codex cannot read,
        so the launch dies before the CLI starts.
        """
        for value in ("🚀 node", "del\x7fhere", 'quo"te', "back\\slash", "tab\there", "nl\nhere"):
            with self.subTest(value=value):
                self.assertEqual(tomllib.loads("x=" + toml_string(value)), {"x": value})

    def test_text_toml_cannot_spell_is_refused_where_it_enters(self):
        """A lone surrogate has no TOML string, and no argv either.

        Only a JSON source can carry one into an option; refusing it with the
        field named beats writing invalid UTF-8 into the command Codex parses.
        """
        for options, named in (({"web_search": "\ud83d"}, r"Codex options\.web_search"),
                               ({"\ud83d": "live"}, r"Codex options\.'\\ud83d'")):
            with self.subTest(options=options), self.assertRaisesRegex(AgentBoxError, named):
                codex_options(options, "Codex options")


    def test_a_connection_string_utf8_cannot_carry_is_refused_where_it_enters(self):
        """A lone surrogate reaches argv and the environment, which encode UTF-8.

        Only a hand-written JSON escape produces one, so the connection is
        refused with the field named instead of failing at spawn.
        """
        for connection, field in (
            ({"api_key": "\ud83d"}, "agents.external_apis.x.api_key"),
            ({"codex": {"url": "https://api.example/\ud83d"}}, "agents.external_apis.x.codex.url"),
            ({"codex": {"env": {"API_TIMEOUT_MS": "\ud83d"}}},
             "agents.external_apis.x.codex.env.API_TIMEOUT_MS"),
            ({"codex": {"models": {"m\ud83d": {"display_name": "x"}}}},
             "agents.external_apis.x.codex.models"),
        ):
            with self.subTest(field=field), self.assertRaises(AgentBoxError) as raised:
                Config.from_dict({"agents": {"external_apis": {"x": connection}}})
            self.assertIn(field, str(raised.exception))
            self.assertIn("a lone surrogate has no UTF-8 form", str(raised.exception))


class ExternalConfigTests(unittest.TestCase):
    def test_agy_uses_an_explicit_gemini_endpoint_with_a_plain_model(self):
        """The route owns the credentials and version prefix and uses shared model defaults."""
        config = agy_config()
        self.assertFalse(validate_connections(config))
        draft = config.to_dict()
        lab = draft['agents']['external_apis']['lab']
        self.assertEqual(Config.from_dict(draft).agents.external_apis, config.agents.external_apis)
        for fields, message in (
            ({'url': 'https://api.example/gateway/v1beta/'}, 'versionless'),
            ({'default_model': 'actor/other'}, 'configured model'),
            ({'env': {'GEMINI_API_KEY': 'unexpected'}}, 'launcher-owned'),
            ({'env': {'GOOGLE_CLOUD_PROJECT': 'unexpected'}}, 'launcher-owned'),
            ({'env': {'PATH': '/unexpected'}}, 'leave env empty'),
            ({'api_format': 'openai-responses'}, r'external_apis\.lab\.agy'),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(AgentBoxError, message):
                Config.from_dict({'agents': {'external_apis': {'lab': {**lab, 'agy': lab['agy'] | fields}}}})
        self.assertIn('Versionless Gemini-compatible', config_menu.help_for(('agents', 'external_apis', 'lab', 'agy', 'url')))

    def test_agy_shares_the_catalog_and_checks_only_the_selected_model_effort(self):
        """Adding a Gemini endpoint preserves Codex discovery for sibling models."""
        draft = agy_config().to_dict()
        lab = draft['agents']['external_apis']['lab']
        lab['models']['codex-model'] = {'discovered': {'effort': 'minimal', 'supported_efforts': ['minimal', 'high']}}
        lab['codex'] = {'url': 'https://api.example/v1', 'default_model': 'codex-model'}
        draft['workflow']['worker']['models'] = [{'provider': 'agy', 'api_provider': 'lab', 'model': 'actor'}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            save_config(Config.from_dict(draft), path)
            config = load_config(path)
        self.assertEqual(validate_connections(config), [])
        connection = config.agents.external_apis['lab']
        self.assertEqual(connection.codex.models['codex-model']['effort'], 'minimal')
        self.assertIn('codex-model', connection.agy.models)
        self.assertEqual(external_launch.selected_model(config, 'lab', 'codex', []), 'codex-model')
        self.assertEqual(external_launch.selected_model(config, 'lab', 'agy', []), 'actor')

        candidate = config.workflow.worker.models[0]
        candidate['model'] = 'codex-model'
        self.assertEqual(config_menu.candidate_efforts(candidate, config.to_dict()), ('default', 'high'))
        self.assertRegex(validate_connections(config)[0], r'workflow\.worker\.models\.0.*Unsupported Antigravity external effort')
        args = ['--model', 'codex-model']
        with self.assertRaisesRegex(AgentBoxError, 'Unsupported Antigravity external effort'):
            external_launch.selected_model(config, 'lab', 'agy', args)
        candidate['effort'] = 'high'
        self.assertEqual(validate_connections(config), [])
        external_launch.check_model_effort(config, candidate)
        self.assertEqual(external_launch.selected_model(config, 'lab', 'agy', [*args, '--effort', 'high']), 'codex-model')

    def test_endpoint_and_model_settings_cannot_split_worker_locks_or_profile_roots(self):
        """Nested commands import integration paths before they restore the parent provider environment."""
        for provider in ("claude", "codex"):
            for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                         "XDG_RUNTIME_DIR", "HERDR_APP_HOME", "MINIMAX_DATA_DIR", "MAVIS_DATA_DIR", "MINIMAX_PROFILE"):
                settings = {provider: {"env": {name: "private-value"}}}
                for layer in (settings, {"models": {"small": settings}}):
                    with self.subTest(provider=provider, name=name, layer=next(iter(layer))):
                        with self.assertRaisesRegex(AgentBoxError, "launcher-owned") as caught:
                            Config.from_dict({"agents": {"external_apis": {"fixture": layer}}})
                        self.assertNotIn("private-value", str(caught.exception))

    def test_named_connections_cannot_reintroduce_cleared_session_markers(self):
        """A named API environment must preserve the launched CLI's workflow identity."""
        for provider in ("claude", "codex", "mcode", "agy"):
            for name in sorted(SESSION_ENV):
                settings = {provider: {"env": {name: "private-value"}}}
                endpoint_error = "leave env empty" if provider == "mcode" else "launcher-owned"
                model_error = "invalid model settings" if provider in ("mcode", "agy") else "launcher-owned"
                for layer, error in ((settings, endpoint_error), ({"models": {"small": settings}}, model_error)):
                    with self.subTest(provider=provider, name=name, layer=next(iter(layer))), \
                            self.assertRaisesRegex(AgentBoxError, error) as caught:
                        Config.from_dict({"agents": {"external_apis": {"fixture": layer}}})
                    self.assertNotIn("private-value", str(caught.exception))

    def test_named_codex_settings_cannot_replace_the_shell_environment_after_launch(self):
        """Either dropping or replacing the coordinator's state root can select a different lock."""
        for policy in ({"set": {"XDG_DATA_HOME": "private-value"}}, {"inherit": "none"}, {"exclude": ["XDG_*"]}):
            api = {"codex": {"config": {"shell_environment_policy": policy}}}
            with self.assertRaisesRegex(AgentBoxError, "shell_environment_policy") as caught:
                Config.from_dict({"agents": {"external_apis": {"fixture": api}}})
            self.assertNotIn("private-value", str(caught.exception))

    def test_model_picker_help_explains_minimax_only_discovery(self):
        """The shared catalog is also available without a Codex or Claude URL."""
        prefix = ("agents", "external_apis", "fixture")
        help_text = config_menu.help_for((*prefix, "models"))
        self.assertLess(help_text.index("Codex"), help_text.index("Claude"))
        self.assertLess(help_text.index("Claude"), help_text.index("MiniMax"))
        self.assertIn("API format", config_menu.help_for((*prefix, "mcode", "url")))

    def test_a_named_key_must_fit_the_environment_before_any_role_runs(self):
        """A JSON escape must neither break process creation nor expose the key in the error."""
        for provider in ("mcode", "codex", "claude", "agy"):
            api = {"enabled": True, "api_key": "synthetic\0key", provider: {"url": "https://example.org"}}
            with self.subTest(provider=provider):
                with self.assertRaisesRegex(AgentBoxError, r"fixture\.api_key") as caught:
                    Config.from_dict({"agents": {"external_apis": {"fixture": api}}})
                self.assertNotIn("synthetic", str(caught.exception))

    def test_unified_picker_pins_api_with_duplicate_model_ids_and_resets_both(self):
        """A project model must not silently move to another API after global changes."""
        import curses
        config = external_config()
        model = menu_tests.BUNDLED_MODELS['codex'][0]
        provider = config.agents.external_apis['deepseek']
        provider.models = {model: provider.models['external-small']}
        path = ('workflow', 'scout', 'models')
        prefix = []
        for index, part in enumerate(path):
            prefix += [*menu_tests.select(part, path[:index]), *(['\n'] if index < len(path) - 1 else [])]
        save = ['\x1b'] * 2 + [curses.KEY_END, curses.KEY_UP, '\n']
        for cli_name, effort in (('codex', 'medium'), ('freehand', 'default')):
            label = f'[{cli_name}@deepseek: {model}]'
            keys = [*prefix, '\n', '\n', *label, '\n', '\x1b', *save]
            edited, screen = menu_tests.ConfigMenuTests().edit(config, keys, project={})
            self.assertEqual(edited.project['workflow']['scout']['models'],
                             [dict(provider=cli_name, model=model, effort=effort, speed='inherit', api_provider='deepseek')])
            self.assertIn(model + ' [codex]', screen.drawn)
            self.assertIn(model + ' ' + label, screen.drawn)
            # The ChatGPT plan route keeps its own manual row beside the connection's.
            self.assertIn('Enter a custom model ID... [freehand]', screen.drawn)
        reset, _ = menu_tests.ConfigMenuTests().edit(config, [*prefix, 'r', *save], project=edited.project)
        self.assertEqual(reset.project, {})
        copied, _ = menu_tests.ConfigMenuTests().edit(config, [*prefix, 'g', *save], project=edited.project)
        self.assertEqual(copied.project['workflow']['scout']['models'], [])
        cancelled, _ = menu_tests.ConfigMenuTests().edit(config, [*prefix, '\n', '\n', '\x1b', '\x1b', *save], project={})
        self.assertEqual(cancelled.project, {})

    def test_global_key_roundtrip_is_private_and_never_printed(self):
        """Stored API keys need the same protected file boundary as tracker tokens."""
        config = external_config()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'config.json'
            save_config(config, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            loaded = load_config(path)
            self.assertEqual(loaded.agents.external_apis, config.agents.external_apis)
        with patch.object(cli, 'effective_config', return_value=config), contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_show()
        self.assertNotIn('private-api-key', output.getvalue())
        self.assertIn('https://api.example/anthropic', output.getvalue())
        self.assertTrue(config_menu.secret(('agents', 'external_apis', 'deepseek', 'api_key')))
        self.assertFalse(Config.from_dict({'agents': {'external_apis': {'new': {}}}}).agents.external_apis['new'].enabled)
        self.assertFalse(validate_connections(config))

    def test_a_malformed_candidate_api_name_is_a_validation_error_not_a_crash(self):
        """The menu and config set run both validators; a list-valued name must reach the schema error."""
        config = external_config()
        for provider in ('codex', 'agy'):
            with self.subTest(provider=provider):
                config.workflow.scout.models = [dict(provider=provider, model='m', effort='medium',
                                                      speed='inherit', api_provider=[])]
                self.assertIn('workflow.scout.models.0: invalid API provider name', config_menu.validate(config))

    def test_invalid_connections_fail_without_echoing_values(self):
        """An invalid URL must not expose embedded credentials in diagnostics."""
        bad = [[], {'bad secret': {}}, {'valid': {'enabled': 'private-api-key'}},
               {'valid': {'api_key': ['private-api-key']}},
               {'valid': {'codex': {'url': 'https://private-api-key@host'}}},
               {'valid': {'codex': {'url': 'https://host?token=private-api-key'}}},
               {'valid': {'claude': {'models': 'private-api-key'}}}]
        for data in bad:
            with self.subTest(data_type=type(data).__name__):
                with self.assertRaises(AgentBoxError) as raised:
                    Config.from_dict({'agents': {'external_apis': data}})
                self.assertNotIn('private-api-key', str(raised.exception))
        config = external_config()
        config.agents.external_apis['deepseek'].api_key = ''
        self.assertTrue(validate_connections(config))
        config.agents.external_apis['deepseek'].enabled = False
        self.assertFalse(validate_connections(config))

    def test_project_routes_reference_global_connections_without_owning_secrets(self):
        """A repository may select an API, but cannot redefine where its key goes."""
        value = {'workflow': {'worker': {'tiers': {'1': [
            {'provider': 'codex', 'api_provider': 'deepseek', 'model': 'external-small'}]}}}}
        project_config.validate(value, Path('.agent-box.json'))
        loaded = Config.from_dict(project_config.merge(external_config().to_dict(), value))
        self.assertEqual(loaded.workflow.worker.tiers['1'][0]['api_provider'], 'deepseek')
        for invalid in ({'provider': 'codex', 'model': 'm', 'api_key': 'private-api-key'},
                        {'provider': 'codex', 'model': 1}, 'codex:m'):
            with self.subTest(invalid=invalid), self.assertRaises(AgentBoxError) as raised:
                project_config.validate({'workflow': {'scout': {'models': [invalid]}}}, Path('.agent-box.json'))
            self.assertNotIn('private-api-key', str(raised.exception))
        with self.assertRaisesRegex(AgentBoxError, 'PROJECT_CREDENTIALS_FORBIDDEN') as raised:
            project_config.validate({'agents': {'external_apis': {'x': {'api_key': 'private-api-key'}}}}, Path('.agent-box.json'))
        self.assertNotIn('private-api-key', str(raised.exception))

    def test_endpoint_syntax_rejects_ambiguous_authorities_and_keeps_local_urls(self):
        """Client URL parsers must not reinterpret a saved authority or userinfo."""
        for url in [r'https://host\evil', 'https://@host', 'https://%20',
                    'https://host?', 'https://host#', 'https://host\x7f', 'https://<host>']:
            with self.subTest(url=url), self.assertRaises(AgentBoxError):
                Config.from_dict({'agents': {'external_apis': {'x': {'codex': {'url': url}}}}})
        for url in ['http://localhost:8000/v1', 'http://127.0.0.1:9',
                    'http://[::1]:8000/v1', 'https://api.example/a%20b']:
            config = Config.from_dict({'agents': {'external_apis': {'x': {'codex': {'url': url}}}}})
            self.assertEqual(config.agents.external_apis['x'].codex.url, url)

    def test_menu_creation_and_deletion_are_draft_only(self):
        """Adding/deleting a connection must respect cancel and confirmation."""
        import curses
        start = [*menu_tests.select('agents'), '\n', *menu_tests.select('external_apis', ('agents',)), '\n']
        add = [*start, '\n', *'new-api', '\n', '\x1b', '\x1b', '\x1b']
        edited, _ = menu_tests.ConfigMenuTests().edit(Config(), [*add, curses.KEY_END, curses.KEY_UP, '\n'])
        self.assertIn('new-api', edited.config.agents.external_apis)
        self.assertFalse(edited.config.agents.external_apis['new-api'].enabled)
        cancelled, _ = menu_tests.ConfigMenuTests().edit(Config(), [*add, '\x1b'])
        self.assertIsNone(cancelled)
        delete = [*start, '\n', curses.KEY_END, '\n', curses.KEY_DOWN, '\n', '\x1b', '\x1b',
                  curses.KEY_END, curses.KEY_UP, '\n']
        config = external_config()
        edited, screen = menu_tests.ConfigMenuTests().edit(config, delete)
        self.assertEqual(edited.config.agents.external_apis, {})
        self.assertIn('deepseek', config.agents.external_apis)
        self.assertNotIn('private-api-key', '\n'.join(screen.drawn))

    def test_all_candidate_lists_select_external_models_and_preserve_other_roles(self):
        """External suggestions reach every role list and change only the list being edited."""
        import curses
        paths = [('workflow', 'scout', 'models'), ('workflow', 'worker', 'tiers', '2'),
                 ('workflow', 'review', 'models'), ('workflow', 'review', 'tiers', '1')]
        for path in paths:
            with self.subTest(path=path):
                config = external_config()
                keys = []
                for index, part in enumerate(path):
                    keys += [*(menu_tests.select(part, path[:index]) if index < 3 else [curses.KEY_HOME, *[curses.KEY_DOWN] * (int(part) - 1)]), '\n']
                keys += ['\n', curses.KEY_END, '\n', '\x1b']
                keys += ['\x1b'] * (len(path) - 1) + [curses.KEY_END, curses.KEY_UP, '\n']
                edited, screen = menu_tests.ConfigMenuTests().edit(config, keys)
                value = edited.config.to_dict()
                for part in path:
                    value = value[part]
                # The last suggestion is the connection's Freehand route, which leaves effort to Freehand.
                self.assertEqual(value, [{'provider': 'freehand', 'model': 'external-large', 'effort': 'default',
                                          'speed': 'inherit', 'api_provider': 'deepseek'}])
                self.assertEqual(len(edited.config.workflow.candidates()), 1)
                self.assertNotIn('private-api-key', '\n'.join(screen.drawn))

    def test_empty_or_deleted_provider_still_allows_manual_model_entry(self):
        """An absent catalog must open on manual entry for the candidate's own API rather than lose it."""
        import curses
        path = ('workflow', 'worker', 'models')
        for deleted in (False, True):
            config = external_config()
            config.agents.external_apis['deepseek'].codex.models = {}
            if deleted:
                del config.agents.external_apis['deepseek']
            config.workflow.worker.models = [{'provider': 'codex', 'model': 'old', 'effort': 'medium', 'speed': 'inherit',
                                              'api_provider': 'deepseek'}]
            keys = []
            for index, part in enumerate(path):
                keys += [*menu_tests.select(part, path[:index]), '\n']
            row = 0 if deleted else len(AGENT_PROVIDERS)
            keys += ['\n', '\n', curses.KEY_HOME, *[curses.KEY_DOWN] * row, '\n', '\x15', *'manual-model', '\n', '\x1b']
            keys += ['\x1b'] * 2 + [curses.KEY_END, curses.KEY_UP, '\n']
            with self.subTest(deleted=deleted):
                edited, _ = menu_tests.ConfigMenuTests().edit(config, keys)
                self.assertEqual(edited.config.workflow.worker.models[0]['model'], 'manual-model')
                self.assertEqual(edited.config.workflow.worker.models[0]['api_provider'], 'deepseek')

    def test_reset_clears_only_the_selected_external_key_in_the_draft(self):
        """Dynamic fields need real defaults, just like fixed connection fields."""
        import curses
        config = external_config()
        config.agents.external_apis['deepseek'].enabled = False
        keys = [*menu_tests.select('agents'), '\n', *menu_tests.select('external_apis', ('agents',)), '\n', '\n', curses.KEY_DOWN, 'R',
                '\x1b', '\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        edited, _ = menu_tests.ConfigMenuTests().edit(config, keys)
        self.assertEqual(edited.config.agents.external_apis['deepseek'].api_key, '')
        self.assertEqual(config.agents.external_apis['deepseek'].api_key, 'private-api-key')


class ExternalModelWarningTests(unittest.TestCase):
    def test_unlisted_workflow_model_warns_without_rejecting_or_disclosing_credentials(self):
        """A typo can work at the API yet silently lose the catalog's context and tool settings."""
        from agent_box.config import model_entry
        from agent_box.external_config import model_warnings
        from agent_box import external_launch
        config = external_config()
        config.workflow.review.models = [model_entry({'provider': 'codex', 'api_provider': 'deepseek',
                                                       'model': 'manual-model'})]
        warnings = model_warnings(config)
        self.assertEqual(len(warnings), 1)
        self.assertIn('workflow.review.models.0', warnings[0])
        self.assertIn('codex@deepseek:manual-model', warnings[0])
        self.assertIn('generic defaults', warnings[0])
        self.assertNotIn('private-api-key', warnings[0])
        self.assertEqual(validate_connections(config), [])
        with tempfile.TemporaryDirectory() as tmp:
            external_launch.prepare(['codex', '--model', 'manual-model'], 'deepseek', 'codex', config, tmp, {})
        with patch.object(cli, 'effective_config', return_value=config), \
             patch.object(cli, 'effective_config_source', return_value={'kind': 'host', 'path': '/config'}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            cli.config_show()
        self.assertIn(warnings[0], err.getvalue())
        config.workflow.review.models[0]['model'] = 'external-small'
        self.assertEqual(model_warnings(config), [])

    def test_tier_and_session_candidates_are_diagnosed_and_claude_suffix_matches_catalog(self):
        """Inactive tier lists are still editable configuration; a valid Claude context suffix is not a typo."""
        from agent_box.config import model_entry
        from agent_box.external_config import model_warnings
        config = external_config()
        candidate = model_entry({'provider': 'claude', 'api_provider': 'deepseek', 'model': 'external-small'})
        candidate['model'] += '[1m]'
        config.workflow.scout.models = [candidate]
        self.assertEqual(model_warnings(config), [])
        config.workflow.review.tiers['2'] = [{**candidate, 'model': 'missing'}]
        config.workflow.pins = {'worker': [{**candidate, 'model': 'also-missing'}]}
        warnings = model_warnings(config)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any('workflow.review.tiers.2.0' in line for line in warnings))
        self.assertTrue(any('--worker.0' in line for line in warnings))
