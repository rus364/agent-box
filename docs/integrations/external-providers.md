# External API providers

Open `agent-box config` → **Agents** → **External APIs** → **Add provider**.
Choose a name such as `deepseek`, enter the API key, and set the URLs for
the CLIs you use. Antigravity Gateway shares the MiniMax Chat Completions URL.
Freehand uses the same URL or the Claude URL.
Under **Models**, use **Sync all models from API** for the entire catalog.
To select individual IDs, use **Add from provider list** or **Add model**,
edit the model and choose **Use as default**. All configured CLIs share the
connection’s model list and key. All four URL editors show text as you enter
it. Press Enter to validate the URL and update the draft. Use HTTP(S) URLs
without credentials, queries or fragments. Enable the connection and save.
New connections start disabled.

## Provider model lists

Opening a provider, its **Models** or one of its models asks the provider for
the models it publishes: `GET {Codex URL}/models` (OpenAI shape, Bearer key)
first, then `GET {Claude URL}/v1/models` (Anthropic shape, `x-api-key`).
MiniMax is tried next using its configured format. For `anthropic-messages`,
discovery uses the same prefix as MiniMax Code 0.8 inference. Both
`/tenant/anthropic` and `/tenant/anthropic/v1` select
`/tenant/anthropic/v1/models` for listing and
`/tenant/anthropic/v1/messages` for inference.
Antigravity Gateway shares the MiniMax `GET {mcode URL}/models` request and
Bearer key. Only an explicit Gemini URL adds `GET {agy URL}/v1beta/models`
using `x-goog-api-key`.
The first successful list is shared. DeepSeek's Anthropic URL has none, while its
OpenAI-compatible one does. Pages are followed only on the configured host.
Browsing reuses the list for the same key and URLs during the menu session.
**Sync all models from API** requests it again on every press, also after a
failed fetch. Each page request has a five-second timeout. The key travels only in the
request header; a failure shows a short diagnostic and leaves manual entry.

**Sync all models from API** (shortcut **S** in the Models menu) makes the draft's model IDs match the complete
response. It adds new IDs, refreshes published metadata, removes absent IDs
(including manual entries), and clears any endpoint default naming a removed
model. If a new ID sorts ahead of a surviving implicit default, sync makes the
previous selection explicit so all clients keep it after save. A successful
empty list clears the catalog. An incomplete or invalid
response leaves the draft intact. An incompatible workflow effort also stops
the sync and identifies the affected candidate. A failed request leaves the
last successful list available for individual selection.
Sync checks the total count when supplied. Cursor pages must declare
`has_more`. A link-based response must supply its next URL, explicitly end
the list with `"next": null`, or account for the advertised total.
It tries the next listing endpoint only if the current one answers 404, 405
or 501 on its initial request. Any later page failure stops the sync.
The menu reports the change counts.
Use **Save and apply** to persist the result or **Cancel** to discard it.
Google discovery keeps only models that advertise `generateContent`. A complete
sync removes embedding-only entries even if Google still lists them. Other
catalogs include rolling aliases such as `~vendor/model-latest`, embedding
models and models that only serve a different protocol. The default
and workflow pickers filter IDs by CLI syntax. **Use as default** leaves
MiniMax unchanged for a leading-`~` alias. Check that
your chosen model supports the client's API.

