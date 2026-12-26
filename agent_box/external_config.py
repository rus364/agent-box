"""Named API connections; CLI identity and credentials have different owners."""
import copy
from dataclasses import dataclass, field, fields
import json
import marshal
import pickle
import posixpath
import re
import threading
from urllib.parse import unquote, urlsplit

from . import agy
from .errors import AgentBoxError
from .sessions import SESSION_ENV

EFFORTS = ('default', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
MCODE_FORMATS = ('openai-completions', 'openai-responses', 'anthropic-messages', 'google-generative-ai')
FREEHAND_EFFORTS = ('none', 'low', 'medium', 'high', 'xhigh', 'max')
API_EFFORTS = {'freehand': ('default', *FREEHAND_EFFORTS),
               'mcode': ('default', 'low', 'medium', 'high', 'xhigh'), 'codex': EFFORTS,
               'claude': ('default', 'low', 'medium', 'high', 'xhigh', 'max'), 'agy': agy.EXTERNAL_EFFORTS}
CODEX_OWNED_CONFIG = {'model', 'model_provider', 'model_providers', 'model_catalog_json',
                      'forced_login_method', 'cli_auth_credentials_store', 'chatgpt_base_url',
                      'profiles', 'profile'}


_SURROGATE = re.compile('[\ud800-\udfff]')


def toml_string(value: str) -> str:
    r"""A TOML basic string for text agent-box writes into a ``-c`` value.

    Codex parses the value portion of ``-c`` as TOML, and ``json.dumps`` is not
    quite that escaper: it writes a non-BMP character as a UTF-16 surrogate
    pair -- two escapes for one emoji -- and TOML rejects a surrogate escape
    because a surrogate is not a Unicode scalar value. It also leaves DEL
    literal when told not to escape non-ASCII, which a basic string forbids.
    Control characters are escaped here and everything else is literal, which
    TOML allows.
    """
    escaped = []
    for char in value:
        if char in '\\"':
            escaped.append("\\" + char)
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\r":
            escaped.append("\\r")
        elif char == "\t":
            escaped.append("\\t")
        elif char < " " or char == "\x7f":
            escaped.append(f"\\u{ord(char):04X}")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def has_toml_spelling(value: str) -> bool:
    """Whether TOML can carry this text at all.

    Only a JSON source can put a lone surrogate in a name or an option -- a
    TOML document cannot hold one -- and no TOML string can spell it: writing
    it would put invalid UTF-8 in the argv Codex parses.
    """
    # Every model ID, name and option passes here, and ASCII text cannot hold a surrogate.
    return value.isascii() or not _SURROGATE.search(value)


def unspelled_path(value, where):
    """Where the first text UTF-8 cannot carry sits, or None.

    Only a hand-written JSON ``\\uXXXX`` escape produces a lone surrogate, and
    it reaches argv, the environment and TOML alike with no representation in
    any of them. The offending key is reported through ``ascii``: text no
    encoding can carry is text no terminal can print either.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and not has_toml_spelling(key):
                return f"{where}.{ascii(key)}"
            found = unspelled_path(item, f"{where}.{key}")
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = unspelled_path(item, f"{where}[{index}]")
            if found:
                return found
    elif isinstance(value, str) and not has_toml_spelling(value):
        return where
    return None


def codex_options(raw, path, *, provider=False):
    """Codex validates native option semantics; agent-box retains API/auth ownership."""
    # A named connection must not strip or redirect the launcher's lock
    # directory in a tool shell after Codex has already started.
    if not provider and isinstance(raw, dict) and 'shell_environment_policy' in raw:
        raise AgentBoxError(f'Invalid {path}.shell_environment_policy: configure the shell in Codex, '
                            'outside the named connection')
    reserved = ({'base_url', 'env_key', 'experimental_bearer_token', 'requires_openai_auth', 'auth'}
                if provider else CODEX_OWNED_CONFIG)
    def valid(value):
        if isinstance(value, dict):
            return all(isinstance(k, str) and k and valid(v) for k, v in value.items())
        if isinstance(value, list):
            return all(valid(v) for v in value)
        return type(value) in (str, bool, int, float)
    if (not isinstance(raw, dict) or not valid(raw) or any(k in reserved for k in raw)
            or not provider and (any('remote' in k for k in raw)
                or isinstance(raw.get('features'), dict) and any('remote' in k for k in raw['features']))):
        raise AgentBoxError(f'Invalid {path}: expected native options without launcher-owned API/auth/Remote Control fields')
    bad_path = unspelled_path(raw, path)
    if bad_path:
        raise AgentBoxError(f'Invalid {bad_path}: TOML cannot carry these characters, '
                            'and Codex parses -c values as TOML')
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError):
        raise AgentBoxError(f'Invalid {path}: expected finite JSON values') from None
    if provider:
        for header_field in ('http_headers', 'env_http_headers'):
            headers = raw.get(header_field, {})
            if (not isinstance(headers, dict) or any(not isinstance(v, str) or
                    k.lower() in {'authorization', 'proxy-authorization', 'x-api-key'} for k, v in headers.items())):
                raise AgentBoxError(f'Invalid {path}.{header_field}: expected string headers without authentication overrides')
    return dict(raw)


def draft_agy_gateway(provider):
    """Resolve the same route while editing an unsaved provider or parsing its catalog."""
    mini = provider.get('mcode', {})
    return agy.gateway_base(provider.get('agy', {}).get('url'), mini.get('url'),
                            mini.get('api_format', MCODE_FORMATS[0]))


def valid_model(model, cli=None, *, gateway=False):
    """A configured ID never carries ``[1m]``; Claude accepts it on an explicit launch ID."""
    if cli == 'mcode':
        return isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]*(?:#(?:thinking|none-thinking))?', model) is not None
    if cli == 'agy':
        return agy.valid_external_model(model, gateway=gateway)
    suffix = r'(?:\[1m\])?' if cli == 'claude' else ''
    return isinstance(model, str) and re.fullmatch(r'~?[A-Za-z0-9][A-Za-z0-9._:/-]*' + suffix, model) is not None


CLI_MODEL_DEFAULTS = {
    'codex': dict(auto_compact_token_limit=0, env={}, supports_parallel_tool_calls=False,
                  supports_reasoning_summaries=False, metadata={}),
    'claude': dict(auto_compact_token_limit=0, env={}),
    'mcode': {},
    'agy': {},
}
SHARED_DEFAULTS = dict(effort='default', supported_efforts=[], context_window=0,
                       max_output_tokens=0, input_modalities=['text'])


def plain_copy(value):
    """An independent copy of configuration data.

    Model lists run to hundreds of entries, and deepcopy of them took longer than the rest of a command.
    """
    try:
        return marshal.loads(marshal.dumps(value, 2))
    except ValueError:
        return copy.deepcopy(value)  # Schema trees hold types, which marshal cannot carry.


def model_defaults():
    """Keep API metadata shared and client tuning separate."""
    return plain_copy(dict(display_name='', **SHARED_DEFAULTS, **CLI_MODEL_DEFAULTS))


def external_model_entry():
    """Null fields follow discovery or the connection; even text-only can be an explicit override."""
    return dict.fromkeys(('display_name', *SHARED_DEFAULTS)) | plain_copy(CLI_MODEL_DEFAULTS) | {'discovered': {}}


def effective_model(entry, defaults):
    manual = {k: v for k, v in entry.items() if v is not None and k != 'discovered'}
    reported = entry.get('discovered', {})
    settings = {**model_defaults(), **defaults, **reported, **manual}
    effort, levels = settings['effort'], settings['supported_efforts']
    if reported.get('supported_efforts') == [] and 'supported_efforts' not in manual:
        if manual.get('effort', 'default') == 'default':
            settings.update(effort='default', effort_unavailable=True)
        else:
            settings['supported_efforts'] = [effort]
    if levels and effort != 'default' and effort not in levels:
        # Compare the final fields' sources. An intermediate list may have been overridden again.
        for layer in (manual, reported, defaults):
            if 'effort' in layer:
                if 'supported_efforts' not in layer:
                    settings['supported_efforts'] = [e for e in EFFORTS[1:] if e in levels or e == effort]
                break
            if 'supported_efforts' in layer:
                settings['effort'] = 'default'
                break
    if reported.get('reasoning_required'):
        if manual.get('effort') == 'none' or 'none' in manual.get('supported_efforts', ()):
            settings['reasoning_required'] = False
        else:
            if settings['effort'] == 'none':
                settings['effort'] = 'default'
            if 'none' in settings['supported_efforts']:
                settings['supported_efforts'] = [level for level in settings['supported_efforts'] if level != 'none']
                if not settings['supported_efforts']:
                    settings['effort_unavailable'] = True
    return settings


def cli_settings(spec, cli):
    """The flat settings one CLI launches with, derived from a shared model entry.

    Claude cannot request an effort outside its own levels, so a shared
    default it lacks becomes the CLI default instead of a launch error. The
    declared list stays whole: narrowed to Claude's levels it could become
    empty, which means "unknown" and would lift the model's restriction.
    """
    flat = {key: spec[key] for key in ('display_name', 'effort', 'supported_efforts', 'context_window',
                                      'max_output_tokens')}
    flat.update(spec[cli])
    if spec.get('reasoning_required'):
        flat['reasoning_required'] = True
    if spec.get('effort_unavailable'):
        flat['effort_unavailable'] = True
    if cli == 'codex':
        flat['input_modalities'] = spec['input_modalities']
    elif cli in ('mcode', 'agy'):
        flat['input_modalities'] = spec['input_modalities']
        flat['env'] = {}
    else:
        flat['effort'] = spec['effort'] if spec['effort'] in API_EFFORTS['claude'] else 'default'
    return flat


def cli_models(models, cli, defaults, *, gateway=False):
    result = {}
    for model, entry in models.items():
        if not valid_model(model, cli, gateway=gateway):
            continue
        if cli == 'claude' and entry.get('effort') not in API_EFFORTS['claude'][1:]:
            # A model-specific native preference is an operator override for this CLI alone.
            effort = entry.get('claude', {}).get('env', {}).get('CLAUDE_CODE_EFFORT_LEVEL')
            if effort:
                entry = {**entry, 'effort': effort}
        result[model] = cli_settings(effective_model(entry, defaults), cli)
        if entry.get('supported_efforts') is None and 'supported_efforts' in entry.get('discovered', {}):
            result[model]['published_effort_limits'] = True
    return result


def parse_env(value, path, cli):
    # Nested commands import integration paths before restoring the parent
    # environment. A second XDG data root would give a worker its own lock.
    # Session markers must come from the CLI that actually started.
    reserved = {*SESSION_ENV, 'HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR',
                'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
                'HERDR_APP_HOME', 'MINIMAX_DATA_DIR', 'MAVIS_DATA_DIR', 'MINIMAX_PROFILE',
                'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_ORG_ID', 'OPENAI_ORGANIZATION',
                'OPENAI_PROJECT_ID', 'CODEX_API_KEY', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                'ANTHROPIC_BASE_URL', 'ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_MODEL',
                'ANTHROPIC_CUSTOM_HEADERS'}
    if not isinstance(value, dict):
        raise AgentBoxError(f'Invalid external provider configuration: {path} must be an environment object')
    for key, item in value.items():
        if (not isinstance(key, str) or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) is None
                or not isinstance(item, str) or '\0' in item or key in reserved
                or (cli == 'agy' and agy.api_environment_name(key))
                or key.startswith(('AGENT_BOX_', 'ANTHROPIC_DEFAULT_', 'CLAUDE_CODE_OAUTH_',
                                   'CLAUDE_CODE_USE_', 'CLAUDE_CODE_API_KEY_'))
                or 'REMOTE_CONTROL' in key):
            raise AgentBoxError(f'Invalid external provider configuration: {path}; invalid or launcher-owned variable')
        if cli == 'claude' and key == 'CLAUDE_CODE_EFFORT_LEVEL' and item not in API_EFFORTS['claude'][1:]:
            raise AgentBoxError(f'Invalid external provider configuration: {path}; invalid Claude effort level')
    return dict(value)


def model_settings(models, model, fallback):
    """An unconfigured ID can use connection defaults without inheriting a sibling's settings."""
    return models.get(model, models.get(model.partition('#')[0].removesuffix('[1m]'), fallback))


def model_default_effort(endpoint, spec, cli, model):
    """A published restriction can rule out a native endpoint default for this model alone."""
    # agy 1.6.0 rejects --effort on the Gateway, even for models that publish a default.
    if cli == 'agy' and not endpoint.url:
        return None
    # Freehand only gets a level explicitly requested for this conversation.
    if cli == 'freehand':
        return None
    if cli == 'mcode' and model.endswith('#none-thinking'):
        return None
    if spec['effort'] != 'default':
        return spec['effort']
    if cli in ('mcode', 'agy'):
        return None
    if cli == 'claude':
        if 'CLAUDE_CODE_EFFORT_LEVEL' in spec['env']:
            return spec['env']['CLAUDE_CODE_EFFORT_LEVEL']
        effort = endpoint.env.get('CLAUDE_CODE_EFFORT_LEVEL')
    else:
        effort = endpoint.config.get('model_reasoning_effort')
    if (spec.get('effort_unavailable') or spec.get('published_effort_limits') and effort not in spec['supported_efforts']
            or spec.get('reasoning_required') and effort == 'none'):
        return None
    return effort


def model_effort_error(endpoint, model, cli, effort):
    if cli == 'agy' and endpoint.url and not agy.valid_external_model(model):
        return 'invalid Antigravity model ID for Gemini. Use a plain model ID'
    spec = model_settings(endpoint.models, model, endpoint.fallback)
    if effort in (None, 'default'):
        effort = model_default_effort(endpoint, spec, cli, model)
    if cli == 'mcode' and (effort is not None and effort not in API_EFFORTS[cli]
                           or endpoint.api_format == 'google-generative-ai' and effort == 'xhigh'
                           or model.endswith('#none-thinking') and (effort or spec.get('reasoning_required'))):
        return 'MiniMax effort or variant conflicts with model settings'
    if cli == 'agy' and effort is not None and effort not in API_EFFORTS[cli]:
        return f'Unsupported Antigravity external effort; use {", ".join(API_EFFORTS[cli])}'
    if (spec.get('reasoning_required') and effort == 'none'
            or (spec['supported_efforts'] or spec.get('effort_unavailable'))
            and effort not in (None, 'default') and effort not in spec['supported_efforts']):
        return f'Requested effort is not supported by configured {cli} model {model}; choose default or a supported level'
    return None


def validate_shared(values, path, *, discovered=False):
    """Check a single source even if another layer currently masks its values."""
    schema = {'display_name': '', **SHARED_DEFAULTS}
    if discovered:
        schema['reasoning_required'] = False
    if not isinstance(values, dict) or any(k not in schema or type(v) is not type(schema[k])
                                           for k, v in values.items()):
        raise AgentBoxError(f'Invalid {path}: invalid model settings')
    efforts = values.get('supported_efforts', [])
    effort = values.get('effort', 'default')
    modalities = values.get('input_modalities', ['text'])
    if (effort not in EFFORTS or any(e not in EFFORTS[1:] for e in efforts) or len(set(efforts)) != len(efforts)
            or efforts and effort != 'default' and effort not in efforts
            or any(m not in ('text', 'image') for m in modalities)
            or len(set(modalities)) != len(modalities)
            or values.get('context_window', 0) < 0 or values.get('max_output_tokens', 0) < 0):
        raise AgentBoxError(f'Invalid {path}: invalid model settings')


def parse_models(raw, path, connection_defaults):
    if not isinstance(raw, dict):
        raise AgentBoxError(f'Invalid external provider configuration: {path} must map model IDs to settings')
    result = {}
    for model, values in raw.items():
        def invalid():
            raise AgentBoxError(f'Invalid external provider configuration: {path}.{model}; invalid model settings')
        defaults = external_model_entry()
        if not valid_model(model) or not isinstance(values, dict) or set(values) - set(defaults):
            invalid()
        spec = {**defaults, **values}
        fields = ('display_name', *SHARED_DEFAULTS)
        validate_shared({k: spec[k] for k in fields if spec[k] is not None}, f'{path}.{model}')
        validate_shared(spec['discovered'], f'{path}.{model}.discovered', discovered=True)
        effective = effective_model(spec, connection_defaults)
        validate_shared({k: effective[k] for k in fields}, f'{path}.{model}')
        for cli, block in CLI_MODEL_DEFAULTS.items():
            if not isinstance(spec[cli], dict) or set(spec[cli]) - set(block):
                invalid()
            spec[cli] = {**defaults[cli], **spec[cli]}
            if any(type(spec[cli][key]) is not type(default) for key, default in block.items()):
                invalid()
        for cli in ('codex', 'claude'):
            context, compact = effective['context_window'], spec[cli]['auto_compact_token_limit']
            if compact < 0 or context and compact >= context:
                invalid()
            spec[cli]['env'] = parse_env(spec[cli]['env'], f'{path}.{model}.{cli}.env', cli)
        # Typed fields have one owner; advanced native metadata fills other slots.
        owned = {'slug', 'display_name', 'default_reasoning_level', 'supported_reasoning_levels',
                 'context_window', 'auto_compact_token_limit', 'input_modalities',
                 'supports_parallel_tool_calls', 'supports_reasoning_summaries'}
        if any(not isinstance(k, str) or k in owned for k in spec['codex']['metadata']):
            invalid()
        try:
            json.dumps(spec['codex']['metadata'], allow_nan=False)
        except (TypeError, ValueError):
            invalid()
        result[model] = spec
    return result


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name) is not None


