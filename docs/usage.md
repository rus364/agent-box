# Using agent-box

## Starting agents

```bash
agent-box                                  # the default agent
agent-box claude -p "summarize this repository"
agent-box codex exec "inspect this repository"
agent-box mcode login --region global --no-browser
agent-box mcode exec --output-format json "inspect this repository"
agent-box mcode --profile work --continue
agent-box agy
agent-box freehand                         # requires the freehand image group
agent-box shell                            # a shell in this project's box
agent-box doctor                           # check the box and its integrations
```

A bare `agent-box` starts Claude. Choose Claude Code, Codex CLI, MiniMax Code,
Antigravity CLI or Freehand under **Agents → Default agent** in `agent-box config` (`agents.default`, global).
An explicit `claude`, `codex`, `mcode`, `agy` or `freehand` always wins. The default agent
receives only options: a prompt needs the agent named, and a word that is not
a command is refused rather than sent as a prompt.

Run `agent-box version` (or `--version`, `-v`, `-V`) to print the installed package version without
building an image or starting an agent. A workspace bundle without package
metadata prints `unknown`.

Everything after the agent name reaches the agent unchanged. For example,
`agent-box codex --version` asks Codex for its version. Use `--` to end
agent-box options early.

Container launches keep the CLI's own permission settings by default. To
explicitly bypass them, enable **Bypass permissions (container)** separately
under **Agents → Claude** or **Agents → Codex**. See
[container permissions](configuration.md#defaults) for the flags and upgrade
path. Native `--host` launches always retain their own permission settings.

### MiniMax Code

See the [integration matrix and verification notes](integrations/minimax.md)
for browser access, status, notifications, recovery and troubleshooting.
Workspace launches, [managed roles](integrations/minimax.md#managed-workflow-roles)
and native scouts support MiniMax Code 0.8.8 or newer. A host update requires no workspace rebuild.

Run `agent-box mcode login --region global --no-browser` and follow the device
verification instructions in your terminal. Keep the link and code private.
Use the same `--profile NAME` for login, prompts and resume. Every new box
mounts private workspace state for the default profile (`~/.minimax`) and every
existing named native profile (`~/.minimax-NAME`) at their host paths, with
only the host's `auth/` directory bind-mounted read-write inside each profile.
Because the path matches the host, MiniMax's credential key matches and the CLI's
own lock coordinates refreshes across host and box without logging either side
out. Host databases, sessions and settings stay separate per workspace; valid
`preferences/mcode-region.json` files are copied at launch when absent or
unchanged from the previous copy. Missing host `auth/` directories are created
with mode `0700` so a login made inside the box is shared too. Creating a new
box with `agent-box mcode --profile NAME` also prepares that profile even if it
does not exist on the host yet. A user-owned symlinked `auth/` directory is
followed when its target passes mount boundary checks; otherwise the host
launch warns and omits that bind.

The launcher passes per-session settings through a separate private directory.
Each box mounts only its own handoffs at `/var/lib/agent-box/launch-env`.
Keep that path free of project mounts. Host tmux sessions use a separate
directory that boxes cannot mount. Keep private directories in place. A
symbolic link to another profile blocks operations that need that directory.

Boxes created before automatic login forwarding lack these mounts. Stop them
with `agent-box stop` and relaunch to recreate them.
All processes in a box can read its forwarded logins.

For a shared account, explicitly mount a dedicated directory on a filesystem
that supports hard links and select it on each launch. Include the mount
when creating the box. An explicit data directory overrides profile selection.
Use the same database on the host and in a box **in turn**. MiniMax Code
0.8 checks ownership by process ID. A process in another PID namespace
can mistake an active turn for an abandoned one and cancel it. Agent-box
refuses that second launch until the first group exits. You can run
several sessions on one host or in one box, or use separate data directories
to work in both modes at once. Direct `mcode` launches outside agent-box
do not participate in this check.
The guard follows the directory selected by the CLI, including an
`app-server --data-dir` override. For an SSH server use
`agent-box mcode app-server --foreground --stdio` or supply `--listen`.
Agent-box refuses to start or restart a background daemon because it
would outlive the lock. Status, stop and version commands remain available.

For `MINIMAX_DATA_DIR` and its alias `MAVIS_DATA_DIR`, a launch flag takes
priority over an `AGENT_BOX_ENV_*` override, then saved assignments, then
inherited values. At equal priority, `MINIMAX_DATA_DIR` wins.
Relative paths are anchored at the launch directory so a nested
`agent-box --host mcode` keeps the selected account after changing directories.

```bash
agent-box --mount /path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode
agent-box --mount /path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode --continue
```

On the host, `agent-box --host mcode` uses your installed CLI and its native
account. From `agent-box shell`, the same command uses the current box's CLI
and workspace profiles. A nested `agent-box --host mcode` keeps its parent
profile unless you select another with `--profile`. An explicitly supplied
data directory still takes precedence. Use `--env MCODE_PROVIDER_API_KEY` to forward an
exported key by name. To use a [named connection](integrations/external-providers.md#launch)
in a disposable profile, run `agent-box ext NAME mcode`. The native
`mcode provider add` command can persist a literal key in the selected profile
even when you supply it through `--api-key-env NAME`.

### Antigravity CLI

See the [capability matrix and orchestration guide](integrations/antigravity.md)
for provider-specific behavior and verification limits.

```bash
agent-box agy login --no-browser
agent-box --links agy login
agent-box agy login --status
agent-box agy conversations list
agent-box agy --conversation ID
agent-box agy --output-format json --print "inspect this repository"
```

Follow the sign-in instructions printed by the CLI. For browser login with
a loopback callback, use `--links` before `agy` to opt in to the
[web-link integration](integrations/links.md#local-workstation).
On a bare host, `agent-box --host agy` uses the installed CLI and its native
account. From a managed box, that command uses the bundled CLI and the same
workspace account as `agent-box agy`.

To resume a conversation, use its ID from `conversations list`. Run both
commands from the original worktree and account, with `--host` before `agy`
for a host conversation.

Every new box mounts this workspace's private Antigravity state at
`~/.gemini`. The directory contains settings and conversations under
`antigravity-cli/` and `config/`, including the file-backed token at
`antigravity-cli/antigravity-oauth-token`. This state survives
`agent-box stop` and is scoped to the workspace and agent-box state profile.
At each host launch, agent-box reads the host token file or the Secret Service
keyring (`service=gemini`, `username=antigravity`) with a 2-second timeout.
It checks `Locked` via `busctl` before calling `secret-tool`, so a missing,
locked or slow keyring never prompts to unlock or delays launch noticeably.
The token is written atomically with mode `0600` only when the box file is
absent, still matches the last synced copy, or holds an older refresh for the
same account. A login made inside the box or a different account chosen there
is never overwritten. Keep all sessions sharing the box within the same trust
boundary because every process in the box can read that mount. Boxes created
before automatic login forwarding lack this mount; save active sessions, run
`agent-box stop`, and relaunch.

Under **Agents → Antigravity CLI**, the container bypass setting adds
`--dangerously-skip-permissions` only when enabled. To grant routine workflow
and tracker operations while keeping Antigravity’s normal approval flow,
enable the separate workflow permissions setting. Antigravity also accepts
its native `--settings`, `--mode` and `--sandbox` options.

Interactive and resume sessions can detach. Print, JSON and ACP protocol
commands run directly with separate stdout and stderr. Give `-p`, `--print`
or `--prompt` its prompt immediately, as in `-p 'inspect this repository'`.
Use `agent-box update` and restart the box to refresh the bundled CLI.

For managed Antigravity workers, scouts, reviewers and Plan sync, see
[workflow billing and prerequisites](integrations/workflow.md#managed-antigravity-roles).

### Freehand

Enable **Workspace box → Image tools → Freehand CLI** (`box.tools.freehand`)
in `agent-box config` before starting a new box. The group is off by default.
If the project already has a running box without the tool or its state,
save active sessions and run `agent-box stop` first.

```bash
agent-box freehand
agent-box freehand -p "summarize the tests" --json
agent-box freehand sessions
agent-box freehand skills
agent-box freehand status
agent-box freehand stats
agent-box freehand -c
agent-box freehand --resume SESSION_ID
```

Use `agent-box freehand login` for ChatGPT sign-in. To use a named API key,
see [Freehand on external providers](integrations/external-providers.md#launch).
Resume a named conversation with the same `ext NAME freehand` prefix.

**Integrations.** Run `agent-box config apply` on the host after enabling
the image group or creating a host profile. Both modes use the same
`~/.freehand/config.json`. Freehand 0.1.6 reads hooks and MCP servers only
from this file. Agent-box preserves your settings, servers and trust choices.

- Freehand has its own [skills directory](integrations/skills.md) at
  `~/.freehand/skills`. Host `agent-box config apply` installs `ab-setup` there
  from saved settings when `~/.freehand` exists or the Freehand image group is enabled.
  Trust the repository in Freehand to load project `AGENTS.md` and project
  skills. Check discovery with `agent-box freehand skills`.
- With the [isolated browser](integrations/browser.md) enabled globally,
  ask Freehand to run `freehand mcp tools agent_box_browser` in the session
  and use the browser to visit a test page.
- Enable [Telegram](integrations/telegram.md) for turn outcomes. Opt into
  session control separately for terminal pictures and text in an idle tmux pane.
- Use Ctrl+V for [PNG paste](integrations/clipboard.md). Check `status` and
  `stats` for native account and usage information. The TUI shows context use.

Interactive sessions can detach. Print, JSON, ACP and management commands
run directly. Use `-p -` to read a task from stdin. After a process exits or
a box stops, return to the same directory and use `-c` for the latest
conversation or `--resume SESSION_ID` for a specific one.

Freehand shares [the host account](security.md#what-a-box-can-reach) at
`~/.freehand`. Starting a box with Freehand grants that access except for
help and version requests. To start with a shell, use
`agent-box --freehand-state shell`, then `agent-box --host freehand` inside
the shell. The latter runs in that box. A running box cannot gain the mount.
Save active sessions and run `agent-box stop` before switching a Freehand
box to another agent.
For a new CLI version, follow the [image refresh instructions](image.md#building-and-refreshing).

## The workspace box

The first command in a project creates its box from the current settings and
flags. Later `claude`, `codex`, `mcode`, `agy`, `freehand`, `shell` (including `shell -c ...`) and
`doctor` commands for the same workspace join that box with `podman exec`,
without repeating its creation flags. The box keeps its image, mounts,
devices, k3s cluster and shared access choices; each new process uses its own
workflow and session settings. A different workspace gets a different box.
When no workload remains — no session, background daemon or nested
container — the box exits and Podman removes it.

A new session can join the running workspace with its existing mounts and
localhost publications. Matching explicit options join the same box.
An option that requests a different access mode or port names the conflict.
Use matching options, or end the box and relaunch to change its policy.
Temporary host networking, host-service forwards and non-loopback
publications still need matching authorization. Changes to the saved settings
apply to the next box.

```bash
agent-box stop                  # end the box and every session in it, and stop its k3s cluster
agent-box stop --cluster-data   # also delete the k3s cluster's data
agent-box stop --podman-data    # also delete nested Podman data that box.podman.persistent_data keeps
```

Each project keeps things on the host beyond its box: a k3s cluster, nested
Podman data and agent-box's state directories, all under a workspace id that
is a hash of the project directory. `agent-box workspaces` lists them with
the directory each belongs to, so moving or deleting a project directory does
not leave them behind unseen:

```bash
agent-box workspaces                  # ID, box, nested Podman data, k3s cluster, directory
agent-box workspaces rm PATH|ID...    # delete everything agent-box keeps for these workspaces
agent-box workspaces prune            # the same for every workspace whose directory is gone
```

Both deletions show what they will remove and ask first; `--yes` skips the
question and is required without a terminal. A directory shown as
`(unknown)` was never recorded, because the workspace has not had a box or
host session since agent-box started recording it; `prune` leaves those
alone, and `rm ID` removes one. Host-only workspaces can be removed without
Podman. If box or cluster state exists, both commands require Podman to
verify shutdown before deleting workspace files.

How the workspace root is chosen and what the box can reach is described in
[Workspace and security model](security.md).

## Networking

Publish workspace services with `--publish 8080:3000`, reach selected host
services with `--host-port 5432:15432`, or explicitly share the host network
with `--network=host`. See [workspace networking](networking.md) for direction,
loopback defaults, k3s, nested containers and running-session rules.

## Session options

Options before the agent change one launch and are never saved;
`agent-box --help` lists them all. Workflow, tracker and access options apply
over the global and project configuration and travel in the session snapshot,
so nested launches inside the session inherit them; `agent-box config show`
inside the session names them.

In interactive Claude Code, Codex, MiniMax Code, Antigravity CLI and Freehand container sessions, press Ctrl+V at
the prompt to paste a PNG image. The built-in bridge also works with
`--no-tmux`. See [clipboard images](integrations/clipboard.md) for host
dependencies and limits.

```bash
agent-box --reviewer claude:opus:high --review always codex
agent-box --worker codex:gpt-5.5:high --no-push claude
agent-box --reviewer agy:claude-sonnet-5-5:low codex
agent-box --host --no-tmux codex exec "run the tests"
```

| Group | Options |
| --- | --- |
| Launch | `--host`, `--workspace PATH`, `--mount PATH[:ro]`, `--env NAME[=VALUE]`, `--no-tmux`, `--no-kvm`, `--freehand-state` |
| Workflow | `--worker SPEC`, `--reviewer SPEC`, `--scout SPEC`, `--sync SPEC`, `--[no-]tiers`, `--review off\|auto\|always`, `--rounds N`, `--merge github\|local`, `--[no-]push`, `--no-workflow` |
| Tracker | `--tracker URL`, `--project ID` ([details](configuration.md#session-tracker-override)) |
| Access | `--[no-]gh-token`, `--[no-]gh-config`, `--[no-]glab-config`, `--[no-]git-config`, `--[no-]registries`, `--[no-]kubeconfigs`, `--[no-]cloud-profiles`, `--[no-]k3s`, `--[no-]links`, `--[no-]api-keys`, `--no-browser`, `--[no-]remote-control`, `--[no-]notify` |

`SPEC` is `PROVIDER[@API]:MODEL[:EFFORT]`, for example `codex:gpt-5.5:high`
or `agy@lab:gemini-test:low`. `--worker`, `--reviewer`, `--scout` and
`--sync` pin that model outright: the role's candidate lists and task tiers
choose no other. `--[no-]tiers` decides whether a task's tier selects the
worker, sync and reviewer lists. Workflow options need the workflow
enabled in `agent-box config`. Options that only a container can honour
(mounts, KVM, credential forwarding) are refused with `--host` rather than
ignored.

The Antigravity reviewer example uses managed execution. Choose a model and
its effort: agent-box groups the levels your account's `agy models` lists
under one model. A session pin uses the plain model ID and chosen effort, as
in the example; an ID that already includes its level still works with
`default`. Without a readable catalog, manual IDs offer every level. For local
review, a coordinator running `agy` needs a reviewer from the configured
candidate list or a session pin. See
[workflow roles and native orchestration](integrations/antigravity.md#orchestration-in-antigravity).

To select a model for only one worker or scout, use
`agent-box workflow delegate TASK --role worker --brief FILE --model codex:gpt-6.1-sol:high`.
It accepts the same `SPEC`, overrides session pins for that call and runs
without changing configuration. When this session's installed subagent
profile runs exactly that model and effort, it returns a native handoff for
that profile; otherwise it runs managed; see [workflow routing](integrations/workflow.md#models-and-routing).

## Detach and reattach

Interactive `claude`, `codex`, `mcode`, `agy`, `freehand` and `shell` sessions run under tmux inside the
box, so closing the terminal detaches instead of killing the session. Detach on
purpose with `Ctrl-\ d` and come back with:

```bash
agent-box attach                 # the only session; with several, lists them to name one
agent-box attach mcode-a1b2c3d4e5f6    # a named session
```

The [clipboard image bridge](integrations/clipboard.md) works automatically
when attaching to an agent session from a host terminal. Previously
pasted images stay in the box across detach, until that container is removed.

A detached session keeps its box alive and can continue sending configured
[Telegram notices](integrations/telegram.md#notifications) until the session
closes. [Telegram session control](integrations/telegram.md#session-control)
has a separate opt-in for interactive tmux launches. Only real terminals are
wrapped. Pipes, redirects and CI write straight to stdout. In the box, a batch command
such as `claude -p` started from a terminal is wrapped too; pass `--no-tmux`
to get its output directly, as for any one launch. A wrapped session that fails reports only its
exit status, because its pane is destroyed with it; rerun with `--no-tmux` to
read the output.

The mouse wheel scrolls history when tmux handles mouse input. Press `q` to
leave copy mode. Full-screen apps such as Codex can switch to the alternate screen,
handle mouse events and manage their own transcript. In inline mode, Codex's
replay limit controls how much earlier output reaches tmux.

agent-box's private servers use the bundled configuration, independently of your
personal tmux configuration and Codex preferences. It caps scrollback at
1,000,000 lines per pane. Memory use grows as each pane accumulates history.
tmux reads the configuration at server startup and sets each pane's limit at
creation.
The bundled configuration also forwards modified keys such as Ctrl+Enter to
programs that request them, so Claude Code can send queued messages
immediately. An outer tmux with extended keys disabled can still turn
Ctrl+Enter into Enter before it reaches agent-box.
A running box uses the runtime bundle from its initial launch. To pick up an
updated limit or key setting, end its sessions with `agent-box stop`, then launch again.

## Extra mounts

The workspace root is the only project path mounted automatically. A box opened
from a linked worktree also gets the repository's common Git directory. A
managed task worktree without its own `.agent-box.json` also gets the main
checkout's file, read-only. Add other paths with `--mount`:

```bash
agent-box --mount ~/code claude
agent-box --mount /mnt/data/specs:ro --mount /srv/generated codex
```

Mounts keep their host absolute paths inside the container and are read-write
unless you append `:ro`.

Containers keep their own `/tmp`; it is not automatically shared with the
host or sidecars. Explicit mounts also reach the session's browser, preserving
their access mode. They do not propagate to the k3s sidecar or its pods.

## HTTP proxy for agent CLIs

In `agent-box config`, open **Agents → HTTP proxy**. Set an `http://host:port`
endpoint that supports CONNECT, enter optional Basic credentials separately,
then enable the setting. Use **Bypass proxy for** to list hosts that should
remain directly reachable. The default list covers localhost and loopback.

The setting applies to new Claude, Codex, MiniMax, Antigravity and Freehand processes in
workspace boxes and with `--host`. Managed workflow launches, built-in model
discovery and live subscription quota checks also use it. Both cases of `HTTP_PROXY`,
`HTTPS_PROXY`, and `NO_PROXY` are set for the launch and take precedence over
external API model and endpoint environment overrides. Use a proxy address
reachable from both modes.
From `agent-box shell`, use `agent-box --host claude`, `agent-box --host codex`
`agent-box --host mcode` or `agent-box --host agy` to launch in the current workspace.
See the mount requirements for [MiniMax](#minimax-code) and [Antigravity](#antigravity-cli). These commands and managed
`agent-box workflow` launches read a private file that the workspace clears
on shutdown. Starting another box from that shell requires nested Podman.
To proxy other shell commands, set the standard proxy variables in the caller
and pass their names with `--env NAME`.
Protocols and tools that ignore these variables can still connect directly.
Desktop browser traffic and host image pulls use their own settings.
For managed launches with proxy credentials, failure artifacts retain error
metadata and omit raw CLI streams that could contain the credentials.

## Extra environment variables

```bash
agent-box --env DATABASE_URL=postgres://localhost/dev codex
agent-box --env MY_TOKEN claude
```

`--env NAME=VALUE` sets a variable. Use `--env NAME` for secrets to forward the
value from your shell without putting it on the command line. Both forms are
repeatable and win over the environment lists stored in `agent-box config`.
Podman receives `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`
by name even when you assign their values explicitly.

With transport forwarding enabled, workspace launches receive both cases
of `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, plus `SSL_CERT_FILE`
and `NODE_EXTRA_CA_CERTS`. New boxes keep the creator's proxy settings out
of the container defaults. Stop and relaunch an older box to clear those
defaults. Direct and detachable launches use the current values.

Enabling `agents.host_env.api_keys` for Claude and Codex leaves Anthropic
credentials out of MiniMax and Antigravity launches. Use `--env NAME`
or the saved forwarding list to explicitly share a variable. Processes
running in the same workspace box still share one trust boundary.
Antigravity launched from inside a managed workspace box also requires explicit
forwarding of an inherited `GEMINI_API_KEY`. Host Antigravity uses its ordinary
environment.

The same request works as a shell prefix:

```bash
AGENT_BOX_ENV_DATABASE_URL=postgres://localhost/dev agent-box codex
```

A bare `DATABASE_URL=... agent-box codex` does not reach the box: inside the
launcher a prefixed variable is indistinguishable from the hundreds inherited
from your login profile, and honouring them would hand the container your
whole host environment.

## Host mode

```bash
agent-box --host              # the default agent
agent-box --host claude
agent-box --host agy          # use the installed Antigravity CLI and host account
agent-box --host freehand     # use the installed Freehand CLI and shared account
agent-box --host attach       # return to a host session in this project
agent-box --host stop         # end this project's agent-box host sessions
```

`--host` runs the installed CLI directly, with your normal host environment
and credentials. Tracker commands, workflow and model routing are shared with
container mode. The optional [agent browser](integrations/browser.md) requires
local Podman and runs in a separate container; disabled host browsing needs no
Podman. The [k3s cluster](integrations/k3s.md) uses the same enabled setting and managed
kubeconfig in both modes; host use requires local rootless Podman and kubectl.

For Freehand, install the CLI on the host with `uv tool install freehand-ai`.
**Freehand has no sandbox.** Its host commands run with your permissions.
The launcher sets `FREEHAND_HOME` to the passwd home’s `.freehand` directory
in both modes, overriding inherited values and `--env` assignments. The
workspace image group has no effect on the installed host CLI.

Direct sessions use Linux process handles through Python or libc. If the host
cannot open or signal a handle, `--host stop` keeps the session registered.
End that session and retry `agent-box --host stop` to finish cleanup.

Inside a managed workspace, `--host` uses that box's cluster policy. In an
ordinary Podman container, the installed CLI starts without a managed cluster
and says so; an explicit `--k3s` is refused there.

Run Claude Code, Codex, MiniMax Code or Antigravity CLI in a Herdr Desktop terminal for automatic live status
and conversation recovery in either mode. See [Herdr Desktop](integrations/herdr.md).

Host clipboard input stays native to each CLI; the automatic image bridge
serves interactive agent terminals in the box.

Interactive host sessions run under your installed `tmux` and `bash` on private
tmux servers for each project. They use the same bundled limit of 1,000,000
lines per pane as box sessions. To adopt an updated limit, end the project's
host sessions with `agent-box --host stop` and relaunch to start a new server.

Host sessions survive a closed terminal. Detach with `Ctrl-\ d` and return with
`agent-box --host attach [SESSION]`. Without tmux the CLI starts directly with
a short notice; agent-box never installs tmux. `--no-tmux`, pipes, redirects
and non-interactive commands such as `claude -p` also start directly.

| Area | In host mode |
| --- | --- |
| CLI, tools and authentication | You install and authenticate them; normal host file and network access applies. |
| CLI permissions | The CLI uses its settings and your arguments. Fresh local Codex sessions in a bound checkout also get two writable [workflow handoff directories](integrations/workflow.md#delegation-approvals). |
| Tracker, workflow, project settings | The same policy, through a per-session configuration snapshot. |
| Environment, Git and `gh` | Inherited from your shell plus explicit `--env`; the container credential switches do not restrict host access. |
| Skills and integrations | Applied by configuration commands and automatically on the first host launch after a package update. |
| Workspace image, extra mounts, `shell`, `doctor` | Container only. |
| k3s | Shared project cluster and kubeconfig; inherit the active project choice. |
| Isolated browser | Separate managed container in both modes; opt-in and local Podman required. |

The host notification service keeps a detached session's event route until the
session ends. Direct processes can send notices while their launcher is alive.
See [Telegram notifications](integrations/telegram.md#notifications) for setup and launch overrides.

## Usage limits and the status line

```bash
agent-box usage                  # advance terminal rotation
agent-box usage --panel          # advance widget rotation
agent-box usage all              # expand all enabled indicators
agent-box usage claude
agent-box usage all --no-cache   # ask enabled providers
agent-box usage codex --json
MINIMAX_PROFILE=work agent-box usage mcode --json --no-cache
agent-box usage agy --json
```

```text
97/88 · 4h51m/5d23h │ 83/61 · 3h24m/4d11h
```

The compact terminal and panel displays default to burnt orange for Claude,
OpenAI green for Codex, raspberry pink for MiniMax, Gemini violet for
Antigravity's Gemini pool and Anthropic orange for its shared Claude/GPT
third-party pool. Each enabled Antigravity pool keeps its slot and color
when quota is unavailable. Open **Usage** and select an indicator
to choose a palette color or enter a hex value such as `#247A91`. **Default**
restores the built-in color, which is magenta for named scripts. Colored
values omit labels even when indicators share a color. Single-provider output
is plain. Set `NO_COLOR=1` to turn off color and show pool and script labels.
JSON identifies the pools in each window's `models` field.

All usage collection starts disabled. Enable each built-in indicator,
including either Antigravity pool, directly from **Usage**. `usage all --json`
and `usage all --no-cache` collect enabled built-in providers in provider
snapshot format. `--no-cache` requests live usage. The explicit commands
`usage claude`, `usage codex`, `usage mcode` and `usage agy` query the chosen
provider regardless of its display setting. If a lookup fails, these commands
print the reason to stderr and keep any usable limits on stdout. With
`--json`, check the snapshot's `error` field. Claude tokens are renewed on
demand, after expiry or HTTP 401 and at most once per call.

MiniMax usage reads the selected profile's unexpired file login. On the host
it uses the native account. For a workspace account, run the same command
inside `agent-box shell`. Set `MINIMAX_PROFILE` for a named
profile or `MINIMAX_DATA_DIR` for a custom directory. No extra mount is
added. The command requests five-hour and weekly plan limits from the
login region. An unlimited window shows ∞. The cache is separate for each
login. The next lookup after either quota reset requests new limits even
when the cache is recent. If only one returned window has reset, the other
still counts toward the workflow reserve. If the request fails, JSON marks cached limits
as stale and the display hides expired windows.
When a valid file login expires, `usage mcode` and enabled MiniMax reads
from `usage all` or `usage --panel` ask `mcode provider list --json` to
renew it once. MiniMax Code owns the credential update. Status-line redraws
and workflow reserve checks never start MiniMax Code. If your login is missing
or revoked, run `mcode login` in the same profile. Check `fresh` and `error`
in JSON.

Antigravity usage reads the native Google OAuth subscription through
`agy usage --json`. Run it in a box for that workspace’s
account. Live usage and its login checks use the same agent proxy settings
as a regular launch, including a workspace shell’s proxy handoff.
Plain and JSON output identify Gemini and third-party pools when
returned. Gemini API-key billing has no subscription quota. In a managed
workspace box, both billing detection and quota probes use `GEMINI_API_KEY`
only with an explicit environment grant.

Both pools share one quota lookup. With a file-backed login, the cache is
specific to the profile and token files. Explicit usage commands can reuse
that result for 60 seconds by default. With a system credential store,
agent-box checks the Google OAuth account before and after each successful
lookup and saves an account fingerprint with the quota. Only status-line
redraws may display that account's cached limits without checking the login.
After an account switch, the previous limits can remain visible until the
next lookup detects the change.

Enabling either pool lets the [status line](#status-line) refresh both
through `agy usage --json` in the background. Once signed in, you can see
limits in Claude Code without opening an Antigravity session first. When
Antigravity supplies quota for its own pane, the redraw uses it directly.
That quota stays out of the shared cache because a pane can outlive a login
change.

### Panel widgets and rotation

Bare `agent-box usage` and `agent-box usage --panel` each advance every
rotation group by one member on every call, including cache hits. Standalone
one-line indicators appear on every call. Each multi-value script rotates
independently. Waiting IDs keep their turns across refreshes, and new IDs
join them in command output order. The terminal and panel have separate
cursors in the private login runtime directory. Processes without a login
runtime directory use private state in their shared-memory namespace.
`agent-box usage all` and status-line redraws expand every group in display
order without advancing either cursor.

Use `agent-box usage --panel` as both the refresh and click command.

For a widget that supports Qt Quick Text AutoText, map the fields in this
generic example to the widget's refresh, click and output settings.

```yaml
refresh:
  interval_seconds: 60
  command: agent-box usage --panel
click:
  command: agent-box usage --panel
text_format: AutoText
```

Use the command's stdout as the widget text. Panel output supplies escaped Qt
rich text with explicit foreground colors. With `NO_COLOR=1`, it supplies
plain text and replaces markup delimiters with visible lookalikes. Provider
diagnostics go to stderr while other blocks stay visible. The launcher needs
`agent-box` and any enabled native CLI and interpreter on its PATH. Allow at
least 15 seconds for MiniMax renewal and its quota request, and allow time for
other enabled sources. Check stderr or run `agent-box usage mcode --json --no-cache`
in the launcher's environment to diagnose a missing MiniMax quota.

### Named script indicators

Open **Usage** and choose **Add indicator**. For example, add **Builds** with
`printf '%s\n' '12 builds'` and **Reports** with `printf '%s\n' '8 reports'`.
Choose **One line** for each and enable them when ready. To rotate them
together, choose **Add rotation group**, name it **Team quota**, mark both
members with Space and press Enter. You can mix one-line scripts and built-in
indicators. To add another standalone indicator, open the group and choose
**Add member**.

Use the Left and Right arrow keys in **Usage** or an open group to move
enabled indicators, groups or group members earlier or later. Disabling an
indicator preserves its position. Choose **Standalone** in a member's rotation
settings to move it out of the group, or open a group and confirm
**Dissolve group** to put all its members back in the display order. Save from
the main menu.

You can configure up to nine named scripts in any mix of output modes. Each
command runs with the permissions and environment of the process drawing the
usage display. The editor shows tabs as ⇥. Use trusted commands, pass secrets
through environment variables and keep them out of stdout. Enabled scripts
may run concurrently, with a five-second timeout and an 8 KiB stdout limit per
command. Display text is stripped of nonprintable characters and limited to
40 characters.

In both output modes, agent-box caches successes and failures for 60 seconds.
When the cache is missing or expired, a status-line redraw queues the script
in the background. While a refresh runs or after it fails, the display keeps
the last successful output. Each value gets a `~` prefix at 10 minutes and
disappears one hour after the last success. Repeated failures do not extend
that hour. A changed command or output mode starts with a dash until it
produces a result. Bare `agent-box usage` and `agent-box usage --panel`
report failures on stderr even when a value remains visible.

#### Multiple values from one script

**One line** displays the first nonempty line. Choose **Multiple values** to
give the script its own rotating block; a grouped script leaves its group and
becomes **Standalone**. Print
`agent-box-usage-v1` on its own line, followed by a JSON array.

```text
agent-box-usage-v1
[{"id":"builds","text":"12 left"},{"id":"reports","text":"8 left","color":"green"}]
```

Use a stable `id` with 1–32 lowercase ASCII letters, digits, hyphens or
underscores, starting with a letter or digit. Use `minimax` for a scripted
MiniMax quota. Agent-box skips that entry while built-in MiniMax usage is
enabled. The first usable entry for each ID wins. Each script accepts the
first nine usable entries and ignores later entries. Optional row colors are
`magenta`, `green`, `red`, `indigo`, `orange`, `cyan`, `olive`, `slate` and
`amber`. The first usable entry to request a color keeps it. Agent-box reuses
assigned colors by ID when a request is missing, unknown or repeated, then
fills gaps in palette order.
The cache remembers up to nine IDs across failures and missing rows, with
current IDs taking priority. Plain output includes the row IDs. The
indicator's own color applies to one-line output and the unavailable
placeholder.

Display preferences live in the top-level `usage` object in global format 4.
Agent-box refuses all earlier global formats. Move the old `config.json` out
of its active path and keep it as a private backup. Run `agent-box config`
to recreate your global settings, including the display under **Usage**.
Changing the version number alone leaves the old format intact. Claude's
native status-line activation uses `agents.claude.statusline.enabled`.
Stop and relaunch existing sessions to pick up the updated runtime and layout.

### Status line

`agent-box statusline` renders the workspace, Git state, context usage and
provider limits in one line for Claude Code. It is on by default, but
agent-box fills Claude's `statusLine` slot in `~/.claude/settings.json` only
when that slot is empty, and removes only its own command when you switch it
off. Since Claude sessions outside agent-box read the same file, the line
appears there too. Antigravity can use the same renderer when
`agents.agy.statusline` is enabled and its native slot is available. The native
footer stays enabled. The version of Antigravity and its terminal layout
determine where its custom command appears. Antigravity's `/statusline`
toggle controls visibility.

A redraw shows the prompt and available native quota immediately. Claude's
native limits update its cache in the background. When the line uses cached
limits, it keeps each window visible while a refresh runs or fails. A `~`
prefix marks observations at least 10 minutes old. A window shows a dash
when it resets or when no value is available. After a MiniMax access token
expires, the line shows cached limits until an explicit command renews it.
[Named scripts](#named-script-indicators) have a one-hour limit.
These display rules leave workflow reserve checks unchanged.

Redraws queue independent background refreshes for enabled indicators and
share any refresh already in progress. By default, Claude, Codex and MiniMax
are due after 60 seconds. Antigravity is due after five minutes. A missing
cache or a window reset can trigger an earlier lookup. After a failed lookup,
the next redraw can retry after 15 seconds for Claude, Codex and MiniMax,
or 60 seconds for Antigravity. Scripts cache failures for 60 seconds.

Redraws never wait for a provider CLI or script. Agent-box never renews
credentials from a status-line read. Explicit usage and panel commands wait
for their results.

`AGENT_BOX_STATUSLINE=0` leaves status-line settings alone while applying.
`agent-box uninstall` removes the agent-box line from Claude. In Antigravity,
uninstall removes the line when it matches a recorded addition.
