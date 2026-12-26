"""Opting out must stop collection, not merely hide its results."""
import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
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

    def test_live_reads_run_together_and_keep_the_display_order(self):
        """Serial reads added every provider's latency; the order of arrival must not reorder the output."""
        together = threading.Barrier(2, timeout=10)

        def claude(*, report):
            together.wait()
            time.sleep(0.05)
            report("claude: last to arrive")
            return "first"

        def codex(*, report):
            report("codex: first to arrive")
            together.wait()
            return "second"

        messages = []
        config = Config(usage={'enabled': ['claude', 'codex']})
        with mock.patch('agent_box.config.effective_config', return_value=config), \
                mock.patch.object(usage, 'claude_usage', claude), mock.patch.object(usage, 'codex_usage', codex):
            blocks = usage.collect_usage_blocks(report=messages.append)
        self.assertEqual([segment.text for block in blocks for segment in block.members.values()], ["first", "second"])
        self.assertEqual(messages, ["claude: last to arrive", "codex: first to arrive"])

    def test_snapshots_are_read_together_and_returned_as_asked(self):
        """`usage --json` waited on each subscription service in turn."""
        together = threading.Barrier(2, timeout=10)

        def snapshot(provider, **options):
            together.wait()
            return {"provider": provider, **options}

        with mock.patch.object(usage, 'usage_snapshot', snapshot):
            found = usage.usage_snapshots(("codex", "claude"), no_cache=True)
        self.assertEqual(found, [{"provider": "codex", "no_cache": True}, {"provider": "claude", "no_cache": True}])

    def test_interrupt_exits_with_a_stalled_provider_and_releases_refresh_locks(self):
        """The interpreter must not join a stalled reader or abandon Claude's credential locks."""
        script = """
import os, signal, threading, time
from pathlib import Path
from agent_box import cli, usage, usage_auth

signal.signal(signal.SIGINT, signal.default_int_handler)
refreshing = threading.Event()
stalled = threading.Event()

def request(url, body):
    refreshing.set()
    stalled.wait()

def snapshot(provider, **options):
    if provider == "claude":
        path = Path("credentials.json")
        return usage_auth.refresh(path, usage_auth.credentials(path)["claudeAiOauth"], request)
    refreshing.wait()
    # A signal that arrives just before the main thread blocks would not wake it.
    time.sleep(0.2)
    os.kill(os.getpid(), signal.SIGINT)
    stalled.wait()

usage.usage_snapshot = snapshot
usage.configured_usage_layout = lambda: usage.Layout({"enabled": ["claude", "codex"]})
cli.main()
"""
        for flags in ([], ["--json"]):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "credentials.json"
                original = '{"claudeAiOauth":{"accessToken":"old","refreshToken":"refresh","expiresAt":1}}'
                path.write_text(original)
                result = subprocess.run([sys.executable, "-c", script, "usage", "all", *flags],
                                        cwd=tmp, timeout=4, capture_output=True)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertEqual(path.read_text(), original)
                self.assertEqual(list(path.parent.iterdir()), [path])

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
                    builtins = dict(claude="CLAUDE", codex="CODEX", mcode="MCODE")
                    collectors = {key: stack.enter_context(mock.patch.object(usage, f"{key}_usage", return_value=value))
                                  for key, value in builtins.items()}
                    windows = [dict(seconds=18000, remaining=91, reset_at=4102444800, models=[])]
                    agy_snapshot = stack.enter_context(mock.patch.object(usage, 'usage_snapshot',
                                                                        return_value={'windows': windows}))
                    cache = stack.enter_context(mock.patch.object(
                        usage, '_statusline_snapshot', side_effect=lambda provider:
                        {'windows': []} if provider == "agy" else builtins[provider]))
                    stack.enter_context(mock.patch.object(usage, "format_snapshot", side_effect=lambda value: value))
                    custom = stack.enter_context(mock.patch.object(usage, "_command_usage", return_value=("CUSTOM", False)))
                    cached_custom = stack.enter_context(mock.patch.object(usage, "_cached_command_usage", return_value=("CUSTOM", {})))
                    payload = stack.enter_context(mock.patch.object(usage, "claude_usage_from_payload", return_value=""))
                    stack.enter_context(mock.patch.object(statusline, 'format_prompt', return_value='PROMPT'))
                    if display == 'cli':
                        out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                        cli.usage_command(['all'])
                        line = out.getvalue().strip()
                    else:
                        line = statusline.render('{"quota": {"gemini-5h": {"remaining_fraction": 0.91, "reset_in_seconds": 3600}}}')
                    for label, enabled in zip(('CLAUDE', 'CODEX', 'MCODE', 'Gemini 91/', 'CUSTOM'), flags):
                        self.assertEqual(label in line, enabled)
                    self.assertEqual([call.args[0] for call in cache.call_args_list],
                                     [key for key, enabled in zip(builtins, flags) if enabled] if display == "statusline" else [])
                    for collect, enabled in zip(collectors.values(), flags):
                        self.assertEqual(collect.call_count, int(enabled and display == "cli"))
                    self.assertEqual(custom.call_count, int(flags[4] and display == "cli"))
                    self.assertEqual(cached_custom.call_count, int(flags[4] and display == "statusline"))
                    self.assertEqual(payload.call_count, int(flags[0] and display == 'statusline'))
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
