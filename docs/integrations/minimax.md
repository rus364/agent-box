# MiniMax Code integration matrix

Start with [login, profiles and workspace storage](../usage.md#minimax-code).
Use `agent-box mcode` in a workspace box or `agent-box --host mcode` on the host.
The [workspace image](../image.md#the-workspace-image) pins `@minimax-ai/code@0.8.9`.
Your installer manages the host CLI. Workspace launches, managed roles and
native scouts accept **0.8.8 or newer**. The two installations can use
different versions.
Use the same mode, worktree and profile when returning to a session.

## Settings and cleanup

Run `agent-box config check mcode` in the target environment to check for
conflicting browser names and disabled or malformed hook settings. It also
reports a custom [shared skills](skills.md) directory. MiniMax
limits each hook file to 64 handlers across all groups and 256 KiB. The
check reserves room for all four agent-box events without changing the
file, reading login credentials or launching a browser. In an existing
`hooks.json`, MiniMax requires an explicit `"enabled": true` for events.
Agent-box leaves a disabled file disabled, including when this key is absent.
Review your other commands before enabling them. Agent-box sends root completion
notices with assistant text when available and permission notices for interactive
terminal launches. For a named profile set
`MINIMAX_PROFILE`. An explicit `MINIMAX_DATA_DIR` takes precedence.
In a nested Bash launch, `--profile child` overrides a restored parent
directory. Pass a directory explicitly on the new launch to keep that
override. Every new box mounts private workspace state at each host native
profile path (`~/.minimax`, `~/.minimax-NAME`) with only the host's `auth/`
directory bind-mounted read-write inside it; databases, sessions and settings
stay separate per workspace, while valid `preferences/mcode-region.json`
files sync at launch when absent or unchanged from the last copy.
Both the check and `usage mcode` apply saved `box.env.set` assignments.
Use `AGENT_BOX_ENV_MINIMAX_DATA_DIR` to override a saved directory for one check.
For a workspace profile, run the check inside the corresponding box shell.

Close editors on `hooks.json` and `mcp.json` before starting or closing
integrated sessions. MiniMax reads both files across a profile. Only the
launching process can use its grants. The last participating observer
removes unchanged registrations. Empty files and a lock can remain.
While a shared settings edit is pending, a hidden
`.agent-box-hooks.json.pending` or `.agent-box-mcp.json.pending` link
identifies the registry for cleanup. A login alone leaves neither link.
If two edits race with link cleanup, the latest edit keeps the original
name. Look for the first edit in a hidden `.agent-box-retire-*` directory
beside the link. Background cleanup has no terminal to report the path.
If a whole box stops abruptly, the next integrated launch can reclaim
abandoned entries. Host `config apply`, package refresh and uninstall
check the default and named native profiles and this state directory's
private workspace profiles. For a linked native profile, cleanup checks
pending links and command ownership at the target. Workspace profile
links are skipped. To clean a custom directory, select it in the shell
when running `agent-box config apply`. Concurrent sessions, edited entries
and user settings are preserved. Uninstall reports edited scouts,
recovery directories and moved-scout recovery notes. Purge also checks
for these files in custom accounts under agent-box state, even in a new
shell. Move the reported files outside that state before retrying. Close
sessions using accounts under that state first. Each environment registers the standalone
client with its running Python interpreter. A digest identifies unchanged
commands even after the package changes. Each browser grant and hook
event belongs to the launching process. Your own server commands still
need to resolve in each environment where you use the profile.

Choose an account outside agent-box's rendered credential stores.
Login and session launches reject those locations before creating account
files. This includes writable Git, GitHub CLI and GitLab CLI snapshots
on the host and their mount destinations in the workspace. Ordinary
`agent-box uninstall` removes workspace boxes and shared rendered credential
roots for the tracker, policy, registries, kubeconfigs and cloud, even when
forwarding is off. The Git and CLI snapshots live in workspace state. A new
box reseeds them. Workspace removal, pruning and `agent-box uninstall --purge`
delete them.
Shared credential refresh and ordinary uninstall check for MiniMax accounts
before removing directories, including stale subdirectories and directories
replaced by credential files. Snapshot reseeding also checks for accounts.
Workspace removal and purge can delete an account left in a snapshot. Move
it out before deleting workspace state.
Before first use, a standalone `config.yaml` identifies a MiniMax account
by the top-level setting `minimaxModelSource`, `minimax_api`, or the pair
`defaultModel` and `custom_provider` in block or flow YAML or JSON. A matching
filename or nested key alone does not establish ownership. Keep other
personal files outside disposable stores.
If a client is active or account data survives there, close the client
and move the account to a separate directory before retrying. A copied file named `agents` or
`.agent-box-mcode.lock` alone is still a disposable credential.

Use different data directories for simultaneous host and box sessions.
With the same database, starting a second raw MiniMax 0.8.8 process in
another PID namespace while the first waited for a model response could
cancel the first turn (exit 130). Two host processes passed that control.
Agent-box refused the conflicting launch in both orders before it reached
the model. The provider keeps its own lock through exec. Terminating only
the host observer during a request still blocked a box launch until the
provider exited. A paused observer did not delay reuse once the provider
exited. Two host sessions and two sessions inside one box each retained
their browser tools. Sequential host and box access remains available.
On the host and for explicitly mounted accounts in a box, a symlink to
an existing account directory shares the same lock as its target. Private
workspace profiles must be real directories. Agent-box rechecks the account and lock immediately
before starting MiniMax. Leave both paths and any links in place until it
exits. MiniMax opens the account by name and uses that name for login.

Sessions in one profile must use the same [shared skills](skills.md)
directory. A conflicting launch stops before inference, including through
a profile alias. Use separate profiles for different trees or finish the
first session before switching. Account management remains available.
Two concurrent profiles with different custom trees each advertised their
own same-name skill and unique skill to a local model. Both also loaded
native Claude and Codex home skills. The unique native `~/.agents` skill
appeared only in the profile where that source was enabled.

For Herdr recovery, a concurrent settings replacement or a busy session
database can delay verification. Only another event from the same root
conversation can finish that check. Until then automatic recovery is disabled.

## What has been checked

Both modes apply unless a row specifies one. The Claude and Codex columns
describe their existing interfaces. MiniMax checks used Linux amd64,
disposable profiles, local model responses and test credentials unless the
evidence says otherwise. Open checks still need evidence before claiming parity.

| User action | Claude Code | Codex CLI | MiniMax Code | Evidence and open checks |
| --- | --- | --- | --- | --- |
| Select an agent or set a default | `claude` | `codex` | `mcode` | Host CLI and built rootless image. Checked defaults, nested host mode, worktree subdirectories and missing tools. |
| Install and update the box | Rebuild and relaunch | Rebuild and relaunch | Image-owned pinned npm package | Verified amd64 build and digest. Arm64 CLI and SQLite ran under emulation. Native arm64 image remains open. |
| Sign in and return later | Native Claude home | Native Codex home | Device login, `--region global`, `--profile NAME` | Local TLS device authorization and revocation. Checked profile separation and persistence. Verified a Global Token Plan on the host. Live device login, other regions and box billing remain open. |
| Run a batch task | `-p` | `exec` | `exec --output-format json` | Checked piped output, exit codes, ACP and stdio app-server. Managed stream fixtures cover denied tools, model changes, incomplete turns, exit failures and authentication, quota and model errors. Live host arithmetic passed. Provider failures used synthetic responses. |
| Bypass permissions in a box | `agents.claude.bypass_permissions` (`--dangerously-skip-permissions`) | `agents.codex.bypass_permissions` (`--dangerously-bypass-approvals-and-sandbox`) | Set `permissionMode: bypassPermissions` in the private workspace profile or use `/permission full` in the TUI. For `mcode exec`, pass `--permission full`. | Accepted for 0.8.8, which has no interactive CLI bypass flag. Tests cover profile isolation from host `~/.minimax` and headless flag passthrough. Real `mcode` 0.8.8 PTY TUI confirmed `permissionMode: bypassPermissions` opens in `Full access` (vs default `Auto`) and `/permission` opens the mode selector. [MiniMax permission modes](https://code.minimax.io/docs/cli/workflows.md#permissions-and-execution). |
| Share a workspace | Join compatible box | Join compatible box | Every new box mounts the profiles | Verified compatible joins and rejection of changed mounts or network policy. Existing boxes cannot gain a missing profile mount. |
| Select credentials and proxy | Explicit grants | Explicit grants | Explicit grants by name | Synthetic keys and changed, cleared and inherited proxies checked in direct and tmux launches. Live cloud, k3s and registry operations remain open. |
| Load [skills](skills.md) and instructions | Skill links, CLAUDE.md | Shared tree, AGENTS.md | Shared tree, temporary links for custom roots, AGENTS.md | Real requests contained the fixture skill and project guidance, including a relocated skills directory with Claude links disabled. |
| [Set up a project](../configuration.md#set-up-a-project-with-an-agent) | Ask in the session | Same | Same | Shared skill discovery was checked with a fixture. Live setup conversations remain unverified. |
| Use an [isolated browser](browser.md) | MCP configuration | MCP overrides | Temporary profile server | Host and box navigated a loopback page with Playwright. Checked disabled access and user server preservation. |
| Use a [personal browser](browser.md#personal-desktop-browser) | Separate MCP server | Separate MCP server | Separate launch grant | Host and box requests included both Playwright tool sets with test profile metadata. Disabling personal access kept the isolated and user servers. Live extension consent and navigation remain open. |
| Open [links](links.md) and use [audio](audio.md) | Host facilities or box bridges | Same | Same | Box link broker and test Pulse socket exercised on and off. Physical devices and desktop callbacks remain open. |
| Paste images | Native host or box Ctrl+V | Same | Same | Two distinct PNGs reached a box TUI across detach and attach with a test clipboard. Physical host clipboard remains open. |
| Receive [Telegram](telegram.md) notices | Foreground dialogs and results | Trusted native hooks for local dialogs and results | Interactive permission pictures and turn finish. The first approval row allows matching actions for the conversation. | A headless `exec` with a v2 ask rule emitted `PermissionRequest` and `Stop` without waiting for a user. Real hook events reached a local sink with the `exec --cwd` project on host and in Podman. In both modes `--env AGENT_BOX_NOTIFY_OFF=` cleared an inherited opt-out, while `--no-notify` still suppressed delivery. With `--no-notify`, host help, version, login and exec received no inherited bot keys. A host MiniMax session delivered a notification and accepted confirmed follow-up text through a real private Telegram bot. |
| Control a session from a phone | Native Remote Control | Native Remote Control | [Telegram session control](telegram.md#session-control) offers snapshots and immediate or queued follow-up text for eligible sessions. | Native MiniMax Remote Control requires MiniMax Desktop, which is unavailable on Linux. [Reproduction and upstream requirements](remote-control.md#minimax-code). |
| See budget and status | Claude status line and usage | Native UI and usage | Native UI, `/statusline` (`context-window`, `context-remaining`) and `usage mcode --json` | Fixtures covered region, cache, expired login and unlimited windows. The host Token Plan reported both usage windows. Real `mcode` 0.8.8 PTY TUI opened the `/statusline` dialog showing `context-window`; persisting both items interactively remains open. [Upstream status line reference](https://github.com/MiniMax-AI/minimax-code/blob/main/packages/tui/docs/status-line-config.md), [optional aggregate display](../usage.md#usage-limits-and-the-status-line). |
| Open [Herdr Desktop](herdr.md) and switch terminals | Desktop profiles and hooks | Desktop profiles and hooks | Native program status and observer hooks | Core 0.1.23 showed completion and two simultaneous permission requests. Reattach transferred one pane and its status. Denial left its sibling blocked. Graphical App interaction remains open. |
| Recover a lost provider | Exact `--resume` | Exact `resume` | Exact `--session` | With synthetic subscription and native API-key profiles, killed a host process and a whole box. Both restored the original prompt. SQLite recorded the second prompt under the same ID. Changed account, policy or worktree refused in tests. |
| Use named external APIs and workflow roles | Managed and native routes | Managed and native routes | Managed roles and four API formats | Loopback protocol tests and mixed routes passed. Live named endpoints remain open. |
| [Keep a subscription reserve](workflow.md#models-and-routing) | Applicable Claude subscription windows | Applicable Codex subscription windows | Token Plan five-hour and weekly windows. Native API-key billing supplies no windows. | Fixtures cover reserve fallback and bypass for named APIs. Both MiniMax windows were observed on one Global host account. Live reserve fallback, exhaustion and box quota remain open. |
| Weight workflow vendors | `claude` or named API weight | `codex` or named API weight | `mcode` or named API weight | Local tests cover Claude/Codex rotation and counters by role and tier. Tests distinguish `mcode` from a named `@mcode` API and select the latter from host and box snapshots. Live mixed balancing remains open. |
| Route by task tier or pin a session | Tier lists for worker, reviewer and sync. Role flags override tiers, reserve and balancing. | Same | Same, including MiniMax model and effort pins | Local tests cover tier and pin precedence. A mixed fixture selects Claude when the MiniMax tier opener reaches reserve, then selects MiniMax with a session pin. Live mixed routing remains open. |
| Delegate a research question | Native or managed scout | Native or managed scout | [Foreground scout](#native-scout) or managed | Global host account and synthetic file verified. Host and offline image matched on tool and role controls. |
| Coordinate a tracked change | Local and PR flows | Same | Same | Eight disposable runs, two directions in each mode on host and image. GitHub and model services simulated. Live PR and bot judgment remain open. |
| Keep one writer and an independent reviewer | Native profiles or scoped managed tools | Same | Managed workers, reviewers and sync | All 18 managed writer pairs refused overlap. A denied scout save left the sample unchanged. [Child memory check](#child-memory-check). |

## Native scout

Agent-box publishes the native scout only for a CLI that passes the
[managed version check](#managed-workflow-roles). A supported version
still needs evidence of the active model, effort and tools.

Save a built-in scout with explicit effort in `workflow.scout.models`, for
example `mcode:minimax/MiniMax-M4:low`. Run the coordinator on the same
model and effort with native tool calls and the advisor off. For example,
start a batch prompt with
`agent-box mcode exec --model minimax/MiniMax-M4#thinking --effort low --advisor off --no-ptc`.
In MiniMax Code 0.8 the session defaults can still say M3.1-Flash and
default effort. Agent-box checks the active account's actual request in
`llm-call.json`. Missing evidence or a different selection keeps the scout
managed before dispatch. Run
`agent-box workflow inspect TASK` from the session. Use the returned route.

Agent-box publishes `agents/ab-scout/agent.md` in the selected data directory
during the session. If a directory moves during publication, agent-box
checks the original directory and retires unchanged files there. The
observer keeps that directory open across launch and session exit.
If it moves, the last observer holding that directory removes its owned
file and marker, preserving editor saves. Sessions that joined after
the move keep their account's shared hooks and browser registrations.
Keep the directories in place until the session ends. If you move one,
check the new location for edits. Maintenance commands use the normal path.
If `agents` or `agents/ab-scout` is a link or a regular file, agent-box
leaves it untouched and uses managed scouting. Cleanup skips link targets.
If an editor prevents retirement, `agent-box config check mcode` reports
the idle account's pending cleanup. Close the editor and run
`agent-box config apply` on the same account. If the directory moved and
an edit, recovery copy or blocked file remains, the observer records the
location in a private JSON note under `.agent-box-scout-recovery`. Agent-box never follows
that stored path automatically. `agent-box config check mcode` and
cleanup report the note directory even when `agents/ab-scout` is absent.
Inspect the named directory and any edits, move it back to
`agents/ab-scout` (or move surviving files outside agent-box state),
remove the note and its empty directory, and run `agent-box config apply`
on the same account. Move both notes and edits out of state before purge.
A conflicting profile, ambiguous active turn, different model, default
effort, external connection or unsupported tool mode keeps the run managed.
An overlapping session cannot replace a live profile. If only the scout
needs an observer and startup fails, the session continues with managed
scouting. Other requested integrations still require their observer.
MiniMax Code 0.8 resolves the directory key and a bare model ID. Adding
`#thinking` to the native profile can select the parent model. Agent-box
checks the actual thinking variant and effort separately.

Pass the returned `task_call` unchanged to `task`. Run `result_command`
without stdin in the same session and working directory. The assignment
is bound to its checkout, coordinator process, account directory, parent
session and scout selection, including in a shared text store. Follow all
`response_text` pages. The command matches the foreground task to its active
parent and checks the child's request, role and read-only tools. Read one
assignment page at a time. The verifier rejects any research call made
before the last page returns, including a call in the same batch. For each
page it checks both the file bytes and the numbered text shown to the
model before archiving the terminal answer. An outer success can conceal
a denied read. A summary can include progress, and a 65,536-byte reply
can be replaced by a reference. Discard unverified results. Use `--managed`
before dispatch if the native tool is unavailable.

Standalone MiniMax sessions retain their own task tools. An agent-box
coordinator follows the workflow route. Assigned roles cannot delegate.
Internal helpers and sibling judgments cannot supply independent review.
MiniMax workers and Plan sync run managed to share grants and writer exclusion.

### Child memory check

From the repository root with a [supported MiniMax CLI](#managed-workflow-roles)
and Node on `PATH`, run the following on the host or in the workspace image.
Use the actual binaries if your version manager needs the normal home.

```bash
mcode --version
python3 tools/mcode_memory_fixture.py
```

The probe uses a temporary home, a fresh `MINIMAX_DATA_DIR` and a loopback
model. It runs `mcode exec --no-ptc --advisor off --permission smart --max-steps 3 --output-format stream-json`
with a synthetic prompt. The model requests one foreground `task`. The
probe reads only the test database and compares the two sessions' `memoryPolicy`.
On both host and image, the IDs differed but `recallEnabled`, `writeEnabled`
and `recallLocked` were true for both, with the same `recallLockedAtMs`.
This measures policy. It cannot establish what the child recalled.
Agent-box therefore uses a separate managed reviewer.

## Managed workflow roles

Use `mcode` in worker, scout, reviewer and sync lists, including tiers and
session pins. Managed preflight and dispatch check the executable before
giving it the assignment or credentials. `mcode --version` must exit zero
and print a plain `MAJOR.MINOR.PATCH` release, **0.8.8 or newer**. There is
no upper bound, so an ordinary update keeps MiniMax available. Prereleases
and extra output fail the check. The CLI version does not establish the stream schema,
tool permissions or scout evidence. Agent-box verifies each independently.

On the host, install or update `@minimax-ai/code` and check `mcode --version`
on the launcher's `PATH`. For a missing or too old workspace CLI, run
`agent-box build` on the host, save active sessions, run `agent-box stop`
and relaunch. A newer host CLI alone requires no rebuild.

The provider list returns no built-in model IDs. Use `minimax/MiniMax-M4` or
`minimax/MiniMax-M3.1-Flash` with default, low, medium, high, xhigh or max.
`minimax/MiniMax-M3` accepts default effort only. The managed built-ins use
thinking, also selectable as `#thinking`. Speed must be inherit. The advisor
is off to keep the assignment on the selected model.

The selected profile supplies its active API key or a current file login.
Host launches carry `--profile` into managed roles and quota checks.
Both billing modes use `MAVIS_REGION` or the profile's saved region.
MiniMax Bash drops the data directory and region. Nested agent-box
commands restore these choices before applying explicit overrides.
Named connections restore their built-in baseline for built-in commands.
Usage retains distinct input, output, cache read, cache write and total
counters when both terminal events agree. Missing counters remain unknown.
For key billing, use `minimaxModelSource: minimax_api_key` and a string
`apiKey` under `minimax_api`. The reader accepts JSON, YAML block mappings
and single-entry inline mappings such as `minimax_api: {apiKey: "${TEAM_KEY}"}`.
Quote environment references in inline YAML. Unsupported billing formats
require a configuration correction before the role can start.
Run `agent-box usage mcode` to let MiniMax Code renew an expired file login.
Use `mcode login` if sign-in is required. Managed runs never copy the
refresh token. Only Token Plan contributes subscription reserve windows.
[Named connections](external-providers.md#launch) use their own endpoint and key.
Every new box mounts the built-in profiles with the host login, whichever CLI
coordinates. An older box without the mount needs a stop and relaunch.

A fresh profile isolates each role from live sessions and from your own MCP
servers and hooks. MiniMax Code does not start MCP servers or hooks found in
the project, and MCP calls stay denied. Without `--write-path`, a managed MiniMax worker runs
`mcode exec --cwd CHECKOUT --permission full` with ordinary file and command
tools, keeps the user's real `HOME` and tool/Git environment, and isolates
only its profile via `MINIMAX_DATA_DIR`. Child agents, skills, web, MCP,
advisor and goal tools stay denied. With `--write-path`, or for scouts,
reviewers and sync, the role starts in a private working directory and uses
the supplied scope tools to read project text and review evidence. Reviewers
and sync can list commits and inspect patches. A reviewer can pass `entry` to
`history` to read a file at the recorded review head even if the checkout
changes.
Source reads preserve line endings. A reviewer that encounters invalid UTF-8
or lacks permission to traverse or read an assigned path must explain the
limitation and return `INCONCLUSIVE`.
For scoped workers, only the granted paths can be edited, saved, moved or
removed as regular files. Prefer `edit_file(entry, old, new)` for small
changes with one exact match. `save_file` cannot replace a non-empty file
with empty text. Pass `--write-path PATH` only to restrict a worker to
specific files or subtrees; without grants, MiniMax stays in the configured
worker order and runs with ordinary tools, while Codex and Claude can still
run natively. End a new directory with `/`. Other
new paths grant one file. Both sides of a move need permission. The tools verify
parent locations before and after reversible renames. If another writer
prevents rollback, inspect both paths and any `.agent-box-move-*`,
`.agent-box-edit-*` or `.agent-box-retire-*` recovery files before retrying.
Edits, saves and removals verify the displaced content and access controls before
discarding it. Coordinate concurrent editors, since a writer with an open
descriptor can still write after that check. Edits and saves preserve ownership,
permissions, ACLs and extended attributes. Files with setuid, setgid or
file capabilities cannot be replaced by a worker.
Use `executable: true` on save to grant owner execution. Use `.` for
project-wide assignments. Scoped file tools exclude Git metadata and
alternate object stores from reads and writes, including relocated Git
directories and nested repositories discovered at assignment time.
File tools and history exclude known credential paths for integrations
such as GitHub CLI, glab, Git, registries and cloud profiles. This includes
paths from the launching shell, `box.env.set` and invocation overrides. Keep
unrelated secrets out of the checkout, commit messages and review inputs.
When the checkout is also the MiniMax data directory, profile settings,
session stores and the launch lock stay private. Project files under
`.minimax/` remain accessible unless that directory is itself a profile.
In-project workflow storage is private. Reviewers can read
their assigned evidence directory and summary scouts receive only the
supplied pages. Workers also cannot edit `.agent-box.json`.
Granted workers use the same scoped tools on Codex and Claude Code and
cannot run project commands, even if availability checks remove MiniMax.
Reviewers retain the recorded head and evidence directory. Ordinary scouts
can inspect project files. Summary scouts can only read their supplied pages.

Only sync can use the tracker tool for reads, revision-checked description
updates and journal comments. Writes require an open task in the bound
project and, for parent scope, the assigned tree. Its text goes directly to tracker stdin. The
coordinator runs validation and owns Git changes. Shell commands, native
edits, child tasks and other tools are unavailable to scoped roles.

The runner checks the process exit, stream identity, tool calls, selected
model, terminal turn and answer before accepting Markdown. Reviewers must
also supply a valid verdict. MiniMax can offer built-ins such as `grep` even
when the private `permission.json` denies them. A completed refusal under
that policy appears in `provider_tool_issues` and leaves the answer usable.
An executed, unknown or unfinished built-in still fails the run.
A missing CLI or missing account before launch can select a fallback.
Later failures follow the [shared rules](workflow.md#models-and-routing).
An invalid profile selection is reported under `failures` so you can correct it. Usage counters describe the CLI report and do not establish cost.
The workflow preserves the reported `totalTokens` as `total_tokens` when
both terminal events agree on a valid numeric counter. A boolean cannot
confirm a numeric value. Missing totals stay unknown.

### Workflow verification

On Linux amd64 the host and disposable rootless image used the installed
CLIs against local protocol fixtures. MiniMax coordinated a Claude worker,
a separate managed MiniMax reviewer and Codex sync. Claude coordinated
a MiniMax worker, Codex review and MiniMax sync. In local and PR modes the
review fixture required the final reading marker and the added line. Sync
updated, reread and journaled the sample task once. Each run ended with a
closed Done issue and the reviewed commit on the local bare origin's main.
The GitHub API and PR transport were fixtures. No public push occurred.

A ninth disposable host run used the same local workflow and a live
M3.1-Flash thinking reviewer at low effort. The managed review returned
PASS and the workflow applied it before sync and landing. The other roles
still used fixtures. Earlier trials stopped before sync on denied tools.
One used Bash, Glob and absolute paths under the private CLI directory.
For scoped review use only the two scope tools. List the project with
`inspect_path(entry='.')`, read source relative to it and use the supplied
absolute evidence paths.

On one Global Token Plan, a short host arithmetic check exercised
M3.1-Flash thinking alone and with an M4 advisor tool call. In a separate
run with M4 thinking at low effort for both roles, a foreground scout
read the synthetic file and returned the verified answer. This is CLI evidence for that account.
It does not establish other account types, an all-live workflow or
user acceptance of the desktop and device integrations.
