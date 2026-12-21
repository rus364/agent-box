# Remote Control

Remote Control lets you follow and drive a new interactive Claude, Codex or
Antigravity session from the provider's own app or web interface. Enable
**Remote control** for the agent you use in `agent-box config`
(`agents.claude.remote_control`, `agents.codex.remote_control` or
`agents.agy.remote_control`). These settings are off by default and global only.

The setting applies to new interactive terminal launches, in boxes and with
`--host`. Running sessions, batch commands and workflow delegates
(`claude -p`, `codex exec`) are unaffected, and `--[no-]remote-control`
overrides it for one launch. When automatic Remote Control is off, agent-box
uses the ordinary provider command. Ineligible launches also use the ordinary
command and show a short notice.

## Antigravity CLI

Agent-box verifies CLI support and Google OAuth sign-in with
`agy login --status`, then adds the native `--remote-control` flag.
Follow the pairing instructions from Antigravity. Gemini API-key billing,
resumed conversations, explicit settings and remote-agent launches use
their native launch behavior. For one session use
`agent-box --remote-control agy`. The native `agy remote-control` command
is also available through agent-box. Keep the original Herdr pane for live
reattachment when Remote Control is enabled.

## MiniMax Code

MiniMax [Remote Control](https://agent.minimax.io/docs/code/automation/remote-control.md)
connects a phone to a running Desktop app. On Linux, `mcode app` reports
that Desktop is unavailable. CLI 0.8.8 rejects `mcode --remote-control`.
Its SSH app-server serves a Desktop client and does not pair the current
terminal with a phone.

An explicit `agent-box --remote-control mcode` prints a local-only notice
and starts the usual terminal session. From another terminal on the same
machine, use `agent-box attach` for a live box session or
`agent-box --host attach` for a host session. No phone pairing occurs.

## Claude

agent-box checks CLI support and a first-party claude.ai login, then starts
Claude with `--remote-control`; connect through the link or QR code Claude
shows. Account eligibility, policy and network access are Claude's own; see
the [Claude requirements](https://code.claude.com/docs/en/remote-control).

Resume or continue, explicit `--settings`, third-party endpoints and API-key or
setup-token authentication use the ordinary launch. Claude retains its existing settings and browser arguments.

## Codex

When Telegram notices are configured, or a launch opts out with `--no-notify`
or `AGENT_BOX_NOTIFY_OFF=1`, agent-box uses `--no-daemon` for local interactive
Codex on versions that support it. The shared daemon can reuse notification
opt-outs and other session environment variables across clients. An isolated
local conversation is unavailable through the shared daemon's phone connection.
The same isolation applies when Remote Control falls back to the local CLI.

To use the native daemon's phone connection, run `codex` directly. You can
also turn off **Host → Notifications** globally and start an ordinary
`agent-box codex` session with Codex Remote Control off, outside Herdr Desktop,
without notification flags or a shell or saved `AGENT_BOX_NOTIFY_OFF` setting.
Use `agent-box --host codex` for the host CLI. For phone access while keeping
your notification settings, use `agent-box --remote-control codex` or
`agent-box --host --remote-control codex` to start a private native app-server.

With the saved opt-in, agent-box checks your Codex configuration and ChatGPT
login, then starts a private app-server for the session. Once the private Unix
socket is ready, agent-box checks Remote Control for about half a second. If
the transport is still connecting or retrying, the TUI opens promptly on the
same server. You can send your first message while agent-box checks the
transport for up to 30 seconds. An already paired device can open that
conversation once the transport connects.

With [Telegram session control](telegram.md#session-control) enabled, a
tmux session can receive follow-up text through this private app-server
while attached or detached. The host service connects over the session's
Unix socket, running the client inside the box for workspace sessions.
It starts a turn only when it finds one loaded user conversation, idle with
no active flags. Starting a turn on a busy thread would interrupt it, so the
bot holds one message until the turn ends. Tap **Cancel** to withdraw it.
A fresh or restored session whose running turn started before the service
saw it has no turn end to wait for, so the bot refuses the text instead;
resend it when the turn finishes.

The launcher follows the conversation across `/resume` and `/new`. It
withdraws pending prompts on a switch and offers no approval buttons while
several user conversations are loaded. When Codex routes approvals to you,
Telegram can offer **Allow** and **Deny** for command and file-change
requests with those one-time decisions. You can still answer in the
terminal or the ChatGPT app. Use either for other
requests and for approvals that time out in Telegram. With
`approvals_reviewer = "auto_review"`, Codex handles approvals without
sending them to Telegram.

For first-time pairing on a slow connection, run
`agent-box --remote-control codex` in a workspace or
`agent-box --host --remote-control codex` on the host. An explicit request
waits up to 30 seconds for the transport before opening the TUI. Ctrl-C
cancels startup. If the wait times out, agent-box opens the local CLI with any
checkout-specific workflow handoff grants.

If no paired device is confirmed, agent-box shows a short-lived pairing code
when Remote Control connects, the paired-device check finishes, and the pairing
request succeeds before the TUI opens. Keep the session running while pairing.
If no code appears and you still need to pair, relaunch with explicit
`--remote-control`.
The launcher reports pairing issues and connection timeouts after you exit
the TUI. In tmux-wrapped sessions, the pane closes on exit, so use
`--remote-control` to wait for pairing or `--no-tmux` to read exit notices directly.

With the saved opt-in, you can keep using the conversation locally if the
transport fails to connect. Remote client mode cannot carry local `--add-dir`
workflow handoff grants. Use `--no-remote-control` when a bound checkout needs
those writes while Remote Control is unreachable. Check network/VPN access
to ChatGPT before retrying. Selective VPN rules and TLS handling can affect
both launch modes.

The native Codex managed daemon and the private app-server share the same
Remote Control identity for one `CODEX_HOME`. If the daemon is already online,
the private server can receive `HTTP 409 Conflict`. With
`agents.codex.remote_control` enabled, host config apply runs
`codex app-server daemon disable-remote-control` with that `CODEX_HOME` when
Codex is installed on the host. To restore Remote Control on the native
daemon, turn off the setting in agent-box and run
`codex app-server daemon enable-remote-control` yourself.

For one launch without automatic phone access, use
`agent-box --no-remote-control codex` in a workspace or
`agent-box --host --no-remote-control codex` on the host. The saved opt-in
still applies to future launches.

- **Use the same conversation.** Send the first message in the terminal, then
  open that conversation on the phone. A conversation started on the phone is a
  separate thread. Codex rejects remote `/resume` when the terminal has explicit
  permission overrides, including **Bypass permissions (container)** or user
  sandbox/approval arguments. Bypass is off by default; leave it off for this
  path. Removing the override does not by itself prove authenticated remote
  resume or phone acceptance for your installed Codex version.
- **Resume from the same directory.** The TUI attaches to the private
  app-server with `--remote` and `--cd`, so its `/resume` picker only opens
  conversations saved for that directory. For one from another directory,
  Codex 0.179.0 reports "Cannot verify saved permissions when resuming in a
  different remote directory." Exit and run `agent-box codex resume` (or
  `agent-box --host codex resume`) from the conversation's directory, which
  uses the native launch without Remote Control, or start a Remote Control
  session in that directory and use `/resume` there.
- **One session per Codex home.** Only one agent-box Codex Remote Control
  session may run per shared `CODEX_HOME`, across boxes and host mode; another
  launch starts normally with a notice. Detaching keeps the slot, exiting
  releases it.
- **Ordinary launch instead** for named profiles (`-p`/`--profile`), custom or
  local providers, explicit `--remote`, resume or fork, worktrees, `--add-dir`,
  unrecognized options, a missing ChatGPT login, or a server that fails to
  start or reports an ineligible transport at startup. A failed pairing
  request before the terminal starts also falls back.
  [External API launches](external-providers.md) never use it.
- Codex's remote terminal mode does not load locally configured runtime
  environments; turn Remote Control off when you need them.

Implementation details are in the
[integration design notes](../design/integrations.md#remote-control).
