"""Per-process API selection; user configuration and RC supervisors keep their owners."""
import json
import hashlib
from dataclasses import asdict
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import tomllib

from . import agy, freehand
from .atomicio import atomic_write_json
from .config import AGENT_PROXY_ACTIVE, AGENT_PROXY_VARIABLES, EXTERNAL_AGENTS
from .errors import AgentBoxError
from .external_config import (API_EFFORTS, CODEX_OWNED_CONFIG, codex_options, model_default_effort, model_effort_error,
                              model_settings, toml_string, valid_model, valid_name)
from .paths import SESSION_TEMP_ROOT

API_ENV = 'AGENT_BOX_EXTERNAL_API_KEY'
BASELINE_ENV = 'AGENT_BOX_API_BASELINE'
_AUTH_NAMES = {
    'MCODE_PROVIDER_API_KEY', 'MINIMAX_API_KEY', 'MAVIS_ACCESS_TOKEN', 'MCODE_AUTH_PROVIDER',
    'MCODE_AUTH_BASE_URL', 'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_ORG_ID', 'OPENAI_ORGANIZATION',
    'OPENAI_PROJECT_ID', 'CODEX_API_KEY', API_ENV,
    'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR',
    'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_ANTHROPIC_AWS',
    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_EFFORT_LEVEL',
    'CLAUDE_CODE_SUBAGENT_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL_FORCE', 'CLAUDECODE',
}


def auth_name(name, *, include_agy=False):
    return (name in _AUTH_NAMES or name.startswith(('ANTHROPIC_', 'AGENT_BOX_EXTERNAL_HEADER_'))
            or (include_agy and agy.api_environment_name(name)))


def toml_value(value):
    """One native Codex option, in the TOML Codex parses it as.

    Strings -- the keys of a table included -- go through the project's TOML
    escaper: JSON's escaping is not TOML's, and a value Codex cannot parse is
    a launch that dies before the CLI starts.
    """
    if isinstance(value, dict):
        return '{' + ', '.join(toml_string(k) + '=' + toml_value(v) for k, v in value.items()) + '}'
    if isinstance(value, list):
        return '[' + ', '.join(toml_value(v) for v in value) + ']'
    if isinstance(value, str):
        return toml_string(value)
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def codex_config_arguments(args):
    """Codex can drop global -c values when exec also has -c; keep one ordered list."""
    clean, overrides = [], []
    index = 0
    while index < len(args):
        arg = args[index]
        key, equal, value = arg.partition('=')
        if arg.startswith('-c') and arg != '-c' and not arg.startswith('--'):
            key, equal, value = '-c', '=', arg[2:]
        if key in ('-c', '--config'):
            if not equal:
                index += 1
                value = args[index]
            overrides += ['-c', value]
        else:
            clean.append(arg)
            if key in value_options('codex') and not equal:
                index += 1
                clean.append(args[index])
        index += 1
    return clean, overrides


def builtin_environment(environment, *, keep_agy_shell=False):
    """Restore the environment before ext, including opt-in built-in API keys."""
    env = {k: v for k, v in environment.items() if not k.startswith(freehand.KEY_PREFIX)}
    baseline = env.pop(BASELINE_ENV, None)
    if baseline:
        try:
            original = json.loads(Path(baseline).read_text())
            if (not isinstance(original, dict) or
                    any(not isinstance(k, str) or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', k) is None
                        or v is not None and not isinstance(v, str) for k, v in original.items())):
                raise ValueError
        except (OSError, ValueError, TypeError):
            raise AgentBoxError('Cannot restore the parent API environment; restart through agent-box ext') from None
        env = {k: v for k, v in env.items() if not auth_name(k) and k not in original}
        env.update({k: v for k, v in original.items() if v is not None})
        # Bash drops the inherited-directory marker. Restore it alongside
        # the account so a nested --profile can select a different one.
        from . import mcode
        if env.get(mcode.BROKER) and mcode.DATA_ENV in original:
            aliases = (mcode.DATA_ENV, "MAVIS_DATA_DIR")
            override = next((environment[key] for key in aliases if environment.get(key)), None)
            if override and override != str(Path(baseline).parent / "profile"):
                env[mcode.DATA_ENV] = override
                env.pop("MAVIS_DATA_DIR", None)
                env.pop(mcode.PROFILE_DIR_ENV, None)
                env.pop("__MAVIS_RUNTIME_MANAGED", None)
            elif any(env.get(key) for key in aliases):
                env["__MAVIS_RUNTIME_MANAGED"] = "1"
    if not keep_agy_shell:
        agy.clear_workflow_shell(env)
    return env


