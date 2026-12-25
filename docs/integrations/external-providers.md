# External API providers

Use your own API keys and endpoints, for launches and workflow roles. In
`agent-box config` → **Agents** → **External APIs** → **Add provider**, choose a
name such as `deepseek`, enter the key and set the URL of each CLI you use
(HTTP(S), without credentials, queries or fragments). Add models under **Models**,
enable the connection and save; new connections start disabled. All CLIs of a
connection share its key and model list. Antigravity Gateway uses the MiniMax
Chat Completions URL; Freehand uses that or the Claude URL.

Keys are stored in the global `config.json` (mode 0600), masked in the menu and
`config show`, and passed by environment or private files. Only enabled connections
enter session snapshots. Projects may pick `api_provider` in workflow candidates but
cannot define connections, URLs or keys.

## Provider model lists

Opening a provider or its models asks the provider for its list: `GET {Codex
URL}/models`, then `GET {Claude URL}/v1/models`, then the MiniMax format
(Antigravity Gateway shares it); only an explicit Gemini URL adds
`GET {agy URL}/v1beta/models`, keeping models that support `generateContent`. The
first successful list is used. The key travels only in request headers and further pages
are followed only on the configured host; a failure
leaves manual entry. A listed model is a suggestion, not proof your account may use
it.

- **Add from provider list** adds chosen models with the published name, efforts,
  context window, output limit and input modalities.
- **Sync all models from API** (**S**) makes the draft's IDs match the complete
  response: adds, refreshes, and removes absent IDs, including manual ones and
  defaults pointing at them. An incomplete or invalid response, or an incompatible
  workflow effort, changes nothing.
- **Update from API** replaces one model's published fields, including your edits
  to them.

Then **Save and apply**, or **Cancel**. Browsing and launching never refresh saved
values. Check that a chosen model supports the client's API. Routers
`openrouter/free` and `openrouter/auto` import only their labels, because their
limits describe no fixed model. Published limits are advertised values, not
guarantees; missing or invalid limits stay unknown, and a reasoning flag alone gives
no effort levels.

**Model defaults** on the connection set a context window, output limit,
modalities, efforts or preferred effort once. Priority per field: your manual model
setting, the published value, the connection default, the built-in value. **R** on a
field resumes inheritance. If a model's levels exclude an inherited preferred
effort, the client default applies; a preference set more specifically than the
levels is added to them. Claude's `CLAUDE_CODE_EFFORT_LEVEL` and Codex's
`model_reasoning_effort` in endpoint settings apply only where the levels allow them.
Interactive Codex keeps your profile's `model_reasoning_effort`; if the model does
not accept it, pass `-c 'model_reasoning_effort="low"'`, pin an effort on the model,
or remove the preference.

## Launch

```bash
agent-box ext deepseek                 # the default agent (agents.default)
agent-box ext deepseek codex
agent-box ext deepseek claude --model your-model-id
agent-box --host ext deepseek codex exec 'Inspect this repository'
agent-box --host ext deepseek claude -p 'Inspect this repository'
```

The connection must set an endpoint for the CLI. Without `--model` the CLI's
`default_model` is used, otherwise the first ID it accepts; set a default to be
explicit. A manual, unlisted ID uses the connection defaults. Codex gets its own
model catalog and Claude a model picker whose Default is your model. In a box,
host-local API addresses map to `host.containers.internal`. Fresh Codex
`exec`/`review` and Claude `-p` work; service, auth, resume, cloud and background
commands, conflicting profiles or API overrides and Claude `--settings` are refused.
Put a literal prompt after `--` if it looks like an option.

**MiniMax.** Set `mcode.url` and `mcode.api_format`: `openai-completions`
(default), `openai-responses`, `anthropic-messages` or `google-generative-ai`,
with any version prefix the endpoint needs.

```bash
agent-box ext lab mcode --model org/model
agent-box --host ext lab mcode exec --model org/model --effort high 'Read README.md'
```

Each run uses a disposable profile with one model, the advisor off and no saved
account or history. Attach still works. Efforts are low, medium, high, xhigh (Google
up to high); `#thinking` or `#none-thinking` select the variant. Set limits and
effort in model settings and leave the endpoint `env` empty.

