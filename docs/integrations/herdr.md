# Herdr Desktop

Open a terminal in Herdr Desktop and run your usual command in the project folder.
The first interactive launch verifies the current terminal against the Core process and sets up status and
conversation recovery automatically. It also adds these optional shortcuts to the
new-terminal menu. In an ordinary terminal, agent-box starts as usual, including
on machines without Herdr installed. The first new launch after a package update
refreshes the remembered Desktop profiles for the current provider directories,
including when agent-box uses default settings.

| Menu choice | Command |
| --- | --- |
| Claude Code · agent-box (box) | `agent-box claude` |
| Claude Code · agent-box (host) | `agent-box --host claude` |
| Codex · agent-box (box) | `agent-box codex` |
| Codex · agent-box (host) | `agent-box --host codex` |
| MiniMax Code · agent-box (box) | `agent-box mcode` |
| MiniMax Code · agent-box (host) | `agent-box --host mcode` |
| Antigravity CLI · agent-box (box) | `agent-box agy` |
| Antigravity CLI · agent-box (host) | `agent-box --host agy` |

MiniMax Code reports terminal status directly. Leave `tui.programStatus`
enabled in MiniMax settings to see it in Desktop. A kept terminal can
reattach to the live pane. For automatic recovery after a crash, leave
MiniMax hooks enabled and select a native billing source in `config.yaml`.

- For a subscription, keep a valid file login and omit `minimaxModelSource`
  or set it to `token_plan`.
- For API billing, set `minimaxModelSource` to `minimax_api_key` and
  configure `minimax_api.apiKey`. A reference such as `${TEAM_KEY}`
  requires the same value in the provider environment at recovery.
  Herdr stores a fingerprint. Changing the key requires manual selection.

Use a single-line value in a block mapping or a JSON object. Ambiguous
settings such as aliases for the source require manual selection. Even a
comment edit after confirmation invalidates the original settings snapshot.
You can start with `--profile NAME` or `--profile=NAME`. After that, use one
of these forms for automatic recovery:

- No arguments, one plain prompt, or `-- PROMPT`.
- `--session`, `--continue` or `-c`.
- `--session ID`, `--session=ID`, `--resume ID` or `--resume=ID`.

Other MiniMax options, including `--model` even with the current model and
permission overrides, allow live reattachment only. After a crash, select
the conversation manually with `--session` in the original profile and
working directory. Session hooks confirm the exact root
conversation in the original working directory. The temporary hook entries
are removed when the last participating session exits. After choosing a
conversation with `--session` or continuing the latest one with
`--continue` (`-c`), send a message so a root event can confirm the selection.
Recovery opens that verified ID even if another session has since become
the most recent one. The replacement pane checks the login, conversation
and settings again just before launching MiniMax.
If MiniMax reopens an interrupted turn while offline, it may still show
`Stopping response` after Esc. Wait for the terminal to become idle before
sending another message. Recovery confirms the conversation ID only.

A changed login, model or permission policy, an unconfirmed ID, a custom
provider or an unavailable session store requires manual selection. Use
`agent-box mcode --profile NAME --session` in the original workspace, adding
`--host` before `mcode` for a host conversation. Select the original session.
`--continue` can select a different conversation when two sessions share a profile.

For a custom MiniMax account, keep its directory and the bind that makes it
available. The manual picker hint includes the selected path and its covering
explicit mount. For example, after a box exits, run this from the original
working directory with your account path substituted.

```bash
agent-box --mount /path/to/account --env MINIMAX_DATA_DIR=/path/to/account mcode --session
```

The hint keeps explicit account resets such as `--env MINIMAX_DATA_DIR=`
and access restrictions such as `--no-notify`. Reapply any other mounts or
environment options your project needs. The hint omits unrelated paths
and credentials. As with Claude and Codex, one-off mounts and environment
options support live reattachment and require manual selection after exit.

Antigravity uses the bundled `icons/antigravity.svg` in the menu and native
OSC 7501 status for both host and boxed panes. Keep `SessionStart` and
`PreInvocation` in the native `agent-box-herdr` hook group to record the
root conversation. After a crash, Herdr resumes the confirmed ID with
`agy --conversation ID` in the original worktree and account. Resume aliases
`--resume` and `-r` and the latest-conversation selectors `--continue` and
`-c` can also record the exact selected ID. Box recovery uses the original
private Antigravity state and checks its current settings without reapplying
them. If the account, workspace trust or native settings (including permissions)
change, use manual recovery. A refreshed OAuth credential can require manual
recovery. Antigravity launches always use the system account’s
passwd home. Herdr checks it before accepting account evidence and
rechecks linked-worktree Git access during cold recovery. Remote Control
and other session-only flags retain live reattachment.

