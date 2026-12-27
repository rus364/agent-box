"""External invocations must preserve the parent API and Remote Control session."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import ANY, patch, Mock

from agent_box import agy, agy_bridge, cli as cli_module, external_launch as ext, paths, runtime, provider_runner
from agent_box.config import AGENT_PROXY_ACTIVE, AgentProxyConfig, Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace
from test_external_config import agy_config, external_config
from test_runtime import IsolatedRuntimeTest
from workflow_fixtures import codex_reply


class ExternalProcessTests(unittest.TestCase):
    def test_codex_and_claude_keep_their_google_environment_on_shared_connections(self):
        """Endpoint and model settings apply to their own CLI and cannot affect nested Antigravity billing."""
        original = {'GOOGLE_CLOUD_PROJECT': 'shell-project', 'GEMINI_API_KEY': 'built-in-key',
                    'GOOGLE_APPLICATION_CREDENTIALS': '/shell/account.json', 'GOOGLE_CLOUD_QUOTA_PROJECT': 'shell-quota'}
        for cli in ('codex', 'claude'):
            with self.subTest(cli=cli), tempfile.TemporaryDirectory() as temp:
                draft = agy_config().to_dict()
                lab = draft['agents']['external_apis']['lab']
                lab[cli].update(url='https://api.example/v1',
                                env={'GOOGLE_APPLICATION_CREDENTIALS': '/endpoint/account.json',
                                     'GOOGLE_CLOUD_PROJECT': 'endpoint-project', 'GOOGLE_CLOUD_LOCATION': 'global'})
                lab['models']['actor'][cli]['env'] = {'GOOGLE_CLOUD_PROJECT': 'model-project',
                                                     'GOOGLE_GENAI_USE_VERTEXAI': 'true'}
                config = Config.from_dict(draft)
                command, env = ext.prepare([cli], 'lab', cli, config, temp, original)
                expected = {'GOOGLE_CLOUD_PROJECT': 'model-project', 'GOOGLE_CLOUD_LOCATION': 'global',
                            'GOOGLE_GENAI_USE_VERTEXAI': 'true', 'GOOGLE_APPLICATION_CREDENTIALS': '/endpoint/account.json'}
                self.assertEqual({key: env[key] for key in expected}, expected)
                self.assertEqual(env['GOOGLE_CLOUD_QUOTA_PROJECT'], original['GOOGLE_CLOUD_QUOTA_PROJECT'])
                self.assertEqual(env[agy.API_KEY_ENV], original[agy.API_KEY_ENV])
                if cli == 'claude':
                    settings = json.loads(Path(command[command.index('--settings') + 1]).read_text())['env']
                    self.assertEqual({key: settings[key] for key in expected}, expected)
                self.assertEqual(ext.builtin_environment(env), original)

                nested = Path(temp) / 'nested'
                nested.mkdir()
                _, agy_env = ext.prepare(['agy'], 'lab', 'agy', config, nested, env)
                self.assertTrue(expected.keys().isdisjoint(agy_env))
                self.assertNotIn('GOOGLE_CLOUD_QUOTA_PROJECT', agy_env)
                self.assertEqual(agy_env[agy.API_KEY_ENV], 'private-agy-key')
                self.assertEqual(agy_env[agy.API_URL_ENV], 'https://api.example/gateway')
                self.assertEqual(ext.builtin_environment(agy_env), original)

    def test_agy_external_settings_and_environment_stay_bound_through_the_browser_bridge(self):
        """Both launchers preserve the browser wrapper while the CLI receives its own endpoint and alias."""
        original = {'GEMINI_API_KEY': 'built-in-gemini-key', 'GOOGLE_API_KEY': 'other-key',
                    'GOOGLE_GENAI_USE_VERTEXAI': 'true', 'GOOGLE_GEMINI_BASE_URL': 'https://other.invalid',
                    'ANTHROPIC_API_KEY': 'anthropic-key'}
        for container in (False, True):
            with self.subTest(container=container), tempfile.TemporaryDirectory() as temp:
                config = agy_config()
                raw = ['agy', '-model=alternate', '-effort', 'max', '--output-format', 'json', '-p', 'login']
                wrapped = agy_bridge.command(raw, {'fixture': ['browser']}, container=container)
                command, env = ext.prepare(wrapped, 'lab', 'agy', config, temp, original)
                prefix, native = agy_bridge.split_command(command)
                self.assertEqual(prefix, agy_bridge.split_command(wrapped)[0])
                self.assertEqual(native[3:], ['--model', agy.EXTERNAL_MODEL, '--effort', 'max',
                                              '--output-format=json', '--print=login'])
                settings = Path(native[2])
                self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(settings.read_text()), agy.external_settings('alternate'))
                self.assertEqual(env['GOOGLE_GEMINI_BASE_URL'], 'https://api.example/gateway')
                self.assertEqual(env['GEMINI_API_KEY'], 'private-agy-key')
                self.assertFalse((set(original) - {'GEMINI_API_KEY', 'GOOGLE_GEMINI_BASE_URL'}) & env.keys())
                self.assertNotIn('private-agy-key', str(command) + settings.read_text())
                self.assertEqual(ext.builtin_environment(env), original)
                other, second_env = ext.prepare(['codex', 'exec'], 'deepseek', 'codex', external_config(),
                                                temp, env)
                self.assertEqual({key: second_env[key] for key in original if key != 'ANTHROPIC_API_KEY'},
                                 {key: value for key, value in original.items() if key != 'ANTHROPIC_API_KEY'})
                self.assertNotIn('private-agy-key', str(other) + str(second_env))
                self.assertEqual(ext.builtin_environment(second_env), original)

    def test_agy_snapshot_shares_one_private_settings_file_with_named_billing(self):
        """Native permission rules must survive API selection without copying other profile fields or keys."""
        config = agy_config()
        config.agents.agy.workflow_permissions = True
        with tempfile.TemporaryDirectory() as temp, patch.object(paths, 'CONTAINER_AGY_ROOT', Path(temp) / 'profile'):
            native = {'allow': ['command(git status)'], 'ask': ['command(git add)'], 'deny': ['read_file(/secret)']}
            profile = paths.agy_settings_path()
            profile.parent.mkdir(parents=True)
            profile.write_text(json.dumps({'permissions': native, 'modelProvider': 'other', 'token': 'personal'}))
            before = profile.read_bytes()
            snapshot = Path(temp) / 'policy/sessions' / ('1' * 32) / 'config.json'
            snapshot.parent.mkdir(parents=True)
            snapshot.write_text('{"token":"private-agy-key"}')
            for model, role in ((None, ''), ('actor', ''), (None, 'worker')):
                with self.subTest(model=model, role=role):
                    source = {'AGENT_BOX_RUNTIME_CONFIG': str(snapshot), 'AGENT_BOX_MANAGED_ROLE': role}
                    command, env = ext.prepare(['agy', '--print', 'prompt'], 'lab', 'agy', config, temp, source, model=model)
                    self.assertEqual(command.count('--settings'), 1)
                    overlay = Path(command[command.index('--settings') + 1])
                    expected = agy.external_settings('actor')
                    if not model and not role:
                        expected['permissions'] = {**native, 'allow': [*native['allow'], f'read_file({snapshot})']}
                    self.assertEqual(json.loads(overlay.read_text()), expected)
                    self.assertEqual(overlay.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(env[agy.API_KEY_ENV], 'private-agy-key')
                    self.assertNotIn('private-agy-key', str(command) + overlay.read_text())
                    self.assertEqual(profile.read_bytes(), before)

    def test_managed_agy_does_not_import_session_reads_into_the_private_profile(self):
        """Managed scouts use their assigned tools even when their coordinator enabled both integrations."""
        from agent_box import agy_launch

        config = agy_config()
        config.agents.agy.workflow_permissions = config.agents.funes = True
        route = dict(provider='agy', model='actor', api_provider='lab', effort='default')
        with tempfile.TemporaryDirectory() as temp:
            private = Path(temp)
            snapshot = private / 'config.json'
            snapshot.write_text('{}')
            with (patch.object(agy_launch, 'role_environment', return_value=('agy', {}, private)),
                  patch('agent_box.role_tools.server', return_value=({'type': 'stdio'}, None))):
                command, *_ = agy_launch.managed(route, 'scout', config, private,
                                                {'AGENT_BOX_RUNTIME_CONFIG': str(snapshot)}, private, (), redactions=set())
            profile = paths.agy_settings_path(private / paths.CONTAINER_AGY_ROOT.name)
            self.assertEqual(json.loads(profile.read_text())['permissions']['allow'], ['mcp(scope/*)'])
            self.assertNotIn('--settings', command)

    def test_agy_named_launch_refuses_settings_switches_services_and_duplicate_flags(self):
        """A named launch cannot change its billing source, reuse a session or inject a model path."""
        config = agy_config()
        for args in (['-settings=other.json'], ['--remote-agent=x'], ['-remote-agent=x'], ['-resume', 'id'],
                     ['login'], ['logout'], ['models'], ['acp'], ['hello'], ['--project', 'project'],
                     ['--'], ['--', 'login'], ['--', '-settings=elsewhere'],
                     ['-p', '--help'], ['-p', '-h'], ['-p', '--version'],
                     ['-p'], ['--print='], ['-p', 'hello', 'models'], ['-p', 'hello', '--', 'login'],
                     ['-p', '--', '-settings=elsewhere'], ['--print', '--output-format', 'json', 'hello'],
                     ['--print=hello', '--settings=elsewhere'], ['-p', 'hello', '--print=other'],
                     ['models', '--prompt'], ['--json', 'models'], ['--prompt=false', 'models'],
                     ['--model', 'first', '-model=second'], ['-effort=low', '--effort=high'], ['--effort', 'none'],
                     ['--model', 'https://other.example/actor'], ['--model', '../actor'], ['--model=']):
            with self.subTest(args=args), self.assertRaises(AgentBoxError):
                ext.selected_model(config, 'lab', 'agy', args)
        with self.assertRaisesRegex(AgentBoxError, 'missing or disabled'):
            ext.selected_model(config, 'missing', 'agy', [])

    def test_agy_named_launch_treats_command_names_as_print_prompts(self):
        """An explicit prompt reaches the configured gateway even if it names a native command."""
        config = agy_config()
        with tempfile.TemporaryDirectory() as temp:
            for args, expected in (
                (['--output-format', 'stream-json', '--prompt', 'models'],
                 ['--output-format=stream-json', '--print=models']),
                (['-p', 'login'], ['--print=login']),
                (['--print=logout', '--output-format', 'json'], ['--print=logout', '--output-format=json']),
                (['-print', '  text\nwith=spacing  '], ['--print=  text\nwith=spacing  ']),
                (['--print=--help'], ['--print=--help']),
                (['-p', '--'], ['--print=--']),
            ):
                with self.subTest(args=args):
                    self.assertEqual(ext.selected_model(config, 'lab', 'agy', args), 'actor')
                    command, env = ext.prepare(['agy', *args], 'lab', 'agy', config, temp, {})
                    self.assertEqual(command[-len(expected):], expected)
                    self.assertEqual(env[agy.API_KEY_ENV], 'private-agy-key')
                    self.assertEqual(env[agy.API_URL_ENV], 'https://api.example/gateway')

    def test_box_helpers_ignore_workspace_python_configuration(self):
        """Named credentials and session control must use the image interpreter."""
        for agent in ("claude", "codex", "mcode", "agy"):
            cmd = runtime.external_command([agent], agent, "fixture", container=True)
            self.assertEqual(cmd[:cmd.index("_external")],
                             ["/usr/bin/python3", "-I", "-S", str(runtime.CONTAINER_LAUNCHER)])

    def test_external_provider_does_not_inherit_native_desktop_identity_hooks(self):
        """An external child must not bind a native account through its configured hooks."""
        from agent_box.herdr import IDENTITY_ENV
        inherited = {key: 'native-pane-only' for key in IDENTITY_ENV}
        for agent in ('codex', 'claude'):
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as temp:
                _, env = ext.prepare([agent], 'deepseek', agent, external_config(), temp, inherited)
                self.assertTrue(IDENTITY_ENV.isdisjoint(env))

    def test_external_codex_daemon_probe_uses_the_provider_executable_after_path_override(self):
        """The provider's PATH may pick an older binary than the caller's PATH."""
        config = external_config()
        endpoint = config.agents.external_apis["deepseek"].codex
        for supports in (False, True):
            with self.subTest(supports=supports), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                before, after = root / "before", root / "after"
                for directory in (before, after):
                    directory.mkdir()
                probe = before / "codex"
                probe.write_text("#!/bin/sh\nprintf '  --no-daemon\\n'\n")
                probe.chmod(0o700)
                launched = root / "args.json"
                provider = after / "codex"
                provider.write_text(
                    "#!/usr/bin/python3\nimport json, sys\nfrom pathlib import Path\n"
                    f"if sys.argv[1:] == ['--help']: print({'  --no-daemon' if supports else 'Usage: codex'!r})\n"
                    f"else: Path({str(launched)!r}).write_text(json.dumps(sys.argv[1:]))\n")
                provider.chmod(0o700)
                endpoint.env["PATH"] = str(after)
                command = runtime.external_command(["codex"], "codex", "deepseek", container=True, codex_no_daemon=True)
                with (patch("agent_box.config.effective_config", return_value=config),
                      patch.dict(os.environ, {"PATH": str(before)})):
                    self.assertEqual(ext.main(command[command.index("_external") + 1:]), 0)
                self.assertEqual("--no-daemon" in json.loads(launched.read_bytes()), supports)

    def test_shared_proxy_takes_precedence_over_external_model_and_endpoint_env(self):
        """An external provider cannot split the shared uppercase and lowercase settings."""
        proxy = AgentProxyConfig(True, 'http://proxy.example:8082').environment()
        config = external_config()
        for agent in ('claude', 'codex'):
            endpoint = getattr(config.agents.external_apis['deepseek'], agent)
            endpoint.env['HTTPS_PROXY'] = 'http://provider.example'
            endpoint.models['external-small']['env'] = {'no_proxy': '*', 'KEEP_ME': 'value'}
            for preserve in (True, False):
                with self.subTest(agent=agent, preserve=preserve), tempfile.TemporaryDirectory() as temp:
                    inherited = {**proxy, AGENT_PROXY_ACTIVE: '1' if preserve else '0'}
                    command, env = ext.prepare([agent], 'deepseek', agent, config, temp, inherited)
                    self.assertEqual(env['KEEP_ME'], 'value')
                    self.assertEqual(env['HTTPS_PROXY'], proxy['HTTPS_PROXY'] if preserve else 'http://provider.example')
                    self.assertEqual(env['no_proxy'], proxy['no_proxy'] if preserve else '*')
                    if agent == 'claude':
                        settings = json.loads(Path(command[command.index('--settings') + 1]).read_text())
                        self.assertEqual('HTTPS_PROXY' in settings['env'], not preserve)

    def test_exec_config_flags_share_one_scope_without_consuming_option_values_or_prompt(self):
        """Exec-level -c must not discard API/auth/catalog overrides in the installed CLI."""
        args = ['-c', 'web_search="cached"', 'exec', '--ignore-user-config',
                '--config=web_search="live"', '-cmodel_reasoning_effort="max"',
                '--output-schema', '-c-literal-path', '--', '-c', 'literal-prompt']
        with tempfile.TemporaryDirectory() as temp:
            command, _ = ext.prepare(['codex', *args], 'deepseek', 'codex', external_config(), temp, {})
        boundary = command.index('exec')
        self.assertEqual(command[boundary:], ['exec', '--ignore-user-config', '--output-schema',
                                             '-c-literal-path', '--', '-c', 'literal-prompt'])
        options = {}
        for index, arg in enumerate(command[:boundary]):
            if arg == '-c':
                options.update(tomllib.loads(command[index + 1]))
        self.assertEqual(options['model_provider'], 'agent_box_external')
        self.assertEqual(options['cli_auth_credentials_store'], 'ephemeral')
        self.assertIn('model_catalog_json', options)
        self.assertEqual(options['web_search'], 'live')
        self.assertEqual(options['model_reasoning_effort'], 'max')

    def test_search_defaults_and_native_session_options_reach_codex_without_cli_overrides(self):
        """A later CLI override must not mask missing defaults or dropped native settings."""
        for search in (None, 'live', 'cached'):
            with self.subTest(search=search), tempfile.TemporaryDirectory() as temp:
                raw = external_config().to_dict()
                endpoint = raw['agents']['external_apis']['deepseek']['codex']
                if search:
                    endpoint['config'] = {'web_search': search, 'model_context_window': 64000,
                                          'model_auto_compact_token_limit': 48000}
                command, _ = ext.prepare(['codex'], 'deepseek', 'codex', Config.from_dict(raw), temp, {})
                options = {}
                for index, arg in enumerate(command[:-1]):
                    if arg == '-c':
                        options.update(tomllib.loads(command[index + 1]))
                self.assertEqual(options['web_search'], search or 'disabled')
                if search:
                    self.assertEqual(options['model_context_window'], 64000)
                    self.assertEqual(options['model_auto_compact_token_limit'], 48000)

    def test_prepare_renders_option_keys_and_values_codex_can_parse(self):
        """A generated -c Codex cannot parse is a launch that never starts.

        Option keys and values reach Codex as TOML text; an astral character in
        a key used to be escaped as a UTF-16 surrogate pair and DEL was left
        literal, both of which TOML rejects -- while the configuration carrying
        them passes validation.
        """
        raw = external_config().to_dict()
        endpoint = raw['agents']['external_apis']['deepseek']['codex']
        endpoint['config'] = {'🚀': 'del\x7fhere', 'web_search': 'live'}
        with tempfile.TemporaryDirectory() as temp:
            command, _ = ext.prepare(['codex'], 'deepseek', 'codex', Config.from_dict(raw), temp, {})
        options = {}
        for index, arg in enumerate(command[:-1]):
            if arg == '-c':
                options.update(tomllib.loads(command[index + 1]))
        self.assertEqual(options['🚀'], 'del\x7fhere')

    def test_native_options_preserve_auth_and_keep_header_values_out_of_argv(self):
        """Native search/transport settings must work without touching subscription auth."""
        raw = external_config().to_dict()
        endpoint = raw['agents']['external_apis']['deepseek']['codex']
        endpoint['provider_options'] = {'query_params': {'api-version': 'test'},
                                        'http_headers': {'X-Tenant': 'private-header'},
                                        'stream_idle_timeout_ms': 12345}
        endpoint['config'] = {'web_search': 'live', 'model_reasoning_effort': 'high'}
        config = Config.from_dict(raw)
        for suffix in ([], ['exec', '--json']):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp:
                command, env = ext.prepare(['codex', *suffix, '-c', 'web_search="disabled"'],
                                           'deepseek', 'codex', config, temp, {})
                options = {}
                for index, arg in enumerate(command[:-1]):
                    if arg == '-c':
                        options.update(tomllib.loads(command[index + 1]))
                self.assertEqual(options['web_search'], 'disabled')
                self.assertEqual(options['cli_auth_credentials_store'], 'ephemeral')
                self.assertNotIn('forced_login_method', options)
                provider = options['model_providers']['agent_box_external']
                self.assertEqual(provider['query_params'], {'api-version': 'test'})
                self.assertEqual(provider['stream_idle_timeout_ms'], 12345)
                self.assertEqual(env[provider['env_http_headers']['X-Tenant']], 'private-header')
                self.assertNotIn('private-header', str(command))
                self.assertEqual(ext.builtin_environment(env), {})

    def test_native_options_cannot_replace_auth_or_restore_persistent_credentials(self):
        """Pass-through flexibility must not reintroduce logout or change the selected API."""
        for field, value in [('config', {'cli_auth_credentials_store': 'file'}),
                             ('config', {'model_provider': 'openai'}),
                             ('provider_options', {'base_url': 'https://other.invalid'}),
                             ('provider_options', {'requires_openai_auth': True}),
                             ('provider_options', {'http_headers': {'Authorization': 'secret'}}),
                             ('config', {'web_search': None})]:
            with self.subTest(field=field, value=value), self.assertRaises(AgentBoxError):
                raw = external_config().to_dict()
                raw['agents']['external_apis']['deepseek']['codex'][field] = value
                Config.from_dict(raw)
        with self.assertRaises(AgentBoxError):
            ext.selected_model(external_config(), 'deepseek', 'codex',
                               ['-c', 'cli_auth_credentials_store="file"'])

    def test_native_effort_default_still_obeys_declared_model_support(self):
        """A native config default must not bypass the model's supported effort list."""
        raw = external_config().to_dict()
        provider = raw['agents']['external_apis']['deepseek']
        provider['codex']['config'] = {'model_reasoning_effort': 'high'}
        provider['models']['external-small']['supported_efforts'] = ['low']
        with self.assertRaisesRegex(AgentBoxError, 'default effort is not supported'):
            Config.from_dict(raw)
        provider['models']['external-small']['effort'] = 'low'
        config = Config.from_dict(raw)
        with tempfile.TemporaryDirectory() as temp:
            command, _ = ext.prepare(['codex'], 'deepseek', 'codex', config, temp, {})
        efforts = [arg for arg in command if arg.startswith('model_reasoning_effort=')]
        self.assertEqual(efforts[-1], 'model_reasoning_effort="low"')

    def test_cli_leaves_an_omitted_cli_to_the_default_agent_in_both_modes(self):
        """`ext NAME` without claude/codex follows the same default agent as a plain launch."""
        for argv, agent, rest in ((['--host', 'ext', 'deepseek', 'claude', '--model', 'x'], 'claude', ['--model', 'x']),
                                  (['--host', 'ext', 'deepseek', '--model', 'x'], None, ['--model', 'x'])):
            with self.subTest(argv=argv), patch.object(cli_module.sys, 'argv', ['agent-box', *argv]), \
                 patch.object(runtime, 'host_main', return_value=0) as host, self.assertRaises(SystemExit):
                cli_module.main()
            self.assertEqual(host.call_args.args[:2], (agent, rest))
            self.assertEqual(host.call_args.kwargs, {'api_provider': 'deepseek', 'before_launch': ANY})
        with patch.object(cli_module.sys, 'argv', ['agent-box', 'ext', 'deepseek']), \
             patch.object(runtime, 'runtime_main') as launch:
            cli_module.main()
        from agent_box.launch_options import LaunchOptions
        launch.assert_called_once_with([], ANY, LaunchOptions(), api_provider='deepseek', before_launch=ANY)
        for argv in (['ext'], ['ext', 'deepseek', 'shell'], ['--host', 'ext', 'deepseek', 'doctor']):
            with self.subTest(argv=argv), patch.object(cli_module.sys, 'argv', ['agent-box', *argv]), \
                 patch.object(runtime, 'runtime_main') as launch, patch.object(runtime, 'host_main') as host, \
                 patch.object(cli_module, 'die', side_effect=SystemExit(1)), self.assertRaises(SystemExit):
                cli_module.main()
            launch.assert_not_called()
            host.assert_not_called()

    def test_separate_cli_endpoints_use_private_auth_and_external_model_catalogs(self):
        """An external process must neither reuse subscription auth nor expose keys in argv."""
        config = external_config()
        original = {'ANTHROPIC_AUTH_TOKEN': 'parent-secret', 'OPENAI_API_KEY': 'parent-openai',
                    'OPENAI_BASE_URL': 'https://parent', 'CLAUDE_CODE_USE_BEDROCK': '1', 'PATH': '/bin'}
        for cli in ('codex', 'claude'):
            with self.subTest(cli=cli), tempfile.TemporaryDirectory() as tmp:
                command, env = ext.prepare([cli, '--model', 'manual-model'], 'deepseek', cli, config, tmp, original)
                self.assertEqual(original['ANTHROPIC_AUTH_TOKEN'], 'parent-secret')
                self.assertNotIn('private-api-key', str(command))
                self.assertNotIn('parent-secret', str(command))
                self.assertEqual(ext.builtin_environment(env), original)
                for path in Path(tmp).iterdir():
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                if cli == 'codex':
                    self.assertEqual(env[ext.API_ENV], 'private-api-key')
                    self.assertNotIn('OPENAI_API_KEY', env)
                    self.assertNotIn('ANTHROPIC_AUTH_TOKEN', env)
                    self.assertIn('https://api.example/v1', str(command))
                    models = json.loads((Path(tmp) / 'models.json').read_text())['models']
                    self.assertEqual([m['slug'] for m in models], ['external-small', 'external-large', 'manual-model'])
                else:
                    self.assertEqual(env['ANTHROPIC_BASE_URL'], 'https://api.example/anthropic')
                    self.assertEqual(env['ANTHROPIC_API_KEY'], 'private-api-key')
                    self.assertEqual(env['CLAUDE_CODE_USE_BEDROCK'], '')
                    settings = json.loads((Path(tmp) / 'claude-settings.json').read_text())
                    self.assertTrue(settings['disableRemoteControl'])
                    self.assertFalse(settings['remoteControlAtStartup'])
                    self.assertTrue(settings['modelPicker']['replaceBuiltInOptions'])
                    self.assertEqual(settings['env']['ANTHROPIC_DEFAULT_MODEL'], 'manual-model')

    def test_nested_external_process_restores_original_builtin_auth(self):
        """A second external process must not capture the first API as its baseline."""
        config = external_config()
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            original = {'OPENAI_API_KEY': 'builtin', 'PATH': '/bin'}
            _, first = ext.prepare(['codex'], 'deepseek', 'codex', config, one, original)
            _, second = ext.prepare(['claude'], 'deepseek', 'claude', config, two, first)
            self.assertEqual(ext.builtin_environment(second), original)
            self.assertEqual(first[ext.API_ENV], 'private-api-key')
        with self.assertRaisesRegex(AgentBoxError, 'Cannot restore'):
            ext.builtin_environment(first)

    def test_native_option_values_and_keys_survive_the_toml_parser(self):
        """Codex parses -c as TOML, so a rendered option has to survive TOML.

        DEL in a value and a non-BMP character in a key both used to render
        through JSON escaping that TOML rejects, which killed the launch
        before Codex started.
        """
        options = {"🚀": "del\x7fhere", "web_search": ["live", {"emoji": "🚀"}],
                   "retries": 3, "stream": True}
        self.assertEqual(tomllib.loads("x=" + ext.toml_value(options))["x"], options)

    def test_remote_control_ownership_is_decided_by_the_root_key(self):
        """The launch owns config keys, not the names nested under them.

        `mcp_servers.remote_dev.enabled=false` is agent-box's own override for
        a desktop MCP whose name merely contains 'remote'; refusing it by
        substring killed the launch it had just been generated for. Codex's
        Remote Control settings stay refused, at the root or under `features`.
        """
        config = external_config()
        self.assertEqual(
            ext.selected_model(config, 'deepseek', 'codex',
                               ['-c', 'mcp_servers.remote_dev.enabled=false']),
            'external-small',
        )
        for args in (['-c', 'remote_models=false'],
                     ['-c', 'features.remote_control=false'],
                     ['-c', 'features={"remote_plugin"=false}']):
            with self.subTest(args=args), self.assertRaises(AgentBoxError):
                ext.selected_model(config, 'deepseek', 'codex', args)

    def test_model_selection_is_explicit_or_from_that_cli_and_conflicts_fail(self):
        """Service/profile flags could reconnect the API process to the parent's RC server."""
        config = external_config()
        for cli, args in [('codex', ['--remote=unix:///parent']), ('codex', ['--model', 'x', 'resume']),
                          ('codex', ['-pother']), ('codex', ['-cmodel_provider="openai"']),
                          ('codex', ['--config', 'model_providers.x.base_url="https://bad"']),
                          ('codex', ['--config', '"model_providers"."x".base_url="https://bad"']),
                          ('claude', ['--settings', '{"disableRemoteControl":false}']),
                          ('claude', ['-rfoo']), ('claude', ['--from-pr', '123']),
                          ('claude', ['-prfoo']), ('claude', ['-pc']),
                          ('claude', ['--session-id', 'a-session']), ('claude', ['--tmux']),
                          ('claude', ['--environment', 'cloud-env']), ('claude', ['respawn', 'id']),
                          ('claude', ['--name', 'x', 'auth', '--help']),
                          ('claude', ['--future-value-option', 'x', 'auth']),
                          ('codex', ['exec', '--model', 'x', 'resume', 'old-id']),
                          ('claude', ['--rc']), ('claude', ['--bg']), ('claude', ['auth', 'login'])]:
            with self.subTest(cli=cli, args=args), self.assertRaises(AgentBoxError):
                ext.selected_model(config, 'deepseek', cli, args)
        self.assertEqual(ext.selected_model(config, 'deepseek', 'codex', ['-mother']), 'other')
        self.assertEqual(ext.selected_model(config, 'deepseek', 'claude', []), 'external-small')
        config.agents.external_apis['deepseek'].claude.models = {}
        with self.assertRaisesRegex(AgentBoxError, 'requires a model ID'):
            ext.selected_model(config, 'deepseek', 'claude', [])
        config.agents.external_apis['deepseek'].enabled = False
        with self.assertRaisesRegex(AgentBoxError, 'disabled'):
            ext.selected_model(config, 'deepseek', 'codex', [])

    def test_fresh_batch_commands_and_print_prompts_remain_supported(self):
        """Batch work is a new API process, and print prompt text is not a CLI subcommand."""
        config = external_config()
        for cli, args in [('codex', ['exec', '--json', 'auth']), ('codex', ['review', '--base', 'main']),
                          ('codex', ['exec', 'review', 'resume']),
                          ('claude', ['-p', 'resume']), ('claude', ['-p', 'auth']),
                          ('claude', ['-pnresume', 'auth']),
                          ('claude', ['--name', 'auth', '-p', 'hello']), ('claude', ['--', 'auth'])]:
            with self.subTest(cli=cli, args=args), tempfile.TemporaryDirectory() as tmp:
                command, _ = ext.prepare([cli, *args], 'deepseek', cli, config, tmp, {})
                if cli == 'codex':
                    self.assertIn('model="external-small"', command)
                    self.assertNotIn('--model', command)

    def test_managed_codex_keeps_model_limits_without_endpoint_tools(self):
        """A reviewer fallback may reuse an interactive API but cannot start its extra MCP commands."""
        config = external_config()
        endpoint = config.agents.external_apis["deepseek"].codex
        endpoint.config.update(mcp_servers={"extra": {"command": "unrelated-command"}},
                               features={"multi_agent": True}, model_context_window=65536)
        spec = dict(provider="codex", api_provider="deepseek", model="external-small", effort="default")
        with tempfile.TemporaryDirectory() as tmp:
            args = ("deepseek", "codex", config, tmp, {})
            interactive, _ = ext.prepare(["codex", "--model", spec["model"]], *args)
            self.assertIn("unrelated-command", " ".join(interactive))
            for role in ("worker", "scout", "reviewer", "sync"):
                command = provider_runner.build_command(spec, role, Path(tmp), None)
                managed, _ = ext.prepare(command, *args, model=spec["model"])
                self.assertIn("model_context_window=65536", managed)
                self.assertNotIn("unrelated-command", " ".join(managed))
                disabled = {managed[i+1] for i, arg in enumerate(managed) if arg == "--disable"}
                self.assertTrue({"multi_agent", "goals"} <= disabled)

    def test_managed_runner_uses_shared_api_preparation_and_keeps_the_answer(self):
        """Managed calls need the same auth boundary without an interactive RC wrapper."""
        config = external_config()
        config.agents.proxy = AgentProxyConfig(True, 'http://proxy.example:8082')
        report = '## Done\nEdited.' 
        for cli in ('codex', 'claude'):
            endpoint = getattr(config.agents.external_apis['deepseek'], cli)
            endpoint.env.update(https_proxy='http://wrong.example', LD_PRELOAD='/blocked')
            endpoint.models['external-small']['env'].update(NODE_OPTIONS='--require=blocked', SAFE_HEADER='carried')
            def popen(command, **kwargs):
                self.assertNotIn('_session', command)
                self.assertNotIn('private-api-key', str(command))
                environments = [kwargs['env']]
                if cli == 'claude':
                    environments.append(json.loads(Path(command[command.index('--settings') + 1]).read_text())['env'])
                for child in environments:
                    self.assertNotIn('LD_PRELOAD', child)
                    self.assertNotIn('NODE_OPTIONS', child)
                    self.assertEqual(child['SAFE_HEADER'], 'carried')
                key = ext.API_ENV if cli == 'codex' else 'ANTHROPIC_API_KEY'
                self.assertEqual(kwargs['env'][key], 'private-api-key')
                for name, value in config.agents.proxy.environment().items():
                    self.assertEqual(kwargs['env'][name], value)
                if cli == 'codex':
                    self.assertNotIn("-o", command)
                    codex_reply(kwargs['stdout'], report)
                else:
                    kwargs['stdout'].write(json.dumps({'type': 'result', 'result': report, 'is_error': False}))
                return Mock(returncode=0)
            with self.subTest(cli=cli), patch('agent_box.config.effective_config', return_value=config), \
                    patch.object(provider_runner, '_claude_stream_communicate'), \
                    patch.object(provider_runner.subprocess, 'Popen', side_effect=popen):
                result = provider_runner.run({'provider': cli, 'api_provider': 'deepseek', 'model': 'external-small',
                                              'effort': 'default'}, 'worker', Path.cwd(), 'Do work')
                self.assertEqual(result, report)


