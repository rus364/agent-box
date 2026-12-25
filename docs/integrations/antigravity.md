# Antigravity CLI and the five-CLI capability matrix

Start with [Antigravity sign-in and workspace state](../usage.md#antigravity-cli).
Use `agent-box agy` in a rootless workspace box or `agent-box --host agy`
with the installed host CLI. Every new box mounts private Antigravity state at
`~/.gemini` and syncs the host OAuth token from the host file or Secret
Service keyring (without prompting to unlock). `--host agy` inside a managed
box uses the bundled binary and that workspace account.

## Orchestration in Antigravity

**Standalone conversation.** Run raw `agy` outside agent-box, or run
`agent-box [--host] agy` without taking a workflow assignment. Use `agy models`
to see the account's catalog, `--model ID` to pin a single model, and `/model`
in a new conversation to choose Orchestrator and its planner/executor pair
when the account offers it. Both Orchestrator models work in the same
conversation. Google also exposes separate subagents through `invoke_subagent`,
groups of workers through `/swarm`, scripted agents through `run_workflow`,
and custom profiles through `--agent` and `agy agents`. Native conversations
use the CLI's own settings, history, tools and permission controls.
[Orchestrator](https://antigravity.google/docs/models#orchestrator),
[subagents](https://antigravity.google/docs/subagents.md).

**Agent-box coordinator.** Enable Workflow, configure a reviewer for local
review, and use the
[`ab-*` workflow skills](workflow.md#enabling-it). To use workflow commands
with the native sandbox, enable [Antigravity workflow permissions](../configuration.md#the-configuration-menu).
The coordinator owns Git, tracker lifecycle and landing. Use
`workflow delegate` for assigned work and follow the
[single-writer rules](workflow.md#roles). When routing says `self`, the
coordinator implements the change.

You can run the coordinating session on Orchestrator: its planner and executor
share one conversation. Subagents, `/swarm` and `run_workflow` are handy for
reading and research. For changes and reviews of a tracked task, `workflow
delegate` and `workflow review` work better: the checkout lock does not cover
native helpers, so one can write while an assigned worker does, and their
verdicts do not count in `workflow review`. If you do ask for a helper to
edit, make sure nothing else, including the coordinator, writes in that
checkout until it finishes. The `ab-work` skill gives the coordinator the same
advice. A review uses a fresh assigned agent or a configured GitHub cloud
reviewer, with acceptance tied to the reviewed head.

When another coordinator issues a native worker handoff, it checks that the
checkout is available at issuance. Only that coordinator observes the
worker's completion. Wait for the native worker to finish before issuing
another write, including a managed launch. For checkout-wide exclusion across
coordinator sessions, use managed workers in every session. They must resolve
the same checkout path and share the underlying `WORKFLOW_STATE` directory
selected by `AGENT_BOX_WORKFLOW_STATE`.

**Assigned worker, scout, reviewer or sync.** All `agy` candidates run in a
separate managed CLI process in both modes. Agent-box installs no native
Antigravity workflow profiles. Without `--write-path`, an `agy` worker runs in
the task checkout with ordinary file and command tools, the user's tool
environment, and no `scope` agent; delegation helpers, web tools and MCP tools
stay denied, and it holds the checkout's exclusive managed-worker lock. With
`--write-path`, or for a scout, reviewer or sync, agent-box renders a private
`scope` profile for each run, starts in a private working directory, and
exposes only the assignment's file, evidence or tracker tools. A scout or
reviewer has read tools. Sync may update descriptions and add journal comments
through the bounded tracker tools. Shell, general file writes and child
delegation are unavailable to scoped roles. A CLI permission refusal leaves a
complete answer usable. An unauthorized tool step or unconfirmed write still
invalidates the answer. For billing, model IDs, effort and fallback rules, see
[managed Antigravity roles](workflow.md#managed-antigravity-roles).

Pass `--write-path PATH` only to restrict a worker to specific files or
subtrees. All candidates and fallbacks then use the same
[worker grants](workflow.md#roles) and cannot run project commands. Without
grants, `agy` stays in the configured worker order and runs managed with
ordinary tools. In a list of any role, Codex and Claude candidates beside `agy` can
still run as the session's native subagents.

### Why workflow roles use managed execution

- On Linux amd64 with `agy` 1.5.30 and one Google AI Pro account, `agy models`
  returned 20 entries. A real managed scout pinned to Claude Sonnet 5.5 Low
  returned `OK`. In a separate new conversation, `/model` saved Claude Opus 5.5
  Low as planner and Claude Sonnet 5.5 Low as executor, labeled
  `Orchestrator (Neon)`. The transcript recorded `claude-opus-5-5-low` followed
  twice by `claude-sonnet-5-5-low`. The run wrote only `ok.txt` containing `OK`
  and produced a single conversation result. A generic Neon, Carbon or Argon
  catalog entry cannot establish the pair. A Gemini API-key fixture rejected
  `gemini-pro-orchestrator-neon`.
- `agy agents` listed an isolated custom profile. With `agy` 1.5.30 the
  `invoke_subagent` tool offered only the `inherit`, `flash_lite`, `flash` and
  `pro` models. With 1.6.3, a Gemini session on a personal Google account also
  listed each Gemini model and level and both Orchestrator entries. The child
  model that actually runs, context and memory isolation, scope enforcement and
  complete result delivery remain unverified. The standalone native features
  remain available. Agent-box uses managed roles
  for the workflow contract and rejects Orchestrator pins in role lists.
- In a managed profile with `excludeDefaultComponents: true` and `tools: []`,
  the CLI initialization listed a broader registry than the actual fixture model
  request. The latter exposed `call_mcp_tool`, `list_resources`, `read_resource`
  and `manage_task`. The runner checks actual tool events and the final result.
  A child tool attempt failed despite outer exit zero. Scoped roles rejected a
  read-only write and an overlapping worker. Trials that retried HTTP 429 or 503
  until timeout stopped instead of switching candidates.

These checks establish the observed behavior on the tested version and account.
[Native and managed probe record](https://github.com/rus364/agent-box/issues/153#issuecomment-7794319243).

## Capability matrix

The modes are Linux host (`--host`) and rootless workspace box. CLI columns
describe supported interfaces. **Fixture** means a synthetic credential,
local model/transport or test double as specified. **Offline CLI** means a
real binary run without provider access. **Live host** means a real provider
account. Tests named below are repository `unittest` modules. Operator-only
checks listed here are accepted limitations. Evidence applies to the tested
version, environment and account.

The [Freehand](../usage.md#freehand) column covers [freehand-ai 0.1.6](https://pypi.org/project/freehand-ai/0.1.6/).
**Both** means host and box. Native limits come from that distribution’s
configuration loader, hook events, command set and terminal UI. The
[launcher](../../agent_box/config.py) supports conversations and
[managed Freehand roles](workflow.md#managed-freehand-roles). **Shared** tests
exercise the underlying agent-box command independently of Freehand. Test
names identify checks to run. The four-CLI runs below predate this integration.

### Launch, state and configuration

| User action | Claude Code | Codex CLI | MiniMax Code | Antigravity CLI | Freehand | Evidence and limits |
| --- | --- | --- | --- | --- | --- | --- |
| [Select the default or start a session](../usage.md#starting-agents) | `claude` | `codex` | `mcode` | `agy`, or set `agents.default: "agy"` for bare launch | Both · `agent-box [--host] freehand` or `agents.default: "freehand"` starts a session. `test_freehand`. | Offline CLI cold starts in both modes. `test_agy` covers explicit/default dispatch, native argument forwarding, nested `--host` and missing or old binaries. |
| [Install, update, check versions](../image.md#building-and-refreshing) | Host installer or image | Host installer or image | Host installer or image npm pin | Host installer or image manifest and SHA-512. Check with `agent-box doctor` or `agy --version`. | Host · `uv tool install freehand-ai` and `uv tool upgrade freehand-ai`. Box · enable `box.tools.freehand`, build and restart. Check `--version` and `doctor` (`test_freehand` checks the image pin). | Linux amd64 host Claude 2.1.346, Codex 0.178.0, MiniMax 0.8.8, Antigravity 1.5.30. Fresh rootless image Claude 2.1.351 and Antigravity 1.5.32 with the same Codex and MiniMax versions. Native arm64 image remains unverified. |
| [Complete launch commands in Bash and Zsh](../installation.md#shell-completion) | `claude` | `codex` | `mcode` | `agy` | Both · complete `freehand` and `ext NAME freehand`. Box · `--freehand-state` for `shell`. `test_completion`. | [Completion tests](../../tests/test_completion.py) exercise the generated scripts in both shells and cover `agy` and file completion after `agy --settings`. |
| Sign in, select an account, sign out | `claude auth status` with host-backed `~/.claude` | `codex login status` with host-backed `~/.codex` | [Device login, region and named profile](../usage.md#minimax-code). Boxes share the host `auth/` and keep other state per workspace | [`agy login`, `login --status`, `logout`](../usage.md#antigravity-cli) for Google OAuth/SSO. Use the native host profile or private workspace `~/.gemini`. Gemini API-key billing is explicit. | Both · `freehand login`, `status`, `logout` share the host account. `test_freehand` covers dispatch. Verify real sign-in separately. | Offline CLI sign-in results below. Live Google AI Pro account on host. Box OAuth and real MiniMax device sign-in remain unverified. |
| Reuse a box or share state with another CLI | Compatible box with host-backed state | Same | Every new box mounts the profiles | Every new box mounts the state. Help and version work without that mount. | Box · start with `freehand` or `--freehand-state shell`. Other agent CLIs require a fresh box. Host · same `~/.freehand`. `test_freehand`. | `test_agy`, `test_workspaces` and `test_workspace_container` cover bind admission, state persistence, immutable joins, stop and cleanup. Offline box `agy conversations list` retained a turn. |
| [Manage workspaces and stored data](../usage.md#the-workspace-box) | Shared `stop` for boxes and `workspaces` list, `rm` and `prune` for project state | Same | Same | Same | Host · `workspaces` and `stop` manage boxes. Freehand account and sessions survive workspace cleanup. `test_freehand`, `test_uninstall`. | `test_workspaces` and `test_workspace_container` cover host-only removal, shutdown checks and data retention. The mixed workflow smoke uses disposable workspace state. |
| Run an interactive, batch or protocol command | TUI, `-p` | TUI, `exec`, `app-server` | TUI, `exec --output-format json`, `acp`, `app-server` | TUI, `-p`/`--print`, JSON/stream JSON, `acp` with direct batch and protocol streams | Both · TUI via tmux, direct `-p`, `--json` or `acp` for streams. `test_freehand` checks PTY selection. | Offline CLI and loopback turn results below. `test_agy` covers command classification and `test_agy_workflow` verifies terminal result and denied events. |
| [Detach, attach and recover](../usage.md#detach-and-reattach) | `attach` or `claude --resume ID` | `attach` or `codex resume ID` | `attach` or `mcode --session ID` | `attach` for a live pane. For recovery, use `agy conversations list` then `agy --conversation ID` from the original mode, worktree and account. | Both · `attach` for live panes. Use `freehand sessions`, then `-c` or `--resume ID` in the original directory and account. `test_freehand`. | `test_agy`, `test_agy_herdr` and the real box conversation listing cover mode and identity. `--no-tmux` is direct. Live Antigravity crash recovery remains unverified. |
| [Configure, check and revoke](../configuration.md#layers) | Host apply for owned hooks, skills and status line | Host apply for owned hooks, skills and profiles | `config check mcode` for temporary profile integrations | `config check agy`. Host `config apply` reconciles owned settings, skills, hooks and stale browser entries | Host · `config apply` and `uninstall` manage shared entries for both modes. The 0.1.6 loader reads hooks and MCP only from the user file. Use launch opt-outs. `test_apply`, `test_uninstall`. | Real host and offline rootless apply/revoke checks preserved user settings. `test_agy_settings`, `test_agy_bridge` and `test_agy` cover conflicts, replaced mounts, interrupted apply and ownership. |
| [Set up a project](../configuration.md#set-up-a-project-with-an-agent) | Ask in the session | Same | Same | Same | Both · ask in the session. | Shared skill discovery is covered by `test_managed_skills`. Live setup conversations remain unverified. |
| [Set permissions](../configuration.md#defaults) | Container bypass or native policy | Container bypass or native sandbox/approval policy | Native `/permission full`, profile setting or `exec --permission full` | Native `--settings`, `--mode`, `--sandbox`. Container bypass and workflow allow rules are separate settings. | Host · commands run with your permissions. Box · use isolation. The 0.1.6 hook API allows a user `pre_bash` veto. Check a harmless denied command manually. | Offline rootless `git status`, `git add`, `workflow --help` and `tracker --help` with sandbox on/off, generated rules and a named gateway. `test_agy` covers stale rules and linked worktree metadata. |
| [Share Git identity and forge credentials](git.md) | Host environment or optional box Git/`gh`/`glab` grants | Same | Same | Same. Workflow permissions cover routine Git commands and verified linked-worktree metadata. | Both · use host Git or configured box Git and forge grants. Verify `git config user.name` in the session. Shared `test_git_credentials`. | Local Git and simulated forge runs below. Box grants are opt-in except Git identity. Live PR and forge credential use remain unverified for Antigravity. |
| [Forward environment, proxy and CA](../usage.md#extra-environment-variables) | Explicit credentials and shared agent proxy | Same | Same, with profile billing | Explicit `--env GEMINI_API_KEY` before `agy` in a box, separate from `--api-keys`. Named connections use their own key. | Both · use the agent proxy and transport settings. Box · forward provider keys explicitly with `--env NAME`. `test_freehand`, shared `test_agent_proxy`. | Real rootless launch forwarded a key by name. `test_agent_proxy`, `test_agy` and `test_agy_usage` cover direct, tmux and nested transport, and credential admission. No live named gateway billing evidence. |
| [Open a named API conversation](external-providers.md#launch) | `ext NAME claude` | `ext NAME codex` | `ext NAME mcode` with the configured API format | `ext NAME agy` for Gateway via MiniMax Chat Completions or an explicit Gemini endpoint. This route supports print and structured output. Use the regular launch for login, listings and resume. | Both · `ext NAME freehand` selects OpenAI Chat or Anthropic and the named key. `test_freehand` and the [live MiniMax endpoint record](external-providers.md#launch). | `test_agy` covers dispatch, native argument forwarding and Remote Control exclusion. Live Gateway print launches through OpenRouter and OpenCode Go on agy 1.6.0. |
| [Synchronize a named API's model catalog](external-providers.md#provider-model-lists) | Shared **Sync all models from API**, with Anthropic listing support | Same catalog, with OpenAI listing support | Same catalog, with listing by configured API format | Same catalog via MiniMax for Gateway, with `generateContent` filtering for explicit Gemini URLs | Host · sync the shared API catalog and save. Both · `ext NAME freehand models` lists the saved IDs (`test_freehand`). | Discovery follows the configured endpoint order and saves changes only on **Save and apply**. `test_api_models` and `test_external_models` cover complete pagination, failed refreshes, default preservation and effort conflicts. Live catalog sync was outside the probes. |
| Access projects, services and tooling | Host tools or [box mounts and networking](../usage.md#the-workspace-box) | Same | Same | Same. The launcher checks that mounts leave the bundled executable visible. | Host · local tools. Box · configure mounts and networking. `test_freehand` checks home and binary protection. Shared `test_mounts`, `test_networking`. | `test_mounts`, `test_networking`, `test_runtime_isolation`, `test_image_tools` and `test_k3s` cover admission/configuration. Optional [k3s](k3s.md), [kubeconfigs](kubeconfigs.md), [cloud profiles](cloud-profiles.md), [registries](registries.md) and [nested Podman](../nested-podman.md) have common launcher controls. Live external operations were outside the Antigravity probes. |

### Everyday integrations

| User action | Claude Code | Codex CLI | MiniMax Code | Antigravity CLI | Freehand | Evidence and limits |
| --- | --- | --- | --- | --- | --- | --- |
| [Load project instructions and shared skills](skills.md) | `CLAUDE.md`, managed skill links | `AGENTS.md`, shared skills | `AGENTS.md`, native skills or temporary links | `AGENTS.md`, `~/.agents/skills`, managed `skills.json` source for a verified custom mount | Both · `freehand skills` lists installed skills. Trust the repository for `AGENTS.md` and project skills. `test_uninstall` checks ownership. Verify a trusted session manually. | Real settings preservation and mount revocation. `test_agy_settings` and `test_agy` cover custom roots, links and stale mounts. |
| [Use an isolated browser](browser.md) | Invocation MCP config | Invocation MCP overrides | Temporary profile server | Temporary `agent_box_browser` registration with a per-process grant | Both · run `freehand mcp tools agent_box_browser` inside a launched session. The 0.1.6 model uses Bash for MCP calls. `test_freehand` checks routing. Verify navigation manually. | Host and offline box MCP observer initialize and list-tools probes. `test_agy_bridge` checks isolation and cleanup. Live Playwright navigation in Antigravity remains unverified. |
| [Use the personal browser](browser.md#personal-desktop-browser) | Separate MCP grant | Separate MCP grant | Separate temporary profile server | Separate `agent_box_personal_browser` registration and grant | Both · use isolated `agent_box_browser` instead. The Freehand registration has no desktop grant (`test_freehand`). | Host and offline box observer probes included safe retirement of both registrations. Live desktop extension consent and navigation remain unverified. |
| [Open links and authenticate through a callback](links.md) | Host facility, optional box broker | Same | Same. Device sign-in can print a code. | `agent-box --links agy login` for a box browser callback, or `--no-browser` for terminal instructions | Host · native links. Box · `agent-box links open URL` and optional `--links` callback broker. Shared `test_links`. Verify `freehand login` manually. | `test_links` and `test_agy` cover opt-in broker and display routing. Live desktop callback and box OAuth remain unverified. |
| [Paste an image](clipboard.md) | Native host input or box Ctrl+V | Same | Same | Same, with a bracketed attachment path in the box | Host · native Ctrl+V uses `wl-paste` or `xclip`. Box · Ctrl+V attaches the PNG as `[Image #1]`; a live Wayland paste reached the ChatGPT model. `test_freehand` checks routing. | Offline real rootless CLI attached a 68-byte PNG. `test_clipboard` covers bounded transfer and direct/tmux PTYs. Physical clipboard gesture and provider-side receipt remain unverified. |
| [Use audio or a remote microphone](audio.md) | Host audio or optional box PulseAudio socket | Same | Same | Same local audio path, plus native [`agy mic-serve`](audio.md#antigravity-remote-microphone) on the microphone host | Host · local tools. Box · opt into `box.audio` for PulseAudio tools. Shared `test_audio`. No native microphone workflow verified. | Agent-box controls the local audio mount. Native microphone server is separate. Real microphone, speakers and remote microphone transport remain unverified. |
| [Receive Telegram notices](telegram.md#notifications) | Foreground dialogs and results, including MCP forms | Trusted native hooks for local dialogs and results | Interactive permissions and results | Native `Stop` hook and interactive OSC 7501 blocked notices. Session control adds terminal pictures, keys and text replies to dialog pictures. **Esc** interrupts the turn. | Both · `post_turn` reports completion or failure. Freehand 0.1.6 asks for no tool permissions. Use `/menu` for pictures and idle editor input. | Offline Antigravity question/status observed. `test_agy_notify` covers root turns, grant and opt-out, blocked deduplication and cancel/error handling. Live bot delivery remains unverified. |
| [Pair a phone](remote-control.md) | Native Claude Remote Control | Native via private app-server | CLI 0.8.8 on Linux uses local attach and outbound notices | `agent-box --remote-control agy` for eligible Google OAuth sessions. Native `agy remote-control` also passes through. | Both · 0.1.6 has no provider Remote Control command. Use Telegram `/menu` and idle text, or `attach`. `test_telegram_control`. | `test_remote_control` covers support probe, login and ineligible routes. Live pairing remains unverified. The accepted MiniMax alternative uses same-machine attach. |
| [Switch and recover terminals in Herdr](herdr.md) | Host/box menu, hooks, exact resume | Host/box menu, hooks, exact resume | Host/box menu, observer, exact session | Host/box menu, OSC 7501, root-ID hooks, exact conversation resume | Both · no Freehand entry in `sessions.DESKTOP_PROGRAMS`. Use `attach` or `freehand --resume ID` (`test_freehand`). | Real Antigravity OSC question and status. `test_agy_herdr` covers same-account and policy checks and manual fallback. Full desktop gestures and live Antigravity Herdr recovery remain unverified. |
| [See quota and the status line](../usage.md#usage-limits-and-the-status-line) | `usage claude`, shared renderer in a free native slot | `usage codex`, native UI | `usage mcode`, native `/statusline` | `usage agy --json`, optional shared renderer in a free native slot and Antigravity block in `usage all` | Both · use `freehand status`, `freehand stats` and the TUI context meter. No agent-box quota adapter. `test_freehand` checks dispatch. Verify account output manually. | Live host Google OAuth reported Gemini and third-party pools. Offline box was signed out. `test_agy_usage` covers cache by account, transport and API-key exclusion. Live box quota remains unverified. |

### Tracked workflow

| User action | Claude Code | Codex CLI | MiniMax Code | Antigravity CLI | Freehand | Evidence and limits |
| --- | --- | --- | --- | --- | --- | --- |
| [Bind, plan, claim and validate](workflow.md#how-work-flows) | `ab-*`, `agent-box tracker` and `agent-box workflow` | Same | Same | Same, with saved workflow permissions when the sandbox needs them | Both · `ab-*`, `agent-box tracker` and `agent-box workflow` from a trusted checkout. `test_uninstall` checks skill installation. Verify a bound task manually. | Real CLI, agent-box and Git with fixture tracker in host and rootless runs below. Live Jira, Vikunja and GitHub Projects with Antigravity were outside the probes. |
| [Search, update and normalize tracker tasks](tracker.md#everyday-commands) | Shared tracker CLI and `ab-normalize` from a bound project | Same | Same | Same, subject to the session's tracker access | Both · `agent-box tracker` and `ab-normalize` use the session’s tracker access. Shared `test_tracker_access`, `test_tracker_normalization`. | `test_tracker_resolution`, `test_tracker_workflow`, `test_tracker_normalization` and `test_tracker_access` cover resolution, edits, normalization and private box configuration. Mixed runs verified checklist changes and Plan sync against a fixture. |
| [Pick a subscription or named API](external-providers.md#workflow) | Built-in account or `claude@NAME` | Built-in account or `codex@NAME` | Token Plan, native API key or `mcode@NAME` | Google OAuth, explicit Gemini key or `agy@NAME` for Chat Completions via Gateway or an explicit Gemini endpoint | Both · `freehand:MODEL` uses the ChatGPT plan through a loopback broker. `freehand@NAME:MODEL` uses the named key. `test_freehand_workflow`. | Live host Google OAuth scout and live Gateway scouts through OpenRouter and OpenCode Go. Loopback named routes and `test_agy_workflow` cover distinct Gemini billing, missing key and selected model. Metered billing attribution remains unverified. |
| [Pick model, effort and speed](workflow.md#models-and-routing) | Catalog, manual ID, supported effort/speed | Catalog, manual ID, supported effort/speed | Bundled suggestions, model effort, `inherit` speed | `agy models` groups a model's listed levels; choose `default` or one of them. Every level stays available when the catalog does not tell the model's levels. Saved IDs that encode a level use `default`. `inherit` speed. | Both · enter a plan model ID or choose a connection model. Set a supported effort and `inherit` speed. `test_freehand_workflow`, `test_config_menu`. | `test_model_catalog`, `test_launch_options` and the real single pin/pair probe above. Managed aliases and Orchestrator are excluded. A catalog listing alone supplies no runtime or billing evidence. |
| [Route by tier, pins, reserve or vendor weight](workflow.md#models-and-routing) | Built-in/vendor reserve and weighted routing | Same | Token Plan windows. API billing has no reserve. | Gemini/third-party OAuth pools. API-key routes have no subscription reserve. Set the `agy` or named vendor weight. | Both · tiers, pins and weights use `freehand` or the connection vendor. No quota reserve. `test_freehand_workflow`, shared `test_routing`. | `test_routing`, `test_launch_options`, `test_agy_usage` and `test_agy_workflow` cover precedence, pool selection, eligible weights and scoped fallback. Live exhaustion and weighted scheduling remain unverified. |
| [Delegate implementation or research](workflow.md#roles) | Eligible native profile or managed | Same | Managed worker (ordinary tools by default; `--write-path` restricts) and eligible [native scout](minimax.md#native-scout) or managed scout | Managed worker (ordinary tools by default; `--write-path` restricts) and managed scout | Both · managed worker (whole-checkout scoped tools by default; `--write-path` restricts) or read-only scout. `test_freehand_workflow`. | Both directions below. Real Antigravity scout on a host account and scoped fixture checks. Native Antigravity role delivery remains unverified. |
| [Keep one writer and enforce role scope](workflow.md#roles) | Coordinator serializes native writers. Managed workers hold the work lock. | Same | Managed workers hold the lock. Scouts are read-only. | Managed workers hold the lock. Scoped reviewer and sync project reads use recorded commits. Plan sync uses its own lock and scoped tracker tools. | Both · managed locks and a private `pre_bash` hook restrict tools to the assigned MCP scope. Denials fail the run. `test_freehand_workflow`. | Cross-session exclusion requires the same resolved checkout path and underlying `WORKFLOW_STATE`. Native issuance checks availability only. An active native worker is invisible to a second workflow session. `test_agy_workflow` and `test_workflow_delegate` cover denied writes, managed overlap and fallback scope. A real CLI rejected a child attempt with a fixture response and exit zero. |
| [Get a fresh independent review](workflow.md#review) | Eligible fresh native or separate managed reviewer | Same, with automatic memories disabled for owned reviewer profiles | Configured managed reviewer | Assigned `agy` reviewers run managed. An Antigravity coordinator uses a configured managed reviewer for local review. | Both · a fresh managed reviewer gets read-only tools. The runner checks evidence delivery against tool receipts. `test_freehand_workflow`. | Real binaries consumed review evidence and produced fixture-driven `PASS` in both modes below. `test_agy_workflow` and `test_workflow_review` cover denied/incomplete results and review acceptance. Live Antigravity model judgment remains unverified. |
| [Require staged final review](workflow.md#final-reviewer) | Ordinary PASS advances to the configured final reviewer unless already given by that reviewer | Same | Same, with a managed final reviewer when selected | Same, with a separate managed Antigravity final reviewer when selected | Both · a managed Freehand candidate can serve as the final reviewer. Shared `test_workflow_review`. | Regression tests cover the second verdict, stale head and fork rejection, local guarded merge and PR fork verification. The mixed-provider fixture below checks one managed review per run. A two-stage run using each real CLI remains unverified. |
| [Use GitHub cloud review](workflow.md#cloud-review-in-the-pull-request) | `@claude review` or configured `@codex review` | Same | Same cloud reviewer choices | Same cloud reviewer choices. Use `workflow review TASK --managed` to request configured local review for the PR. | Both · `workflow review` can request the configured Claude or Codex bot on a PR. Shared `test_github_workflow`. | `test_github_workflow` covers cloud review. The PR evidence below used local managed reviewers and a simulated forge. The cloud bot choices are Claude and Codex. Live cloud verdicts remain unverified in these runs. |
| [Run Plan sync](workflow.md#plan-sync) | Managed | Eligible native profile or managed | Managed | Managed, with assigned tracker reads and updates | Both · managed Plan sync gets scoped tracker reads and updates. `test_freehand_workflow`, shared `test_plan_sync`. | Sync ran in both directions below against a fixture tracker. Codex- and MiniMax-coordinated runs each verified one description edit and one comment. `test_agy_workflow` and `test_provider_runner` cover scope and tool error boundaries. Live sync with a real tracker was outside the probes. |
| [Use the review budget](workflow.md#verdicts-and-acceptance) | `workflow review-budget` for native, managed or cloud review | Same | Same for managed or cloud review | Same for managed or cloud review | Both · `workflow inspect TASK` shows `review.budget`; `workflow review-budget` records an authorized extension. Shared `test_workflow_review`. | `test_workflow_review` verifies the shared policy. Verdicts spend the per-task budget, two invalid review answers without an intervening verdict stop further review, and an explicit extension preserves the prior acceptance. The smoke records one normal verdict per run. Budget exhaustion with real CLIs remains unverified. |
| [Apply incremental review policy](workflow.md#verdicts-and-acceptance) | `workflow.review.incremental` can accept a small follow-up against an eligible applied round. `workflow.review.dismiss` lets the coordinator dismiss eligible findings with a reason | Same | Same | Same | Both · `workflow.review.incremental` can accept eligible follow-ups. Shared `test_workflow_delta_review`. | `test_workflow_delta_review` covers the reviewed baseline, severity ceilings, dismissals, sensitive paths and local landing. Follow-up rounds with real CLIs were outside the mixed smoke. |
| [Approve the validated head](workflow.md#verdicts-and-acceptance) | `workflow approve` with a human's decision | Same | Same | Same | Both · `workflow approve` records a human decision on the validated head. Shared `test_local_workflow`. | `test_local_workflow` verifies the explicit approval expires after a new commit. `test_github_workflow` verifies a human GitHub approval applies to its exact reviewed head and that successful validation is still required. Explicit human approval was outside the mixed smoke. |
| [Reconcile a result](workflow.md#review) | `workflow review-result` and `workflow sync --reconcile` | Same, including native sync receipts | Same | Same for managed review and sync receipts | Both · `workflow review-result` or `workflow sync --reconcile` recovers managed results. Shared `test_workflow_review`, `test_plan_sync`. | `test_workflow_review` verifies managed review receipts survive interruption and cannot overwrite a newer round. `test_plan_sync` verifies conflicting or uncertain tracker writes need checked recovery and cannot credit a newer head. Interrupted real CLI review or sync recovery was outside the smoke. |
| [Read paged assignments and results](workflow.md#text-delivery) | Native handoff and bounded managed delivery | Same | Native scout handoff and verified paged child answer, plus managed delivery | Bounded managed delivery through scoped tools | Both · `agent-box text` reads paged references for shared workflow commands. Shared `test_text_delivery`. | Mixed reviewers below read through `END OF TEXT` and observed the diff addition. `test_workflow_text_delivery` verifies refusal before launch and reference delivery with saved originals. `test_text_delivery` verifies lossless paging and bounded reads. Oversized CLI responses remain unverified in the smoke. |
| [Pause and resume task work](workflow.md#stopping-and-resuming-work) | `workflow pause` and `workflow resume` | Same | Same | Same | Both · `workflow pause` and `workflow resume` restore task progress separately from conversation history. Shared `test_workflow_pause`. | Shared workflow tests cover local-only and remote checkpoints, unchanged lifecycle, clean base checkout and exact-head resume from the same checkout or a fresh clone. This is task resumption. Native conversation recovery has separate evidence above. A pause/resume run driven by each real CLI remains unverified. |
| [Land locally or through GitHub](workflow.md#landing) | `workflow land TASK merge` and `ab-pr` for GitHub | Same | Same | Same | Both · `workflow land` or `ab-pr` uses the shared landing checks. Shared `test_local_workflow`, `test_github_workflow`. | Reviewed HEAD reached bare origin and the fixture tracker closed in both modes. See `test_local_workflow` and `test_github_workflow`. Public PR, public push and live CI or branch protection remain unverified. |
| [Clean up integrated task branches](workflow.md#landing) | Optional local and remote cleanup with `workflow land TASK cleanup` for retries | Same | Same | Same | Both · `workflow land TASK cleanup` retries eligible branch removal. Shared `test_branch_cleanup`. | `test_branch_cleanup` covers local-base and merged-PR proof, moved refs, worktrees, remote leases and idempotent retry. Live GitHub branch deletion was outside the mixed smoke. |

## Verification records

### Clean starts and representative turns

The cold starts used real binaries and clean homes in disposable Git
repositories on the amd64 host and in the rootless image. There was no operator
login or network. Separate loopback workflow turns used synthetic credentials
and scripted model responses delivered to the real CLIs.

| CLI | Signed-out offline start | Representative isolated loopback turn |
| --- | --- | --- |
| Claude Code | Welcome then offline error. `claude auth status` exited 1 with `loggedIn: false` | Worker in an Antigravity-coordinated task produced `total.txt` containing `14` and a newline. |
| Codex CLI | Login picker. `codex login status` exited 1 with `Not logged in` | Reviewer in a Claude-coordinated task read the required pages and diff and returned `PASS` under the fixture. |
| MiniMax Code | Working-tree UI. Separate `mcode exec --output-format json OK` exited 3 and asked for login | Reviewer under an Antigravity coordinator read the evidence and returned `PASS` under the fixture in the simulated PR path. |
| Antigravity CLI | Google/SSO prompt. `agy login --status` exited 1 and reported signed out | Worker under a Claude coordinator produced the expected `total.txt` change. A separate Antigravity review process returned `PASS` under the fixture in the reverse direction. |

No further real prompt was submitted in the signed-out checks. For prior
MiniMax host account and emulation evidence, see the
[MiniMax verification record](minimax.md#what-has-been-checked).

### Mixed-provider landing

Each disposable run used real agent-box orchestration, CLI binaries and Git,
with local API model aliases (`actor`, `worker`, `reviewer`, `sync`), synthetic
credentials, scripted loopback model responses and fixture tracker and forge
services. Reviewers read the assignment through the end marker and saw `+14`
in the diff before returning `PASS`. Each run wrote one tracker journal comment,
ended at `Done` with a `CLOSED` issue and left the reviewed commit at the local
bare origin's `main` head. The eight Codex- and MiniMax-coordinated runs at
agent-box `33ade1a` also verified one tracker description edit each.

| Coordinator | Worker | Independent reviewer | Sync | Host local | Host simulated PR | Rootless local | Rootless simulated PR |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Antigravity | Claude | Separate Antigravity | Codex | `4a413fc` | `9e10b6a` | `bb38a88` | `dbc991d` |
| Claude | Antigravity | Codex | Antigravity | `3989131` | `28ea66e` | `d82f0f5` | `3f0f46d` |
| Antigravity | Claude | MiniMax | Codex | — | `27343fe` | — | `2a14bc5` |
| Codex | Antigravity | Separate Codex | Antigravity | `63935eb` | `395fce8` | `9224044` | `9dc5f40` |
| MiniMax | Antigravity | Separate Codex | Antigravity | `23064ba` | `cace486` | `bdd15c5` | `8dca499` |

The commit IDs identify the reviewed heads from the fixture. For the three
Antigravity-coordinated rootless runs, the real passwd home matched the fixture
home and the native CLI wrote the coordinator transcript to the `.gemini` bind.
Those runs verify workflow transport, scope, acceptance and landing with
scripted decisions. Live provider judgment, public GitHub PR integration
and account billing remain unverified for these mixed-provider paths.
[Mixed workflow record](https://github.com/rus364/agent-box/issues/124#issuecomment-7794365013),
[rootless and PR record](https://github.com/rus364/agent-box/issues/124#issuecomment-7795742817),
[Codex and MiniMax coordinator record](https://github.com/rus364/agent-box/issues/153#issuecomment-7798057725).

The launcher reruns below verified actual Antigravity and Claude session
identity from their tool processes. All ten runs printed `LAUNCH` with
`configuration=runtime` and `worker=managed`. Each run applied the independent
fixture `PASS`, made one sync description edit and journal comment, and closed
the tracker issue after the reviewed head reached the bare origin.

| Coordinator | Independent reviewer | Host local | Host simulated PR | Rootless local | Rootless simulated PR |
| --- | --- | --- | --- | --- | --- |
| Antigravity | Separate Antigravity | `c773da3` | `ca38006` | `ea63e60` | `64ca78a` |
| Antigravity | MiniMax | — | `068df30` | — | `6bd5b09` |
| Claude | Codex | `9916b14` | `01c1fd3` | `c047dd5` | `a7ee4e1` |

#### Reproduce with disposable fixtures

Use the opt-in [mixed workflow smoke](../../tests/smoke_mixed_workflow.py) from
the checkout with Python 3 and the required installed CLIs on `PATH`. If you
use a version manager, expose the actual CLI and interpreter directories
before running the smoke. The host run needs no Podman.

```bash
python3 tests/smoke_mixed_workflow.py --run --mode host --coordinator agy --landing local
python3 tests/smoke_mixed_workflow.py --run --mode host --coordinator agy --landing github --reviewer mcode
```

Choose one coordinator (`agy`, `claude`, `codex` or `mcode`) and one landing
path (`local` or `github`) per run. Antigravity uses a separate `agy` reviewer
by default and supports `--reviewer mcode` for the alternate route. The
script creates private temporary state, profiles and Git repositories. It
uses synthetic credentials, loopback model and tracker responses, and
process-local forge stubs backed by a bare file origin. The selected CLI
drives the seven stages from claim through landing. Antigravity and Claude
start through `agent-box --host --no-tmux ext fixture` with a private rendered
seed. Antigravity's fixture overlay grants `command(python3 ../stage.py)`.
Each stage must inherit the new snapshot and named API baseline.
`workflow inspect` must detect the CLI's own session marker, read the runtime
configuration and select a managed worker. `LAUNCH` records these checks.
Codex and MiniMax drive the independent MCP transport fixture and print
`TRANSPORT`. Those runs make no launcher or MCP session identity claim.
Every run verifies the managed worker's returned provider and model, then
prints `VERIFIED` after the reviewed head reaches the origin and the tracker closes.

For the rootless check, use a locally built agent-box image with all four
CLIs present. The example uses the image tag from the verification runs.
Run from the checkout root.

```bash
(
  set -e
  fixture=$(mktemp -d)
  trap 'rm -rf -- "$fixture"' EXIT
  mkdir -m 700 "$fixture/workflow" "$fixture/home" "$fixture/gemini"
  printf 'root:x:0:0:root:/root:/bin/bash\nfixture:x:%s:%s:fixture:/tmp/ab-flow-agy:/bin/bash\n' \
    "$(id -u)" "$(id -g)" > "$fixture/passwd"
  podman run --rm --pull=never --network none --userns=keep-id --passwd=false \
    --volume "$fixture/passwd:/etc/passwd:ro" \
    -v "$PWD/agent_box:/usr/local/lib/agent-box/agent_box:ro" \
    -v "$PWD/tests:/usr/local/lib/agent-box/tests:ro" \
    -v "$fixture/workflow:/workstore:rw" \
    -v "$fixture/home:/tmp/ab-flow-agy:rw" \
    -v "$fixture/gemini:/tmp/ab-flow-agy/.gemini:rw" \
    -w /usr/local/lib/agent-box \
    localhost/agent-box-124:lab \
    python3 tests/smoke_mixed_workflow.py --run --mode box --coordinator agy \
    --landing github --work-store /workstore --agy-home /tmp/ab-flow-agy
)
```

Repeat with each coordinator and landing path to cover the main table. Use the
fixture passwd override, the two home mounts and `--agy-home` for the
Antigravity coordinator only. It uses the nested `--host` path and the bundled
binary. The smoke requires the actual passwd home to match `--agy-home` and
checks for the coordinator's native transcript on the private `.gemini` mount.
The dedicated workflow bind holds workflow state and review receipts. The
shell removes the fixture files after the container exits. The container has
only loopback networking.

### Freehand matched-model comparison

These runs compare managed workers on the same task, model and effort. They
used a disposable clone of agent-box on the Linux host, with agent-box at
`e0d804c`, `freehand-ai` 0.1.6 and Codex CLI 0.179.0. Both CLIs used the same
ChatGPT plan account. Each run checked out the parent of a historical fix and
ran `workflow delegate --role worker --model CLI:MODEL:medium` with `--write-path`
grants for the fixed source and its test module. The brief described the bug
without the fix. Afterwards, the worker's own test module ran. Then the
historical regression test from the fix commit replaced it and ran again.

| Task | Fix commit | Bug |
| --- | --- | --- |
| Bundle | `32ac865` | A runtime bundle reported another installation's version |
| Gateway | `3a777b3` | Workflow validation accepted a Gateway model ID for a Gemini-URL connection |
| Glyphs | `abbbf6c` | Screen images dropped combining accents |

Results list the historical test outcome. Each "solved" count gives passing
historical tests out of runs. Time is wall time for `workflow delegate`.
Tokens are the runner's input/cached/output counters per run, averaged over
the runs.

| Model | CLI | Bundle | Gateway | Glyphs | Solved | Time per run | Tokens per run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `gpt-6-luna` | Codex | 2/2 | 0/2 | 0/2 | 2/6 | 17–46 s | 164k/139k/0.7k |
| `gpt-6-luna` | Freehand | 2/2 | 2/2 | 0/2 | 4/6 | 38–87 s | 180k/163k/1.5k |
| `gpt-6.2-sol` | Codex | 1/1 | 1/1 | 1/1 | 3/3 | 53–87 s | 377k/336k/2.5k |
| `gpt-6.2-sol` | Freehand | 1/1 | 1/1 | 1/1 | 3/3 | 80–97 s | 436k/367k/2.9k |

Both CLIs consume the same ChatGPT plan, and agent-box has no plan quota
counter for either. The token counts above are the usage measure. Freehand's
own list-price estimate was $0.002–0.008 per `gpt-6-luna` run and
$0.18–0.24 per `gpt-6.2-sol` run. That estimate is not a charge on a plan.

Observations:

- With `--write-path` grants, both workers use the same scoped file tools and
  cannot run tests. Freehand reaches them through Bash and the `pre_bash`
  gate, and Codex as structured tool calls. Every run returned a report.
- Codex on `gpt-6-luna` wrote tests that failed in both bundle runs. In the
  gateway runs it either changed nothing or inverted the check. Freehand on
  `gpt-6-luna` fixed both and wrote passing tests. Neither CLI on that model
  passed the historical glyph test.
- On `gpt-6.2-sol`, Freehand matched Codex's results. It took 10–50% longer
  and used 1.05–1.45 times the input tokens, mostly cached.
- Before #209, a `gpt-6-luna` Freehand worker could only replace whole files
  and saved an empty `runtime_bundle.py` in three runs. After the
  here-document form and `edit_file` were added, every run edited by fragment.

A mixed-provider task ran end to end in the same disposable clone. A managed
`freehand:gpt-6-luna` worker fixed the bundle bug in 40 s. The coordinator
committed the change. `workflow validate` ran the module's tests and they
passed. The configured Codex `gpt-6.2-sol` reviewer then returned an applied
verdict for the round in 170 s. Its findings accepted the fix and asked for
this comparison, which the clone lacked.

Recommendation: keep the default routes. Freehand is a usable managed
worker or scout on the ChatGPT plan. Codex on the same frontier model gave
the same results faster and with fewer tokens. A `freehand:gpt-6-luna`
candidate is the useful addition for cheap worker and scout lists. It solved
twice as many tasks as Codex on that model. Add it only by explicit
configuration. These are a few small bug fixes with one or two runs per
cell on one account and the host only. Treat them as a routing hint, not as
a general benchmark.

### Repeat focused checks

```bash
python3 tests/run_suite.py discover -s tests -p 'test_agy*.py'
python3 tests/run_suite.py discover -s tests -p 'test_routing.py'
python3 tests/run_suite.py discover -s tests -p 'test_model_catalog.py'
python3 tests/run_suite.py discover -s tests -p 'test_api_models.py'
python3 tests/run_suite.py discover -s tests -p 'test_external_models.py'
python3 tests/run_suite.py discover -s tests -p 'test_completion.py'
python3 tests/run_suite.py discover -s tests -p 'test_workflow_delegate.py'
python3 tests/run_suite.py discover -s tests -p 'test_smoke_mixed_workflow.py'
python3 tests/run_suite.py discover -s tests -p 'test_workflow_review.py'
python3 tests/run_suite.py discover -s tests -p 'test_workflow_pause.py'
python3 tests/run_suite.py discover -s tests -p 'test_local_workflow.py'
python3 tests/run_suite.py discover -s tests -p 'test_github_workflow.py'
python3 tests/run_suite.py discover -s tests -p 'test_branch_cleanup.py'
```

The suite runs both named Gateway launch paths with a stand-in CLI and a
loopback streaming server. To check the same requests with the native
Antigravity binary, run this test directly. Use the executable itself so
the disposable home stays in effect. The test uses a fixture key.

```bash
AGY_GATEWAY_TEST_BINARY=/absolute/path/to/agy PYTHONPATH=tests \
  python3 -m unittest test_agy_gateway.GatewayStreamTests.test_native_gateway_streams_to_the_same_loopback_routes
```

See also the [host and rootless setup record](https://github.com/rus364/agent-box/issues/124#issuecomment-7789336268),
[offline CLI record](https://github.com/rus364/agent-box/issues/124#issuecomment-7776630676)
and [integration probes](https://github.com/rus364/agent-box/issues/124#issuecomment-7777524130).