Finish and close edits to Herdr App’s `programs.json`, Codex’s `hooks.json` and
Claude’s `settings.json` before the first Desktop launch, running `agent-box config apply`,
launching after a package update, or uninstalling. If a file changes during
reconciliation and agent-box detects the conflict, it stops and reports the
file. The checks compare the displaced and installed files, including their
permissions and extended attributes. If agent-box cannot preserve the existing
access controls, it leaves the file in place. An editor that
still holds the old inode can write after the final check, even while agent-box
finishes other files. Reopen the current file before editing it again.
If an apply is interrupted during conflict recovery, check the sibling
`.agent-box-edit-*` directory for displaced saves before reopening the file.
agent-box preserves a linked Claude `settings.json` and can still register the
menu and Codex hooks. Claude's automatic recovery requires its identity hooks.
Use a regular file and run `agent-box config apply` to apply Claude changes.
Disabling the integration or uninstalling removes unchanged agent-box entries
from its remembered App profiles. If cleanup fails or a profile was registered
with different provider directories, agent-box keeps the registration and
reports what is needed to retry.

Install Herdr Desktop separately and make the public `agent-box` launcher
available on the desktop login shell's PATH. The first Desktop launch can find
the profile of a single running host App even if Core started separately. If
several App profiles are open, set an absolute `HERDR_APP_HOME` to select one.
Agent-box remembers the selected profile for configuration refresh and cleanup.
Host entries use the installed
provider CLI. Box entries use the workspace image and normal rootless Podman
admission, including the project's mount and network policy. To opt out,
set `host.herdr_desktop` to `false` in the global configuration and run
`agent-box config apply`. Standalone Herdr TUI uses a different runtime.

**Status.** The provider reports working, waiting for permission or an answer,
and done or ready for input. Child reports have separate IDs. The box receives
terminal capabilities per launch. The signing token, Core socket and host
recovery commands stay on the host. A workspace or browser mount that would
include the Core state, socket or private recovery directory needs a narrower
path. The check covers ordinary terminals, pipes and launches with Herdr
integration disabled. It reserves known Core directories and private host state
before they exist. It also checks configured socket paths and visible running Core listeners. Before
writing new recovery data for either launch mode, agent-box checks existing
workspace and browser containers on the local Podman engine.
One host-private directory protects recovery files for all state profiles,
including launches with different `AGENT_BOX_STATE_DIR` settings. If a container
already shares that directory, or Podman cannot verify its mounts promptly,
the new session uses ordinary tmux. Stop the container or narrow its mount to
enable Desktop recovery. A host launch can run without Podman and still relay
Desktop status. Without a mount inspector, use manual attach or resume. This
keeps automatic recovery disabled while earlier mounts cannot be checked.
Mount checks also include the profile directories of
running Herdr App processes. Keep new App profiles and Core sockets outside
host directories you already shared.
Saved recovery uses a protected copy of the launcher. The interpreter,
its installation prefixes and `/usr/bin/env` must be system-owned and
protected against group and other writes. If the installer uses a private
Python, agent-box checks for an isolated system Python 3.11 or newer under
`/usr/bin/python3` for recovery. The installed command stays unchanged.
Recoverable host panes
keep their tmux socket and pending launch environment in private host state.
These paths are checked before starting a new recoverable pane. While the
recovery plan is active, other boxes cannot mount either the saved launcher's
executable dependencies or the boxed recovery helpers with write access. If
that protection cannot be verified, use manual recovery.
Box recovery uses the box’s own IPC namespace and reserves
`/dev/shm/agent-box-herdr` for its per-launch channels and `/dev/shm/agent-box-herdr.tmux` for its tmux server.
Noninteractive commands, other terminals and workflow delegates use their
ordinary launch paths.

**Returning to a session.** A closed Desktop window keeps its terminals. A
Core restart with a surviving terminal holder also retains the same processes.
After a lost terminal connection, agent-box looks for the original, uniquely
named tmux session first. This preserves work in progress and unanswered
questions, including when another pane shares the box. The host uses its
installed tmux and bash. The workspace image provides both for box sessions.

If a pane exits before confirming a conversation, use its exit status and
the `--no-tmux` command shown to diagnose the same host or box launch. Keep
the original launch options. For an external launch whose recovery record
is gone, replace `NAME` in the command with the original API name.