def tracker_transport(name):
    """urllib accepts mixed-case proxy names and gives lowercase names precedence."""
    return (name.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
            or name in {"SSL_CERT_FILE", "SSL_CERT_DIR", "REQUEST_METHOD"})


def connection(config, name, cli):
    if not valid_name(name):
        raise AgentBoxError("External launch requires a valid provider name")
    if cli not in EXTERNAL_AGENTS:
        raise AgentBoxError(f"ext {name} does not support {cli}. Specify {' or '.join(EXTERNAL_AGENTS)} after the provider name.")
    spec = config.agents.external_apis.get(name)
    if spec is None or not spec.enabled:
        raise AgentBoxError(f'External provider {name} is missing or disabled; configure External API providers')
    # A Freehand coordinator's snapshot omits the active connection key for every harness.
    spec = freehand.keyed_connection(config, name)
    if cli == "freehand":
        endpoint = freehand.external_route(spec)
    else:
        endpoint = getattr(spec, cli)
    if not spec.api_key.strip() or not (endpoint.url or cli == 'agy' and spec.agy_gateway):
        if cli == 'freehand':
            raise AgentBoxError(f'External provider {name} requires an API key. Check the connection in agent-box config.')
        urls = 'either agy.url or an openai-completions mcode.url' if cli == 'agy' else f'a {cli} URL'
        raise AgentBoxError(f'External provider {name} requires an API key and {urls}')
    return spec, endpoint


def route_identity(config, name, cli):
    spec, endpoint = connection(config, name, cli)
    # Credentials stay private; rotation does not change the routed endpoint.
    definition = asdict(endpoint)
    if cli == 'agy' and (gateway := spec.agy_gateway):
        definition['gateway'] = gateway
    payload = json.dumps([name, cli, definition], sort_keys=True).encode()
    return {'api_provider': name, 'api_fingerprint': hashlib.sha256(payload).hexdigest(),
            **({'transport': endpoint.provider} if cli == 'freehand' else {})}


def check_route(config, route, *, environment=None):
    identity = route_identity(config, route['api_provider'], route['provider'])
    if route.get('api_fingerprint') and route['api_fingerprint'] != identity['api_fingerprint']:
        raise AgentBoxError('External API definition changed after prepare; prepare a new route before execution')
    check_external_speed(config, route, environment=environment)
    return identity


def check_external_speed(config, route, *, environment=None):
    """Inspection and preflight share launch settings even when the snapshot omits the key."""
    if route.get('speed') != 'fast' or not valid_name(route.get('api_provider')):
        return
    spec = config.agents.external_apis.get(route['api_provider'])
    if not spec or not spec.enabled:
        return
    if route['provider'] == 'codex':
        settings = model_settings(spec.codex.models, route['model'], spec.codex.fallback)
        codex_service_tiers(settings['metadata'])
    elif route['provider'] == 'claude':
        from .provider_runner import check_claude_fast
        env = builtin_environment(os.environ) if environment is None else environment
        _, overrides = model_environment(spec.claude, route['model'], env, managed=True)
        # Named launches clear ambient cloud selectors before applying the model's settings.
        return check_claude_fast({k: v for k, v in env.items() if not auth_name(k)} | overrides)


def codex_service_tiers(metadata):
    tiers = metadata.get('service_tiers', [])
    if not isinstance(tiers, list) or not all(isinstance(tier, dict) for tier in tiers):
        raise AgentBoxError('Codex service_tiers metadata must be a list of objects')
    return tiers


def check_model_effort(config, route):
    if route.get('api_provider') and route.get('model'):
        _, endpoint = connection(config, route['api_provider'], route['provider'])
        error = model_effort_error(endpoint, route['model'], route['provider'], route.get('effort'))
        if error:
            raise AgentBoxError(error)


