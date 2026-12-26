"""Speed requests stay independent and never silently select another model."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_box import agent_profiles, launch_options, provider_runner, routing, runtime, workflow
from agent_box.config import Config, load_config, model_entry, save_config


class SpeedTests(unittest.TestCase):
    def test_default_inherit_preserves_native_profiles(self):
        """An unused speed option must not add speed settings to any role's profile."""
        for provider, model in [('codex', 'gpt-6-astra'), ('claude', 'claude-opus-5')]:
            for role, tier in [('worker', 1), ('scout', None), ('reviewer', 1)]:
                with self.subTest(provider=provider, role=role), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    config = Config()
                    config.workflow.enabled = True
                    spec = model_entry(dict(provider=provider, model=model, effort='high'))
                    if tier is None:
                        config.workflow.role(role).models = [spec]
                    else:
                        config.workflow.role(role).tiers[str(tier)] = [spec]
                    agent_profiles.sync(config, root / 'codex', root / 'claude')
                    content = agent_profiles.body(provider, role, tier, spec)
                    self.assertNotIn('service_tier', content)
                    self.assertNotIn('fast_mode', content)

    def test_speed_roundtrips_without_leaking_to_other_candidates(self):
        """Each candidate keeps its own opt-in across save and rendering."""
        config = Config()
        config.workflow.enabled = True
        fast = model_entry(dict(provider='codex', model='gpt-6-astra', speed='fast'))
        slow = model_entry(dict(provider='codex', model='gpt-6-astra'))
        standard = model_entry(dict(provider='codex', model='gpt-6-astra', speed='standard'))
        config.workflow.scout.models = [fast, slow, standard]
        config.workflow.review.tiers['2'] = [dict(standard)]
        config.workflow.worker.models = [dict(fast)]
        config.workflow.review.models = [dict(slow), dict(fast), dict(standard)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            save_config(config, path)
            loaded = load_config(path)
            self.assertEqual(loaded.to_dict(), config.to_dict())
            runtime.sync_tracker_runtime(loaded, Path(directory) / 'runtime')
            rendered = json.loads((Path(directory) / 'runtime/config.json').read_text())
            self.assertEqual(Config.from_dict(rendered).workflow, loaded.workflow)
        from test_workflow_config import shown
        rows = shown(config)
        self.assertEqual('codex:gpt-6-astra:medium speed=fast, codex:gpt-6-astra:medium speed=inherit, codex:gpt-6-astra:medium speed=standard', rows['workflow.scout.models'])
        self.assertEqual([spec['speed'] for spec in loaded.workflow.review.models], ['inherit', 'fast', 'standard'])
        self.assertEqual(loaded.workflow.review.tiers['1'], [])
        self.assertEqual(config.workflow.validate(), [])

    def test_claude_transport_without_fast_keeps_the_model_and_records_the_default(self):
        """The first managed candidate can still answer, including before a native fallback."""
        def launch(command, **kwargs):
            self.assertEqual(command[command.index('--model') + 1], 'claude-opus-5')
            self.assertEqual(command[command.index('--effort') + 1], 'high')
            self.assertEqual(kwargs['env'][selector], '1')
            self.assertNotIn('--settings', command)
            kwargs['stdout'].write(json.dumps({'result': 'Done'}))
            return Mock(returncode=0, pid=None)

        spec = dict(provider='claude', model='claude-opus-5', effort='high', speed='fast')
        backup = dict(provider='codex', model='backup', effort='high')
        for selector, name in [('CLAUDE_CODE_USE_BEDROCK', 'Bedrock'), ('CLAUDE_CODE_USE_FOUNDRY', 'Foundry'),
                               ('CLAUDE_CODE_USE_ANTHROPIC_AWS', 'Claude Platform on AWS')]:
            with (self.subTest(selector=selector), tempfile.TemporaryDirectory() as tmp,
                  patch.dict(os.environ, {selector: '1'}, clear=True),
                  patch('agent_box.config.effective_config', return_value=Config()),
                  patch.object(provider_runner.shutil, 'which', return_value='/bin/claude'),
                  patch.object(provider_runner.subprocess, 'Popen', side_effect=launch) as process):
                selected, native, skipped = workflow.startable_route(
                    dict(spec, fallbacks=[backup]), lambda item: {'native': {}} if item == backup else None)
                self.assertEqual((native, skipped), (None, []))
                saved = Mock()
                result = workflow.execute(Config().workflow, selected, 'scout', Path(tmp), 'read', on_completed=saved)
                process.assert_called_once()
                saved.assert_called_once_with(result)
                self.assertEqual(result['route'], dict(spec, speed='inherit', requested_speed='fast'))
                self.assertRegex(result['diagnostics']['warnings'][0], f'{name}.*fast.*default speed')
                self.assertEqual(selected['speed'], 'fast')
                for speed in ('standard', 'inherit'):
                    cmd = provider_runner.build_command(dict(spec, speed=speed), 'worker', Path(tmp), None)
                    self.assertEqual('--settings' in cmd, speed == 'standard')
                    if speed == 'standard':
                        self.assertIs(json.loads(cmd[cmd.index('--settings') + 1])['fastMode'], False)
                with (patch.dict(os.environ, {'CLAUDE_CODE_DISABLE_FAST_MODE': '1'}),
                      self.assertRaisesRegex(provider_runner.ProviderFailure, 'CLAUDE_CODE_DISABLE_FAST_MODE')):
                    provider_runner.check_settings(spec)

    def test_claude_vertex_allows_explicit_fast_in_noninteractive_roles(self):
        """Vertex supports Fast in print mode, so entitlement belongs to the provider."""
        spec = model_entry(dict(provider='claude', model='claude-opus-5-6', effort='high', speed='fast'))
        with patch.dict(os.environ, {'CLAUDE_CODE_USE_VERTEX': '1'}, clear=True):
            cmd = provider_runner.build_command(spec, 'scout', Path('/tmp'), None)
        self.assertTrue(json.loads(cmd[cmd.index('--settings') + 1])['fastMode'])

    def test_invalid_speed_is_rejected_before_launch(self):
        """A malformed speed must not silently disable Fast."""
        for value in ('true', True, False, 1, None, [], {}, ''):
            config = Config.from_dict({'workflow': {'worker': {'tiers': {'1': [
                {'provider': 'codex', 'model': 'gpt-6-astra', 'speed': value}]}}}})
            self.assertTrue(any('speed must be inherit, standard, or fast' in e for e in config.workflow.validate()))

    def test_cli_roles_only_override_speed_when_requested_without_changing_effort(self):
        """Explicit speed reaches every CLI role without replacing model or effort."""
        for provider, model in [('codex', 'gpt-6.3-astra'), ('claude', 'opus')]:
            for role in ('worker', 'scout', 'reviewer', 'sync'):
                for speed in ('inherit', 'standard', 'fast'):
                    with self.subTest(provider=provider, role=role, speed=speed):
                        spec = model_entry(dict(provider=provider, model=model, effort='high', speed=speed))
                        config = Config()
                        config.workflow.role(role).models = [spec]
                        self.assertEqual(config.workflow.validate(), [])
                        cmd = provider_runner.build_command(spec, role, Path('/tmp'), Path('/tmp/result'))
                        self.assertEqual(cmd[cmd.index('--model') + 1], model)
                        if provider == 'codex':
                            self.assertEqual('service_tier="fast"' in cmd, speed == 'fast')
                            self.assertEqual('features.fast_mode=true' in cmd, speed == 'fast')
                            self.assertEqual('service_tier="default"' in cmd, speed == 'standard')
                            self.assertEqual('features.fast_mode=false' in cmd, speed == 'standard')
                            if speed == 'inherit':
                                self.assertFalse(any('service_tier=' in arg or 'features.fast_mode=' in arg for arg in cmd))
                            self.assertIn('model_reasoning_effort="high"', cmd)
                        else:
                            if speed != 'inherit':
                                self.assertEqual(json.loads(cmd[cmd.index('--settings') + 1]), {'fastMode': speed == 'fast'})
                            else:
                                self.assertNotIn('--settings', cmd)
                            self.assertEqual(cmd[cmd.index('--effort') + 1], 'high')

    def test_session_pins_and_retry_specs_keep_speed_separate_from_effort_and_model(self):
        """A copied retry must request the same tier, including for a literal model suffix."""
        config = Config()
        config.workflow.enabled = True
        options, _ = launch_options.parse(['--worker', 'codex:gpt-6.3-astra:xhigh:fast',
                                           '--reviewer', 'claude:opus:standard',
                                           '--sync', 'codex:gpt-6.2-sol:medium:fast',
                                           '--scout', 'codex:org/model:fast:default'])
        launch_options.apply(config, options.overrides)
        for role, expected in [('worker', ('gpt-6.3-astra', 'xhigh', 'fast')),
                               ('reviewer', ('opus', 'default', 'standard')),
                               ('sync', ('gpt-6.2-sol', 'medium', 'fast')),
                               ('scout', ('org/model:fast', 'default', 'inherit'))]:
            with self.subTest(role=role):
                spec, = config.workflow.pins[role]
                self.assertEqual((spec['model'], spec['effort'], spec['speed']), expected)
                self.assertEqual(launch_options.parse_spec('--model', workflow.model_spec(spec)), [spec])

    def test_speed_is_a_launch_choice_even_when_a_transport_cannot_send_it(self):
        """A saved pin must keep speed separate from the model until launch."""
        for target in ('codex@lab:org/model:high', 'claude@lab:model:low', 'mcode:minimax/MiniMax-M4', 'mcode@lab:model',
                       'freehand:model', 'freehand@lab:model', 'agy:gemini-test', 'agy@lab:gemini-test:high'):
            for speed in ('fast', 'standard'):
                with self.subTest(target=target, speed=speed):
                    spec, = launch_options.parse_spec('--model', f'{target}:{speed}')
                    self.assertEqual(spec['speed'], speed)
                    self.assertEqual(launch_options.parse_spec('--model', workflow.model_spec(spec)), [spec])
                    config = Config()
                    config.workflow.scout.models = [spec]
                    self.assertEqual(config.workflow.validate(), [])
                    provider_runner.check_settings(spec)
        literal, = launch_options.parse_spec('--model', 'codex@lab:org/model:fast:default')
        self.assertEqual(literal['model'], 'org/model:fast')

    def test_routing_and_failed_primary_keep_fallback_speed(self):
        """A fallback uses its own candidate rather than inheriting primary fast."""
        config = Config().workflow
        config.worker.tiers['1'] = [model_entry(dict(provider='codex', model='gpt-6-astra', speed='fast')),
                                    model_entry(dict(provider='claude', model='claude-opus-5', speed='standard'))]
        selected = routing.select(config, 'worker', 1)
        self.assertEqual(selected['speed'], 'fast')
        self.assertEqual(selected['fallbacks'][0]['speed'], 'standard')
        with patch.object(workflow, 'run', side_effect=[provider_runner.ProviderFailure('Unavailable', 'unavailable'),
                                                       '## Done']) as run, \
             patch.object(workflow.gw, '_worktree_clean', return_value=True):
            result = workflow.execute(config, selected, 'worker', Path('/tmp'), 'brief')
        self.assertEqual(run.call_args_list[1].args[0]['speed'], 'standard')
        self.assertEqual(result['route']['speed'], 'standard')

    def test_codex_speed_is_per_spawn_and_never_written_to_a_profile(self):
        """A second launch may request a different speed on the same installed role."""
        for role in ('worker', 'scout', 'reviewer', 'sync'):
            config = Config()
            config.workflow.enabled = True
            spec = model_entry(dict(provider='codex', model='new-model', effort='high', speed='fast'))
            config.workflow.role(role).models = [spec]
            with tempfile.TemporaryDirectory() as directory, self.subTest(role=role):
                codex = Path(directory) / 'codex'
                agent_profiles.sync(config, codex, Path(directory) / 'claude')
                self.assertNotIn('service_tier', (codex / f'agents/ab-{role}.toml').read_text())
                with patch.object(runtime, 'CODEX_HOME', codex):
                    for speed in ('standard', 'fast', 'inherit'):
                        self.assertEqual(workflow.native_profile(config, role, None, dict(spec, speed=speed)), 'ab-' + role)

    def test_explicit_speed_retires_claude_profiles_that_cannot_enforce_it(self):
        """A Claude child could inherit the opposite speed from its parent."""
        for role in ('worker', 'scout', 'reviewer'):
            for speed in ('standard', 'fast'):
                with self.subTest(role=role, speed=speed), tempfile.TemporaryDirectory() as directory:
                    config = Config()
                    config.workflow.enabled = True
                    spec = model_entry(dict(provider='claude', model='claude-opus-5'))
                    config.workflow.role(role).models = [spec]
                    codex, claude = Path(directory) / 'codex', Path(directory) / 'claude'
                    agent_profiles.sync(config, codex, claude)
                    profile = claude / 'agents' / f'ab-{role}.md'
                    self.assertTrue(profile.exists())
                    spec['speed'] = speed
                    messages = agent_profiles.sync(config, codex, claude)
                    self.assertTrue(any('managed CLI to request ' + speed in m for m in messages))
                    self.assertFalse(profile.exists())
                    spec['speed'] = 'inherit'
                    agent_profiles.sync(config, codex, claude)
                    self.assertTrue(profile.exists())

    def test_apply_non_native_speed_removes_only_intact_owned_profiles(self):
        """A malformed speed must not leave a stale native profile."""
        for invalid in ({'model': 'new-model', 'speed': 'invalid'},
                        {'model': 'gpt-6-astra', 'speed': 'true'}):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as directory:
                config = Config()
                config.workflow.enabled = True
                spec = model_entry(dict(provider='codex', model='gpt-6-astra'))
                config.workflow.worker.tiers['1'] = [spec]
                config.workflow.worker.tiers['2'] = [dict(spec)]
                codex, claude = Path(directory) / 'codex', Path(directory) / 'claude'
                agent_profiles.sync(config, codex, claude)
                profile = codex / 'agents/ab-worker-1.toml'
                edited = codex / 'agents/ab-worker-2.toml'
                edited.write_text(edited.read_text() + '# user edit\n')
                spec.update(invalid)
                messages = agent_profiles.sync(config, codex, claude)
                self.assertFalse(profile.exists())
                self.assertFalse(profile.with_name(profile.name + '.agent-box').exists())
                self.assertTrue(edited.read_text().endswith('# user edit\n'))
                self.assertTrue(any('ab-worker-1.toml' in m for m in messages))


if __name__ == "__main__":
    unittest.main()
