# External API providers

Use your own API keys and endpoints, for launches and workflow roles. In
`agent-box config` → **Agents** → **External APIs** → **Add provider**, choose a
name such as `deepseek` (`[a-z][a-z0-9_-]{0,47}`), enter the key and set URLs
(HTTP(S), without credentials, queries or fragments). Add models under **Models**,
enable the connection and save; new connections start disabled. All CLIs of a
connection share its key and model list. Antigravity Gateway uses the MiniMax
Chat Completions URL; Freehand uses that or the Claude URL.

Keys are stored in the global `config.json` (mode 0600), masked in the menu and
`config show`, and passed by environment or private files. Session snapshots
include all enabled connections and keys. An `ext NAME freehand` snapshot omits
the selected key wherever reused and passes it by environment. Projects can pick
`api_provider` in workflow candidates but cannot define connections, URLs or keys.

## Provider model lists

Opening a provider or its models asks the provider for its list: `GET {Codex
URL}/models`, then `GET {Claude URL}/v1/models`, then the MiniMax format
(Antigravity Gateway shares it); only an explicit Gemini URL adds
`GET {agy URL}/v1beta/models`, keeping models that support `generateContent`. The
first successful list is cached in the menu. Requests send the key in headers.
Pagination stays on the same scheme and host (20 pages, five seconds each).
If discovery fails, use **Add model**. **Use as default** sets the ID for
each CLI whose syntax accepts it.

- **Add from provider list** adds chosen models with the published name, efforts,
  context window, output limit and input modalities.
- **Sync all models from API** (**S**) fetches again. Only an initial 404, 405
  or 501 tries the next endpoint. Sync replaces published fields, preserves
  surviving overrides and defaults, and removes absent IDs (even manual ones)
  and their defaults. A complete empty list clears the catalog. Incomplete or
  invalid data or an incompatible workflow effort changes nothing.
- **Update from API** replaces one model's published fields, including your edits
  to them.

Then **Save and apply**, or **Cancel**. Browsing and launching never refresh saved
values. Check that a chosen model supports the client's API. Routers
`openrouter/free` and `openrouter/auto` import only their labels, because their
limits describe no fixed model. Published limits are advertised values, not
guarantees; missing or invalid limits stay unknown, and a reasoning flag alone gives
no effort levels. Published mandatory reasoning excludes `none` unless
overridden manually. No compatible published levels means client default only.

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
explicit. An empty catalog needs `--model`. Unlisted IDs use connection defaults.
On the default box network, host-local addresses map to
`host.containers.internal` and local DNS names keep their spelling for TLS.

**Codex** gets a model catalog. **Claude** gets a replacement picker. Fresh Codex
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