def value_options(cli):
    return ({'--model', '-m', '--config', '-c', '--image', '-i', '--cd', '-C', '--sandbox', '-s',
             '--output-schema', '--output-last-message', '-o', '--base', '--commit', '--title',
             '--ask-for-approval', '-a', '--add-dir', '--enable', '--disable', '--effort'}
            if cli == 'codex' else {'--model', '--effort', '--name', '-n', '--add-dir',
             '--mcp-config', '--agent', '--agents', '--permission-mode', '--tools', '--allowedTools',
             '--allowed-tools', '--disallowedTools', '--disallowed-tools', '--append-system-prompt',
             '--system-prompt', '--output-format', '--input-format', '--json-schema', '--max-turns',
             '--settings', '--setting-sources'})


def invocation_settings(cli, args, *, managed=False):
    """Read model/effort and enforce launch ownership in one argument walk."""
    if cli == 'mcode':
        from .mcode_launch import arguments
        model, effort, rest = arguments(args)
        return model, effort, 'exec' in rest
    if cli == 'agy':
        model, effort, _, headless = agy.external_arguments(args)
        return model, effort, headless
    model, effort = None, None
    commands = ({'agents', 'login', 'logout', 'mcp', 'plugin',
                'app-server', 'remote-control', 'completion', 'update', 'doctor', 'sandbox',
                'debug', 'apply', 'a', 'resume', 'fork', 'queue', 'archive', 'delete',
                'migrate-rollouts', 'unarchive', 'cloud', 'exec-server', 'features', 'help'}
                if cli == 'codex' else {'agents', 'auth', 'mcp', 'plugin', 'doctor',
                'attach', 'logs', 'stop', 'rm', 'import', 'install', 'auto-mode', 'gateway',
                'plugins', 'project', 'respawn', 'setup-token', 'kill', 'ultrareview', 'upgrade', 'update'})
    blocked = ({'--remote', '--remote-auth-token-env', '--oss', '--local-provider', '--profile', '-p'}
               if cli == 'codex' else
               {'--remote-control', '--rc', '--cloud', '--teleport', '--settings', '--setting-sources',
                '--resume', '-r', '--continue', '-c', '--fork-session', '--from-pr', '--session-id',
                '--environment', '--tmux', '--background', '--bg'})
    if managed:
        blocked.discard('--settings')
        blocked.discard('--setting-sources')
    values = value_options(cli)
    index, subcommand, print_mode, positionals = 0, None, False, []
    headless = False
    while index < len(args):
        arg = args[index]
        if arg == '--':
            break
        key, equal, value = arg.partition('=')
        if cli == 'claude' and arg.startswith('-') and not arg.startswith('--'):
            for flag in arg[1:]:
                if flag in 'rc':
                    raise AgentBoxError('ext cannot resume another session')
                if flag == 'p':
                    print_mode = True
                # These consume the rest as a value, not as more short flags.
                if flag in 'dnw' or flag not in 'phv':
                    break
        compact = ('-p',) if cli == 'codex' else ('-r', '-c')
        if (key in blocked or (arg.startswith(compact) and not arg.startswith('--'))
                or key.startswith('--remote-control')):
            raise AgentBoxError('ext cannot override API/profile/Remote Control or resume another session')
        if cli == 'codex' and arg.startswith('-c') and arg != '-c' and not arg.startswith('--'):
            key, equal, value = '-c', '=', arg[2:]
        if cli == 'codex' and arg.startswith('-m') and arg != '-m' and not arg.startswith('--'):
            key, equal, value = '-m', '=', arg[2:]
        if key in values and not equal:
            index += 1
            if index == len(args):
                raise AgentBoxError('External CLI option needs a value')
            value = args[index]
        if key in {'--model', '-m'}:
            model = value
        if cli == 'claude' and key == '--effort':
            effort = value
        if cli == 'claude' and key in {'-p', '--print'}:
            print_mode = True
        if cli == 'claude' and key in {'--init-only', '--sdk-url', '--dry-run', '--yes'}:
            headless = True
        if cli == 'codex' and key in {'-c', '--config'}:
            field = value.partition('=')[0].strip()
            try:
                root = next(iter(tomllib.loads(field + '=0')))
            except (ValueError, StopIteration):
                raise AgentBoxError('Invalid external CLI configuration override') from None
            # The root key only: a later segment can be a name the user chose,
            # and a desktop MCP called `remote_dev` is not a Remote Control
            # setting. Remote Control keys Codex keeps under `features` are
            # refused as native options just below.
            if root in CODEX_OWNED_CONFIG or 'remote' in root:
                raise AgentBoxError('ext owns API/model catalog and Remote Control settings; use --model for the model')
            if root == 'features':
                try:
                    codex_options(tomllib.loads(value), 'Codex override')
                except ValueError:
                    raise AgentBoxError('Invalid Codex feature override; use native TOML values') from None
            if root == 'model_reasoning_effort':
                try:
                    effort = tomllib.loads(value)['model_reasoning_effort']
                except ValueError:
                    # Codex accepts a bare string when TOML value parsing fails.
                    effort = value.partition('=')[2].strip()
        if key in {'--enable', '--disable'} and 'remote' in value:
            raise AgentBoxError('ext cannot override Remote Control features')
        if not arg.startswith('-'):
            if cli == 'codex' and subcommand is None and not positionals and arg in {'exec', 'e', 'review'}:
                subcommand = arg
                commands = {'resume'} if arg in {'exec', 'e'} else set()
            elif cli == 'codex' and subcommand in {'exec', 'e'} and not positionals and arg == 'review':
                subcommand, commands = 'review', set()
            else:
                # Check every unconsumed positional: an unknown value-taking option
                # must not hide a following management command.
                positionals.append(arg)
                if cli == 'codex' and arg in commands:
                    raise AgentBoxError('ext cannot run service, authentication or resume commands')
        index += 1
    if cli == 'claude' and not print_mode and any(arg in commands for arg in positionals):
        raise AgentBoxError('ext cannot run service, authentication or resume commands')
    return model, effort, print_mode or headless


