# Herdr Desktop

Open a terminal in Herdr Desktop and run your usual command in the project folder.
The first interactive launch checks the terminal against the Core process and sets
up status and conversation recovery for Claude Code, Codex, MiniMax Code and
Antigravity, plus optional shortcuts in the new-terminal menu (one "box" and one
"host" entry per CLI). In other terminals agent-box behaves as usual. Freehand has
no Desktop integration.

## Setup

Install Herdr Desktop and put the public `agent-box` command on your desktop login
shell's PATH. With several App profiles open, set an absolute `HERDR_APP_HOME`.
Box entries use normal rootless Podman admission, host entries your installed CLI.
Finish edits to Herdr's `programs.json`, Codex's `hooks.json` and Claude's
`settings.json` before the first Desktop launch, `agent-box config apply`, a package
update or uninstall. If a file changes meanwhile, agent-box reports it and
may leave displaced saves in `.agent-box-edit-*`. Check there and reopen
the current file before editing. For separate provider homes set `CODEX_HOME`
or `CLAUDE_CONFIG_DIR` in the host shell before launching. If linked hook files
prevent registration, use regular files and run `agent-box config apply`.
Automatic recovery also needs a system-owned Python 3.11 or newer; when the
installer uses a private one, agent-box looks for `/usr/bin/python3`.

To opt out, set `host.herdr_desktop` to `false` and run `agent-box config apply`,
or run `agent-box uninstall` from a host terminal outside agent-box before removing
the package. Only unchanged entries are removed; conflicting or edited ones are kept
and reported, and uninstall keeps the registration until cleanup succeeds. Run apply
from each combination of `HERDR_APP_HOME`, `CODEX_HOME` and `CLAUDE_CONFIG_DIR`
you used, and stop recoverable sessions in other state profiles before uninstalling.
If another program owns a menu key, agent-box uses a free one. If a
provider-only `CODEX_HOME` or `CLAUDE_CONFIG_DIR` override differs from the home
holding the hooks, you get live reattach and manual resume only.

Codex may ask you to review the `agent-box _herdr-identity` hooks: accept them.
Missing or disabled identity hooks mean no automatic cold recovery. For MiniMax,
keep `tui.programStatus` and hooks enabled. Antigravity needs `SessionStart`
and `PreInvocation` in `agent-box-herdr`.

## Status and returning to a session

The CLI reports working, waiting for permission or an answer, and done. A closed
Desktop window keeps its terminals. After a lost connection agent-box first
reattaches the original tmux session, keeping work in progress. To move a session to
another Desktop terminal, detach and run `agent-box attach` (or `agent-box --host
attach`); the detach message names the workspace.

When the agent process is gone, a kept terminal can start the same conversation
again after checking the working directory, launch settings, provider routing,
account and conversation ID, using `codex resume`, `claude --resume`,
`mcode --session` or `agy --conversation` in the original mode. It tries once; the
first prompt is never sent again, and unsubmitted input and running commands are
lost. A normal exit, explicit stop or workspace removal ends recovery.

## When recovery is manual

Direct launches (`--no-tmux` or a host without tmux) have no pane to reattach.
After process loss, restart external launches with `agent-box [--host] ext NAME
PROVIDER`. For native launches select the conversation manually after:

- session-only flags, Remote Control, one-off mounts or environment options;
- a changed login, model or permission policy, account, endpoint, proxy, history
  directory, settings or worktree path, or an unverifiable Codex keyring;
- Claude with Bedrock, Vertex AI, Foundry or a credential helper;
- MiniMax with custom providers, ambiguous settings, or arguments beyond
  an optional `--profile NAME` and one prompt, `-- PROMPT`, `--session [ID]`,
  `--resume ID`, `--continue` or `-c`;
- Claude or Antigravity with an OAuth login its CLI has refreshed since. Check that
  the account is the same, then use the resume command agent-box prints.

```bash
agent-box --workspace PATH codex resume
agent-box --workspace PATH claude --resume
agent-box --workspace PATH mcode --profile NAME --session
agent-box --workspace PATH agy conversations list
agent-box --workspace PATH agy --conversation ID
```

Run these from the original directory with the original workspace path.
For host sessions add `--host` before `--workspace`. Restore the original endpoint,
proxy and required mounts or environment options.

For automatic MiniMax recovery, use a file login (`minimaxModelSource: token_plan`)
or `minimax_api_key` with the same `minimax_api.apiKey`. Even a comment edit to
`config.yaml` can invalidate confirmation. Send a message after picking or
continuing a session to confirm its ID.

A custom MiniMax directory needs its mount, for example `agent-box --mount
/path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode --session`; the
printed hint names it. `--continue` may pick another conversation when two sessions
share a profile.

## Restrictions

The signing token, Core socket and recovery commands stay on the host. A workspace
or mount that would include Core state, the socket or agent-box's private recovery
directory must be narrowed, for any terminal. If another container already shares
that directory, or Podman cannot verify its mounts, the session runs in ordinary
tmux without Desktop recovery. Keep new App profiles and sockets outside folders you
share with boxes. A parked host session reserves its launcher and dependencies, so
a writable mount of a parent directory can block unrelated projects. If the project
and socket are permanently gone, inspect the ID from the error. Confirm the
workspace and that the session has ended before revoking.

```bash
agent-box workspaces revoke-recovery ID        # inspect
agent-box workspaces revoke-recovery ID --yes  # give up recovery for that session
```

History and other sessions are unaffected. `stop` in one state profile reports a
boxed recovery parked in another; stop it from that profile, then retry. Use the
original `AGENT_BOX_STATE_DIR` to attach or stop. A tmux socket that disappears
while its agent still runs is never duplicated: restore it or end the process. A
paused box keeps its panes; unpause it first, and closing a paused pane cancels
recovery and ends its agent on unpause.

## Troubleshooting

- If Core cannot confirm the terminal, agent-box warns and launches normally.
- If the box lacks private IPC or an unchanged, read-only launcher, new sessions
  start in ordinary tmux without Desktop recovery. Remove any mount that exposes
  the launcher for writing. If the identity collector fails or a pane exits
  before confirmation, retry the original command with `--no-tmux` first.
- A full path or `python -m` launch can start and attach a session, but recovery and
  host hooks need `agent-box` on PATH (MiniMax hooks use an absolute path).
- An unreadable recovery record or settings leaves the previous terminal as owner;
  live panes still attach.
- If closing a pane in Desktop leaves its agent running, use `agent-box --host stop`
  for host panes or `agent-box stop` for boxed ones.
- Host image paste uses the CLI's clipboard; boxes use
  [Ctrl+V](clipboard.md).
