# Remote Control

Remote Control lets you follow and drive a new interactive Claude or Codex
session from the provider's own app or web interface. Enable
**Agents → Claude → Remote control** or **Agents → Codex → Remote control**
(`agents.claude.remote_control`, `agents.codex.remote_control`) in
`agent-box config`; both are off by default and global only.

The setting applies to new interactive terminal launches, in boxes and with
`--host`. Running sessions, batch commands and workflow delegates
(`claude -p`, `codex exec`) are unaffected, and `--[no-]remote-control`
overrides it for one launch. When automatic Remote Control is off, agent-box
uses the ordinary provider command. Ineligible launches also use the ordinary
command and show a short notice.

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
setup-token authentication use the ordinary launch. Existing settings,
Telegram channels and browser arguments are not rewritten.

## Codex

agent-box checks the effective Codex configuration and ChatGPT login, then
starts a private app-server for this session. Once its Unix socket is ready,
the launcher briefly checks Remote Control. If the transport is still
connecting or retrying, the terminal opens on that same server and you can
start a conversation while the transport retries for up to 30 seconds.
An already paired device can open that conversation when the transport connects.
The socket is private and the server opens no public port.

When Remote Control connects during startup, a session without a registered
device shows a short-lived pairing code before the terminal UI opens. Keep
the session running while pairing. When the transport connects after the
terminal opens, agent-box keeps pairing codes out of the live UI. If you
still need to pair, exit and start a new session when the transport is
reachable to display a code. Ctrl-C cancels startup before the terminal opens.

If transport retries expire, you can keep using the conversation locally.
The launcher reports the timeout after you exit. Check network/VPN access to
ChatGPT before retrying in a new session. Host and workspace routes can both
be affected by selective VPN rules or TLS handling.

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