def selected_model(config, name, cli, args):
    _, endpoint = connection(config, name, cli)
    if cli == 'freehand':
        return freehand_model(endpoint, freehand.invocation(args, external=True))
    model, effort, _ = invocation_settings(cli, args)
    return checked_model(endpoint, cli, model, effort)


def freehand_model(endpoint, call, model=None):
    # Freehand checks effort against the saved model. Supplying a connection
    # default on resume would replace that model, even on the same account.
    if call.resume is not None and call.model is None and model is None:
        return None
    return checked_model(endpoint, 'freehand', model or call.model, call.effort)


def checked_model(endpoint, cli, model, effort):
    model = choose_model(endpoint, cli, model)
    error = model_effort_error(endpoint, model, cli, effort)
    if error:
        raise AgentBoxError(error)
    return model


def choose_model(endpoint, cli, model):
    if model is None:
        model = endpoint.default_model or next(iter(endpoint.models), None)
    if not valid_model(model, cli, gateway=cli == 'agy' and not endpoint.url):
        if cli == 'agy' and endpoint.url:
            raise AgentBoxError('Antigravity ext requires a plain model ID: configure models or pass --model ID')
        raise AgentBoxError('External launch requires a model ID: configure models or pass --model ID')
    return model


def catalog(models):
    return {'models': [{
        'slug': model, 'display_name': spec['display_name'] or model, 'description': 'Configured external model',
        'default_reasoning_level': None if spec['effort'] == 'default' else spec['effort'],
        'supported_reasoning_levels': [{'effort': e, 'description': e} for e in spec['supported_efforts']],
        'shell_type': 'shell_command', 'visibility': 'list', 'supported_in_api': True, 'priority': i,
        'base_instructions': 'Follow the user request and repository instructions. Use tools when needed and verify changes.',
        'supports_reasoning_summaries': spec['supports_reasoning_summaries'], 'support_verbosity': False, 'default_verbosity': None,
        'apply_patch_tool_type': None, 'web_search_tool_type': 'text',
        'truncation_policy': {'mode': 'tokens', 'limit': 10000},
        'supports_parallel_tool_calls': spec['supports_parallel_tool_calls'],
        'context_window': spec['context_window'] or None,
        'auto_compact_token_limit': spec['auto_compact_token_limit'] or None,
        'input_modalities': spec['input_modalities'], 'experimental_supported_tools': [], 'supports_search_tool': False,
        **spec['metadata'],
    } for i, (model, spec) in enumerate(models.items())]}


