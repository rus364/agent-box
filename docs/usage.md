# Using agent-box

## Starting agents

```bash
agent-box                                  # the default agent
agent-box claude -p "summarize this repository"
agent-box codex exec "inspect this repository"
agent-box mcode exec --output-format json "inspect this repository"
agent-box agy
agent-box freehand                         # needs the freehand image group
agent-box shell                            # a shell in this project's box
agent-box doctor                           # check the box and its integrations
agent-box version                          # or --version, -v, -V
```

A bare `agent-box` starts `agents.default` (**Agents → Default agent**, Claude
Code unless changed). The default agent receives only options: to pass a prompt,
name the agent. An unknown word is refused rather than sent as a prompt.

Everything after the agent name reaches the agent unchanged, so
`agent-box codex --version` asks Codex. `--` ends agent-box options early.

Boxes keep each CLI's own permission settings unless you enable
[bypass](configuration.md#defaults). `--host` launches always keep them.

### MiniMax Code

Sign in on the host or in a box:

```bash
agent-box mcode login --region global --no-browser
```

Follow the device verification instructions and keep the link and code private.
Use the same `--profile NAME` for login, prompts and resume. Integrations and
limits are in the [MiniMax Code page](integrations/minimax.md).

Every new box mounts private state for the default profile (`~/.minimax`) and each
named one (`~/.minimax-NAME`) at their host paths. Only the host's `auth/`
directory is shared, read-write, so a token refresh does not sign either side out.
Databases, sessions and settings stay separate per workspace. A missing host
`auth/` is created, so a login made in the box is shared too. An `auth/` symlink
whose target is not mountable is skipped with a warning. Every process in the box
can read the forwarded logins.

On the host, `agent-box --host mcode` uses your installed CLI and account. Inside
`agent-box shell` it uses the box's CLI and profiles; a nested launch keeps the
parent's profile unless you pass `--profile`. `--env MCODE_PROVIDER_API_KEY`
forwards an exported key by name. To use a
[named connection](integrations/external-providers.md#launch), run
`agent-box ext NAME mcode`. The native `mcode provider add` can store a literal
key in the selected profile even with `--api-key-env`.

#### One MiniMax account in both modes

Use the host and box **in turn**, or separate data directories. MiniMax Code 0.8
tracks ownership by process ID, so a process in another namespace can cancel a
running turn; agent-box refuses the second launch until the first exits. Several
sessions on the host, or in one box, are fine. Direct `mcode` runs outside
agent-box are not checked.

To share a dedicated account directory, mount it when the box is created and
select it on every launch. It must be on a filesystem that supports hard links.

```bash
agent-box --mount /path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode
agent-box --mount /path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode --continue
```

An explicit `MINIMAX_DATA_DIR` (or its alias `MAVIS_DATA_DIR`) overrides the
profile. For SSH, use `agent-box mcode app-server --foreground --stdio` or pass
`--listen`. agent-box refuses to start a background daemon because it would
outlive the lock; status, stop and version still work.

### Antigravity CLI

```bash
agent-box agy login --no-browser           # or: agent-box --links agy login
agent-box agy login --status
agent-box agy conversations list
agent-box agy --conversation ID
agent-box agy --output-format json --print "inspect this repository"
```

Follow the printed sign-in instructions. A browser login with a loopback callback
needs [web links](integrations/links.md#local-workstation) (`--links`). To resume,
run `conversations list` and `--conversation` from the original worktree and
account, with `--host` before `agy` for a host conversation.

Every new box mounts this workspace's private state at `~/.gemini`, which holds
settings, conversations and the file-backed token. It survives `agent-box stop`
and belongs to the workspace and state directory. At each host launch agent-box
copies the host token from `~/.gemini/antigravity-cli/antigravity-oauth-token` or
the Secret Service keyring into that state. It never unlocks a locked keyring, and it never replaces a login made in
the box or a different account chosen there. Every process in the box can read
the token.

On a bare host, `agent-box --host agy` uses the installed CLI and its account;
from a box it uses the box's CLI and account.

Interactive and resume sessions can detach. Print, JSON and ACP commands run
directly. Give `-p`, `--print` or `--prompt` its prompt immediately, as in
`-p 'inspect this repository'`. Container bypass and workflow allow rules are
separate settings under **Agents → Antigravity CLI**; `--settings`, `--mode` and
`--sandbox` pass through. Refresh the bundled CLI with `agent-box update` and a
box restart. Workflow roles:
[managed Antigravity roles](integrations/workflow.md#managed-antigravity-roles).

### Freehand

Enable **Workspace box → Image tools → Freehand CLI** (`box.tools.freehand`,
off by default). A running box without it must be stopped first.

```bash
agent-box freehand login                   # ChatGPT sign-in
agent-box freehand
agent-box freehand -p "summarize the tests" --json
agent-box freehand sessions                # also: skills, status, stats
agent-box freehand -c                      # latest conversation in this directory
agent-box freehand --resume SESSION_ID
```

For a named API key see [Freehand on external providers](integrations/external-providers.md#launch).

Host and box share `~/.freehand`, see [what that grants](security.md#freehand-home).
A box started for Freehand gets it, except for help and version requests. To
begin with a shell, run `agent-box --freehand-state shell`, then
`agent-box --host freehand` inside it. A running box cannot gain the mount, and
you must `agent-box stop` before switching a Freehand box to another agent.

After enabling the image group or creating a host profile, run
`agent-box config apply` on the host. It installs the
[skills](integrations/skills.md) into `~/.freehand/skills` and writes hooks and
MCP entries into `~/.freehand/config.json`, keeping your settings and trust
choices. Trust the repository in Freehand to load its `AGENTS.md`. The
[isolated browser](integrations/browser.md), [Telegram](integrations/telegram.md)
and [image paste](integrations/clipboard.md) work with it.

Interactive sessions can detach. Print, JSON, ACP and management commands run
directly; `-p -` reads the task from stdin. Freehand has no sandbox.

## The workspace box

The first command in a project creates its box from the current settings and
flags. Later `claude`, `codex`, `mcode`, `agy`, `freehand`, `shell` and `doctor`
commands for the workspace join it. The box keeps its image, mounts, devices,
k3s cluster and shared access choices; each process has its own workflow and
session settings. A different workspace gets a different box. When nothing runs
in it (no session, daemon or nested container), the box exits and is removed.

A join with matching options works. A launch asking for different access or ports
is refused and names the conflict: use matching options, or stop the box and
relaunch. If the box changes while a launch starts, the launch tries again itself. Changes to saved settings apply to the next box.

```bash
agent-box stop                  # end the box, its sessions and its k3s cluster
agent-box stop --cluster-data   # also delete the k3s cluster's data
agent-box stop --podman-data    # also delete nested Podman data kept by box.podman.persistent_data
```

A project keeps a k3s cluster, nested Podman data and agent-box state on the host,
under a workspace ID derived from its directory. Moving or deleting the directory
does not remove them.

```bash
agent-box workspaces                  # ID, box, nested Podman data, k3s cluster, directory
agent-box workspaces rm PATH|ID...    # delete everything kept for these workspaces
agent-box workspaces prune            # the same for every workspace whose directory is gone
```

Both deletions list what they remove and ask first; `--yes` skips the question and
is required without a terminal. `prune` leaves `(unknown)` directories alone,
which `rm ID` removes. Workspaces with a box or cluster need Podman so shutdown
can be verified.

## Networking

Publish a service with `--publish 8080:3000`, reach a host service with
`--host-port 5432:15432`, or share the host network with `--network=host`. See
[workspace networking](networking.md).

## Session options

Options before the agent change one launch and are never saved; `agent-box --help`
lists them all. Workflow, tracker and access options override global and project
configuration, travel with the session to nested launches, and appear in
`agent-box config show` inside it.

| Group | Options |
| --- | --- |
| Launch | `--host`, `--workspace PATH`, `--mount PATH[:ro]`, `--env NAME[=VALUE]`, `--no-tmux`, `--no-kvm`, `--freehand-state`, `--network`, `--[no-]publish`, `--host-port`, `--no-host-ports` |
| Workflow | `--worker SPEC`, `--reviewer SPEC`, `--scout SPEC`, `--sync SPEC`, `--[no-]tiers`, `--review off\|auto\|always`, `--rounds N`, `--merge github\|local`, `--[no-]push`, `--no-workflow` |
| Tracker | `--tracker URL`, `--project ID` ([details](configuration.md#session-tracker-override)) |
| Access | `--[no-]gh-token`, `--[no-]gh-config`, `--[no-]glab-config`, `--[no-]git-config`, `--[no-]registries`, `--[no-]kubeconfigs`, `--[no-]cloud-profiles`, `--[no-]k3s`, `--[no-]links`, `--[no-]api-keys`, `--[no-]personal-browser`, `--personal-browser-profile`, `--no-browser`, `--[no-]remote-control`, `--[no-]notify` |

`SPEC` is `PROVIDER[@API]:MODEL[:EFFORT]`, for example `codex:gpt-5.5:high` or
`agy@lab:gemini-test:low`. `--worker`, `--reviewer`, `--scout` and `--sync` pin
that model outright: candidate lists and tiers choose no other. `--[no-]tiers`
decides whether a task's tier picks the worker, sync and reviewer lists. Workflow
options need the workflow enabled. Options only a box can honor are refused with
`--host`.

For an `agy` pin, use the model ID and one effort that `agy models` lists for it
(an ID that already names a level also works with `default`). For local review, an
`agy` coordinator needs a configured or pinned reviewer, see
[orchestration](integrations/antigravity.md#orchestration-in-antigravity).

```bash
agent-box --reviewer claude:opus:high --review always codex
agent-box --worker codex:gpt-5.5:high --no-push claude
agent-box --reviewer agy:claude-sonnet-5-5:low codex
agent-box --host --no-tmux codex exec "run the tests"
```

To pick a model for one worker or scout only:

```bash
agent-box workflow delegate TASK --role worker --brief FILE --model codex:gpt-6.1-sol:high
```

It overrides session pins for that call and saves nothing. See
[workflow routing](integrations/workflow.md#models-and-routing).

## Detach and reattach

Interactive agent and `shell` sessions run under tmux in the box. Detach with
`Ctrl-\ d`; closing the terminal also detaches.

```bash
agent-box attach                      # the only session, or lists them
agent-box attach mcode-a1b2c3d4e5f6   # a named session
```

A detached session keeps its box alive and can still send
[Telegram notices](integrations/telegram.md#notifications) and, if opted in, take
[Telegram control](integrations/telegram.md#session-control). Only real terminals
are wrapped: pipes, redirects and CI write to stdout. In a box, a batch command
such as `claude -p` started from a terminal is wrapped too. A wrapped command that fails
reports only its exit status, so rerun with `--no-tmux` to read the output.

The mouse wheel scrolls history when tmux handles the mouse (`q` leaves copy
mode). Full-screen programs such as Codex may handle it themselves. agent-box's
tmux ignores your tmux configuration, keeps up to 1,000,000 lines per pane (which
uses memory), and passes keys such as Ctrl+Enter through; an outer tmux without
extended keys can still turn Ctrl+Enter into Enter.

## Extra mounts

Only the workspace root is mounted automatically. A linked worktree also gets the
repository's common Git directory, and a task worktree without its own
`.agent-box.json` gets the main checkout's file read-only. Add paths with
`--mount`:

```bash
agent-box --mount ~/code claude
agent-box --mount /mnt/data/specs:ro --mount /srv/generated codex
```

Mounts keep their host paths and are read-write unless you append `:ro`. Boxes
have their own `/tmp`. Mounts also reach the session's browser with the same
access, but not the k3s sidecar or its pods.

## HTTP proxy for agent CLIs

In **Agents → HTTP proxy**, set an `http://host:port` endpoint that supports
CONNECT, enter Basic credentials in their own fields if needed, and enable it.
**Bypass proxy for** lists hosts reached directly (by default localhost and
loopback).

It applies to new Claude, Codex, MiniMax, Antigravity and Freehand processes in
boxes and with `--host`, including managed roles, model discovery and quota
checks. It sets both cases of `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`, over any
proxy variables in an external API's `env`, so use an address reachable from both
modes. To proxy other shell commands, export the standard variables and pass
them with `--env NAME`. Programs that ignore them connect directly. The desktop
browser and host image pulls use their own settings. With proxy credentials,
failed managed launches keep no raw CLI output.

## Extra environment variables

```bash
agent-box --env DATABASE_URL=postgres://localhost/dev codex
agent-box --env MY_TOKEN claude
AGENT_BOX_ENV_DATABASE_URL=postgres://localhost/dev agent-box codex
```

Use `--env NAME` for secrets: it forwards your shell's value without putting it on
the command line. `--env` is repeatable and wins over the lists saved in
`agent-box config`. A plain `DATABASE_URL=... agent-box codex` does not reach the
box, which would otherwise receive your whole host environment.

**Provider environment** under **Agents** forwards variables from your shell.
`agents.host_env.transport` (on) passes proxy and CA settings (`HTTP_PROXY`,
`HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` in both cases, `SSL_CERT_FILE`,
`NODE_EXTRA_CA_CERTS`), and Claude, Codex, `shell` and `doctor` also get the
Anthropic endpoint, Bedrock and Vertex settings. `agents.host_env.api_keys` (off)
forwards `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` to Claude, Codex, `shell`
and `doctor`, not to MiniMax or Antigravity: use `--env NAME` to share one with them. Antigravity
launched from inside a box needs `--env GEMINI_API_KEY` again. All processes in a
box share one trust boundary.

## Host mode

```bash
agent-box --host              # the default agent
agent-box --host claude
agent-box --host attach       # return to a host session in this project
agent-box --host stop         # end this project's host sessions
```

`--host` runs the installed CLI with your own environment, credentials, file and
network access.

| Area | In host mode |
| --- | --- |
| CLI, tools, sign-in | Yours. For Freehand, `uv tool install freehand-ai`; its commands run with your permissions and always use `~/.freehand` |
| Permissions | The CLI's own settings and your arguments. Fresh Codex sessions in a bound checkout also get two writable [workflow handoff directories](integrations/workflow.md#delegation-approvals) |
| Tracker, workflow, project settings | The same as in a box |
| Environment, Git, `gh` | Inherited plus `--env`; box credential switches do not restrict you |
| Skills and integrations | Installed by `config apply` and after package updates |
| Image, extra mounts, `shell`, `doctor` | Box only |
| [k3s](integrations/k3s.md) | The same setting and project cluster; needs local rootless Podman and `kubectl`. Inside a box, `--host` uses that box's cluster; in another container the CLI starts without the cluster and says so |
| [Browser](integrations/browser.md) | A separate container; needs Podman only when enabled |
| [Herdr Desktop](integrations/herdr.md) | Status and recovery for Claude, Codex, MiniMax and Antigravity |

Host sessions use your installed `tmux` and `bash` on private servers per project,
with the same history limit. Without tmux the CLI starts directly with a note;
`--no-tmux`, pipes and `claude -p` also start directly. agent-box never installs
tmux. If `--host stop` cannot signal a session, end it and retry.

## Usage limits and the status line

```bash
agent-box usage                      # terminal display; advances the rotation
agent-box usage all                  # every enabled indicator
agent-box usage claude               # or codex, mcode, agy
agent-box usage all --no-cache       # ask providers for live values
agent-box usage codex --json
MINIMAX_PROFILE=work agent-box usage mcode --json --no-cache
```

```text
97/88 · 4h51m/5d23h │ 83/61 · 3h24m/4d11h
```

All collection is off until you enable indicators under **Usage** in
`agent-box config`. A named provider command queries it regardless. Failures go to
stderr and usable limits stay on stdout; with `--json` check `fresh` and `error`.
Claude tokens are renewed on demand only.

Colors default to orange for Claude, green for Codex, pink for MiniMax, violet
for Antigravity Gemini and Anthropic orange for its Claude/GPT pool. Pick another
under **Usage**. `NO_COLOR=1` turns color off and adds labels.

**MiniMax** usage needs a file login and reads the selected profile. For a box
account, run it inside `agent-box shell`. An unlimited window shows ∞. If a valid
login has expired, `usage mcode`, `usage all` and `--panel` ask MiniMax Code to
renew it once. Status lines and workflow checks never start MiniMax Code. If it is
missing or revoked, run `mcode login`.

**Antigravity** usage reads the Google OAuth subscription through `agy usage
--json`; run it in a box for that workspace's account. API-key billing has no
quota, and in a box counts only with `--env GEMINI_API_KEY`. After switching
accounts, a status line can show the old limits until the next lookup.

### Panel widgets and rotation

Bare `agent-box usage` and `agent-box usage --panel` each move every rotation
group on by one member per call, with separate positions. `usage all` and the
status line show every member without moving them. A widget uses the same command
for refresh and click:

```yaml
refresh:
  interval_seconds: 60
  command: agent-box usage --panel
click:
  command: agent-box usage --panel
text_format: AutoText
```

`--panel` prints escaped Qt rich text (plain with `NO_COLOR=1`); diagnostics go to
stderr. The widget needs `agent-box` and the enabled CLIs on its PATH. Allow at
least 15 seconds for a MiniMax renewal.

### Named script indicators

Under **Usage → Add indicator**, name a command such as
`printf '%s\n' '12 builds'`, choose **One line** and enable it. **Add rotation
group** puts indicators in turn (Space marks members, Enter creates); Left and
Right reorder; **Standalone** or **Dissolve group** take members out. Save from the
main menu. The global setting is `usage` in `config.json`.

You can have up to nine scripts. They run with the permissions and environment of
the process drawing the display, so use trusted commands, pass secrets by
environment variable and keep them out of stdout. A script has 5 seconds and 8 KiB
of output; the text is stripped of control characters and cut to 40 characters.
Results, including failures, are cached for 60 seconds and refreshed in the
background. A failed refresh keeps the last value, marked `~` after 10 minutes and
removed an hour after the last success.

#### Multiple values from one script

**Multiple values** gives the script its own rotating block. Print
`agent-box-usage-v1` on its own line, followed by a JSON array:

```text
agent-box-usage-v1
[{"id":"builds","text":"12 left"},{"id":"reports","text":"8 left","color":"green"}]
```

`id` is 1-32 lowercase ASCII letters, digits, `-` or `_`, starting with a letter
or digit; `minimax` is skipped while the built-in MiniMax indicator is on. The
first nine usable entries count, first per ID. Colors: `magenta`, `green`, `red`,
`indigo`, `orange`, `cyan`, `olive`, `slate`, `amber`; a taken or missing color is
assigned for you. A script in a group leaves it on changing output mode.

### Status line

`agent-box statusline` renders the workspace, Git state, context use and provider
limits for Claude Code. It is on by default and fills Claude's `statusLine` slot in
`~/.claude/settings.json` (`agents.claude.statusline.enabled`) only when empty, so it also appears in Claude sessions
outside agent-box. Turning it off removes only agent-box's command. With
`agents.agy.statusline`, Antigravity uses it too when its slot is free; `/statusline`
toggles it there.

A redraw never waits for a provider or script and never renews credentials: it
shows cached limits and refreshes them in the background. `~` marks a value at
least 10 minutes old, a dash means it reset or is unknown.
`AGENT_BOX_STATUSLINE=0` leaves status-line settings alone while applying.
