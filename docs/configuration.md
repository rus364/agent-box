# Configuration

## Layers

Settings come from built-in defaults, your global overrides in
`~/.config/agent-box/config.json`, the repository's `.agent-box.json`, then
[your own settings for that project](#personal-project-settings). Launch flags win
over all of them. A missing setting inherits from the layer below. A global save
keeps only what differs from the defaults; a project file keeps every value it sets.

```bash
agent-box config              # global menu: save and apply
agent-box config --project    # the same menu for .agent-box.json
agent-box config --personal   # the same menu for your settings of this project
agent-box config show         # effective settings, tokens redacted
agent-box config apply        # apply the saved file without questions
agent-box config check        # check notification setup
agent-box config check mcode  # MiniMax hook, MCP and skill conflicts
agent-box config check agy    # Antigravity settings, hooks, MCP and skills
```

The first host agent launch after a package update refreshes configured
integrations. An unsupported saved format stops the launch without rewriting the
file; see the [experimental release policy](compatibility.md#stored-formats).

## The configuration menu

The menu works down to 40×8 terminals.

| Key | Action |
| --- | --- |
| Up / Down, Home / End, Page Up / Page Down | Move |
| Left / Right | Reorder items in model lists and Usage; elsewhere Left goes back |
| Space | Toggle or cycle a value |
| Enter | Open a section, list or editor |
| `?` | Full help for the item |
| Escape | Go back; in a checkbox list, discard |
| R | Reset the field or section to its default |
| F1 | Keyboard help inside an editor |

**Cancel** writes nothing. **Save and apply** saves and performs the changes:
installing and linking skills, rendering credential files and updating Claude's
`settings.json`. After editing `config.json` by hand, run `agent-box config apply`;
it first checks types and values and names the first problem (`"false"` is not the
boolean `false`).

API keys, tracker and Telegram tokens, proxy passwords and external API endpoint
and model `env` maps stay masked. The proxy URL is masked in its editor and shown
once accepted, and its username is visible in its editor. External API URLs stay
visible. The Codex **Provider options** and **Config** editors show all text,
including literal header values, so put secret headers in `env_http_headers` (see
[native Codex options](integrations/external-providers.md#native-codex-options)).

Inside a box or a host session without the saved file, `agent-box config apply`
applies only skills and agent profiles from the snapshot. Host-only integrations
stay untouched. With the file available in a host session, use the global menu's
**Save and apply** or apply outside the session to update Antigravity too.

**Usage** is described under
[usage limits](usage.md#usage-limits-and-the-status-line); **R** on the root row
restores its defaults. **Host → Notifications** holds Telegram, see
[notifications](integrations/telegram.md#notifications) and
[session control](integrations/telegram.md#session-control).

### Models and workflow

**Model lists.** Worker, scout, sync and reviewer models are ordered candidate
lists: Left and Right reorder, opening an entry changes its model, effort or speed
or removes it. The picker offers built-in Codex, Claude Code, MiniMax and
Antigravity models and the models of enabled
[external APIs](integrations/external-providers.md#workflow). For
[Freehand roles](integrations/workflow.md#managed-freehand-roles) enter a custom
model ID (ChatGPT plan) or pick a `freehand@NAME` model. Codex and Claude query the
installed CLI and fall back to bundled suggestions; MiniMax uses a bundled list;
Antigravity runs `agy models`. You can always type an ID. A suggestion does not
confirm access, quota or effort. See
[managed Antigravity roles](integrations/workflow.md#managed-antigravity-roles).

**Delegation grant.** Workflow → Delegation → Delegation grant
(`workflow.delegation_grant`, off) is standing permission to share relevant work
with configured providers and fallbacks for all four roles in all projects. Read
[delegation approvals](integrations/workflow.md#delegation-approvals) first.

**Text delivery.** `workflow.text_max_bytes` (65,536 UTF-8 bytes) limits one
delivery. `workflow.text_retention_days` (7) fixes expiry at creation. Both are
global and must be positive.
See [text delivery](integrations/workflow.md#text-delivery).

**Engineering guidance.** `agent-box workflow behavior --role
coordinator|worker|reviewer|scout|sync` prints the current instructions, see
[engineering guidance](integrations/workflow.md#engineering-guidance).

### Project languages

Workflow → Project text:

- **Engineering language**, `workflow.language`: comments, docstrings,
  documentation, commits, PRs and review replies. Empty means English.
- **Tracker language**, `workflow.tracker_language`: task titles, descriptions,
  plans, checklists, comments, normalization, adoption and plan sync. Empty
  inherits `workflow.language`; with both empty, new tasks use your interaction
  language and existing tasks keep their own.

A minimal `.agent-box.json` can set both languages.

```json
{"version": 2, "workflow": {"language": "English", "tracker_language": "Russian"}}
```

Global and project values merge per field. Resetting a project override inherits
again; an explicit empty tracker override falls back to the engineering setting.
Each value is one line of at most 40 characters. `agent-box tracker status` reports
`language`; `workflow inspect` shows `configuration.tracker_language` and
`configuration.engineering_language`. `configuration.language` shows the base
value or null. Tracker settings also apply without workflow.
A rewritten task description is saved wholly in the tracker language; nothing else
is translated. Coordinators answer you in your language, and briefs, reports and
CLI output stay in English.

### Antigravity CLI

Under **Agents → Antigravity CLI** (all off by default, apply from a host
terminal):

- `agents.agy.remote_control` asks for native Remote Control where eligible.
- `agents.agy.bypass_permissions` adds `--dangerously-skip-permissions` in boxes.
  `agents.agy.host_bypass_permissions` does the same for `--host` on the host.
  Both are separate from the scoped workflow rules below.
- `agents.agy.statusline` adds `agent-box statusline` to a free native slot; `/statusline`
  toggles it, and applying again keeps that choice.
- `agents.agy.workflow_permissions` adds the workflow and tracker commands, routine Git
  commands and the workflow state directory to Antigravity's allow list, so
  its sandbox can work in an opted-in checkout. At launch from the host, a
  linked worktree gets the common `.git` grant only for ordinary Git metadata
  you own, with a matching backlink and no group or other writes. In a box
  keep the directory on a writable bind at the same host path. If verification
  fails, launch can continue without the grant. Remove covering read-only
  mounts and recreate the box.
  A session with `--settings` keeps its own policy.

  Antigravity can start terminal commands with `umask 0000`. For a verified
  linked worktree, ordinary host and box launches (including `ext`) use a
  packaged Bash startup file to replace that zero with `0022` or your
  stricter launch mask. This applies to files created by those Bash commands.
  Nonzero terminal masks, Git sharing rules and your shell files stay unchanged.
  If you use a custom shell or the index is already writable by others,
  [check the terminal and index permissions](integrations/antigravity.md#recover-a-linked-worktree).

  Choose a dedicated directory you own, outside personal configuration, without
  links or shared writes. Use only ASCII letters, digits, spaces and `._-/`.
  Set `AGENT_BOX_WORKFLOW_STATE` in the host shell before
  both `config apply` and launch. Session overrides cannot change it. A missing,
  stale or overlapping workflow bind drops file grants but keeps command rules.

agent-box records what it adds and removes only unchanged entries on disable or
uninstall. A rule you remove in Antigravity stays removed until
`agent-box config apply` or package refresh. Excess managed grants block new
conversations. Login and listing still work. Repair conflicts reported by
`agent-box config check agy` and apply again.
After replacing a mounted directory, or for a box on an older runtime, run
`agent-box stop` and relaunch. If local Podman cannot verify which boxes are live,
profile changes stay pending: restore access and apply again.

## Defaults

**CLI permissions.** Under **Agents**, each supported CLI has two independent
switches, both off by default. **Bypass permissions (container)** sets
`agents.<cli>.bypass_permissions` for new box launches. **Bypass permissions
(--host)** sets `agents.<cli>.host_bypass_permissions` for launches on the host.
**Host bypass can run commands with your account's permissions.** Only global
settings can grant it. Both MiniMax switches are global too.

| CLI | What enabling either switch adds in that mode |
| --- | --- |
| Claude Code (`claude`) | `--dangerously-skip-permissions` for conversations, including print and resume |
| Codex (`codex`) | `--dangerously-bypass-approvals-and-sandbox` for sessions and batch work |
| Antigravity CLI (`agy`) | `--dangerously-skip-permissions` for conversations, independently of [workflow permissions](#antigravity-cli) |
| MiniMax Code (`mcode`) | `--permission full` for `exec` only. The TUI has no bypass flag |
| Freehand | No switch. Commands already run without a sandbox or approval prompts |

These switches affect ordinary launches, including named APIs. Off leaves
native settings and arguments in control. Explicit permission options win,
including Codex approval or sandbox overrides in a named API's **Config**.
Agent-box also skips bypass for an explicit Codex profile, Claude
`--safe-mode` or `--settings`, and Antigravity `--mode`, `--sandbox` or a
settings file. Managed roles keep their own policies. Inside a box, `--host`
adds neither override. Codex remote `/resume` rejects permission overrides,
so leave bypass off in the mode you use with [Remote Control](integrations/remote-control.md#codex).

```bash
agent-box config set --global agents.claude.bypass_permissions=true agents.codex.bypass_permissions=true
agent-box config proposal apply   # in your own host terminal; review and confirm
```

| Setting | Default | Purpose |
| --- | --- | --- |
| Default agent | `claude` | What a bare `agent-box` starts |
| [Shared memory (Funes)](integrations/funes.md) | off | Search local transcripts across projects from all five CLIs |
| Host and container permission bypass | off | Keep native permissions for Claude, Codex, Antigravity and MiniMax Code |
| Claude status line | on | Workspace, Git, context and usage in one line |
| Git identity | on | `user.name` and `user.email` for commits |
| Provider transport settings | on | Proxy, CA and endpoint variables so a box can reach the network |
| Claude skill links | on | Link `~/.agents/skills` into `~/.claude/skills` |
| Tool skills | on | [Skills for enabled tools](integrations/skills.md#tool-skills) |
| Herdr Desktop | on in a verified Desktop terminal | See the [Desktop guide](integrations/herdr.md) |
| Image tool groups | `analysis`, `kubernetes` | What the [image](image.md) includes |
| Optional access | off | Credential forwarding switches, tracker, workflow, browser, k3s, persistent Podman data, audio and notifications |

Host MiniMax and Antigravity logins are forwarded into every new box without a
setting. In an enabled workflow, `workflow.auto_push` is on and
`workflow.reserve_percent` is 5. See [model routing](integrations/workflow.md#models-and-routing).

## Environment variables

| Variable | Effect |
| --- | --- |
| `AGENT_BOX_IMAGE` | Workspace image (default `localhost/agent-box:latest`) |
| `AGENT_BOX_CONFIG_DIR` | Instead of `~/.config/agent-box` |
| `AGENT_BOX_STATE_DIR` | Instead of `~/.local/share/agent-box` |
| `AGENT_BOX_AGENTS_DIR` | Instead of `~/.agents` for skills, see [shared skills](integrations/skills.md) |
| `AGENT_BOX_STATUSLINE=0` | Leave the Claude and Antigravity status lines alone when applying |
| `AGENT_BOX_ENV_<NAME>` | Set `<NAME>` in the session, see [extra environment variables](usage.md#extra-environment-variables) |

Choices for one launch are [session options](usage.md#session-options).

## Project configuration

`agent-box config --project` edits `.agent-box.json` at the Git repository or
worktree root, also from subdirectories; outside Git it uses the current
directory. A task worktree without its own file reads the main checkout's, which
`config describe` names; saving creates the task checkout's own file and leaves
the main one unchanged. Save global edits before opening **Project settings**
from the global menu or discard them when prompted.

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

- `workflow`, except `enabled`, `delegation_grant`, `reserve_percent`, `balance`,
  `text_max_bytes`, `text_retention_days` and the final reviewer
  (`review.final_review`, `review.final_reviewer`), which are global. This
  includes model lists (`models` and, for worker, sync and reviewer, `tiers.N`),
  `use_tiers` and languages;
- `box.tools`, `box.browser`, `box.k3s`, `box.podman`, `box.persistent_cache` and
  loopback `box.network.ports`;
- `tracker.provider` and `tracker.connections.<provider>.url`;
- `tracker.project` and `tracker.recursive`, which exist only here.

Nested objects merge by key and lists replace the inherited list. An explicit
`false`, empty list or allowed empty string is a choice. Unknown fields, wrong
types and invalid JSON are errors.

**Credentials never go in the repository.** Credential fields, even empty, are
refused with `PROJECT_CREDENTIALS_FORBIDDEN`, as are URLs with credentials,
queries or fragments. Tracker tokens come from your global configuration, whose
account must match the project URL. A project file cannot enable the tracker; only
global or personal settings can.

In the project menu values are **Inherited** or **Overridden**. **R** removes an
override, **G** pins the current global value. Credentials, environment,
integration switches and install settings are **Global only**. **Save project**
writes only explicit values and applies nothing. The menu, `config set --project`
and `tracker setup` check the result against this host's global settings or the
session's snapshot and say which; for example, published ports conflict with an
inherited host network. A tool change builds the image before the next new box.

## Personal project settings

`.agent-box.json` travels with the repository, so it cannot open credentials, your
desktop browser or the host network. Make those choices for one project here:

```bash
agent-box config --personal
agent-box config set --personal host.personal_browser.enabled=true 'host.personal_browser.profiles=["chrome:Profile 1"]'
agent-box config set --personal --reset host.personal_browser
```

The global menu also opens it as **Personal project settings**. Files are stored
with mode 0600 under `~/.config/agent-box/projects/`, one per project path; the
repository does not change. Moving the project leaves its settings behind. All
worktrees of a repository share the main checkout's settings; other clones have
their own. The current directory selects the settings, even with `--workspace`; an inherited
`GIT_DIR` or `GIT_WORK_TREE` does not.

This layer accepts everything a project file may, except `tracker`, plus:

- `agents.default`, and `remote_control` and `bypass_permissions` for Claude, Codex
  and Antigravity;
- `agents.host_env`, `agents.proxy.enabled` and `agents.proxy.no_proxy`;
- `box.network.mode`, `box.network.host_ports`, ports published on any address,
  `box.audio`, `box.links` and `box.env`;
- everything under `credentials`;
- `tracker.enabled` and `workflow.enabled` (the binding stays in `.agent-box.json`
  and the account in the global file). Enabling one installs its skills in the
  shared homes; disabling it for one project keeps them for the others;
- `host.personal_browser` settings, including
  [auto connect](integrations/browser.md#connect-without-confirmation), and
  `host.notifications.enabled=false` to silence a project (notifications must be set
  up and enabled globally).

Named entries such as `box.env.set` merge with global ones; set an inherited
variable to an empty string to cancel it.

Tokens, the proxy address and login, external API connections, the delegation
grant, final reviewer, balancing and reserve, text retention, usage, status lines,
Herdr, skill links and other settings written to shared files stay global.

Only you can change this layer, in a host terminal outside agent sessions. Agents
can read it with `config describe` (`personal_allowed` marks fields, secrets
redacted). Changes apply to new launches; box settings such as network or
credentials need `agent-box stop` and a relaunch.

**Switching projects from a session.** A session keeps its settings. Opening
another project from a host session, when either project has personal settings,
reads your saved settings as a new terminal would and keeps only the flags you
gave the session; variables, proxy and k3s login set by the first project are
removed (`KUBECONFIG`, `AGENT_BOX_WORKFLOW_STATE` and names ending in `PATH`,
`HOME` or `DIR` keep your previous values). A new box for the same project from a
host session takes the project's variables but not the global ones; pass `--env`
or use a new terminal. A project that changes `XDG_CONFIG_HOME` or a `PATH`
without Git changes where agent-box commands look for settings and programs. In a
box, personal settings apply only to the project it was started for, and
everything in that box, including launches from other repositories joining through
`--workspace`, shares its network, variables and credentials. Sessions keep only
the names of the variables you set, which `config describe` lists under
`box.env.forward`.

## Session tracker override

`--tracker URL` selects another Vikunja server and `--project ID` another project
for one session, even in an unbound repository. Both need the tracker enabled. The
token is read by name from `VIKUNJA_TOKEN` in the launching shell and reaches the
session only in its private snapshot:

```bash
export VIKUNJA_TOKEN=...
agent-box --tracker https://tasks.example.org --project 12 codex
```

`--tracker` needs Vikunja selected globally or in the project; `--project` alone
works with any provider. Neither changes a file.

Each launch renders an immutable snapshot of its settings, so a later global apply
or another project cannot change an active session. A box mounts only its own
workspace's snapshots. With tracker and workflow off it holds no tracker or GitHub
account. See [external APIs](integrations/external-providers.md) for which keys
reach the snapshot.

## Set up a project with an agent

Ask your agent "set up agent-box here". Saving in `agent-box config` installs the
[`ab-setup` skill](integrations/skills.md), even without workflow. The agent reads
the repository and settings, recommends values and previews changes for your
approval, including tracker binding and workflow instructions when enabled. It
changes settings only through checked commands:

```text
agent-box config describe [PATH]    # settings as JSON, secrets redacted
agent-box config set --project [--dry-run] PATH=JSON... [--reset PATH]...
agent-box config set --global [--dry-run] PATH=JSON... [--reset PATH]...
agent-box config proposal [apply | discard]
```

For external APIs, `config describe agents.external_apis[.NAME[.models[.ID]]]`
shows each level. Keep dots in model IDs. Describe an exact path such as
`agents.external_apis.NAME.codex.default_model` to see choices. For
[personal settings](#personal-project-settings) the agent gives you
the `config set --personal` command to run yourself.

Project changes are validated as a whole and saved with a diff. An agent never
writes global settings: `config set --global` records a proposal in the checkout's
`.git/agent-box/`. `<unknown>` means the saved value is hidden or the session
already sees the proposed value. Run
`agent-box config proposal apply` on the host; it rechecks, shows the changes and
applies only after you answer yes. Credentials, tokens, API keys, environment,
installation settings, tracker connections, proxy settings, external API switches,
URLs and native Codex options, Usage layout and shell commands are never proposed:
use `agent-box config`.

## Networking

**Workspace box → Network** groups publications, host services and network mode,
see [workspace networking](networking.md). Model and quota probes and managed
roles use the session's proxy and CA variables, including those from `box.env.set`
and `AGENT_BOX_ENV_*`. Relative CA paths resolve from the calling directory.
The configured agent proxy wins for HTTP(S) and bypass.