**Model defaults** belongs to the connection. Set a known common context
window, output limit, input modalities, supported efforts or preferred effort
once. The order for each field is a manual model setting, the last published
value saved for that model, the connection default, then the built-in value.
The menu marks values supplied by the API or inherited. Editing a model
field pins it, and **R** on that field resumes inheritance. Existing literal
model settings remain explicit. If the provider drops a field, a full sync
releases its old published value. If a model's levels exclude the inherited
preferred effort, the client uses its default. A more specific preferred effort
adds that level to an inherited list while keeping the other supported levels.
An explicit API declaration that no compatible effort is available limits the
picker and launch to the client default. Setting a manual model override takes
precedence. A missing list continues to use the connection settings.
Claude's endpoint `CLAUDE_CODE_EFFORT_LEVEL` and Codex's endpoint
`model_reasoning_effort` apply only where the published levels allow them.
When a model has no Claude-compatible level, interactive Claude uses
[`auto`](https://code.claude.com/docs/en/model-config#send-no-effort-level)
so the API chooses the effort. With selectable levels, a terminal session
honors changes made through `/effort`. For unattended Claude launches with
published limits and no compatible preference, agent-box keeps `auto`.
With no published values or manual settings, agent-box leaves token limits
and effort unspecified and Codex assumes text input.

Interactive Codex retains its personal profile. When agent-box supplies no
effort override, Codex may send the `model_reasoning_effort` from
`$CODEX_HOME/config.toml`. For example, if the profile selects `high` and a
model accepts only `low`, the catalog still syncs, but the provider may reject
the request. Pass `-c 'model_reasoning_effort="low"'` for that launch or pin
`low` on the model. If the model accepts no effort parameter, remove the
preference from the native profile to let the provider choose. Managed Codex
workflow runs use `--ignore-user-config`.

**Add from provider list** offers the models not configured yet; typing
filters them by ID or name. A chosen model gets the settings the list states:
`display_name`, `supported_efforts` and the provider's default `effort`,
`context_window`, `max_output_tokens` and `input_modalities`. DeepSeek, OpenRouter and Anthropic
state most of these; a plain OpenAI-compatible list gives only IDs. Compaction
thresholds, Codex tool flags, `metadata` and `env` stay manual. A configured
model the list lacks is marked `not listed` while browsing. **Update from API**
deliberately replaces the fields the list states for that model, including
any manual edits to those shared fields. A new effort list also releases the
old published preferred effort. A preferred effort on its own replaces an
incompatible old published enumeration. Browsing and launching never refresh
saved values. CLI-specific overrides remain intact. A listed model is a
suggestion, not proof that the account may use it.

Known routing aliases `openrouter/free` and `openrouter/auto` import only their
labels. Their advertised limits and capabilities do not describe a fixed model;
the menu explains this rather than filling them in. Unknown metadata uses the
normal conservative defaults. Deliberate manual settings, including previously
saved alias settings, remain untouched; review them when the router changes.
Other custom aliases cannot be classified from an arbitrary ID alone: verify
what they route to before adopting the advertised settings.

### Metadata and client mapping

| Published field | Stored setting and client behavior |
| --- | --- |
| DeepSeek `context_window`, OpenRouter `context_length` (or `top_provider.context_length`) | Exact `context_window`; Codex catalog and Claude custom-ID environment |
| Anthropic `max_input_tokens` | Conservative `context_window` from the input limit; no output budget is added to invent a total capacity |
| DeepSeek `max_output_tokens`, OpenRouter `top_provider.max_completion_tokens`, Anthropic model `max_tokens` | `max_output_tokens`; Claude uses the smaller of this ceiling and its 32,000-token unknown-model default. Codex has no mapped output-limit setting; this field is not inserted into its catalog |
| `input_modalities`, OpenRouter `architecture.input_modalities`, Anthropic `capabilities.image_input.supported` | Codex gets the text/image subset. An explicit audio-only list yields no compatible inputs. Missing data inherits the connection setting, initially text. Claude has no equivalent modality setting |
| DeepSeek `effort`, OpenRouter explicit `reasoning.supported_efforts`, Anthropic `capabilities.effort` | Shared effort list/default, Codex catalog and Claude launch effort within each client's vocabulary |
| OpenCode `limit.context`, `limit.output`, `modalities.input` | Context window, output ceiling and supported text/image inputs, including image MIME types |
| OpenCode `capabilities.reasoning.effort` and its typed `default` | Import enumerated efforts and a declared effort default. Reasoning support alone supplies no levels. |
| OpenRouter `reasoning.supported_efforts: null` | The documented gateway effort vocabulary. An omitted enumeration supplies no levels. |
| OpenRouter `reasoning.mandatory: true` | Excludes `none` from inherited settings, agent-box effort choices and launch options even when the provider omits its level list. An explicit model override can allow it. |
| Gateway entries containing only `id`, `model_type` and `ingress_apis` | Model ID. Protocol names provide no numeric limits or effort levels. |
| OpenRouter `supported_parameters` such as `tools` or `reasoning` | Not enough to infer parallel calls, reasoning levels/summaries, freeform patch tools, or Claude thinking/adaptive-thinking behavior; these remain manual |
| Output modalities, DeepSeek `api_capabilities.anthropic_messages.system_prompt_update` | Not mapped: neither describes a supported generic client launch setting |

These are advertised values, not live capability guarantees. OpenRouter limits
may vary by the selected backend even for a fixed model ID. A missing, null,
non-integer or nonpositive token limit stays unknown. We do not synthesize effort
levels from a generic reasoning flag, or enable Claude capability overrides from
unrelated provider flags. See the provider contracts for
[DeepSeek](https://api-docs.deepseek.com/api/list-models/),
[OpenCode](https://opencode.ai/docs/console/api/models/),
[OpenRouter reasoning](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens),
[OpenRouter](https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties),
[its free router](https://openrouter.ai/openrouter/free/providers), and
[Anthropic](https://platform.claude.com/docs/en/api/models/list).

Keys live in the global protected `config.json` (mode `0600`), are masked in the
menu and `config show`, and reach processes through their environment or private
runtime files. Only enabled connections enter session snapshots. Projects may
select an `api_provider` in workflow candidates but cannot define connections,
URLs or keys. Cancel leaves the saved configuration unchanged.

## Launch

For **Freehand 0.1.6**, enable the connection and set its key. Freehand uses
the first matching row below. The selected endpoint supplies the default
model. There is no separate Freehand URL or key setting. For `openai-chat`,
include the service's version in `mcode.url`. For example, `/api/paas/v4`
becomes `/api/paas/v4/chat/completions`.

| Connection settings | Freehand provider | Request path for the example |
| --- | --- | --- |
| `mcode.url=https://gateway.example/team/v1` and `mcode.api_format=openai-completions` (default) | `openai-chat` | `/team/v1/chat/completions` |
| Otherwise, `claude.url=https://gateway.example/team` | `anthropic` | `/team/v1/messages` |

```bash
agent-box ext lab freehand models
agent-box ext lab freehand --model org/model --effort high
agent-box --host ext lab freehand -p 'Read README.md' --json
agent-box ext lab freehand -c
agent-box ext lab freehand --resume SESSION_ID
```

`models` lists IDs from the saved shared catalog. Refresh it under **Models**
in the provider menu. Pass `--model` for an exact ID, including a manual one.
Freehand gets an effort only when you request `none`, `low`, `medium`, `high`,
`xhigh` or `max`. For box setup and account access, see
[Freehand](../usage.md#freehand).

The launch notice identifies the provider, model and connection paying for
the request. Check whether your key is metered or covered by a plan with
the issuer. Quota is unknown. Verified live with Freehand 0.1.6: a MiniMax
plan key on `https://api.minimax.io/v1` through `openai-chat`; MiniMax plans
allow third-party clients. OpenCode Go does not
work: it requires an `x-opencode-session` header that Freehand cannot send.
Kimi Code and GitHub Copilot are not verified. Claude subscriptions cannot pay
for the Anthropic API.

Use `agent-box freehand login` and `agent-box freehand` for ChatGPT sign-in
and subscription usage. Keep metered credentials out of that environment.
A named launch removes inherited provider keys and passes only the connection
key by variable name. A failed request does not switch to another account.

To resume, use the original connection and endpoint. Get an ID from
`agent-box freehand sessions` and pass `--resume ID`. A unique prefix works.
Named launches require an ID for `--resume` because the picker opens after
the account check. Use `-c` only when every session in the current directory
uses this connection, provider and base URL. If the provider or base URL has
changed, start a new conversation. A resumed conversation keeps its model
unless you pass `--model`.

For MiniMax, set `mcode.url` and choose `mcode.api_format` under the named
connection. Choose `openai-completions` (default), `openai-responses`,
`anthropic-messages` or `google-generative-ai`. Use the API base URL,
including any version prefix required by the endpoint. Google model discovery
uses `x-goog-api-key` and follows page tokens at the same URL.

```bash
agent-box ext lab mcode --model org/model
agent-box --host ext lab mcode exec --model org/model --effort high 'Read README.md'
```

Each run selects one model in a disposable profile. The CLI reads the key
through an environment reference. The profile has no saved account or history
to resume on a later launch. Live attach remains available with a detachable
terminal. Use the ordinary `agent-box mcode` command for profile management.
Named connections own the model source and disable the advisor. Use shared
model settings for input modalities, token limits and effort. Leave the
MiniMax endpoint environment empty. Explicit efforts are low, medium, high
and xhigh (Google supports up to high). Select `#thinking` or `#none-thinking`
on a launch ID where supported. The latter suppresses inherited effort and conflicts
with explicit effort or required reasoning. The shared catalog uses base IDs without a variant.

For **Antigravity Gateway**, leave `agy.url` empty. Under **MiniMax Code** on
the same connection, choose `openai-completions` (the default). Enter the base
URL below, set the connection key and add the model under **Models**. Enable
the connection and save. No MiniMax login or separate Gateway key is needed.

| Connection | `mcode.url` | Model ID |
| --- | --- | --- |
| `openrouter` | `https://openrouter.ai/api/v1` | `openrouter/free` |
| `opencode` | `https://opencode.ai/inference/go/openai/v1` | `subq-savant-1.4-free` |

```bash
agent-box ext openrouter agy --model openrouter/free
agent-box ext opencode agy --model subq-savant-1.4-free
```

The provider menu, workflow picker and `agent-box config show` identify the
Gateway route. These examples use Antigravity CLI 1.6.0. It sends the exact
model ID to `/api/v1/chat/completions` on OpenRouter or
`/inference/go/openai/v1/chat/completions` on OpenCode Go.
Every Gateway request carries an `x-opencode-session` header. OpenCode Go
requires it. Reattaching to a running conversation keeps its ID. A fresh
launch gets a new ID.

<a id="gateway-effort"></a>

Antigravity 1.6.0 accepts only the first 32 Gateway models and rejects
`--effort` for all of them. agent-box sends the selected model first and
ignores catalog effort. The workflow picker offers only `default`. Managed
launches omit `--effort` even when a saved candidate specifies a level.
On a standalone launch, an explicit `--effort` reaches the CLI, which refuses it.

For **Gemini**, set `agy.url` to a versionless Gemini-compatible HTTP(S)
base URL such as `https://gateway.example/gemini`. This takes precedence over
`mcode.url`. Antigravity appends `/v1beta`. Use a plain Gemini ID such as
`gemini-test`. Both routes require the named connection's key and an empty
`agy.env`.

```bash
agent-box ext lab agy
agent-box --host ext lab agy --model gemini-test --effort low --output-format json -p 'Read README.md'
```

A standalone named launch uses temporary session settings and supplies the named
key through the environment. It keeps the native Antigravity profile and
conversation history. Use the regular Antigravity launch for account and
conversation management. For print mode, put the prompt immediately after
`-p`, `--print` or `--prompt`, or use `--print='text'`. For example, `-p login`
sends the word `login` as the prompt. Use `--print=--help` or
`--print=--version` to send those flags as literal prompt text. Standalone
arguments and `--` separators are rejected. Resume, Remote Control, custom
settings and explicit modes are unavailable on this route.
[Managed Antigravity roles](workflow.md#managed-antigravity-roles) use private profiles.

```bash
agent-box ext deepseek                 # when the default is Claude or Codex
agent-box ext deepseek codex
agent-box ext deepseek claude --model your-model-id
agent-box --host ext deepseek codex exec 'Inspect this repository'
agent-box --host ext deepseek claude -p 'Inspect this repository'
```

Omitting the CLI selects `agents.default`.
The connection must configure an endpoint for the selected CLI.

The selected CLI's `default_model` starts the session unless `--model` selects
another ID. An empty default uses the first ID accepted by the selected CLI.
Choose a default explicitly
to make selection independent of JSON object ordering. Empty models require an
explicit ID. Configured models supply workflow suggestions; manual IDs remain available. Codex
gets a separate model catalog and Claude gets a replacement model picker whose
Default points at the selected external model. Launches use these configured
definitions; the provider's list is read only by the configuration menu. A
manual, unconfigured ID uses the connection's model defaults.

## Native Codex options

The Codex endpoint has two JSON objects with native Codex option names:

- `provider_options` extends `model_providers.<id>`: query parameters, headers,
  retries, timeouts and transport options.
- `config` supplies session settings such as `web_search` and reasoning behavior.

Both editors show all text, including incomplete JSON, literal
`http_headers` values and `env_http_headers` names. Enter checks JSON syntax
and object type. **Save and apply** validates the options. Use
`env_http_headers` for secret headers. Codex reads each value by name from
the environment. Supply the names' values in the endpoint's masked `env`
map. There is no generic variable expansion in either option object.

```json
{
  "provider_options": {
    "query_params": {"api-version": "YOUR_API_VERSION"},
    "env_http_headers": {"X-Tenant": "TENANT_HEADER"},
    "stream_idle_timeout_ms": 300000
  },
  "env": {
    "TENANT_HEADER": "YOUR_TENANT"
  },
  "config": {
    "web_search": "live"
  }
}
```

`query_params` adds URL parameters; `http_headers` sends HTTP headers. Session
settings are interpreted by Codex, not appended to the URL. Use only options
supported by the installed CLI and endpoint. Agent-box passes their native
values without maintaining a second catalog of supported provider settings.
Nested JSON objects represent native TOML tables; do not use dotted JSON keys.

The URL, API key, selected model/catalog and credential store remain owned by
agent-box. Native options cannot replace API/auth fields or enable Remote
Control. At launch, agent-box moves literal `http_headers` values into private
per-process environment variables. Authentication headers cannot override the
connection's API key. Use non-secret query parameters and session settings.
These appear in CLI arguments. Store API keys in the API-key field and secret
header values in endpoint `env`.

Managed roles resolve executables and helpers on the coordinator's search
path, restored to its original value inside an external session. Endpoint
and model `PATH` overrides apply only to interactive launches. A nested
`--host` launch looks up its CLI, tmux and shell on the original path,
including when switching to another named connection.

All sessions in a checkout must use the same workflow locks. Endpoint and
model `env` cannot set the XDG data, configuration, cache, state or runtime
directories, `HERDR_APP_HOME`, `MINIMAX_DATA_DIR`, `MAVIS_DATA_DIR` or
`MINIMAX_PROFILE`. Set these in the launch environment. Keep Codex
`shell_environment_policy` outside the named connection and let tool
shells inherit the launcher's workflow and configuration paths.

Managed Codex roles use `provider_options`. From `config` they accept only
`model_context_window`, `model_auto_compact_token_limit`, `model_reasoning_effort`,
`model_reasoning_summary`, `model_verbosity` and `model_supports_reasoning_summaries`.
This keeps user-defined tools, plugins and MCP startup commands out of role
launches. Interactive launches use the full endpoint configuration.

Defaults are applied first, then endpoint `config`, then an explicit model's
configured effort, then explicit CLI `-c`/workflow effort. Search defaults to
`disabled`; use `config: {"web_search": "live"}` or the CLI's `--search` when the
endpoint supports the native Responses search tool. A provider's website search
feature alone does not establish API support. This setting cannot translate a
provider-specific search protocol. Native `/model` changes do not restart the
session or reapply endpoint settings.

Native session settings such as `model_context_window` and
`model_auto_compact_token_limit` override the model catalog values. Leave them
unset to use each model's configured context and compaction threshold. They
remain available for deliberate session-wide overrides; agent-box does not
duplicate Codex's configuration schema.

See the [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
and the provider's integration guide, for example
[Kimi with Codex](https://platform.kimi.ai/docs/guide/codex-kimi) or
[Kimi with Claude Code](https://platform.kimi.ai/docs/guide/claude-code-kimi).
Claude retains its native per-process `env` settings; the Codex option objects
are specific to Codex.

## Model settings

A provider's `models` is an object keyed by the model ID and shared by all
configured CLIs. Each entry accepts `display_name`, `effort` (default: `default`),
`supported_efforts` (default: empty/unknown), `context_window` (default: `0`,
CLI default), `max_output_tokens` (default: `0`, unknown) and `input_modalities` (`text`, `image`; default: `text`). A
declared effort list constrains launch requests. Explicit CLI/workflow effort
wins over the model default. Set workflow effort to `default` to use the
model's settings. The provider's `model_defaults` holds shared fallbacks.
A null or omitted model field inherits. The model's `discovered` object
records published fields separately from explicit overrides.

Both named Antigravity routes use the selected model ID. Only the Gemini
route supports effort levels. Choose `default`, `low`, `medium`, `high`, `xhigh`
or `max`. With workflow `default`, Gemini uses the connection's effective
model effort. If that effort is also `default`, the CLI chooses. See the
[Gateway effort limits](#gateway-effort) for standalone and managed launches.
Shared context and token limits can be recorded in the catalog for other CLIs.

Settings one CLI alone uses live in the entry's `codex` and `claude` objects.
Both accept `auto_compact_token_limit` (default: `0`, CLI default) and `env` (a
JSON object of strings). `codex` also accepts `supports_parallel_tool_calls`,
`supports_reasoning_summaries`, and `metadata`.
The latter supplies additional native catalog fields, such as `base_instructions`,
`support_verbosity`, `default_verbosity`, or `truncation_policy`. It cannot
override fields owned by the typed editor. Use fields supported by your installed
Codex; unknown native metadata is passed through, not interpreted by agent-box.
External catalogs default `apply_patch_tool_type` to `null`: a provider that
accepts function tools need not support Codex's custom freeform patch tool.
For an endpoint that supports it, set `"apply_patch_tool_type": "freeform"`
in the model's `codex.metadata` object. Explicit
`null` keeps the conservative default. Other tool support still depends on
the installed Codex and the API.
Additional session config can use ordinary permitted Codex `-c` arguments;
API/profile/catalog and Remote Control ownership remain with agent-box.

Claude receives the exact `context_window` as
`CLAUDE_CODE_MAX_CONTEXT_TOKENS`, without rounding or changing the model ID.
For an unrecognized custom ID without `[1m]`, this corrects the assumed window
while keeping compaction enabled. Claude's own ID resolution limits this setting:
recognized Claude models and bare `claude-` IDs keep their native context rules
while compaction is enabled. Agent-box does not disable compaction, impersonate a
Claude model through `behavesAs`/`modelOverrides`, or declare arbitrary
`_SUPPORTED_CAPABILITIES` to work around those rules.

Configured IDs never carry `[1m]`; an explicit `--model ID[1m]` still selects that
model and retains the requested suffix, without generating a competing context
override. For a real Claude model requiring that suffix, select it explicitly.
For other windows use an untagged custom ID with the correct configured limit.
Explicit endpoint/model environment values override generated context/output
values; a pre-existing startup environment value is also retained unless the
endpoint/model environment replaces it. Claude may cap output below the supplied
limit. Increasing the provider's advertised output ceiling alone does not increase
the generated request budget above 32,000 tokens.

The compaction threshold remains separate, must be below the configured window,
and becomes `CLAUDE_CODE_AUTO_COMPACT_WINDOW`. Claude uses only efforts among its
own levels: a shared default it lacks, such as `minimal`, launches with Claude's
default; a model declaring no level Claude supports accepts only that default.
In an interactive terminal, agent-box passes a configured initial level with
`--effort` so you can change it with `/effort`. Without an initial level,
Claude uses its saved preference or its native default. An explicit launch
request such as `agent-box ext NAME claude --effort high` pins that session
through `CLAUDE_CODE_EFFORT_LEVEL`. Unattended launches also use the environment
for a configured level. A Claude-specific model environment preference takes
precedence over discovery and connection defaults. An explicit typed model
preference or launch option can override it.

Agent-box validates explicit launch requests against `supported_efforts`.
Claude's native picker builds its own list. For example, a model advertising
`low`, `high` and `max` may also show `medium` in Claude. A native selection
or saved preference outside the published levels can be rejected by the API.

Claude's generated context, output, compaction and effort settings apply at
launch. Its `/model` picker does not rerun agent-box: **restart with `--model ID`
when switching models with different limits or tuning**. Codex's catalog carries
per-model context/compaction; native session-wide overrides still win.
See [Claude custom-model context rules](https://code.claude.com/docs/en/model-config#correct-the-window-for-a-gateway-or-custom-model-id)
and [output-limit behavior](https://code.claude.com/docs/en/env-vars#claude_code_max_output_tokens).

`max_output_tokens` is an optional field within the current configuration schema;
existing current-format entries without it load as unknown. No schema identity
changes or historical conversions are introduced. Saved credentials, models and
overrides are not refreshed or rewritten at launch. Existing workspaces need
explicit stop/relaunch to adopt updated runtime code.

Endpoint `env` applies to that CLI only; the model's `env` for that CLI
overrides matching names.
`ANTHROPIC_CUSTOM_HEADERS` is reserved because custom headers can override authentication.
Typed effort/compact values and explicit effort then take priority. Native env
maps are stored in protected config and snapshots. The editor, menu summary
and `config show` mask their values. Only the validated effort name can become
a generated CLI flag.
Native env maps cannot override API credentials,
endpoint/main model selection, integration homes, agent-box identity or Remote
Control. Nested external launches and managed built-in fallbacks restore the
original environment before applying their own settings. Global env remains
independent. Native `/model` switches do not re-run agent-box: restart with
`--model` to apply another model's env or Claude effort/compact defaults.

Claude subagent/small-model env variables, such as `CLAUDE_CODE_SUBAGENT_MODEL`
and `ANTHROPIC_SMALL_FAST_MODEL`, remain user-controlled. They select auxiliary
models on the same API; the main model's capabilities/defaults are not applied
to those models. They are restored at the same process boundary as other env
values. Managed workflow routes describe the main CLI model.

For example, this global definition shows DeepSeek V4 Pro as its model list
described it on 2026-10-12; **Add from provider list** fills the shared fields.
Agent-box does not ship a fixed DeepSeek registry. The empty key and disabled
connection must be configured before use.

```json
{
  "agents": {
    "external_apis": {
      "deepseek": {
        "enabled": false,
        "api_key": "",
        "models": {
          "deepseek-v4-pro": {
            "display_name": "DeepSeek-V4-Pro",
            "effort": "high",
            "supported_efforts": ["low", "high", "max"],
            "context_window": 1048576,
            "input_modalities": ["text"],
            "codex": {
              "supports_parallel_tool_calls": true,
              "supports_reasoning_summaries": true,
              "metadata": {"support_verbosity": true, "default_verbosity": "low"}
            },
            "claude": {"auto_compact_token_limit": 786432}
          }
        },
        "codex": {"url": "https://api.deepseek.com", "default_model": "deepseek-v4-pro"},
        "claude": {
          "url": "https://api.deepseek.com/anthropic",
          "default_model": "deepseek-v4-pro",
          "env": {"API_TIMEOUT_MS": "600000"}
        }
      }
    }
  }
}
```

OpenRouter serves both CLIs from one key: `https://openrouter.ai/api/v1` for
Codex and `https://openrouter.ai/api` for Claude, with model IDs such as
`deepseek/deepseek-v4.1-flash` or `anthropic/claude-opus-5`.

See the provider's [Codex catalog example](https://api-docs.deepseek.com/quick_start/agent_integrations/codex/),
[Claude Code integration](https://api-docs.deepseek.com/quick_start/agent_integrations/claude_code/),
and the [Codex configuration reference](https://developers.openai.com/codex/config-reference).

`--host` runs the installed CLI directly. Inside an existing workspace box it
runs directly in that box. The ordinary launch uses the existing workspace
container, mounts and integrations. Container snapshots map host-local API
addresses through `host.containers.internal`; host-local DNS names retain their
name for TLS and use the existing host-gateway mapping. Host settings remain
unchanged. New snapshots do not modify already running sessions.

Fresh Codex `exec`/`review` and Claude `-p` calls are supported. These two
CLIs reject service, auth, resume, cloud and background-management commands, along with
conflicting Codex profiles/API overrides and Claude `--settings`. Use the
ordinary CLI for those operations. Put literal prompt text after `--` when it
would otherwise look like an option or command.

## Workflow

Workflow model IDs must match the provider's configured catalog to use its
context, compaction and tool settings. `config show`, `config apply`, launch
and `workflow inspect` warn when an external candidate has no matching entry.
Correct the candidate ID or add that model under **External APIs → Models**.
An explicit unlisted model remains allowed and uses the connection defaults;
agent-box never guesses an alias or copies another model's metadata.

Open **Model** for a Codex, Claude Code, MiniMax Code, Antigravity CLI or Freehand
candidate in any role's `models` list or a worker, reviewer or sync `tiers.N` list. The picker includes
built-in models and configured models from enabled API connections, labeled
with their API. Selecting a row saves API and model together; project overrides
pin both, and resetting the model restores inheritance for both. Custom IDs can
be entered for any enabled API. Every candidate needs a model; to stop using one,
remove the candidate. For example, a project may select this global connection:

```json
{
  "workflow": {
    "worker": {
      "models": [
        {
          "provider": "codex",
          "api_provider": "deepseek",
          "model": "your-model-id",
          "effort": "default",
          "speed": "inherit"
        }
      ]
    }
  }
}
```

A native subagent runs on its parent's API. Codex and Claude Code send the child's
requests to the session's endpoint with the session's credentials. A candidate on
another API therefore runs in a separate managed CLI process, and a built-in
candidate called from an external session uses one with
the original API environment restored. Configured candidates for
`workflow delegate`, `workflow review` and `workflow sync` run managed from
external sessions, including launch-time picks of the session's own CLI.
A changed endpoint, a deleted or disabled connection or a missing key fails
before anything runs. With an empty reviewer list, Codex and Claude Code
can launch a fresh native reviewer on the coordinator's own API. MiniMax,
Antigravity and Freehand coordinators require a configured managed reviewer,
including on named APIs. [Antigravity](workflow.md#managed-antigravity-roles)
and [Freehand](workflow.md#managed-freehand-roles) candidates always run managed.

Pinned native profiles use only built-in candidates and are removed when none
remain. With configured candidates, the project Codex reviewer profile requires
a built-in API pick.
Existing role contracts, the reviewer's verdict format, review budgets
and fallback rules still apply. Candidate order keeps its meaning; subscription
usage and exhaustion are ignored for external candidates. In an external
session, built-in quota checks run with the original account, proxy, TLS
and cache settings, including when selecting a fallback. Subscription fast mode
is unsupported for external workflow candidates. Managed review from an external
session needs configured reviewer models. See
[workflow models](workflow.md#models-and-routing).

## API and Remote Control boundaries

Codex endpoints must implement the **Responses API**, including streaming and
tool use; Chat Completions compatibility alone is insufficient. Claude endpoints
must implement the **Anthropic Messages API** and the tool/streaming behavior
Claude Code requires. Structured reports and requested reasoning effort also
need support from the selected API/model. The URL for one CLI need not be the
URL for the other: use each provider's documented endpoint. For example,
DeepSeek documents [Codex integration](https://api-docs.deepseek.com/quick_start/agent_integrations/codex/)
and a separate [Anthropic-compatible API](https://api-docs.deepseek.com/guides/anthropic_api/).
No external proxy or custom CLI build is required by agent-box.

`/model` changes models within the current API. It does not switch between
subscription and external APIs. Start another `ext` process or use a managed
workflow candidate to change API identity.

External Codex launches use its ephemeral credential store, so they neither read
nor delete the saved subscription login. External launches bypass agent-box
Remote Control without starting an app-server or acquiring its slot.
`agent-box --remote-control ext NAME` prints a local-only notice in both
launch modes. Native Remote Control flags passed to the provider are rejected.
Freehand can resume a conversation on its original connection as described
under [Launch](#launch).
Claude's external session settings also disable native RC startup. A normal
session and an external process can coexist without changing the parent's
endpoint, auth, settings or RC lifecycle. See [Remote Control](remote-control.md).

Compatibility evidence for these boundaries is recorded in the
[integration design notes](../design/integrations.md#external-api-providers).
