"""Opting out must stop collection, not merely hide its results."""
import contextlib
import io
import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli, runtime, statusline, usage
from agent_box.config import Config, load_config, save_config
from agent_box.errors import AgentBoxError


class UsageBlockTests(unittest.TestCase):
    def test_defaults_collect_nothing_until_explicitly_enabled(self):
        """A fresh or sparse config must not initiate usage requests or commands."""
        for config in (Config(), Config(usage={'commands': {'command:balance': {'name': 'Balance', 'command': 'echo balance'}}})):
            with self.subTest(config=config), mock.patch('agent_box.config.effective_config', return_value=config), \
                    mock.patch.object(usage, 'usage_snapshot') as snapshot, \
                    mock.patch.object(usage, '_command_usage') as custom:
                self.assertEqual(usage.usage_segments(), [])
                snapshot.assert_not_called()
                custom.assert_not_called()

    def test_each_switch_gates_collection_in_both_displays(self):
        """All combinations keep enabled blocks and never touch disabled sources."""
        for flags in itertools.product((False, True), repeat=5):
            config = Config()
            config.usage = {
                'enabled': [key for key, enabled in zip(('claude', 'codex', 'mcode', 'agy', 'agy-third-party'),
                                                        (*flags[:4], flags[3])) if enabled],
                'commands': {'command:balance': {'name': 'Balance', 'command': 'echo balance', 'enabled': flags[4]}},
            }
            for display in ('cli', 'statusline'):
                with self.subTest(flags=flags, display=display), contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch('agent_box.config.effective_config', return_value=config))
                    stack.enter_context(mock.patch.dict(os.environ, {'NO_COLOR': '1'}))
                    collectors = [stack.enter_context(mock.patch.object(usage, name, return_value=text))
                                  for name, text in (('claude_usage', 'CLAUDE'), ('codex_usage', 'CODEX'),
                                                     ('mcode_usage', 'MCODE'), ('agy_usage_windows', []),
                                                     ('_command_usage', ('CUSTOM', False)))]
                    payload = stack.enter_context(mock.patch.object(usage, 'claude_usage_from_payload', return_value=''))
                    collectors[3].return_value = [dict(seconds=18000, remaining=91, reset_at=4102444800, models=[])]
                    agy_snapshot = stack.enter_context(mock.patch.object(usage, 'usage_snapshot',
                                                                        return_value={'windows': collectors[3].return_value}))
                    stack.enter_context(mock.patch.object(statusline, 'format_prompt', return_value='PROMPT'))
                    if display == 'cli':
                        out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                        cli.usage_command(['all'])
                        line = out.getvalue().strip()
                    else:
                        line = statusline.render('{"rate_limits": {}, "quota": {}}')
                    for index, label in enumerate(('CLAUDE', 'CODEX', 'MCODE', 'Gemini 91/', 'CUSTOM')):
                        self.assertEqual(label in line, flags[index])
                        if index != 3:
                            self.assertEqual(collectors[index].call_count, int(flags[index]))
                    if flags[4]:
                        self.assertEqual(collectors[4].call_args.kwargs["refresh"], display == "cli")
                    self.assertEqual(payload.call_count, int(flags[0] and display == 'statusline'))
                    self.assertEqual(collectors[3].call_count, int(flags[3] and display == 'statusline'))
                    self.assertEqual(agy_snapshot.call_count, int(flags[3] and display == 'cli'))
                    self.assertEqual(f'Third-party {usage.PLACEHOLDER_USAGE}' in line, flags[3])
                    self.assertNotIn('│ │', line)

    def test_structured_and_forced_refresh_skip_disabled_providers(self):
        """Refresh flags must not bypass an opt-out; an explicit provider can."""
        config = Config()
        for args, expected in ((['all', '--json'], []), (['--no-cache'], []),
                               (['claude', '--json', '--no-cache'], ['claude']),
                               (['codex', '--json'], ['codex']), (['agy', '--json'], ['agy'])):
            with self.subTest(args=args), mock.patch('agent_box.config.effective_config', return_value=config), \
                    mock.patch.object(usage, 'usage_snapshot', return_value={'fresh': True}) as snapshot, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                cli.usage_command(args)
                self.assertEqual([c.args[0] for c in snapshot.call_args_list], expected)
                if args == ['all', '--json']:
                    self.assertEqual(json.loads(out.getvalue()), [])
        config.usage = {"enabled": ["codex"]}
        with mock.patch('agent_box.config.effective_config', return_value=config), \
                mock.patch.object(usage, 'usage_snapshot', return_value={'fresh': True}) as snapshot, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.usage_command(['all', '--json', '--no-cache'])
            snapshot.assert_called_once_with('codex', no_cache=True, allow_refresh=True)

    def test_disabled_switches_survive_saved_and_rendered_configuration(self):
        """The status line inside a box must honor the host's opt-outs."""
        config = Config()
        config.usage = {
            'enabled': ['mcode', 'agy'],
            'commands': {'command:balance': {'name': 'Balance', 'command': 'echo balance'}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_config(config, root / 'saved.json')
            self.assertEqual(load_config(root / 'saved.json').usage, config.usage)
            runtime.sync_tracker_runtime(config, root / 'session', policy=True)
            snapshot = root / 'session/config.json'
            self.assertNotIn('statusline', json.loads(snapshot.read_text())['agents']['claude'])
            with mock.patch.dict(os.environ, {'AGENT_BOX_RUNTIME_CONFIG': str(snapshot)}, clear=True):
                self.assertEqual(usage.configured_usage_layout().to_dict(), config.usage)

    def test_invalid_snapshot_does_not_reenable_collection(self):
        """Unreadable configuration must not silently restart opted-out requests."""
        with mock.patch('agent_box.config.effective_config', side_effect=AgentBoxError('invalid snapshot')), \
                mock.patch.object(usage, 'usage_snapshot') as snapshot, \
                mock.patch.object(usage, '_command_usage') as custom:
            self.assertEqual(usage.usage_segments(), [])
            snapshot.assert_not_called()
            custom.assert_not_called()
