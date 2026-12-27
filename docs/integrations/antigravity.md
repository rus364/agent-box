# Antigravity CLI and the five-CLI capability matrix

Sign-in and workspace state are in
[Antigravity CLI usage](../usage.md#antigravity-cli). Use `agent-box agy` in a box
or `agent-box --host agy` with your installed CLI (managed roles and boxes need
1.5.30 or newer).

## Orchestration in Antigravity

**Standalone conversation.** Run `agy`, or `agent-box [--host] agy` without a
workflow assignment. Native features work with the CLI's own settings, history and
permissions. `agy models` lists choices. Pin one with `--model ID` or choose
Orchestrator with `/model` when available. Native helpers include
`invoke_subagent`, `/swarm`, `run_workflow`, `agy agents` and `--agent`.
See Google's
[Orchestrator](https://antigravity.google/docs/models#orchestrator) and
[subagents](https://antigravity.google/docs/subagents.md) docs.

**Coordinator.** Enable Workflow, configure a reviewer for local review and use the
[`ab-*` skills](workflow.md#enabling-it). To run workflow commands in the native
sandbox, enable
[workflow permissions](../configuration.md#antigravity-cli). The coordinator owns
Git, the tracker and landing. Orchestrator is fine for the coordinating session;
use subagents and `/swarm` for reading and research only. Do changes and reviews of
a tracked task with `workflow delegate` and `workflow review`: native helpers are
not covered by the checkout lock and their verdicts do not count. If a helper must
edit, nothing else may write in that checkout until it finishes.

A native worker issued by another coordinator is visible only to it: wait for it
before starting another write. For exclusion across sessions, use managed workers
with the same checkout path and `AGENT_BOX_WORKFLOW_STATE`.

**Assigned roles** always run as separate managed processes, with no native
Antigravity profiles. Without `--write-path` a worker has ordinary file and command
tools and holds the checkout lock; delegation, web and MCP tools are denied. With
`--write-path`, and for scouts, reviewers and sync, it gets only the assignment's
file, evidence or tracker tools, without shell, general writes or child agents; see
[worker grants](workflow.md#roles). Role lists reject Orchestrator, because a
catalog entry cannot establish which planner and executor actually ran. Billing,
model IDs, effort and fallback:
[managed Antigravity roles](workflow.md#managed-antigravity-roles). Claude and Codex
candidates in the same list can still run as native subagents.

### Recover a linked worktree

Run `umask` in the Antigravity terminal. If it prints `0000`, set a mask
in the same command as each Git write, for example `umask 0022 && git add file`.
Use `0077` for owner-only access. The automatic fix needs Bash and leaves
your `SHELL`, `BASH_ENV` and `ENV` settings alone. If the sandbox hides a
custom installation, use a standard system or uv installation. For a box
on an older runtime, save your work, run `agent-box stop` and relaunch.

If the launch warning names a group- or world-writable index, stop writers
and run `git rev-parse --git-path index` in that worktree on the host. Check
that the file is yours and review the staged changes with `git diff --cached`.
If you trust the index and intend private use, run
`chmod go-w -- "$(git rev-parse --git-path index)"` and relaunch. For a
deliberately shared repository, check your sharing policy before changing
permissions. The automatic grant requires that only you can write the index.

## Native sandbox reads

For ordinary `agent-box` conversations, either
[workflow permissions](../configuration.md#antigravity-cli) or
[Funes search](funes.md#setup-and-search) lets Antigravity read the current
launch's `AGENT_BOX_RUNTIME_CONFIG` file. Tracker, workflow and Funes commands
load it before they run. **This snapshot can contain credentials for enabled
tracker and API connections.** The rule covers only this file. Funes adds
its own local reads and does not enable workflow or Git permissions.

Host and box launches pass the current native permission rules and the extra
`read_file` entries in a private session settings file. Named API launches
use their existing settings file. The saved profile stays unchanged. Native
ask and deny rules still apply, and Antigravity can ask before running a
terminal command. Managed roles use their own policy.

On a built-in launch, agent-box warns and skips the extra reads if you
supply `--settings`, change the profile directory or use `--remote-agent`.
Omit those options to use automatic rules. `ext NAME agy` owns its settings
and rejects a second `--settings`.

Use absolute paths without symlinks and with only ASCII letters, digits,
spaces and `._-/` for the state directory and local memory. Agent-box skips
paths with a `.git` component or characters that could act as permission patterns.

## Capability matrix

Use the command fragments below after `agent-box`. Launch and resume commands also
work after `agent-box --host`; `usage` commands do not take it.
Resume in the original mode, directory and account.

| | Claude Code | Codex CLI | MiniMax Code | Antigravity CLI | Freehand |
| --- | --- | --- | --- | --- | --- |
| Start | `claude` | `codex` | `mcode` | `agy` | `freehand`, needs `box.tools.freehand` in a box |
| Login and state | Host `~/.claude` | Host `~/.codex` | Host `auth/` shared, other state per workspace | Host token copied, state per workspace | Host `~/.freehand` when granted |
| Resume after a crash | `claude --resume ID` | `codex resume ID` | `mcode --session ID` | `agy --conversation ID` | `freehand -c` or `freehand --resume ID` |
| [Permission bypass](../configuration.md#defaults) | Separate host and container opt-ins | Separate host and container opt-ins | Host and container opt-ins for `exec` only. Use `/permission full` manually in the TUI | Separate host and container opt-ins, independent of workflow rules | No switch |
| Named API | `ext NAME claude` | `ext NAME codex` | `ext NAME mcode` | `ext NAME agy` (Gateway or Gemini) | `ext NAME freehand` |
| [Shared Funes memory](funes.md) | Search and index | Search and index | Search only | Search and index | Search only |
| Workflow roles | Native or managed | Native or managed | Native scout, otherwise managed | Managed only | Managed only |
| Reviewer | Fresh native or managed | Fresh native or managed | Managed | Managed | Managed |
| Quota and status line | `usage claude`, status line | `usage codex` | `usage mcode` | `usage agy`, status line | `freehand status`, no quota or reserve |
| [Telegram](telegram.md) | Yes | Yes | Yes | Yes | Turn outcomes and text, no dialogs |
| [Remote Control](remote-control.md) | Yes | Yes | No, use `attach` | Yes | No, use Telegram or `attach` |
| [Herdr Desktop](herdr.md) | Yes | Yes | Yes | Yes | No |
| [Personal browser](browser.md#personal-desktop-browser) | Yes | Yes | Yes | Yes | Isolated browser only |
| Voice | [`/voice`](audio.md) | [`/voice`](audio.md#codex-voice-during-a-long-turn) | | [`mic-serve`](audio.md#antigravity-remote-microphone) | |

Live checks cover Linux amd64. Native arm64 images, physical audio devices, desktop
callbacks, live pull requests and box OAuth sign-in are not verified.