def model_environment(endpoint, model, original, *, managed):
    """Resolve the same connection and model overrides for preflight and execution."""
    settings = model_settings(endpoint.models, model, endpoint.fallback)
    custom_env = {**endpoint.env, **settings['env']}
    if original.get(AGENT_PROXY_ACTIVE) == "1":
        for key in (*AGENT_PROXY_VARIABLES, AGENT_PROXY_ACTIVE):
            custom_env.pop(key, None)
    if managed:
        # Claude reapplies --settings env to helpers after the process starts.
        from .provider_runner import managed_environment
        custom_env = managed_environment(custom_env)
        # Keep the coordinator's CLI and helper lookup, including in
        # Claude's settings file which can override the process environment.
        custom_env = {k: v for k, v in custom_env.items() if k != "PATH" and not k.startswith("GIT_")}
    return settings, custom_env


def prepare(command, name, cli, config, directory, environment, *, model=None, terminal=False,
            private_names=None, speed="inherit"):
    """Shared by the interactive wrapper and managed exec/-p; secrets stay in env/files."""
    spec, endpoint = connection(config, name, cli)
    wrapper = []
    if cli == 'mcode':
        from .runtime import helper_arguments
        for container in (False, True):
            args = helper_arguments(command, container=container)
            if len(args) >= 3 and args[0] == '_mcode-start':
                wrapper, command = command[:len(command) - len(args) + 2], args[2:]
                break
    elif cli == 'agy':
        from .agy_bridge import split_command
        wrapper, command = split_command(command)
    managed = model is not None
    if cli == 'freehand':
        call = freehand.invocation(command[1:], external=True)
        model = freehand_model(endpoint, call, model)
    else:
        if cli == 'agy':
            explicit_model, effort, agy_args, headless = agy.external_arguments(command[1:])
        else:
            explicit_model, effort, headless = invocation_settings(cli, command[1:], managed=managed)
        model = checked_model(endpoint, cli, model or explicit_model, effort)
    # _external is still starting the verified conversation.
    original = builtin_environment(environment, keep_agy_shell=cli == 'agy' and not managed)
    from .herdr import IDENTITY_ENV
    for key in IDENTITY_ENV:
        original.pop(key, None)
    if cli == 'freehand':
        env = {k: v for k, v in original.items() if not auth_name(k)}
        variable = freehand.bind_key(config, name, env)
        if private_names is not None:
            private_names.add(variable)
        flags = ['--provider', endpoint.provider, '--api-base', endpoint.url, '--api-key-env', variable]
        if model is not None:
            flags.extend(['--model', model])
        if call.effort:
            flags.extend(['--effort', call.effort])
        return [command[0], *flags, *freehand.resume_arguments(call, name=name, route=endpoint)], env
    settings, custom_env = model_environment(endpoint, model, original, managed=managed)
    default_effort = model_default_effort(endpoint, settings, cli, model)
    if private_names is not None:
        # Only explicit endpoint/model settings can carry custom credentials.
        private_names.update(custom_env)
    if cli == 'claude':
        # Native env overrides are deliberate. Discovery supplies defaults only;
        # neither context nor output capacity implies a compaction threshold.
        if settings['context_window'] and not model.endswith('[1m]'):
            custom_env.setdefault('CLAUDE_CODE_MAX_CONTEXT_TOKENS',
                                  original.get('CLAUDE_CODE_MAX_CONTEXT_TOKENS') or str(settings['context_window']))
        if settings['max_output_tokens']:
            custom_env.setdefault('CLAUDE_CODE_MAX_OUTPUT_TOKENS',
                                  original.get('CLAUDE_CODE_MAX_OUTPUT_TOKENS') or str(min(32000, settings['max_output_tokens'])))
        custom_env.pop('CLAUDE_CODE_EFFORT_LEVEL', None)
        levels = settings['supported_efforts']
        interactive = terminal and not headless
        default_only = settings.get('effort_unavailable') or (levels and set(levels).isdisjoint(API_EFFORTS['claude'][1:]))
        level = default_effort if effort in (None, 'default') else effort
        if interactive and effort is None and not default_only:
            # A launch flag supplies the initial level but yields to /effort.
            if default_effort:
                command = [command[0], '--effort', default_effort, *command[1:]]
        elif level:
            custom_env['CLAUDE_CODE_EFFORT_LEVEL'] = level
        elif settings.get('published_effort_limits') or (interactive and default_only):
            # Without auto Claude can send an implicit or saved level.
            custom_env['CLAUDE_CODE_EFFORT_LEVEL'] = 'auto'
        if settings['auto_compact_token_limit']:
            custom_env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'] = str(settings['auto_compact_token_limit'])
    directory = Path(directory)
    if cli == 'mcode':
        from . import mcode
        profile = directory / 'profile'
        profile.mkdir(mode=0o700)
        custom_env.update({mcode.DATA_ENV: str(profile), mcode.PROFILE_DIR_ENV: '', 'MINIMAX_PROFILE': '',
                           'MAVIS_DATA_DIR': ''})
        # Bash drops the region even when the connection did not override it.
        if 'MAVIS_REGION' in original:
            custom_env.setdefault('MAVIS_REGION', original['MAVIS_REGION'])
    elif cli == 'agy':
        # Record all overrides, even originally absent ones, so nested
        # launches can restore the account before selecting another route.
        run = original.get('AGENT_BOX_RUNTIME_CONFIG') or directory
        agy_settings, agy_model, overrides = agy.external_launch(spec, model, run)
        custom_env.update(overrides)
    hidden = {k: v for k, v in original.items() if auth_name(k, include_agy=cli == 'agy')}
    baseline = directory / 'api-baseline.json'
    atomic_write_json(baseline, {**hidden, **{k: original.get(k) for k in custom_env}}, 0o600)
    env = {k: v for k, v in original.items() if k not in hidden}
    env[BASELINE_ENV] = str(baseline)
    env.update(custom_env)
    if cli == 'agy':
        snapshot = original.get('AGENT_BOX_RUNTIME_CONFIG')
        if snapshot and not managed and not original.get('AGENT_BOX_MANAGED_ROLE'):
            from .agy_settings import session_permissions
            from .runtime import warn
            report = []
            if permissions := session_permissions(config, agy_args, Path(snapshot), report=report):
                agy_settings['permissions'] = permissions
            for problem in report:
                warn(problem)
        path = directory / 'agy-settings.json'
        atomic_write_json(path, agy_settings, 0o600)
        flags = ['--settings', str(path), '--model', agy_model]
        level = default_effort if effort in (None, 'default') else effort
        if level:
            flags.extend(['--effort', level])
        return [*wrapper, command[0], *flags, *agy_args], env
    if cli == 'mcode':
        from .mcode_launch import arguments, external
        _, _, args = arguments(command[1:])
        env[API_ENV] = spec.api_key
        level = default_effort if effort in (None, 'default') else effort
        target, _ = external(profile, endpoint, model, settings, level, API_ENV)
        flags = ['--model', target, '--advisor', 'off']
        if level and args[:1] == ['exec']:
            flags.extend(['--effort', level])
        offset = 1 if args[:1] == ['exec'] else 0
        return [*wrapper, command[0], *args[:offset], *flags, *args[offset:]], env
    models = {**endpoint.models, model: settings}
    if cli == 'claude' and model.endswith('[1m]'):
        models.pop(model.removesuffix('[1m]'), None)
    args = list(command[1:])
    boundary = args.index('--') if '--' in args else len(args)
    before, tail = args[:boundary], args[boundary:]
    if cli == 'codex':
        env[API_ENV] = spec.api_key
        path = directory / 'models.json'
        entries = catalog(models)
        if managed and speed == 'fast':
            # Codex silently drops a tier missing from the selected catalog entry.
            # Limit the opt-in to this request and preserve user-supplied tier metadata.
            selected = next(entry for entry in entries['models'] if entry['slug'] == model)
            tiers = codex_service_tiers(selected)
            if not any(tier.get('id') == 'priority' for tier in tiers):
                selected['service_tiers'] = [*tiers, {'id': 'priority', 'name': 'Fast',
                                                      'description': 'Request priority processing'}]
        atomic_write_json(path, entries, 0o600)
        table = {'name': name, 'wire_api': 'responses', 'supports_websockets': False,
                 **endpoint.provider_options, 'base_url': endpoint.url,
                 'env_key': API_ENV, 'requires_openai_auth': False}
        headers = dict(table.get('env_http_headers', {}))
        for index, (header, value) in enumerate(table.pop('http_headers', {}).items()):
            variable = f'AGENT_BOX_EXTERNAL_HEADER_{index}'
            env[variable] = value
            headers[header] = variable
        if headers:
            table['env_http_headers'] = headers
            if private_names is not None:
                private_names.update(headers.values())
        # Native config can start MCP commands or plugins outside a role's
        # sandbox. Carry only model settings into managed processes.
        native = endpoint.config
        if managed:
            native = {k: v for k, v in native.items() if k in {
                'model_context_window', 'model_auto_compact_token_limit', 'model_reasoning_effort',
                'model_reasoning_summary', 'model_verbosity', 'model_supports_reasoning_summaries'}}
        options = {'web_search': 'disabled', **native,
                   'model': model, 'model_provider': 'agent_box_external',
                   'model_providers': {'agent_box_external': table},
                   # An external API must never read/delete the subscription login.
                   'cli_auth_credentials_store': 'ephemeral',
                   'model_catalog_json': str(path)}
        if default_effort is None:
            options.pop('model_reasoning_effort', None)
        else:
            options['model_reasoning_effort'] = default_effort
        overrides = [(key if re.fullmatch(r'[A-Za-z0-9_-]+', key) else toml_string(key))
                     + '=' + toml_value(value) for key, value in options.items()]
        before, explicit = codex_config_arguments(before)
        return [command[0], *[arg for value in overrides for arg in ('-c', value)],
                *explicit, *before, *tail], env
    clean = {k: '' for k in _AUTH_NAMES | {k for k in original if k.startswith('ANTHROPIC_')}}
    clean.update(custom_env)
    clean.update({'ANTHROPIC_API_KEY': spec.api_key, 'ANTHROPIC_BASE_URL': endpoint.url,
                  'ANTHROPIC_MODEL': model, 'ANTHROPIC_DEFAULT_MODEL': model})
    for family in ('OPUS', 'SONNET', 'HAIKU', 'FABLE'):
        clean['ANTHROPIC_DEFAULT_' + family + '_MODEL'] = model
    env.update(clean)
    settings = {'env': clean, 'apiKeyHelper': '', 'model': model,
                'disableRemoteControl': True, 'remoteControlAtStartup': False,
                'modelPicker': {'replaceBuiltInOptions': True, 'options': [
                    {'model': m, **({'label': s['display_name']} if s['display_name'] else {})}
                    for m, s in models.items()]}}
    # Managed speed settings use the same single --settings argument.
    if '--settings' in before:
        i = before.index('--settings')
        settings = {**json.loads(before[i + 1]), **settings}
        del before[i:i + 2]
    if managed and settings.get('fastMode'):
        from .provider_runner import check_claude_fast
        if check_claude_fast(env):
            settings.pop('fastMode')
    path = directory / 'claude-settings.json'
    atomic_write_json(path, settings, 0o600)
    return [command[0], *before, '--settings', str(path),
            *([] if model_option(before, cli) else ['--model', model]), *tail], env


