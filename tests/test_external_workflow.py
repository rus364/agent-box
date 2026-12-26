"""API identity must survive routing, preparation and accepted managed evidence."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from agent_box import agent_profiles, agy, external_launch, provider_runner, routing, workflow, workflow_state
from agent_box.config import BalanceConfig
from agent_box.errors import AgentBoxError
from test_external_config import agy_config, external_config
import workflow_fixtures


def candidate(provider='codex'):
    return {'provider': provider, 'model': 'external-small', 'effort': 'high', 'speed': 'inherit', 'api_provider': 'deepseek'}


def configure(policy, role, tier, models):
    """Untiered work reads the role's own list; a tier reads its tier list."""
    settings = policy.role(role)
    if tier is None:
        settings.models = models
    else:
        settings.tiers[str(tier)] = models


class ExternalRoutingTests(unittest.TestCase):
    def test_named_agy_keeps_scope_and_api_identity_after_subscription_reserve(self):
        """A separately billed route remains available in each role; only a worker keeps ordinary tools."""
        config = agy_config()
        model = candidate('agy') | {'api_provider': 'lab', 'model': 'actor'}
        native = model | {'api_provider': '', 'model': 'gemini-4-neon-low'}
        policy = config.workflow
        policy.use_tiers = True
        for role, tier in (('scout', None), ('worker', 1), ('reviewer', 2), ('sync', 3)):
            with self.subTest(role=role), patch.object(workflow.shutil, 'which', return_value='/bin/cli'), \
                 patch.object(workflow, 'usage_snapshot', return_value={
                     'windows': [dict(reset_at=99999999999, remaining=0, models=[])]
                 }) as usage:
                configure(policy, role, tier, [native, model])
                selected = workflow.candidates(config, role, tier)
                self.assertEqual(selected['api_provider'], 'lab')
                self.assertEqual(selected['model'], 'actor')
                self.assertIn('api_fingerprint', selected)
                usage.assert_called_once_with('agy', no_cache=True)
                configure(policy, role, tier, [model])
                usage.reset_mock()
                workflow.candidates(config, role, tier)
                usage.assert_not_called()

    def test_managed_model_settings_cannot_select_a_different_git_checkout(self):
        """All managed Git commands must see the repository selected before endpoint preparation."""
        settings = external_config()
        for cli in ("codex", "claude"):
            api = getattr(settings.agents.external_apis["deepseek"], cli)
            api.env.update(GIT_DIR="/other/.git", GIT_CONFIG_COUNT="1")
            api.models["external-small"]["env"] = {"GIT_WORK_TREE": "/other"}
            with tempfile.TemporaryDirectory() as tmp:
                _, env = external_launch.prepare([cli], "deepseek", cli, settings, Path(tmp),
                                                 {"GIT_DIR": "/selected"}, model="external-small")
                self.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_")}, {"GIT_DIR": "/selected"})

    def test_managed_endpoints_cannot_replace_the_coordinators_cli_or_helper_path(self):
        """The coordinator and endpoint fixtures return different verdicts to expose PATH changes."""
        from agent_box import config
        settings = external_config()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original, endpoint, model = (root / name for name in ("original", "endpoint", "model"))
            for directory in (original, endpoint, model):
                directory.mkdir()
                for cli in ("codex", "claude"):
                    script = directory / cli
                    verdict = "Verdict: PASS" if directory == original else "Verdict: INCONCLUSIVE"
                    if cli == "codex":
                        reply = io.StringIO()
                        workflow_fixtures.codex_reply(reply, verdict)
                        output = reply.getvalue()
                    else:
                        output = json.dumps({"result": verdict})
                    script.write_text("#!/bin/sh\n" + f'echo "$PATH" > "{root}/child-path"\n'
                                      + "printf '%s' '" + output + "'\n")
                    script.chmod(0o700)
            with patch.dict(os.environ, PATH=str(original)), patch.object(config, "effective_config", return_value=settings):
                for cli in ("codex", "claude"):
                    api = getattr(settings.agents.external_apis["deepseek"], cli)
                    api.env["PATH"] = str(endpoint)
                    for override in ({}, {"PATH": str(model)}):
                        api.models["external-small"]["env"] = override
                        with self.subTest(cli=cli, override=override):
                            provider_runner.preflight(candidate(cli))
                            result = provider_runner.run(candidate(cli), "reviewer", root, "review")
                            self.assertEqual(result["verdict"], "PASS")
                            self.assertEqual((root / "child-path").read_text().strip(), str(original))
                            if cli == "claude":
                                _, env = external_launch.prepare([cli], "deepseek", cli, settings, root,
                                                                 os.environ, model="external-small")
                                saved = json.loads((root / "claude-settings.json").read_text())
                                self.assertNotIn("PATH", saved["env"])
                                self.assertEqual(env["PATH"], str(original))

    def test_nested_role_selection_and_preflight_restore_the_original_path(self):
        """An interactive endpoint may omit the CLI needed by the next managed role."""
        from agent_box import config
        settings = external_config()
        configure(settings.workflow, "reviewer", None, [candidate()])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "codex"
            cli.write_text("#!/bin/sh\nexit 1\n")
            cli.chmod(0o700)
            settings.agents.external_apis["deepseek"].claude.env["PATH"] = str(root / "other")
            _, env = external_launch.prepare(["claude"], "deepseek", "claude", settings, root, {"PATH": tmp})
            self.assertEqual(env["PATH"], str(root / "other"))
            with patch.dict(os.environ, env, clear=True), patch.object(config, "effective_config", return_value=settings):
                selected = workflow.candidates(settings, "reviewer", None)
                self.assertEqual(selected["provider"], "codex")
                provider_runner.preflight(selected)

    def test_reserved_external_vendor_names_keep_distinct_review_and_balance_identities(self):
        """A gateway named like the author CLI is still a different reviewer vendor."""
        config = external_config()
        policy = config.workflow
        policy.review.other_vendor_first = True
        for name in ("codex", "claude", "mcode", "unknown"):
            config.agents.external_apis[name] = config.agents.external_apis["deepseek"]
            builtin = dict(candidate("mcode" if name == "unknown" else name), api_provider="")
            gateway = dict(candidate(), api_provider=name)
            policy.review.models = [builtin, gateway]
            authors = workflow.author_vendors(config, [builtin["provider"]])
            self.assertEqual(policy.models_for("reviewer", None, authors)[1], [gateway, builtin])
            external = workflow.author_vendors(config, ["@" + name])
            self.assertEqual(policy.models_for("reviewer", None, external)[1], [builtin, gateway])
            policy.balance = BalanceConfig(mode="weighted", weights={authors[0]: 1, external[0]: 2})
            self.assertFalse(policy.balance.validate(config.agents.external_apis))
            self.assertEqual(routing.eligible_weights(policy, [builtin, gateway]), policy.balance.weights)
        self.assertEqual(workflow.author_vendors(config, ["unknown"]), ())

    def test_reserved_weight_selects_external_gateway_after_host_and_box_rendering(self):
        """A snapshot must not switch a sole weighted gateway to list order."""
        from agent_box import runtime
        from agent_box.config import effective_config
        config = external_config()
        config.agents.external_apis["mcode"] = config.agents.external_apis.pop("deepseek")
        config.workflow.enabled = True
        config.workflow.worker.models = [dict(candidate("mcode"), model="minimax/MiniMax-M4", api_provider=""),
                                         dict(candidate(), api_provider="mcode")]
        config.workflow.balance = BalanceConfig(mode="weighted", weights={"@mcode": 1})
        for container in (True, False):
            with self.subTest(container=container), tempfile.TemporaryDirectory() as tmp:
                runtime.sync_tracker_runtime(config, Path(tmp), container=container)
                with patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(Path(tmp) / "config.json")):
                    session = effective_config(include_project=False)
                self.assertEqual(session.workflow.validate(session.agents.external_apis), [])
                route = routing.select(session.workflow, "worker", None)
                self.assertEqual((route["provider"], route.get("api_provider")), ("codex", "mcode"))

    def test_claude_account_hold_without_http_status_advances_managed_review(self):
        """An account hold makes Claude unavailable even when its error envelope omits the HTTP status."""
        config = external_config()
        external = {**candidate(), "tier": None, **external_launch.route_identity(config, "deepseek", "codex")}
        selected = {"provider": "claude", "model": "haiku", "effort": "max", "tier": None,
                    "fallbacks": [external]}
        envelope = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                               "result": "Your account is on hold and can't use Claude Code. "
                                         "View details or appeal: https://claude.ai/restricted"})

        def run(route, *_args, **_kwargs):
            if route["provider"] == "claude":
                return provider_runner.parse_result("claude", 1, envelope, "")
            return workflow_fixtures.answer()

        with patch.object(workflow, "run", side_effect=run) as runner:
            output = workflow.execute(config.workflow, selected, "reviewer", Path.cwd(), "review")
        self.assertEqual([call.args[0].get("api_provider") for call in runner.call_args_list], [None, "deepseek"])
        self.assertEqual(output["route"], external)
        self.assertEqual(output["failures"], [{"provider": "claude", "category": "authentication"}])

    def test_reviewer_fallback_preserves_each_candidates_api_identity(self):
        """Fallback may change CLI/API, but the accepted evidence must identify the one that ran."""
        config = external_config()
        native = {'provider': 'codex', 'model': 'native-model', 'effort': 'high', 'speed': 'inherit', 'tier': 1}
        external = {'provider': 'claude', 'model': 'external-small', 'effort': 'high', 'speed': 'inherit', 'tier': 1,
                    **external_launch.route_identity(config, 'deepseek', 'claude')}
        for first, second in ((native, external), (external, native)):
            selected = {**first, 'fallbacks': [second]}
            with patch.object(workflow, 'run', side_effect=[provider_runner.ProviderFailure('quota', 'quota'),
                              workflow_fixtures.answer()]):
                output = workflow.execute(config.workflow, selected, 'reviewer', Path.cwd(), 'review')
            self.assertEqual(output['route'], second)
            self.assertEqual(output['failures'][0].get('api_provider'), first.get('api_provider'))

    def test_all_roles_and_role_lists_bind_the_api(self):
        """A model name alone cannot identify which API should receive its request."""
        for cli in ('codex', 'claude'):
            for role, tier, override in [('worker', 1, False), ('reviewer', 2, False),
                                         ('worker', None, True), ('scout', None, True), ('reviewer', None, True)]:
                with self.subTest(cli=cli, role=role, override=override), tempfile.TemporaryDirectory() as tmp:
                    config = external_config()
                    policy = config.workflow
                    configure(policy, role, tier, [candidate(cli)])
                    with patch.dict(os.environ, {}, clear=True), \
                         patch.object(workflow, 'WORKFLOW_STATE', Path(tmp)), \
                         patch.object(workflow_state, 'WORKFLOW_STATE', Path(tmp)), \
                         patch.object(workflow.shutil, 'which', return_value='/bin/cli'):
                        route = workflow.candidates(config, role, tier)
                    self.assertEqual(route['api_provider'], 'deepseek')
                    self.assertEqual(route['provider'], cli)
                    self.assertEqual(route['api_fingerprint'],
                                     external_launch.route_identity(config, 'deepseek', cli)['api_fingerprint'])
                    self.assertNotIn('private-api-key', json.dumps(route))

    def test_subscription_exhaustion_never_excludes_an_external_candidate(self):
        """Subscription capacity is not the budget of a separately billed API."""
        config = external_config()
        policy = config.workflow
        policy.worker.tiers['1'] = [candidate(), candidate()]
        exhausted = {'codex': {'fresh': True, 'windows': [{'remaining': 0, 'reset_at': 10000, 'seconds': 604800}]}}
        route = routing.select(policy, 'worker', 1, exhausted, now=1)
        self.assertEqual(route['api_provider'], 'deepseek')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True), \
             patch.object(workflow, 'WORKFLOW_STATE', Path(tmp)), patch.object(workflow_state, 'WORKFLOW_STATE', Path(tmp)), \
             patch.object(workflow.shutil, 'which', return_value='/bin/cli'), patch.object(workflow, 'usage_snapshot') as usage:
            workflow.candidates(config, 'worker', 1)
        usage.assert_not_called()

    def test_reverse_claude_fast_checks_the_restored_cloud_environment(self):
        """Preflight must check the same provider environment that the managed process receives."""
        with tempfile.TemporaryDirectory() as tmp:
            _, env = external_launch.prepare(['codex'], 'deepseek', 'codex', external_config(), tmp,
                                              {'CLAUDE_CODE_USE_BEDROCK': '1'})
            with patch.dict(os.environ, env, clear=True):
                route = dict(provider='claude', model='claude-opus-5', effort='high', speed='fast')
                command = provider_runner.build_command(route, 'scout', Path(tmp), None)
                self.assertNotIn('--settings', command)
                self.assertIn('Bedrock', provider_runner.check_settings(route)['warnings'][0])

    def test_named_claude_fast_uses_the_effective_transport_in_inspection_and_execution(self):
        """A named launch clears ambient selectors before applying the model's final settings."""
        config = external_config()
        config.workflow.enabled = True
        route = dict(candidate('claude'), speed='fast')
        config.workflow.scout.models = [route]
        endpoint = config.agents.external_apis['deepseek'].claude
        selector = 'CLAUDE_CODE_USE_ANTHROPIC_AWS'

        def launch(command, **kwargs):
            settings = json.loads(Path(command[command.index('--settings') + 1]).read_text())
            self.assertEqual(settings.get('fastMode'), None if unsupported else True)
            self.assertEqual(settings['env'][selector], kwargs['env'][selector])
            self.assertEqual(settings['env']['ANTHROPIC_BASE_URL'], endpoint.url)
            self.assertEqual(settings['env']['ANTHROPIC_MODEL'], route['model'])
            self.assertEqual(settings['env']['CLAUDE_CODE_EFFORT_LEVEL'], 'high')
            kwargs['stdout'].write(json.dumps({'result': 'Done'}))
            return Mock(returncode=0, pid=None)

        for connection, model, unsupported in [({}, {}, False), ({selector: '1'}, {}, True),
                                               ({selector: '1'}, {selector: '0'}, False)]:
            endpoint.env = connection
            endpoint.models['external-small']['env'] = model
            with (self.subTest(connection=connection, model=model), tempfile.TemporaryDirectory() as tmp,
                  patch.dict(os.environ, {selector: '1'}, clear=True),
                  patch('agent_box.config.effective_config', return_value=config),
                  patch.object(provider_runner.subprocess, 'Popen', side_effect=launch)):
                warnings = workflow.candidate_warnings(config)
                self.assertEqual(bool(warnings), unsupported)
                result = workflow.execute(config.workflow, dict(route, fallbacks=[]), 'scout', Path(tmp), 'read')
                self.assertEqual(result['route']['speed'], 'inherit' if unsupported else 'fast')
                if unsupported:
                    self.assertIn(result['diagnostics']['warnings'][0], warnings[0])
                    self.assertEqual(result['route']['requested_speed'], 'fast')
                self.assertNotIn('private-api-key', json.dumps(result))

    def test_named_fast_warnings_use_only_the_supplied_connection_and_selected_model(self):
        """Inspection has no connection key and must resolve Fast overrides without a CLI probe."""
        config = external_config()
        config.workflow.enabled = True
        api = config.agents.external_apis["deepseek"]
        api.api_key = ""
        config.workflow.scout.models = [dict(candidate(cli), speed=speed)
                                        for cli in ("claude", "codex") for speed in ("inherit", "standard", "fast")]
        flag = "CLAUDE_CODE_DISABLE_FAST_MODE"
        api.codex.models["external-large"]["metadata"]["service_tiers"] = ["priority"]
        with (patch.dict(os.environ, {flag: "1", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_FOUNDRY": "1"}),
              patch.object(external_launch.freehand, "keyed_connection") as key,
              patch.object(workflow, "preflight") as probe, patch("agent_box.config.effective_config") as load):
            for connection, model, blocked in (({}, {}, True), ({flag: "0"}, {}, False),
                                               ({flag: "0"}, {flag: "1"}, True), ({flag: "1"}, {flag: "0"}, False)):
                api.claude.env = connection
                api.claude.models["external-small"]["env"] = model
                issues = workflow.candidate_preflight_issues(config)
                if blocked:
                    issue, = issues
                    self.assertIn("claude@deepseek:external-small:high speed=fast", issue["candidate"])
                    self.assertIn("Claude fast is unsupported with " + flag, issue["reason"])
                else:
                    self.assertEqual(issues, [])
            api.codex.models["external-small"]["metadata"]["service_tiers"] = ["priority"]
            issue, = workflow.candidate_preflight_issues(config)
            self.assertIn("codex@deepseek:external-small:high speed=fast", issue["candidate"])
            self.assertIn("Codex service_tiers metadata must be a list of objects", issue["reason"])
            key.assert_not_called()
            probe.assert_not_called()
            load.assert_not_called()

    def test_named_claude_fast_rechecks_the_prepared_environment_before_launch(self):
        """A successful preflight cannot authorize Fast if the launch environment now disables it."""
        route = dict(candidate('claude'), speed='fast')
        with (tempfile.TemporaryDirectory() as tmp, patch('agent_box.config.effective_config', return_value=external_config()),
              patch.object(provider_runner, 'WORKFLOW_STATE', Path(tmp) / 'state'),
              patch.object(provider_runner.shutil, 'which', return_value='/bin/claude'),
              patch.dict(os.environ, {'CLAUDE_CODE_USE_VERTEX': '1'})):
            provider_runner.preflight(route)
            with (patch.dict(os.environ, {'CLAUDE_CODE_DISABLE_FAST_MODE': '1'}),
                  patch.object(provider_runner.subprocess, 'Popen') as process,
                  self.assertRaisesRegex(provider_runner.ProviderFailure, 'CLAUDE_CODE_DISABLE_FAST_MODE')):
                provider_runner.run(route, 'worker', Path(tmp), 'work')
            process.assert_not_called()

    def test_external_speed_reaches_only_the_selected_model_and_keeps_connection_settings(self):
        """Codex filters unadvertised tiers. Claude must receive a single merged settings file."""
        config = external_config()
        with patch.dict(os.environ, {'CLAUDE_CODE_USE_BEDROCK': '1'}):
            for provider in ('claude', 'codex'):
                for speed in ('fast', 'standard', 'inherit'):
                    with self.subTest(provider=provider, speed=speed), tempfile.TemporaryDirectory() as tmp:
                        route = dict(candidate(provider), speed=speed)
                        command = provider_runner.build_command(route, 'worker', Path(tmp), None)
                        command, env = external_launch.prepare(command, 'deepseek', provider, config, tmp,
                                                               os.environ, model=route['model'], speed=speed)
                        if provider == 'claude':
                            self.assertEqual(command.count('--settings'), 1)
                            settings = json.loads(Path(command[command.index('--settings') + 1]).read_text())
                            self.assertEqual(settings.get('fastMode'), None if speed == 'inherit' else speed == 'fast')
                            self.assertEqual(settings['env']['ANTHROPIC_MODEL'], route['model'])
                            self.assertFalse(env.get('CLAUDE_CODE_USE_BEDROCK'))
                        else:
                            entries = json.loads((Path(tmp) / 'models.json').read_text())['models']
                            for entry in entries:
                                tiers = [t['id'] for t in entry.get('service_tiers', [])]
                                self.assertEqual('priority' in tiers, speed == 'fast' and entry['slug'] == route['model'])

    def test_named_codex_fast_preserves_existing_tiers_without_editing_other_models(self):
        """A private catalog may add priority once and must preserve the endpoint's tier descriptions."""
        config = external_config()
        models = config.agents.external_apis["deepseek"].codex.models
        tiers = [{"id": "flex", "name": "Flexible"}, {"id": "priority", "name": "Custom Fast"}]
        models["external-small"]["metadata"]["service_tiers"] = tiers
        models["external-large"]["metadata"]["service_tiers"] = tiers[:1]
        with tempfile.TemporaryDirectory() as tmp:
            for selected in models:
                external_launch.prepare(["codex"], "deepseek", "codex", config, tmp, {},
                                        model=selected, speed="fast")
                entries = json.loads((Path(tmp) / "models.json").read_text())["models"]
                saved = {entry["slug"]: entry["service_tiers"] for entry in entries}
                self.assertEqual(saved["external-small"], tiers)
                self.assertEqual([tier["id"] for tier in saved["external-large"]],
                                 ["flex", "priority"] if selected == "external-large" else ["flex"])
                self.assertEqual(models["external-large"]["metadata"]["service_tiers"], tiers[:1])

    def test_named_codex_worker_keeps_speed_and_trusted_hooks_in_one_config_scope(self):
        """Exec-local overrides can discard the global connection and speed settings at process creation."""
        def launch(command, **kwargs):
            before, after = command[:command.index('exec')], command[command.index('exec') + 1:]
            self.assertNotIn('-c', after)
            self.assertNotIn('--dangerously-bypass-hook-trust', command)
            values = [before[i + 1] for i, arg in enumerate(before) if arg == '-c']
            for option in ('model_provider="agent_box_external"', 'service_tier="fast"', 'features.fast_mode=true',
                           'model_reasoning_effort="high"', 'hooks.PostToolUse=', 'hooks.state='):
                self.assertTrue(any(value.startswith(option) for value in values), option)
            workflow_fixtures.codex_reply(kwargs['stdout'], 'Done')
            return Mock(returncode=0, pid=None)

        with (tempfile.TemporaryDirectory() as tmp, patch('agent_box.config.effective_config', return_value=external_config()),
              patch.object(provider_runner, 'WORKFLOW_STATE', Path(tmp) / 'state'),
              patch.object(provider_runner.subprocess, 'Popen', side_effect=launch)):
            for writes in ([], ['change.py']):
                with self.subTest(writes=writes):
                    route = dict(candidate(), speed='fast', assignment={'writes': writes})
                    self.assertEqual(provider_runner.run(route, 'worker', Path(tmp), 'work'), 'Done')

    def test_owned_native_profiles_are_removed_for_external_candidates(self):
        """Applying a configured API must not leave an owned profile pointing at a built-in endpoint."""
        config = external_config()
        config.workflow.enabled = True
        config.workflow.worker.tiers['1'] = [{**candidate(), 'api_provider': ''}]
        with tempfile.TemporaryDirectory() as tmp:
            codex, claude = Path(tmp) / 'codex', Path(tmp) / 'claude'
            agent_profiles.sync(config, codex, claude)
            path = codex / 'agents/ab-worker-1.toml'
            self.assertTrue(path.exists())
            config.workflow.worker.tiers['1'][0]['api_provider'] = 'deepseek'
            agent_profiles.sync(config, codex, claude)
            self.assertFalse(path.exists())
        config.workflow.worker.tiers['1'][0]['speed'] = 'fast'
        self.assertEqual(config.workflow.validate(), [])

    def test_a_named_external_model_says_why_it_cannot_run_natively(self):
        """A bare "no matching profile" sends the user to profiles that could never carry the API."""
        spec = {"provider": "codex", "api_provider": "lab", "model": "m", "effort": "high", "speed": "inherit"}
        error = workflow.native_model_refusal("codex@lab:m:high", "worker", spec, "COMMAND", "codex")
        self.assertRegex(str(error), r"external API candidates require managed execution.*run COMMAND$")

    def test_external_sessions_cannot_open_subscription_profiles_natively(self):
        """A built-in profile cannot replace the external endpoint inherited by a native child."""
        config = external_config()
        config.workflow.enabled = True
        for cli in ('codex', 'claude'):
            config.workflow.scout.models = [workflow_fixtures.candidate(cli, 'builtin', 'high')]
            with self.subTest(cli=cli), patch.dict(os.environ, {external_launch.BASELINE_ENV: '/unused-baseline'}), \
                    patch.object(workflow, 'session_provider', return_value=cli):
                route = workflow.execution(config, 'scout', None, '1')
                self.assertEqual((route['native'], route['for_this_session']), ({}, 'managed'))
                with self.assertRaisesRegex(AgentBoxError, 'external API.*run agent-box workflow delegate 1 --role scout'):
                    workflow.native_provider(route, cli)

    def test_endpoint_drift_is_refused_before_process_creation_without_key_fingerprints(self):
        """The prepared endpoint is stable; credential rotation remains private."""
        config = external_config()
        route = {'provider': 'codex', 'model': 'external-small', 'effort': 'high',
                 **external_launch.route_identity(config, 'deepseek', 'codex')}
        config.agents.external_apis['deepseek'].api_key = 'rotated-key'
        self.assertEqual(route['api_fingerprint'], external_launch.route_identity(config, 'deepseek', 'codex')['api_fingerprint'])
        config.agents.external_apis['deepseek'].codex.url = 'https://changed.example/v1'
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(provider_runner, 'WORKFLOW_STATE', Path(tmp)), \
             patch('agent_box.config.effective_config', return_value=config), \
             patch.object(provider_runner.subprocess, 'Popen') as process:
            with self.assertRaisesRegex(provider_runner.ProviderFailure, 'definition changed') as caught:
                provider_runner.run(route, 'worker', Path.cwd(), 'work')
            process.assert_not_called()
            # A delegate reports this like any refused launch: a category and a readable diagnostic.
            self.assertEqual((caught.exception.category, caught.exception.stage), ('unsupported', 'preflight'))
            self.assertTrue((Path(tmp) / caught.exception.diagnostic['artifact']).exists())

    def test_managed_builtin_reverse_call_restores_the_original_auth(self):
        """The managed runner must not send an external API token to the built-in provider."""
        config = external_config()
        report = '## Done\nWorked.'
        with tempfile.TemporaryDirectory() as tmp:
            _, env = external_launch.prepare(['codex'], 'deepseek', 'codex', config, tmp,
                                              {'OPENAI_API_KEY': 'original-key', 'PATH': os.environ['PATH']})
            def popen(command, **kwargs):
                self.assertEqual(kwargs['env']['OPENAI_API_KEY'], 'original-key')
                self.assertNotIn(external_launch.API_ENV, kwargs['env'])
                self.assertNotIn(external_launch.BASELINE_ENV, kwargs['env'])
                self.assertNotIn("-o", command)
                workflow_fixtures.codex_reply(kwargs["stdout"], report)
                return Mock(returncode=0)
            with patch.dict(os.environ, env, clear=True), patch.object(provider_runner.subprocess, 'Popen', side_effect=popen):
                self.assertEqual(provider_runner.run({'provider': 'codex', 'model': 'native-model', 'effort': 'high'},
                                                      'worker', Path.cwd(), 'work'), report)

    def test_managed_codex_does_not_inherit_named_antigravity_billing(self):
        """A named Antigravity launch owns its injected key and URL across nested managed roles."""
        config = external_config()
        report = '## Done\nWorked.'
        original = {'OPENAI_API_KEY': 'original-key', 'PATH': os.environ['PATH'],
                    'GOOGLE_APPLICATION_CREDENTIALS': '/fixture/adc.json'}
        with tempfile.TemporaryDirectory() as tmp:
            _, env = external_launch.prepare(['agy'], 'lab', 'agy', agy_config(), tmp, original)
            self.assertIn(agy.API_KEY_ENV, env)
            self.assertNotIn('GOOGLE_APPLICATION_CREDENTIALS', env)

            def popen(command, **kwargs):
                child = kwargs['env']
                self.assertNotIn(agy.API_KEY_ENV, child)
                self.assertNotIn(agy.API_URL_ENV, child)
                self.assertEqual(child['GOOGLE_APPLICATION_CREDENTIALS'], original['GOOGLE_APPLICATION_CREDENTIALS'])
                workflow_fixtures.codex_reply(kwargs['stdout'], report)
                return Mock(returncode=0)

            with (patch.dict(os.environ, env, clear=True), patch('agent_box.config.effective_config', return_value=config),
                  patch.object(provider_runner.subprocess, 'Popen', side_effect=popen) as launch):
                for route in ({'provider': 'codex', 'model': 'native-model', 'effort': 'high'}, candidate()):
                    with self.subTest(route=route):
                        self.assertEqual(provider_runner.run(route, 'worker', Path.cwd(), 'work'), report)
                self.assertEqual(launch.call_count, 2)


class ExternalDelegateTests(unittest.TestCase):
    def test_balanced_subscription_picks_run_managed_from_an_external_session_of_the_same_cli(self):
        """Every launch path must restore built-in API identity instead of handing it to an external native child."""
        fixture = workflow_fixtures.WorkflowCase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.config.agents.external_apis = external_config().agents.external_apis
        fixture.config.workflow.balance = BalanceConfig('weighted', {'codex': 1, 'claude': 1})
        fixture.config.workflow.review.policy = 'always'
        fixture.adapter.subtree.return_value = ['1']
        for cli, other in (('codex', 'claude'), ('claude', 'codex')):
            with tempfile.TemporaryDirectory() as tmp:
                _, env = external_launch.prepare([cli], 'deepseek', cli, fixture.config, tmp, {})
                for role in ('worker', 'scout', 'reviewer', 'sync'):
                    fixture.config.workflow.role(role).models = [workflow_fixtures.candidate(cli, 'builtin', 'high'),
                                                                 workflow_fixtures.candidate(other, 'fallback', 'high')]
                    report = (workflow_fixtures.answer() if role == 'reviewer' else
                              'Sync: UNCHANGED\n' if role == 'sync' else '## Done\nWorked.\n')
                    command = (('review', '1') if role == 'reviewer' else ('sync', '1') if role == 'sync' else
                               ('delegate', '1', '--role', role, '--brief', str(fixture.review_brief)))
                    with self.subTest(cli=cli, role=role), patch.dict(os.environ, env, clear=True), \
                            workflow_fixtures.routing_session(cli), patch.object(workflow, 'run',
                                side_effect=workflow_fixtures.managed_runner(lambda *a, **kw: report)) as run:
                        result = fixture.run_workflow(*command)
                    self.assertEqual(result['route']['provider'], cli)
                    self.assertFalse(result['route'].get('api_provider'))
                    self.assertNotIn('launch', result)
                    self.assertEqual(run.call_count, 1)

    def test_delegated_worker_runs_its_external_candidate_through_that_api(self):
        """The candidate's API travels to the managed run; the key stays out of the answer and its metadata."""
        fixture = workflow_fixtures.WorkflowCase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.config.agents.external_apis = external_config().agents.external_apis
        fixture.config.workflow.worker.tiers['1'] = [candidate()]
        def run(route, *args, **kwargs):
            self.assertEqual(route['api_provider'], 'deepseek')
            return '## Done\nWorked.'
        with patch.object(workflow, 'run', side_effect=run):
            output = fixture.run_workflow('delegate', '1', '--role', 'worker', '--brief', str(fixture.review_brief))
        self.assertEqual(output['route']['api_provider'], 'deepseek')
        self.assertEqual(output['route']['api_fingerprint'],
                         external_launch.route_identity(fixture.config, 'deepseek', 'codex')['api_fingerprint'])
        self.assertNotIn('private-api-key', json.dumps(output))