**Freehand.** The connection's `mcode.url` with `openai-completions` selects the
OpenAI Chat route (include the version, such as `/api/paas/v4`), otherwise
`claude.url` selects Anthropic. The endpoint's default model applies.

```bash
agent-box ext lab freehand models                      # saved IDs
agent-box ext lab freehand --model org/model --effort high
agent-box --host ext lab freehand -p 'Read README.md' --json
agent-box ext lab freehand -c                          # or --resume SESSION_ID
```

Effort is sent only when you ask for `none`, `low`, `medium`, `high`, `xhigh` or
`max`. The launch notice names the connection that pays; check with the issuer
whether the key is metered or a plan, quota is unknown. Inherited provider keys are
removed and a failed request never switches accounts. Resume with the same
connection; `--resume` needs an ID, and `-c` only when every session in the directory
used the same connection and URL. OpenCode Go does not work with Freehand (it needs
a header Freehand cannot send). Kimi Code and GitHub Copilot are unverified, and a
Claude subscription cannot pay for the Anthropic API. For ChatGPT billing use
[`agent-box freehand`](../usage.md#freehand) and keep metered keys out of it.

**Antigravity Gateway.** Leave `agy.url` empty, set **MiniMax Code** to
`openai-completions` with the base URL, the key and the model. No MiniMax login is
needed.

```bash
agent-box ext openrouter agy --model openrouter/free     # mcode.url https://openrouter.ai/api/v1
agent-box ext opencode agy --model subq-savant-1.4-free  # mcode.url https://opencode.ai/inference/go/openai/v1
```

<a id="gateway-effort"></a>

Antigravity accepts only the first 32 Gateway models (agent-box sends your choice
first) and rejects `--effort` for all of them, so the workflow picker offers only
`default`, and managed launches omit it.

**Antigravity with Gemini.** Set `agy.url` to a versionless Gemini-compatible base
URL such as `https://gateway.example/gemini` (Antigravity appends `/v1beta`); it
wins over `mcode.url`. Use a plain Gemini ID. Both routes need the connection key
and an empty `agy.env`.

```bash
agent-box --host ext lab agy --model gemini-test --effort low --output-format json -p 'Read README.md'
```

A named Antigravity run uses temporary settings and your native history. In print
mode put the prompt right after `-p`, `--print` or `--prompt`, or use
`--print='text'`. Other standalone arguments, resume, Remote Control, custom
settings and explicit modes are unavailable.

## Native Codex options

The Codex endpoint has two JSON objects with native Codex names:
`provider_options` extends `model_providers.<id>` (query parameters, headers,
retries, timeouts, transport) and `config` sets session options such as
`web_search`. **Save and apply** validates them. Put secret headers in
`env_http_headers` and their values in the endpoint's masked `env`; there is no
variable expansion. Use JSON objects for TOML tables, not dotted keys.

```json
{
  "provider_options": {
    "query_params": {"api-version": "YOUR_API_VERSION"},
    "env_http_headers": {"X-Tenant": "TENANT_HEADER"},
    "stream_idle_timeout_ms": 300000
  },
  "env": {"TENANT_HEADER": "YOUR_TENANT"},
  "config": {"web_search": "live"}
}
```

agent-box keeps the URL, key, model catalog and credential store; options cannot
replace API or authentication fields or enable Remote Control. Web search is off
unless you set `web_search` or pass `--search` and the endpoint supports the
Responses search tool. Order of precedence: defaults, endpoint `config`, the model's
effort, then `-c` or workflow effort. Managed Codex roles use `provider_options` and,
from `config`, only `model_context_window`, `model_auto_compact_token_limit`,
`model_reasoning_effort`, `model_reasoning_summary`, `model_verbosity` and
`model_supports_reasoning_summaries`, so your tools, plugins and MCP commands stay
out of role launches. Leave context and compaction overrides unset to use each
model's values.

Endpoint and model `env` cannot set XDG directories, `HERDR_APP_HOME`,
`MINIMAX_DATA_DIR`, `MAVIS_DATA_DIR` or `MINIMAX_PROFILE`, API credentials, endpoint
or model selection, integration homes, agent-box identity or Remote Control; set
those in the launch environment, and keep Codex `shell_environment_policy` out of
the connection. See the [Codex configuration reference](https://developers.openai.com/codex/config-reference).

## Model settings

`models` is an object keyed by model ID, shared by the connection's CLIs. Fields:

| Field | Default |
| --- | --- |
| `display_name` | |
| `effort` | `default` |
| `supported_efforts` | empty (unknown); a declared list constrains requests |
| `context_window`, `max_output_tokens` | 0 (CLI default, unknown) |
| `input_modalities` (`text`, `image`) | `text` |

`model_defaults` on the connection holds shared fallbacks; a missing or null field
inherits, and `discovered` records published values apart from yours. Explicit CLI or
workflow effort wins; workflow `default` uses the model's settings. Antigravity
Gemini accepts `default`, `low`, `medium`, `high`, `xhigh` and `max`.

Per-CLI settings live in the entry's `codex` and `claude` objects. Both accept
`auto_compact_token_limit` and `env`. `codex` also accepts
`supports_parallel_tool_calls`, `supports_reasoning_summaries` and `metadata` (other
native catalog fields; set `"apply_patch_tool_type": "freeform"` there if the
endpoint supports Codex's patch tool). `ANTHROPIC_CUSTOM_HEADERS` is reserved. Claude's auxiliary model variables, such as
`CLAUDE_CODE_SUBAGENT_MODEL` and `ANTHROPIC_SMALL_FAST_MODEL`, stay yours. `env`
values are masked and apply to that CLI only; a model's `env` overrides the
endpoint's.

```json
{
  "agents": {"external_apis": {"deepseek": {
    "enabled": false,
    "api_key": "",
    "models": {"deepseek-v4-pro": {
      "effort": "high",
      "supported_efforts": ["low", "high", "max"],
      "context_window": 1048576,
      "claude": {"auto_compact_token_limit": 786432}
    }},
    "codex": {"url": "https://api.deepseek.com", "default_model": "deepseek-v4-pro"},
    "claude": {"url": "https://api.deepseek.com/anthropic", "default_model": "deepseek-v4-pro"}
  }}}
}
```

Claude gets `context_window` as `CLAUDE_CODE_MAX_CONTEXT_TOKENS` and the
compaction limit (below the window) as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`; known
Claude model IDs keep their native rules, and a configured ID never carries `[1m]`
(add it in `--model` to request it). Claude uses at most 32,000 output tokens for
unknown models, so a larger published ceiling does not raise it. Its picker does not
rerun agent-box, so **restart with `--model` to switch between models with different
limits**. See [Claude context rules](https://code.claude.com/docs/en/model-config#correct-the-window-for-a-gateway-or-custom-model-id).

## Workflow

Workflow candidates take their context, compaction and tool settings from the
matching catalog entry; `config show`, `apply`, launch and `workflow inspect` warn
when there is none. Pick a candidate under **Model** in any role list (and
`tiers.N`), from built-in and enabled-API models; custom IDs are allowed for any
enabled API. API and model are saved together.

```json
{"workflow": {"worker": {"models": [
  {"provider": "codex", "api_provider": "deepseek", "model": "your-model-id", "effort": "default", "speed": "inherit"}
]}}}
```

A native subagent runs on its parent's API, so a candidate on another API runs as a
managed CLI process; so do configured candidates from external sessions, and
Antigravity and Freehand candidates always. A changed or disabled connection or a
missing key fails before anything runs. With an empty reviewer list, only Codex and
Claude can start a fresh native reviewer on their own API; MiniMax, Antigravity and
Freehand coordinators need a configured managed reviewer. External candidates ignore
subscription usage and fast mode. See
[workflow models](workflow.md#models-and-routing),
[Antigravity roles](workflow.md#managed-antigravity-roles) and
[Freehand roles](workflow.md#managed-freehand-roles).

## API and Remote Control boundaries

Codex endpoints must implement the **Responses API** with streaming and tools; Chat
Completions alone is not enough. Claude endpoints must implement the **Anthropic
Messages API** as Claude Code needs it. Structured reports and effort need support
from the API and model. `/model` changes models only within the current API: start
another `ext` process to change APIs.

External launches never use agent-box Remote Control, and
`agent-box --remote-control ext NAME` prints a local-only notice; native Remote
Control flags are rejected. External Codex uses its own ephemeral credential store,
so your subscription login is untouched. A normal session can run beside an
external one. See [Remote Control](remote-control.md).