@dataclass
class Endpoint:
    """``models`` is this CLI's flat view of the provider's list, derived on parse and never saved.

    Launch code reads one CLI's settings, and a route fingerprint covers what
    that CLI would run; the shared list stays the single stored copy.
    """
    url: str = ""
    models: dict[str, dict] = field(default_factory=dict)
    default_model: str = ""
    env: dict[str, str] = field(default_factory=dict)
    fallback: dict = field(default_factory=dict, kw_only=True)


@dataclass
class CodexEndpoint(Endpoint):
    provider_options: dict = field(default_factory=dict)
    config: dict = field(default_factory=dict)


@dataclass
class MCodeEndpoint(Endpoint):
    api_format: str = 'openai-completions'


@dataclass
class ExternalProvider:
    enabled: bool = False
    api_key: str = ""
    models: dict[str, dict] = field(default_factory=dict)
    codex: CodexEndpoint = field(default_factory=CodexEndpoint)
    claude: Endpoint = field(default_factory=Endpoint)
    mcode: MCodeEndpoint = field(default_factory=MCodeEndpoint)
    agy: Endpoint = field(default_factory=Endpoint)
    model_defaults: dict = field(default_factory=lambda: plain_copy(SHARED_DEFAULTS))

    @property
    def agy_gateway(self):
        return agy.gateway_base(self.agy.url, self.mcode.url, self.mcode.api_format)

    def to_dict(self):
        """The saved form: the per-CLI ``models`` and ``fallback`` views are derived on parse."""
        data = {item.name: getattr(self, item.name) for item in fields(self)}
        for cli in CLI_MODEL_DEFAULTS:
            data[cli] = {item.name: getattr(data[cli], item.name) for item in fields(data[cli])
                         if item.name not in ('models', 'fallback')}
        return plain_copy(data)

    def __deepcopy__(self, memo):
        # The same copy as the default, several times faster for a connection with hundreds of models.
        return pickle.loads(pickle.dumps(self, pickle.HIGHEST_PROTOCOL))