After detaching, use `agent-box attach` or `agent-box --host attach` in another
Herdr Desktop terminal to move the session there. The detach message includes
the workspace so an enclosing workspace remains selectable from a nested
Git checkout. Once tmux confirms the
attachment, the new terminal handles recovery and explicit close. You can close
the previous terminal and continue in the new one. `agent-box attach` can
still find a live pane in its box after the host recovery files are lost.
Automatic Core recovery retains the state and configuration directories used by
the original launch. When rebuilding a box for Claude or Codex, it shares the
workspace's MiniMax profiles only if the original box mounted them, including
when the session joined a box started with `--mcode-state`.
Use the original `AGENT_BOX_STATE_DIR` for manual workspace attachment and stop.
Agent-box checks the box's state profile before stopping it or transferring
its terminal ownership.
If another state profile still has a parked boxed recovery, `stop` ends the
selected profile's box and recovery and reports the remaining scope. Shared
data stays available. Stop the parked recovery from its original profile,
then retry the original stop or workspace removal to finish cleanup.

A parked host session reserves its executable and dependencies across state
profiles. A writable mount of a parent directory can therefore block a launch
in an unrelated project. For a disposable test, run `agent-box --host stop`
in its isolated workspace and original state profile before removing either.

If the project and terminal socket are permanently gone, use the opaque ID
in the mount error to inspect the reservation on the host with
`agent-box workspaces revoke-recovery ID`. Confirm the reported workspace
and that the original session has ended. Add `--yes` to give up automatic
recovery for that session. This leaves conversation history, other sessions
and active mount reservations alone. A missing socket alone never releases a
reservation. If a directory is temporarily unavailable, restore it instead.

When the pane's agent process is gone, a kept terminal can start the same
conversation through agent-box. It validates the terminal, working directory,
launch settings, provider routing, native account and root conversation ID, then uses `codex resume ID`,
`claude --resume ID`, `mcode --session ID` or `agy --conversation ID` in the original mode. The first prompt is never resent.
Automatic recovery leaves the menu and repository guidance alone. MiniMax renews its temporary session hooks.
If the provider crashes while the launcher is attached, agent-box attempts
one recovery. A second failure returns control. A normal provider exit,
explicit stop, workspace removal or uninstall ends recovery. A restored Codex
session receives the same checkout-specific workflow directories as its
original launch. If these permissions changed, use manual recovery.
Saved conversation history survives subject to the provider's own storage.
In-flight commands and unsubmitted input belong to the lost process.

**Troubleshooting.**

- If Core cannot confirm the terminal at the initial check, agent-box warns
  and launches in ordinary terminal mode. If Core restarts after verification
  and the terminal survives, the same launch can continue. Use the manual
  attach or resume commands below if automatic recovery is unavailable.
  If the private recovery state cannot be written before startup, a new
  session can still launch with ordinary tmux and manual attach. Host sessions
  retain Desktop status in this fallback. A boxed fallback uses its normal
  provider launch without the Desktop relay. For provider-native status in a
  direct Desktop terminal, launch with `--no-tmux`.
  If the box cannot admit its identity collector, rerun the original command
  with `--no-tmux` as its first option to start a direct session.
- If the public `agent-box` command is absent from `PATH`, an absolute or
  Python module invocation can still start the session. Use the same launcher
  with `attach` to return to it. Automatic recovery requires the public command
  on the launcher's `PATH`. Claude, Codex and Antigravity host hooks also need it on
  the provider's `PATH`. MiniMax invokes its hook client by absolute path.
  For host sessions, use manual attachment if Core cannot represent the
  working directory. Podman needs a UTF-8 working directory. If a box can
  write to the host launcher or its dependencies, use manual attachment.
  Explicit Desktop closure uses the protected observer when available. If that
  observer cannot run safely, use `agent-box --host stop` for host panes or
  `agent-box stop` for boxed panes.
  Desktop mode requires the box's read-only launcher bundle. If an extra
  mount exposes it for writing, remove the mount or launch directly with
  `--no-tmux` as the first option.

- To use a separate provider home, set `CODEX_HOME` or `CLAUDE_CONFIG_DIR` in
  the host shell before launching agent-box. A provider-only override can select
  a different home from the one containing the registered hooks. Agent-box
  reports this at launch and offers live reattachment and manual resume.
