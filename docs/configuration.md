# Configuration

## Layers

Settings come from four layers: built-in defaults, your global overrides in
`~/.config/agent-box/config.json`, the project overrides in the repository's
`.agent-box.json`, then [your own settings for that project](#personal-project-settings),
kept on this host. Launch flags win over all of them. Missing settings inherit
from the layer below. A global save keeps only what differs from the defaults; a project file
keeps every value it sets explicitly, even one equal to the global setting. The defaults are defined by the
configuration dataclasses in `agent_box/config.py`; there is no separate JSON
template.

The global `agents.default` setting accepts `claude`, `codex`, `mcode`, `agy` or `freehand`.
Every new box automatically forwards host MiniMax (`auth/` only) and
Antigravity (synced OAuth token file only) logins while keeping databases,
sessions and settings per workspace. See
[MiniMax Code](usage.md#minimax-code) and
[Antigravity CLI](usage.md#antigravity-cli).
The [capability matrix](integrations/antigravity.md#capability-matrix)
lists the integrations available to each CLI in both modes.

```bash
agent-box config            # global menu: save and apply
agent-box config --project  # the same menu for .agent-box.json
agent-box config --personal # the same menu for your own settings of this project
agent-box config show       # effective settings, tokens redacted
agent-box config apply      # apply the saved file without questions
agent-box config check      # check notification setup
agent-box config check mcode  # inspect the selected MiniMax profile for hook and MCP conflicts
agent-box config check agy    # inspect Antigravity settings, hooks, MCP and skill sources
```

**Configured integrations refresh automatically.** The first host agent launch
after an update validates the saved format and refreshes configured integrations.
Unsupported formats stop the launch without rewriting the file; no historical
migrations are provided. Reinstalling the package alone does not reset settings.
Unchanged launches do not reapply them, and rendered sessions do not rewrite
host settings. `agent-box config apply` remains available for manual edits and
retry; `agent-box uninstall` removes owned integrations. See
[experimental release policy](compatibility.md).

Global configuration uses format 4 (`"version": 4`). Agent-box refuses all
earlier global formats. Move the old `config.json` out of its active path and
keep it as a private backup, then run `agent-box config` to recreate your
global settings. Changing the version number alone leaves the old format intact.

## The configuration menu

`agent-box config` is a standard-library curses menu that works down to 40×8
terminals and keeps the terminal's background.

| Key | Action |
| --- | --- |
| Up / Down, Home / End, Page Up / Page Down | Move |
| Left / Right | Reorder the selected item in model lists and Usage; elsewhere Left goes back |
| Space | Toggle or cycle the current value |
| Enter | Open a section, choice list or editor |
| `?` | Full help for the selected item |
| Escape | Go back; in a checkbox list, discard |
| R | Reset the field or section to its default |
| F1 | Keyboard help inside an editor |

API keys, tracker and Telegram tokens, proxy passwords and external provider
endpoint and model environment maps stay masked. The HTTP proxy URL stays
masked in its editor and appears in the menu summary once accepted. Use the
separate username and password fields for proxy credentials. The username is
visible in its editor. External API URLs are visible throughout editing. Enter
validates them before updating the draft.

The Codex **Provider options** and **Config** editors show all text, including
incomplete JSON and literal header values. Enter checks JSON syntax and object
type. **Save and apply** validates the options. For secret headers, use names
in `env_http_headers` and supply their values in the endpoint's masked `env`
map. Agent-box performs no generic variable expansion in these fields.

**Cancel** writes nothing. **Save and apply** saves the file and performs the
selected changes, including installing the skills your integrations need, linking them for Claude,
rendering credential files and reconciling Claude's `settings.json`.
After editing `config.json` by hand, run `agent-box config apply`. Before
changing integrations, it checks the types and values of saved settings and
names the first problem. For example, `workflow.auto_push` takes the JSON
boolean `false`. Quoting it as `"false"` makes it a string and stops apply.
Package upgrades through uv/pipx apply on the next host launch. That installer
manages PATH and package updates.

**Usage.** Open **Usage** to see your display order, enabled and disabled
indicators, and the members of each rotation group. Select a group to edit
its members, or press `?` for its member names when the row is clipped.
Choose **Add indicator** to create a named script. Choose **Add rotation
group**, enter a name and select its members with Space. Enter creates the
group. Escape cancels creation. Open a group to reorder its members, add
another member or dissolve it. **Standalone** removes a member from its group.
**Dissolve group** replaces the group with its members in order, including
disabled members.

Use Left and Right in **Usage** or an open rotation group to move the selected
item earlier or later; moves skip disabled entries and preserve their slots.
Gemini and third-party Antigravity usage are independent opt-ins. Usage supports
up to nine named scripts in any mix of output modes. New scripts start disabled
with a color unused by the other named scripts. Select **Default** to restore
the built-in color. Script text is visible in its editor, with tabs shown as ⇥.
Use environment variables for secrets. The editors leave quota collection and
scripts idle. After you enable a script and save, status-line redraws run it
when its 60-second cache is missing or expired.

Press **R** on the root **Usage** row to restore the display defaults.
**Save and apply** persists `usage` in the global file for the host and future
sessions. **Cancel** discards the draft. Claude's native status-line activation
is under **Agents → Claude**.
[Usage displays and script examples](usage.md#usage-limits-and-the-status-line)

**Antigravity CLI.** Under **Agents → Antigravity CLI**, enable
`agents.agy.workflow_permissions` to add the workflow and tracker commands,
routine Git commands and the dedicated workflow state directory to Antigravity’s
native allow list. The command rules govern approval. The absolute file rules
let the CLI sandbox read and write workflow state, including locks, handoffs and
review scratch files. The sandbox already grants the current workspace write
access. For an opted-in workflow checkout opened from the host, agent-box can add
a linked worktree’s common `.git` directory with a launch-scoped `--add-dir`.
The directory must be a user-owned, ordinary Git directory, with a matching
worktree backlink and writable access in the launch environment. A workspace
box [opened from a linked worktree](integrations/workflow.md#git-worktrees)
mounts that directory automatically. Replacing a mounted Git directory at the
same path requires a box restart to restore the grant. Agent-box keeps the native
permission rules and any existing `--add-dir` options. A session using `--settings` retains its
own policy. If verification fails, the CLI keeps its existing sandbox access.
The workflow directory must be dedicated to agent-box. Apply rejects broad paths,
symlinks and path characters that can change the meaning of a permission rule.
With workflow permissions enabled, host Antigravity sessions use the launcher’s
`AGENT_BOX_WORKFLOW_STATE` even when saved session variables or `--env` specify
another workflow directory or change the XDG or agent-box state directory.
To select a different workflow directory, set `AGENT_BOX_WORKFLOW_STATE` in the
host shell before running both `agent-box config apply` and the launcher.
Before a new host conversation starts, agent-box checks active managed rules
against the saved opt-in and current workflow directory. If those rules still
grant access beyond the saved choice, agent-box refuses to start the
conversation. Resolve any reported conflicts and run `agent-box config apply`.
Information commands such as `agy conversations list` remain available.
For workspace boxes, apply and ordinary launches verify an exact writable
bind from the currently selected directory. Replacing the host directory at
the same path makes a running bind stale. A missing, stale or overlapping
mount removes agent-box’s workflow file rules. Command rules and user
permissions stay in place. Stop and relaunch the box to change its mounts.
After initial workspace setup, ordinary launches only revoke managed workflow
grants that exceed the saved policy or the verified mount. A command or file
grant removed in Antigravity stays removed on ordinary launches. To restore
the saved grants after editing permissions or restoring a verified bind in a
running box, run `agent-box config apply` from the host. A package refresh also
reapplies the saved grants.
A launch from a rendered host session checks the private profile against the
saved host choice and the running box’s bind before starting an Antigravity
conversation. If active managed grants exceed that policy, run
`agent-box config apply` from a host terminal. Login and listing commands
remain available.
When an information command starts an Antigravity box, the next ordinary host
launch can initialize its private profile using the mounted skills tree.
Host `config apply`, package refresh and Herdr registration add integrations
only to active boxes whose runtime and private profile mount can be verified.
If the skills bind of a configured box could not be verified, retry host
`config apply` after restoring the mount to refresh its custom skills source.
Agent-box can also revoke disabled integrations after confirming the box has
stopped or been removed. An Antigravity workspace profile directory or a
retained workspace box policy triggers a local Podman inventory check. A live
box can still use its original bind after the entire profile tree moves.
If local Podman cannot verify the inventory, agent-box preserves the workspace
profiles and leaves the refresh pending.
Restore access to local Podman and retry `agent-box config apply`.
If an active box uses an older runtime, finish its sessions, run
`agent-box stop` in that workspace, and relaunch to apply your saved choices.

If you replace the box’s private Antigravity profile directory while the box
runs, the box still uses the original directory. Agent-box defers profile
updates until it can verify the mount. Stop and relaunch the box to apply
new permissions or finish revoking existing ones.
`agents.agy.bypass_permissions` adds `--dangerously-skip-permissions`
to workspace sessions. `agents.agy.remote_control` requests native Remote
Control for eligible sessions. `agents.agy.statusline` installs
`agent-box statusline` in an available native slot, alongside the native
display. Custom output appears where the native terminal layout places it.
Use Antigravity's `/statusline` to toggle the command and **Usage** to show
its quota. Reapplying restores the managed line's stacked layout if the native
toggle removed it, while keeping the selected visibility. These settings start off.
Apply these integrations from a host terminal
outside a rendered session, or choose **Save and apply** in the global menu
from a host session. The menu reloads the saved host file before applying changes
to the host and workspace profiles. New boxes get their profile from the host.
Disable and uninstall remove unchanged entries that agent-box recorded adding.
Existing entries stay in place, including hooks and status lines that match the
agent-box defaults. Run `agent-box config check agy`
in the target environment to see profile conflicts without launching Antigravity.
Invalid files, blocked hook or MCP registrations, and interrupted ownership
updates that need intervention give a nonzero exit status. Custom status
lines and shared skills locations are advisory.
If a profile uses a redirected directory or a conflicting settings file, repair
the reported path and retry `agent-box config apply`. An automatic refresh that
cannot finish leaves the package marker pending and allows unrelated launches.
If browser cleanup is pending behind a symlink, restore the original profile
or configuration directory at the reported location and retry apply or uninstall.

**Model lists.** Worker, scout, sync and reviewer models are ordered
candidate lists: use Left and Right to reorder candidates in the list, or
open an entry to change its model, effort or speed, or remove it.
The picker offers built-in Codex, Claude Code, MiniMax Code and Antigravity
models alongside configured models from enabled
[external API connections](integrations/external-providers.md#workflow).
For [managed Freehand roles](integrations/workflow.md#managed-freehand-roles),
enter a custom model ID under `freehand` for ChatGPT plan billing or select
a model under `freehand@NAME` for connection billing.
Codex and Claude Code query the installed CLI and use bundled suggestions if
the probe fails. MiniMax uses a bundled list. Antigravity queries `agy models`
with the selected Google sign-in or Gemini API-key billing and groups each
model's listed levels under one row. Its managed picker excludes native custom
aliases and Orchestrator. Enter a model ID manually if it is absent.
Suggestions do not confirm account access, quota or supported effort.
Antigravity role candidates always use a private managed profile that
agent-box creates for the run. See [managed Antigravity roles](integrations/workflow.md#managed-antigravity-roles)
for billing, model and effort requirements.

**Engineering guidance.** Read the current instructions with
`agent-box workflow behavior --role coordinator|worker|reviewer|scout|sync`.
New assignments use the maintained instructions for their role. See
[engineering guidance](integrations/workflow.md#engineering-guidance).

**Delegation grant.** Workflow → Delegation → Delegation grant
(`workflow.delegation_grant`, off by default) adds standing permission to
share relevant work with the configured providers and fallbacks for all four
workflow roles across all projects. Read the [authorization and how to limit
it](integrations/workflow.md#delegation-approvals) before enabling it on the host.

**Text delivery.** Workflow → Delegation exposes the positive global-only
`workflow.text_max_bytes` (65,536 UTF-8 bytes) and `workflow.text_retention_days`
(7 days). The first limits one complete delivery; the second fixes each new
record's expiry. Oversized notes and managed reports use the configured scout for
one summary; requirements stay exact and diffs are read on demand. See
[text delivery](integrations/workflow.md#text-delivery) for failure, paging and
session-context boundaries.

**Project languages.** Workflow → Project text has two settings:

- **Engineering language**, `workflow.language`: code comments, docstrings,
  documentation, commits, PRs and review replies. Empty defaults to English.
  Tracker language inherits this value when its current setting is empty.
- **Tracker language**, `workflow.tracker_language`: task titles, descriptions,
  plans, checklists, journal comments, normalization, adoption and plan sync.
  Empty inherits `workflow.language`. With both empty, new tasks use your
  interaction language and existing tasks keep their own language.

For Russian tracker work and English engineering, set globally or per project:

```json
{"workflow": {"language": "English", "tracker_language": "Russian"}}
```

Global and project values merge per field before resolving these fallbacks.
Reset a project override to inherit the global value; an explicit empty tracker
override clears the global tracker choice and follows the effective engineering
setting. Each setting accepts one line of at most 40 characters.

`agent-box tracker status` reports the resolved tracker value as `language`.
`agent-box workflow inspect` exposes `configuration.tracker_language` (nullable)
and `configuration.engineering_language` (English by default); the legacy
`configuration.language` retains the configured base value or null.
Generated assignments name the appropriate language for their destination.
Tracker settings also apply without workflow enabled. A rewritten task
description is saved wholly in the tracker language; older comments and
untouched files are not translated. Agents report conflicting repository
language requirements before editing and preserve user-owned instructions.
Coordinators use your language for every message, including progress updates,
review status and labels, questions and summaries, even after context compaction.
Agent briefs, handoffs, agent reports and agent-box CLI output stay in English.
These instructions guide agents. They do not translate text automatically.

**Inside a workspace box** the saved file is not mounted. There
`agent-box config apply` applies the session's rendered configuration — the
shipped skills and the configured agent profiles — and leaves host-only parts
(personal delegation grants, notifications, hooks, status line, credentials,
PATH and Claude's skill links) alone. The interactive menu refuses in a box.

**Telegram.** The global bot token, chat ID and control user ID stay in the
saved host configuration. Telegram session control has a separate switch in
**Host → Notifications** and defaults to off. Session snapshots carry launch overrides such as `--no-notify`.
An enabled launch receives an event route from the host service.
See [Telegram notifications](integrations/telegram.md#notifications) and
[session control setup](integrations/telegram.md#session-control).

## Defaults

**Clipboard images.** Interactive Claude Code, Codex, MiniMax Code, Antigravity CLI and Freehand terminals in a box support
Ctrl+V PNG paste automatically, including attach and `--no-tmux`. There is no
configuration switch; only an explicit host key reads an image. See
[host dependencies, bounds and cleanup](integrations/clipboard.md).

**Container permissions.** Under **Agents → Claude** and **Agents → Codex**,
**Bypass permissions (container)** sits near Remote Control. Both
`agents.claude.bypass_permissions` and `agents.codex.bypass_permissions`
default to `false`, including when absent from older configuration files.
These global settings apply to new container launches, including external API
sessions. They leave native `--host` permissions and managed workflow role
policy unchanged.

Off leaves the provider's own configuration and your explicit CLI arguments in
effect; it does not select a specific sandbox or approval mode. On adds
`--dangerously-skip-permissions` for Claude sessions, or
`--dangerously-bypass-approvals-and-sandbox` for Codex. Enable either separately
in the menu, or explicitly restore the previous container behavior with:

```bash
agent-box config set --global agents.claude.bypass_permissions=true agents.codex.bypass_permissions=true
agent-box config proposal apply
```

The first command only stages a proposal. Run the second in your own host
terminal, review the changes and confirm to save and apply them.

Codex's remote `/resume` rejects explicit permission overrides, including its
bypass flag. Leave this setting off when resuming through Remote Control, and
avoid explicit permission overrides in the CLI arguments. See
[Remote Control](integrations/remote-control.md#codex) for remaining limits.

| Setting | Default | Purpose |
| --- | --- | --- |
| Default agent | `claude` | What a bare `agent-box` starts |
| Container permission bypass | off for Claude and Codex | Keep provider-native permissions unless explicitly enabled |
| Claude status line | on | Workspace, Git state, context and provider usage in one line |
| Git identity | on | `user.name` / `user.email` for commit attribution |
| Provider transport settings | on | Base URL, proxies and CA bundle, so a box behind a proxy reaches the network |
| Claude skill links | on | Link `~/.agents/skills` into `~/.claude/skills` |
| Tool skills | on | Install [skills for the enabled tools](integrations/skills.md#tool-skills) |
| Herdr Desktop | automatic in a verified Desktop terminal | Status, optional menu shortcuts and session recovery. See the [Herdr Desktop guide](integrations/herdr.md). |
| Image tool groups | `analysis`, `kubernetes` | What the [workspace image](image.md) is built with |
| Everything else | off | Credentials, tracker, workflow, browser, k3s, kept nested Podman data, audio, notifications and the other [integrations](integrations/README.md) |

Within the opt-in workflow, auto-push defaults to on and the global
`workflow.reserve_percent` defaults to 5. See [model routing](integrations/workflow.md#models-and-routing).

## Environment variables

| Variable | Effect |
| --- | --- |
| `AGENT_BOX_IMAGE` | Workspace image (default `localhost/agent-box:latest`) |
| `AGENT_BOX_CONFIG_DIR` | Instead of `~/.config/agent-box` |
| `AGENT_BOX_STATE_DIR` | Instead of `~/.local/share/agent-box` |
| `AGENT_BOX_AGENTS_DIR` | Shared tree for agent-box installation, links and mounts (default `~/.agents`). See [native skill discovery](integrations/skills.md). |
| `AGENT_BOX_STATUSLINE=0` | Leave Claude's status line alone when applying |
| `AGENT_BOX_ENV_<NAME>` | Set `<NAME>` inside the session; see [extra environment variables](usage.md#extra-environment-variables) |

Choices for one launch are [session options](usage.md#session-options), not
variables.

## Project configuration

`agent-box config --project` edits `.agent-box.json` at the Git repository or
worktree root; commands from subdirectories use that root too. Outside Git the
current directory is used for launch settings. Tracker and workflow commands
need a complete tracker binding. When a managed task worktree has no
`.agent-box.json`, agent-box reads the main checkout's file for effective
settings and the tracker binding. `config describe` names the file it read.
The project menu and `config set --project` start with those same settings.
Saving creates or updates the task checkout's own file, which takes precedence
on subsequent reads. The main checkout stays unchanged.

The global `agent-box config` menu also has **Project settings**. It opens the
project menu with saved global values. If the global draft has changes, choose
to keep editing or explicitly discard them before switching; save first to
keep those changes. Opening or cancelling the project menu saves nothing.

```json
{
  "version": 2,
  "tracker": {
    "provider": "github",
    "project": "octo-org/5",
    "recursive": false,
    "connections": {"github": {"url": "https://api.github.com"}}
  },
  "workflow": {"auto_push": false},
  "box": {"browser": {"enabled": true}}
}
```

A project may set:

- `workflow`, except global-only `enabled`, `delegation_grant`, `reserve_percent`,
  `balance`, `text_max_bytes` and `text_retention_days` — including each role's
  candidate lists (`models`, and `tiers.N` for worker, sync and
  reviewer models), `use_tiers`, `language` and `tracker_language`;
- `box.tools`, `box.browser`, `box.k3s`, `box.podman`, `box.persistent_cache` and
  loopback `box.network.ports`;
- `tracker.provider` and `tracker.connections.<provider>.url`;
- `tracker.project` and `tracker.recursive`, which identify the project and
  exist only here.

Nested objects merge by key and lists replace the inherited list. An explicit
`false`, an empty list or an allowed empty string is a choice, not a gap.
Unknown fields, wrong types and invalid JSON are errors.

**Credentials never go in the repository.** Every agent-box command validates
the project file first and refuses recognized credential fields even when
empty, with `PROJECT_CREDENTIALS_FORBIDDEN`, the file and the field path.
URLs with credentials, queries or fragments are refused too. The token for a
project's tracker comes from your global configuration, whose account must
match the project URL; a project URL never redirects a global token. A project
file cannot enable the tracker: only the global configuration or your
[personal settings](#personal-project-settings) can.

In the project menu values are labelled **Inherited** or **Overridden**.
**R: Inherit global** removes the selected override so the value follows the
global setting again; **G: Copy current global** pins the current global value
as a project override. Credentials, environment, integration switches and host
installation settings are **Global only** there. **Save project** writes only
explicit project values and applies nothing immediately. The menu,
`config set --project` and `tracker setup` check the result against this host's
global settings or the session snapshot. For a snapshot they say so, because the snapshot can differ
from the settings saved on the host. For example, publishing workspace ports conflicts
with an inherited host network. Image tool changes trigger
a cached build before the next new workspace; stop/relaunch existing workspaces
explicitly, or run `agent-box build` to prepare the image ahead of time.

## Personal project settings

`.agent-box.json` travels with the repository, so it cannot open credentials,
your desktop browser or the host network: any cloned project could then grant
itself access. Make those choices for one project in your personal layer:

```bash
agent-box config --personal
agent-box config set --personal host.personal_browser.enabled=true 'host.personal_browser.profiles=["chrome:Profile 1"]'
agent-box config set --personal --reset host.personal_browser
```

The global menu also opens it under **Personal project settings**. Values are
stored with mode 0600 in `~/.config/agent-box/projects/`, one file per project
path; the repository does not change. Moving the project leaves its settings
behind under the old path. All worktrees of a repository share the personal
settings of its main checkout. Other clones have their own.
The current directory selects the settings, also with `--workspace`; an
inherited `GIT_DIR` or `GIT_WORK_TREE` does not.

Besides everything a project file may set except `tracker`, the personal layer accepts:

- `agents.default`, and `remote_control` and `bypass_permissions` for Claude,
  Codex and Antigravity;
- `agents.host_env`, `agents.proxy.enabled` and `agents.proxy.no_proxy`;
- `box.network.mode`, `box.network.host_ports`, published ports on any address,
  `box.audio`, `box.links` and `box.env`;
- every selection under `credentials`;
- `tracker.enabled` and `workflow.enabled`. The binding stays in
  `.agent-box.json` and the account in the global configuration. Turning either
  on for one project installs its skills and agent profiles in the homes your
  projects share, and turning it off for one keeps them for the others;
- `host.personal_browser.enabled`, `browser`, `profiles` and `auto_connect`, and
  `host.notifications.enabled=false` to silence a project. Notifications must be
  set up and enabled globally. In **Host → Personal browser**, use **Connect
  without confirmation** to override the global checkbox for this project and
  **Profiles** to narrow the selection. It starts off and requires no additional
  setup. When enabled, new sessions with personal browser access can act in the
  chosen signed-in profiles without a click. See [automatic connection, limits
  and revocation](integrations/browser.md#connect-without-confirmation).

Named entries such as `box.env.set` merge with the global ones. To cancel an
inherited variable, set it to an empty string.

These stay global: tokens, the proxy address and login, external API
connections, the standing delegation grant, the final reviewer, balancing and
reserve, text retention, usage, status lines, Herdr, skill links and other
settings applied to files that all projects share.

Only you can change this layer, in a host terminal outside agent sessions.
Agents can read it with `config describe`, where `personal_allowed` marks the
fields and secrets stay redacted. Changes apply to new launches. A setting that
belongs to the box, such as its network or credentials, needs `agent-box stop`
and a relaunch.

A session keeps the settings it started with. If you open another project from
a host session, and either project has personal settings, that launch reads your saved
settings as a new terminal would and keeps only the flags you gave the session.
Variables the first project set are removed, together with its proxy. So is the login of its
k3s cluster. They do not return to the values your shell had before, except
`KUBECONFIG`, `AGENT_BOX_WORKFLOW_STATE` and those that name places and end in
`PATH`, `HOME` or `DIR`. Inside a box, personal
settings apply only to the project the box was started for: the box cannot read
the host's files. Everything started in that box, in any directory, shares the
network, variables and credentials given to it. That includes a launch from
another repository that joins the box through the same `--workspace`. A session
never stores `box.env.set` values. A host session keeps your shell's value of a
place variable that the project replaced, to return to it. A new box started
from a host session of the same project gets the project's variables from that
session's own environment, but not the global ones, whether set or forwarded:
pass `--env` or use a new terminal. The same goes for commands you run in another project from that
session. A launch from a host session
uses your saved personal browser choice for its project. The session keeps its
project's proxy choice. `config describe` shows both there as `host-only`.
A session keeps the names of the variables you set, without their values, so
`config describe` lists them there under `box.env.forward`.

Variables also reach the agent-box commands that an agent runs. A project that
sets `XDG_CONFIG_HOME` or a `PATH` without Git changes where those commands look
for your global settings and programs.

## Session tracker override

For one session, `--tracker URL` selects another Vikunja server and
`--project ID` another project; together they bind even an unbound repository.
Both need the tracker enabled in `agent-box config`. The token is read by name
from `VIKUNJA_TOKEN` in the launching shell, never from an argument, and
reaches the session only through its private snapshot:

```bash
export VIKUNJA_TOKEN=...
agent-box --tracker https://tasks.example.org --project 12 codex
```

`--tracker` requires Vikunja selected globally or in the project; `--project` alone works with
either provider. Neither changes a configuration file.

**Session snapshots.** Every launch renders an immutable snapshot of its
settings into agent-box's runtime state. A box mounts only its own workspace's
snapshots, and each consumer applies the current project's overrides to the
snapshot's global baseline, so another project, session or a global apply
cannot change an active session's settings or credentials. With tracker and
workflow disabled, only a policy directory is mounted; it holds no tracker or
GitHub account, but the keys of enabled
[external API providers](integrations/external-providers.md) are rendered
there for the sessions of that box.

## Set up a project with an agent

Ask your agent “set up agent-box here” from a session in the project. Saving
in `agent-box config` installs the shared [`ab-setup` skill](integrations/skills.md),
even with workflow disabled. The agent reads your repository and settings,
recommends values for your goals, and previews the changes for your approval.
It handles tracker binding and workflow instructions when enabled.

The agent changes settings only through checked commands, after showing you
the change:

```bash
agent-box config describe [PATH]    # settings as JSON, secrets redacted
agent-box config set --project [--dry-run] PATH=JSON... [--reset PATH]...
agent-box config set --global [--dry-run] PATH=JSON... [--reset PATH]...
agent-box config proposal [apply | discard]
```

The overview lists each external API once. Use these paths with `agent-box config describe`.

| Path | Details |
| --- | --- |
| `agents.external_apis` or `agents.external_apis.NAME` | API settings and model counts |
| `agents.external_apis.NAME.models` | One entry per model ID, with a command for its settings |
| `agents.external_apis.NAME.models.ID` | The model's settings. Use the full ID, including any dots. |

To see the model choices for a specific endpoint, describe its exact
`default_model` path, for example `agents.external_apis.NAME.codex.default_model`.
For [personal project settings](#personal-project-settings),
the agent gives you the exact `agent-box config set --personal` command to
run in your own host terminal.

Project changes are validated as a whole `.agent-box.json` and saved with a
diff. An agent never writes global settings: `config set --global` saves a
proposal in the checkout's `.git/agent-box/`. A session cannot see every saved
value, so when the old value is not in its snapshot or equals the proposed one,
the preview shows `<unknown>` and keeps the proposal. You review it with
`agent-box config proposal apply` in your own host terminal, which rechecks it
against the saved configuration, shows the changes and applies them only after
you answer yes. Credentials, tokens, API keys, environment and
installation settings are never proposed this way. This includes credential
forwarding switches and selections, tracker connections, agent proxy settings
and the switches, URLs and native Codex options of external API connections. Use `agent-box config`
for these settings and for changes to the Usage layout and shell commands.
`config describe` reports the Usage layout as one redacted field.

## Networking

**Workspace box → Network** groups workspace and k3s publications, selected
host services and mode. The k3s list remains `box.k3s.ports`. See
[workspace networking](networking.md) for settings, scopes and launch overrides.

Built-in model and quota probes and managed roles use the current session's
transport. They accept assignments for HTTP(S), all-protocol and bypass proxy
variables, `SSL_CERT_FILE` and `NODE_EXTRA_CA_CERTS` from `box.env.set` and
`AGENT_BOX_ENV_*`. The configured agent HTTP proxy takes precedence for
HTTP(S) and bypass settings. Relative CA paths resolve from the calling
directory before a CLI changes to a private directory.
