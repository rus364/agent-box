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
update or uninstall: agent-box stops and reports the file if it changed meanwhile,
and may leave `.agent-box-edit-*` copies of displaced saves. A linked Claude
`settings.json` or Codex `hooks.json` is kept, but recovery needs a regular file.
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
keep `tui.programStatus` and hooks enabled.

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

Recovery is automatic only for ordinary launches whose settings agent-box can
reproduce. Live reattach still works, but select the conversation yourself after:

- `--no-tmux`, a host without tmux, or `ext` launches (start a new `ext` session if
  it ended);
- session-only flags, Remote Control, one-off mounts or environment options;
- a changed login, model or permission policy, account, endpoint, proxy, history
  directory, settings or worktree path, or an unverifiable Codex keyring;
- Claude with Bedrock, Vertex AI, Foundry or a credential helper;
- MiniMax with custom providers, ambiguous settings, or options other than none,
  one prompt, `-- PROMPT`, `--session`, `--resume`, `--continue` or `-c`;
- Claude or Antigravity with an OAuth login its CLI has refreshed since. Check that
  the account is the same, then use the resume command agent-box prints.

```bash
codex resume                                       # or claude --resume
agent-box mcode --profile NAME --session           # add --host before mcode on the host
agent-box agy conversations list                   # then: agent-box agy --conversation ID
```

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
is gone, revoke the reservation with the ID from the error:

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
- If the box cannot run the identity collector, or a pane exits before confirming a
  conversation, rerun the printed command with `--no-tmux` first.
- A full path or `python -m` launch can start and attach a session, but recovery and
  host hooks need `agent-box` on PATH.
- An unreadable recovery record or settings leaves the previous terminal as owner;
  live panes still attach.
- If closing a pane in Desktop leaves its agent running, use `agent-box --host stop`
  for host panes or `agent-box stop` for boxed ones.
- Host image paste uses the CLI's clipboard; boxes use
  [Ctrl+V](clipboard.md).