class ExternalRuntimeTests(IsolatedRuntimeTest):
    def test_nested_host_uses_the_parent_search_path_for_programs_and_tmux(self):
        """A named endpoint must not select the executable receiving the next session's credentials."""
        config = external_config()
        config.agents.external_apis["deepseek"].mcode.url = "https://model.example/v1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent, outer, workspace = root / "parent", root / "outer", root / "workspace"
            workspace.mkdir()
            for directory in (parent, outer, workspace / "parent"):
                directory.mkdir()
                for name in ("codex", "claude", "mcode", "tmux", "bash", "node"):
                    executable = directory / name
                    if name == "node":
                        executable.write_text(f"#!/bin/sh\nexit {0 if directory == parent else 1}\n")
                    else:
                        executable.write_text("#!/usr/bin/env node\n")
                    executable.chmod(0o700)
            config.agents.external_apis["deepseek"].claude.env["PATH"] = str(outer)
            _, inherited = ext.prepare(["claude"], "deepseek", "claude", config, root, {"PATH": "parent"})
            with (contextlib.chdir(root), patch.dict(os.environ, inherited, clear=True),
                  patch.object(runtime, "resolved_workspace", return_value=Workspace(workspace, workspace)),
                  patch.object(runtime, "codex_workflow_storage", return_value=[]),
                  patch.object(runtime, "launch_config", return_value=config),
                  patch.object(runtime, "prepare_repository_guidance"),
                  patch.object(runtime, "inside_box", return_value=False),
                  patch.object(runtime, "desktop_launch", return_value=False),
                  patch.object(runtime.host_k3s, "reserve", return_value=None),
                  patch.object(runtime, "tmux_enabled", return_value=True),
                  patch.object(runtime, "host_interactive_invocation", return_value=True),
                  patch.object(runtime, "host_tmux_launch", return_value=0) as launch):
                for agent in ("mcode", "codex", "claude"):
                    with self.subTest(agent=agent):
                        runtime.host_main(agent, [], api_provider="deepseek")
                        _, _, command, env, tmux = launch.call_args.args
                        self.assertIn(str(parent / agent), command)
                        self.assertEqual(tmux, str(parent / "tmux"))
                        self.assertEqual(subprocess.run([parent / agent], env=env, cwd=workspace).returncode, 0)
                        self.assertEqual(env["PATH"], str(parent))
                        self.assertEqual(os.environ["PATH"], str(outer))

    def test_explicit_external_remote_control_warns_and_stays_local_in_both_modes(self):
        """An explicit request needs a visible answer even when the provider bypasses pairing."""
        options = runtime.LaunchOptions(tmux=False, overrides={"remote-control": True})
        for host in (True, False):
            with (self.subTest(host=host), patch.object(runtime.host_podman, "require"),
                  patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"),
                  patch.object(runtime, "resolved_workspace", return_value=Workspace(Path.cwd(), Path.cwd())),
                  patch.object(runtime, "launch_config", return_value=external_config()),
                  patch.object(runtime, "ensure_workspace_image", return_value="sha256:test-image"),
                  patch.object(runtime, "interactive_terminal", return_value=True),
                  patch.object(runtime, "desktop_launch", return_value=None),
                  patch.object(runtime, "remote_control_command") as remote,
                  patch.object(runtime, "launch_in_workspace_container", return_value=0),
                  patch.object(runtime.subprocess, "call", return_value=0),
                  patch.object(runtime, "warn") as warn):
                if host:
                    runtime.host_main("codex", [], options, api_provider="deepseek")
                else:
                    with self.assertRaises(SystemExit):
                        runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, options, api_provider="deepseek")
                self.assertTrue(any("local only" in call.args[0] for call in warn.call_args_list))
                remote.assert_not_called()

    def test_ext_host_and_container_bypass_rc_while_builtin_launch_keeps_it(self):
        """An occupied RC slot must never be inspected by the external launcher."""
        config = external_config()
        config.agents.codex.remote_control = config.agents.claude.remote_control = True
        for cli in ('codex', 'claude'):
            for host in (True, False):
                with self.subTest(cli=cli, host=host), \
                     patch.object(runtime.host_podman, 'require'), \
                     patch.object(runtime.shutil, 'which', return_value='/usr/bin/' + cli), \
                     patch.object(runtime, 'resolve_workspace', return_value=Workspace(Path.cwd(), Path.cwd())), \
                     patch.object(runtime, 'launch_config', return_value=config), \
                     patch.object(runtime, 'tmux_enabled', return_value=False), \
                     patch.object(runtime, 'interactive_terminal', return_value=True), \
                     patch.object(runtime, 'desktop_launch', return_value=None), \
                     patch.object(runtime, 'remote_control_command') as rc, \
                     patch.object(runtime, 'ensure_state_dirs'), patch.object(runtime, 'ensure_refresh_token'), \
                     patch.object(runtime, 'ensure_workspace_image', return_value='sha256:test-image'), \
                     patch.object(runtime, 'codex_runtime_overrides', return_value=[]), \
                     patch.object(runtime, 'is_host_local', return_value=False), \
                     patch.object(runtime, 'launch_in_workspace_container', return_value=0) as container, \
                     patch.object(runtime.subprocess, 'call', return_value=0) as call:
                    if host:
                        runtime.host_main(cli, [], api_provider='deepseek')
                        command = call.call_args.args[0]
                    else:
                        with self.assertRaises(SystemExit):
                            runtime.runtime_main([cli], runtime.PACKAGE_ROOT, api_provider='deepseek')
                        command = container.call_args.args[2]
                    self.assertIn('_external', command)
                    self.assertNotIn('private-api-key', str(command))
                    rc.assert_not_called()
                    if host:
                        runtime.host_main(cli, [])
                        rc.assert_called_once()

    def test_disabled_connections_are_absent_from_private_session_snapshot(self):
        """Opt-out definitions must not expose unused credentials to the workspace."""
        config = external_config()
        config.agents.external_apis['disabled'] = Config.from_dict({'agents': {'external_apis': {
            'disabled': {'api_key': 'unused-secret'}}}}).agents.external_apis['disabled']
        with tempfile.TemporaryDirectory() as tmp:
            runtime.sync_tracker_runtime(config, Path(tmp), policy=True)
            path = Path(tmp) / 'config.json'
            rendered = path.read_text()
            self.assertNotIn('unused-secret', rendered)
            self.assertEqual(set(json.loads(rendered)['agents']['external_apis']), {'deepseek'})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_invalid_ext_is_rejected_before_snapshot_or_process(self):
        """Bad invocation options must fail before writing session credentials."""
        with patch.object(runtime.shutil, 'which', return_value='/bin/codex'), \
             patch.object(runtime, 'resolve_workspace', return_value=Workspace(Path.cwd(), Path.cwd())), \
             patch.object(runtime, 'launch_config', return_value=external_config()), \
             patch.object(runtime, 'session_runtime') as snapshot, \
             patch.object(runtime.subprocess, 'call') as call, self.assertRaises(AgentBoxError):
            runtime.host_main('codex', ['--remote', 'unix:///parent'], api_provider='deepseek')
        snapshot.assert_not_called()
        call.assert_not_called()

    def test_container_snapshots_map_host_apis_without_changing_host_definitions(self):
        """A shared provider definition must reach the host service in either launch mode."""
        config = external_config()
        config.agents.external_apis.update(agy_config().agents.external_apis)
        spec = config.agents.external_apis['deepseek']
        spec.codex.url = 'http://127.0.0.1:8123/v1'
        spec.claude.url = 'http://localhost:8124/anthropic'
        spec.mcode.url = 'http://127.0.0.1:8126/tenant/v1'
        agy_endpoint = config.agents.external_apis['lab'].agy
        agy_endpoint.url = 'http://127.0.0.1:8125/gateway'
        with tempfile.TemporaryDirectory() as tmp:
            for container, mode in ((True, 'default'), (True, 'host'), (False, 'default')):
                config.box.network.mode = mode
                runtime.sync_tracker_runtime(config, Path(tmp), policy=True, container=container)
                data = json.loads((Path(tmp) / 'config.json').read_text())
                loaded = Config.from_dict(data)
                for cli in ('codex', 'claude'):
                    with tempfile.TemporaryDirectory() as invocation:
                        command, env = ext.prepare([cli], 'deepseek', cli, loaded, invocation, {})
                        target = ('host.containers.internal' if container and mode != 'host' else
                                  '127.0.0.1' if cli == 'codex' else 'localhost')
                        self.assertIn(target, str(command) if cli == 'codex' else env['ANTHROPIC_BASE_URL'])
                with tempfile.TemporaryDirectory() as invocation:
                    _, env = ext.prepare(['agy'], 'lab', 'agy', loaded, invocation, {})
                    target = 'host.containers.internal' if container and mode != 'host' else '127.0.0.1'
                    self.assertEqual(env[agy.API_URL_ENV], f'http://{target}:8125/gateway')
                with tempfile.TemporaryDirectory() as invocation:
                    _, env = ext.prepare(['agy'], 'deepseek', 'agy', loaded, invocation, {})
                    self.assertEqual(env['AGY_LLM_GATEWAY_URL'], f'http://{target}:8126/tenant')
                    self.assertEqual(loaded.agents.external_apis['deepseek'].agy.url, '')
        self.assertEqual(spec.codex.url, 'http://127.0.0.1:8123/v1')
        self.assertEqual(spec.claude.url, 'http://localhost:8124/anthropic')
        self.assertEqual(agy_endpoint.url, 'http://127.0.0.1:8125/gateway')
        self.assertEqual(spec.mcode.url, 'http://127.0.0.1:8126/tenant/v1')
        spec.mcode.url = ''
        spec.codex.url = 'https://api.internal/v1'
        spec.claude.url = ''
        agy_endpoint.url = ''
        with patch.object(runtime, 'is_host_local', return_value=True):
            config.box.network.mode = 'default'
            self.assertEqual(runtime.tracker_host_args(config), ['--add-host=api.internal:host-gateway'])
            self.assertEqual(runtime.container_tracker_url(spec.codex.url), spec.codex.url)
            config.box.network.mode = 'host'
            self.assertEqual(runtime.tracker_host_args(config), [])