Only the TUI and `exec` work. Each disposable profile has one model, the advisor
off and no saved account or history. Attach still works. Efforts are low,
medium, high, xhigh (Google up to high). Append `#thinking` or `#none-thinking`
only at launch. The latter suppresses inherited effort and conflicts with
explicit effort or mandatory reasoning. Leave the endpoint `env` empty.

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
connection, provider and URL. Use `--resume` with a unique ID prefix from
`agent-box freehand sessions`, or `-c` only if every session in the directory
matches. The saved model stays unless you pass `--model`. Freehand cannot send
OpenCode Go's required `x-opencode-session`. Kimi Code and GitHub Copilot are
unverified. A Claude subscription cannot pay for the Anthropic API. For ChatGPT use
[`agent-box freehand`](../usage.md#freehand) and keep metered keys out of it.

**Antigravity Gateway.** Leave `agy.url` empty, set **MiniMax Code** to
`openai-completions` with the base URL, the key and the model. No MiniMax login is
needed.

```bash
agent-box ext openrouter agy --model openrouter/free     # mcode.url https://openrouter.ai/api/v1
agent-box ext opencode agy --model subq-savant-1.4-free  # mcode.url https://opencode.ai/inference/go/openai/v1
```

<a id="gateway-effort"></a>

Antigravity 1.6.0 accepts 32 Gateway models and rejects `--effort`. Agent-box
sends your choice first, gives each launch its own `x-opencode-session` header,
offers only `default` in workflow and omits effort on managed launches.

**Antigravity with Gemini.** Set `agy.url` to a versionless Gemini-compatible base
URL such as `https://gateway.example/gemini` (Antigravity appends `/v1beta`); it
wins over `mcode.url`. Use a plain Gemini ID. Both routes need the connection key
and an empty `agy.env`.

```bash
agent-box --host ext lab agy --model gemini-test --effort low --output-format json -p 'Read README.md'
```

A named Antigravity run uses temporary settings and your native history. In print
mode put the prompt right after `-p`, `--print` or `--prompt`, or use
`--print=--help` for a literal flag. Positional arguments, `--`, resume,
Remote Control, custom settings and explicit modes are unavailable.

## Native Codex options

The Codex endpoint has two JSON objects with native Codex names:
`provider_options` extends `model_providers.<id>` (query parameters, headers,
retries, timeouts, transport) and `config` sets session options such as
`web_search`. **Save and apply** validates them. Use nested objects for TOML
tables. There is no variable expansion.

**Keep secrets out of `query_params` and session settings.** They appear in CLI
arguments (`-c`). Literal `http_headers` values move into the environment at
launch but remain visible in the editor. Use `env_http_headers` with values in
the endpoint's masked `env`. Headers cannot override authentication.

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
out of role launches. Managed Codex also uses `--ignore-user-config`. Leave
context and compaction overrides unset to use each model's values.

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
native fields only). In `metadata`, change `apply_patch_tool_type` from `null`
to `"freeform"` only if supported. Codex ignores `max_output_tokens`. Claude
has no input modality setting. `ANTHROPIC_CUSTOM_HEADERS` is reserved. You can
set `CLAUDE_CODE_SUBAGENT_MODEL` and `ANTHROPIC_SMALL_FAST_MODEL` independently.

For Codex and Claude, model `env` overrides endpoint `env`. Managed roles ignore
both sources of `PATH` and `GIT_*`. Nested launches restore the original API
environment. Freehand ignores endpoint and model `env` and strips inherited
provider keys. Restart with `--model` to change model-specific variables.

```json
{
  "version": 4,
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
compaction limit (below the window) as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`.
Known Claude models retain native rules. Add `[1m]` only on `--model` to skip
the generated context override. Generated `CLAUDE_CODE_MAX_OUTPUT_TOKENS`
caps at 32,000. Existing context/output variables win over generated defaults.
`/effort` can change an interactive default, but explicit `--effort` pins it.
The native picker may offer unsupported levels. See
[Claude context rules](https://code.claude.com/docs/en/model-config#correct-the-window-for-a-gateway-or-custom-model-id).

## Workflow

Workflow candidates take their context, compaction and tool settings from the
matching catalog entry; `config show`, `apply`, launch and `workflow inspect` warn
when there is none. Pick a candidate under **Model** in any role list (and
`tiers.N`), from built-in and enabled-API models; custom IDs are allowed for any
enabled API. Project overrides save and reset API and model together.

```json
{"version": 2, "workflow": {"worker": {"models": [
  {"provider": "codex", "api_provider": "deepseek", "model": "your-model-id", "effort": "default", "speed": "inherit"}
]}}}
```

Candidates naming an API and configured candidates in external sessions always
run managed, as do Antigravity and Freehand candidates. Changed or disabled
endpoints and missing keys block launch. With an empty reviewer list only Codex and
Claude can start a fresh native reviewer on their own API; MiniMax, Antigravity and
Freehand coordinators need a configured managed reviewer. External candidates skip
subscription usage checks. A requested speed travels through the selected CLI
when supported. Otherwise agent-box warns and runs the same model on that
endpoint at its default speed. The endpoint controls availability and cost. See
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