def model_option(args, cli):
    return any(a == '--model' or a.startswith('--model=') or
               (cli == 'codex' and a.startswith('-m') and not a.startswith('--')) for a in args)


def main(args):
    no_daemon = args[:1] == ['--codex-no-daemon']
    if no_daemon:
        args = args[1:]
    if len(args) < 3:
        raise AgentBoxError('Invalid internal external launch')
    name, cli, *command = args
    from .config import effective_config
    from . import host_k3s
    config = effective_config(include_project=False)
    with tempfile.TemporaryDirectory(prefix='ab-api-', dir=SESSION_TEMP_ROOT) as temp:
        command, env = prepare(command, name, cli, config, temp, os.environ, terminal=sys.stdout.isatty())
        if cli == 'freehand':
            provider = command[command.index('--provider') + 1]
            model = command[command.index('--model') + 1] if '--model' in command else "kept from the session"
            print(f"agent-box: Freehand {provider} · model {model} · "
                  f"billing: API key of connection {name} (the issuer decides metered or plan; quota unknown)", file=sys.stderr)
        if no_daemon and cli == 'codex':
            from .herdr import codex_args
            command = codex_args(command, env=env)
        process = host_k3s.popen(command, env=env)
        previous = {}
        def forward(signum, frame):
            process.send_signal(signum)
        try:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                previous[sig] = signal.signal(sig, forward)
            return process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