def http_endpoint(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        # urlsplit separates components but does not validate URI syntax.
        if (parsed.scheme not in {"http", "https"} or not host
                or parsed.username is not None or parsed.password is not None
                or "?" in url or "#" in url or "\\" in url or "%" in host
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
                or any(c in host for c in '<>"{}|^`')):
            raise ValueError
        parsed.port
    except ValueError:
        # urllib's error text can contain part of the original URL.
        raise ValueError("must be HTTP(S), without credentials, query or fragment") from None
    return parsed


def anthropic_base(url):
    """Anthropic clients append /v1 themselves, including for model discovery."""
    base = url.rstrip('/')
    if urlsplit(base).path.endswith('/v1/messages'):
        base = base.removesuffix('/messages')
    if urlsplit(base).path.endswith('/v1'):
        base = base.removesuffix('/v1').rstrip('/')
    return base


def agy_endpoint_base(url):
    parsed = http_endpoint(url)
    base = url.rstrip('/')
    version = posixpath.basename(posixpath.normpath(unquote(parsed.path)))
    if re.fullmatch(r'v[0-9]+(?:alpha[0-9]*|beta[0-9]*)?', version, re.I):
        raise ValueError('must be versionless; Antigravity adds /v1beta')
    return base


#: Parsed connections by the exact input that produced them. One command builds its configuration
#: several times from the same hundreds of models. The values are pickled, not objects, so that each
#: caller gets its own and no edit reaches another configuration.
_PARSED: dict[bytes, bytes] = {}
_PARSE_LOCK = threading.Lock()


def _input_key(data):
    # marshal format 2 spells values and types alone; later formats also record object identity.
    try:
        return marshal.dumps(data, 2)
    except ValueError:
        return None  # Not plain data, which the parser itself will report.


def parse_connections(data):
    if data is None:
        return {}
    key = _input_key(data)
    # Usage readers can reach the first parse concurrently. Publish both forms together.
    with _PARSE_LOCK:
        parsed = _PARSED.get(key)
        if parsed is None:
            result = _parse_connections(data)
            parsed = pickle.dumps(result, pickle.HIGHEST_PROTOCOL)
            written = _input_key({name: spec.to_dict() for name, spec in result.items()})
            for known in (key, written):
                if known is not None:
                    _PARSED[known] = parsed
            return result
    return pickle.loads(parsed)


def _parse_connections(data):
    def invalid(path):
        raise AgentBoxError(f"Invalid external provider configuration: {path}")
    if not isinstance(data, dict):
        invalid("agents.external_apis must be an object")
    result = {}
    for name, raw in data.items():
        if not valid_name(name):
            invalid("provider name must match [a-z][a-z0-9_-]{0,47}")
        path = f"agents.external_apis.{name}"
        if not isinstance(raw, dict) or set(raw) - {"enabled", "api_key", "models", *CLI_MODEL_DEFAULTS, "model_defaults"}:
            invalid(path)
        unspelled = unspelled_path(raw, path)
        if unspelled:
            invalid(f"{unspelled}: a lone surrogate has no UTF-8 form")
        spec = ExternalProvider()
        for key, kind in (("enabled", bool), ("api_key", str)):
            value = raw.get(key, getattr(spec, key))
            if type(value) is not kind:
                invalid(f"{path}.{key}")
            setattr(spec, key, value)
        if "\0" in spec.api_key:
            invalid(f"{path}.api_key cannot contain a NUL byte")
        fallback = raw.get('model_defaults', {})
        validate_shared(fallback, f'{path}.model_defaults')
        if 'display_name' in fallback:
            invalid(f'{path}.model_defaults.display_name')
        spec.model_defaults.update(fallback)
        spec.models = parse_models(raw.get('models', {}), f'{path}.models', spec.model_defaults)
        for cli in CLI_MODEL_DEFAULTS:
            endpoint = raw.get(cli, {})
            allowed = {'url', 'default_model', 'env'} | ({'provider_options', 'config'} if cli == 'codex' else set())
            if cli == 'mcode':
                allowed = {'url', 'default_model', 'api_format', 'env'}
                if not isinstance(endpoint, dict) or endpoint.get('env') or endpoint.get('api_format', MCODE_FORMATS[0]) not in MCODE_FORMATS:
                    invalid(f'{path}.mcode: choose a supported api_format and leave env empty')
            if not isinstance(endpoint, dict) or set(endpoint) - allowed:
                invalid(f"{path}.{cli}")
            url = endpoint.get("url", "")
            if not isinstance(url, str):
                invalid(f"{path}.{cli}.url")
            if url:
                try:
                    if cli == 'agy':
                        url = agy_endpoint_base(url)
                    else:
                        http_endpoint(url)
                except ValueError as exc:
                    invalid(f'{path}.{cli}.url {exc}')
            gateway = cli == 'agy' and bool(draft_agy_gateway(raw))
            models = cli_models(spec.models, cli, spec.model_defaults, gateway=gateway)
            default = endpoint.get('default_model', '')
            if not isinstance(default, str) or default and default not in models:
                invalid(f'{path}.{cli}.default_model must name a configured model')
            env = parse_env(endpoint.get('env', {}), f'{path}.{cli}.env', cli)
            if cli == 'agy' and env:
                invalid(f'{path}.agy: leave env empty')
            if cli == 'codex':
                parsed_endpoint = CodexEndpoint(url, models, default, env,
                    codex_options(endpoint.get('provider_options', {}), f'{path}.codex.provider_options', provider=True),
                    codex_options(endpoint.get('config', {}), f'{path}.codex.config'))
            elif cli == 'mcode':
                parsed_endpoint = MCodeEndpoint(url, models, default, env, endpoint.get('api_format', MCODE_FORMATS[0]))
            else:
                parsed_endpoint = Endpoint(url, models, default, env)
            parsed_endpoint.fallback = cli_settings(effective_model({}, spec.model_defaults), cli)
            setattr(spec, cli, parsed_endpoint)
            # Bare IDs can also belong to other CLIs. Antigravity checks the
            # effort once a launch or workflow candidate selects a model.
            if cli == 'agy':
                continue
            for model in models:
                if cli == 'mcode' and url and model_effort_error(parsed_endpoint, model, cli, 'default'):
                    entry = spec.models[model]
                    if entry.get('effort') is None and 'effort' in entry.get('discovered', {}):
                        # Keep shared discovery intact for other CLIs and preserve
                        # the supported list for explicit requests on this route.
                        models[model]['effort'] = 'default'
                if (url or cli != 'mcode') and model_effort_error(parsed_endpoint, model, cli, 'default'):
                    invalid(f'{path}.{cli}.models: default effort is not supported')
        result[name] = spec
    return result


def validate_connections(config):
    errors = []
    for name, spec in config.agents.external_apis.items():
        if spec.enabled and (not spec.api_key.strip() or not any(getattr(spec, cli).url for cli in CLI_MODEL_DEFAULTS)):
            errors.append(f"agents.external_apis.{name}.enabled requires an API key and a CLI URL")
    return errors + validate_candidates(config)


def validate_candidates(config):
    """Project overrides can select models, but a session need not carry every host credential."""
    errors = []
    for path, candidate in config.workflow.candidates():
        api, cli = candidate.get('api_provider'), candidate.get('provider')
        # A malformed name is WorkflowConfig.validate's error to report, not a lookup to crash on.
        connection = config.agents.external_apis.get(api) if isinstance(api, str) else None
        model = candidate.get("model")
        if (connection and isinstance(cli, str) and cli in API_EFFORTS
                and isinstance(model, str) and model.strip()):
            if cli == "freehand":
                from .freehand import external_route
                try:
                    endpoint = external_route(connection)
                except AgentBoxError as exc:
                    errors.append(f'{path}: {exc}')
                    continue
            else:
                endpoint = getattr(connection, cli)
            error = model_effort_error(endpoint, model, cli, candidate.get("effort"))
            if error:
                errors.append(f'{path}: {error}')
    return errors


def model_warnings(config):
    """Unknown explicit IDs remain usable, but inherit no catalog metadata."""
    warnings = []
    for path, candidate in config.workflow.candidates():
        api, model = candidate.get('api_provider'), candidate.get('model', '')
        connection = config.agents.external_apis.get(api) if isinstance(api, str) else None
        if (connection and connection.enabled and isinstance(model, str) and model.strip()
                and model.partition('#')[0].removesuffix('[1m]') not in connection.models):
            warnings.append(f'{path}: {candidate["provider"]}@{api}:{model} has no configured model settings; '
                            'shared settings follow the connection defaults; CLI-specific settings use generic defaults. '
                            f'Match the model ID or add it under agents.external_apis.{api}.models.')
    return warnings