- On first launch Codex may ask you to review the `agent-box _herdr-identity`
  hooks. Review them through Codex's normal trust prompt. All four providers use
  session hooks to record only the root conversation ID. In a box, a private
  Podman exec stream accepts IDs from the original pane and stores them on
  the host. The same private channel delivers that pane’s launch environment.
  Ordinary box sessions use their own tmux server and receive the usual launch environment.
  Nested CLI sessions keep their own conversation IDs. Codex also confirms worktree trust after its first-use prompt. Missing, disabled or
  conflicting identity hooks make automatic cold recovery unavailable.
  A symlinked Codex `hooks.json` is preserved. After replacing it with a
  regular file, the next verified Desktop launch checks it again.
- For manual recovery, open the original folder and use `agent-box attach` or
  `agent-box --host attach` to find a live session. If the agent ended, use
  the original mode with `codex resume`, `claude --resume` or `mcode --session`.
  For Antigravity, run `agent-box agy conversations list` in the original
  account and open the selected ID with `agent-box agy --conversation ID`.
  Put `--host` before `agy` in both commands for a host conversation.
  If agent-box settings are unreadable, manual attachment can
  still open the live pane with its previous Desktop owner. An unreadable
  recovery record also leaves ownership with the previous terminal. A moved worktree
  or changed launch policy requires manual selection. Restore the original
  API endpoint and proxy environment when
  routing changed. A paused box keeps its panes and local k3s data. Unpause
  the box before starting or reattaching a pane. Closing a paused pane cancels recovery immediately and ends
  its agent on unpause. If the tmux socket disappears while its agent is still running,
  agent-box refuses to start a duplicate. Restore the socket or end the original
  process before resuming. An unverifiable process lifetime requires manual
  recovery. A changed history directory, account or unverifiable Codex keyring
  requires manual selection. A Claude OAuth refresh can change the credential
  file without proving account continuity. In that case, confirm the original
  account and use the displayed agent-box resume command. An explicit quit or
  terminal kill ends the interaction.
- `--no-tmux` and host launches without tmux use a direct terminal. After
  process loss, select the conversation manually. An older provider may offer
  fewer terminal states. Codex gets `--no-daemon` only when the executable in
  the selected environment supports it.
- A boxed Claude session started without the Telegram channel stays local on
  recovery. A session that owned the channel needs the same bot and an available
  channel to resume automatically.
- Claude launches using Bedrock, Vertex AI, Foundry or a credential helper can
  reattach to a live pane. Resume the conversation manually after process loss
  when agent-box cannot verify the account from the launch and saved settings.
- Session-only flags, Remote Control and `ext` can reattach to the live pane.
  Automatic cold recovery is limited to ordinary launches whose settings
  agent-box can reproduce. Start a new `agent-box [--host] ext NAME PROVIDER`
  session if its process ended. External providers have their own access policy.
  Herdr skips native sign-in inspection for `ext`.
- `agent-box config ai` can reattach to the live pane. If the process ends,
  run `agent-box config ai` again to keep the guided setup integration policy.
- Host image paste uses the CLI's desktop clipboard. The box uses the
  [Ctrl+V image bridge](clipboard.md). A terminal shortcut that consumes Ctrl+V
  must allow the keystroke to reach the focused prompt.
- If you used multiple profiles, turn off Herdr Desktop in agent-box settings, then run
  `agent-box config apply` from each combination of `HERDR_APP_HOME` (or XDG configuration),
  `CODEX_HOME` and `CLAUDE_CONFIG_DIR` that you used. This removes the owned entries in each profile.
- To remove the integration from a single profile, turn the setting off and save, or run
  `agent-box uninstall` from a host terminal outside agent-box before removing the package. Agent-box updates its
  entries in Herdr App's `programs.json` and its provider hooks. Conflicting
  or edited menu entries are preserved and reported. If another command owns
  a menu key, agent-box adds its launch choice under a free key. Ordinary
  launches, new Desktop sessions and verified recovery can continue while
  registration awaits repair. Fix JSON that cannot be safely rewritten or
  restore access to the reported file, then retry `agent-box config apply` or
  `agent-box uninstall`. Uninstall keeps the registration until profile
  cleanup succeeds, including when you request `--purge`.
  Stop any recoverable sessions in other state profiles before uninstalling.

The lowest versions verified together on Linux are Herdr App 0.1.21,
herdr-core 0.1.23, Codex CLI 0.175.0, Claude Code 2.1.340, tmux 3.8a and
Podman 6.2.1. The integration uses Core's [Program Status
Protocol](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/status.rs)
and [Program Resume Protocol](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/resume.rs).
