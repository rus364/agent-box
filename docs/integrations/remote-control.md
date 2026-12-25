# Remote Control

Remote Control lets you follow and drive a new interactive Claude, Codex or
Antigravity session from the provider's app or web. Enable
`agents.claude.remote_control`, `agents.codex.remote_control` or
`agents.agy.remote_control` in `agent-box config` (off by default, set globally or
in personal project settings).

It applies to new interactive launches in boxes and with `--host`, not to running
sessions, batch commands or workflow delegates. `--[no-]remote-control` overrides
one launch. An ineligible launch uses the ordinary command with a short notice.

## Claude

agent-box checks CLI support and a claude.ai login and starts Claude with
`--remote-control`; connect through the link or QR code. Eligibility, policy and
network access are Claude's, see its
[requirements](https://code.claude.com/docs/en/remote-control). Resume, continue,
explicit `--settings`, third-party endpoints and API-key or setup-token
authentication use the ordinary launch.

## Codex

With the saved setting, agent-box checks your Codex configuration and ChatGPT
login and starts a private app-server for the session. The TUI opens quickly while
the connection is still retried (up to 30 seconds); a paired device can open the
conversation once it connects. If it cannot connect, you can keep working locally.

**Pairing.** If no paired device is confirmed, a short-lived code appears before
the TUI when the connection is ready. To wait for it, use
`agent-box --remote-control codex` (or with `--host`), which waits up to 30 seconds,
then falls back to the local CLI. Pairing issues are reported after you exit, and a
tmux pane closes on exit, so use `--remote-control` or `--no-tmux` to see them.

- **Same conversation.** Send the first message in the terminal, then open that
  conversation on the phone; one started on the phone is a separate thread. Remote
  `/resume` rejects explicit permission overrides, including bypass permissions.
- **Same directory.** `/resume` lists only this directory's conversations. For
  another one, exit and run `agent-box codex resume` from there.
- **One session per `CODEX_HOME`** across boxes and host; others start normally
  with a notice. Detaching keeps the slot, exiting frees it.
- **Ordinary launch** for named profiles (`-p`), custom or local providers, explicit
  `--remote`, resume or fork, worktrees, `--add-dir`, unrecognized options, a missing
  ChatGPT login, or a server that fails or reports an ineligible connection.
  [External API launches](external-providers.md) never use it.
- The remote terminal mode cannot carry `--add-dir` workflow handoff grants and does
  not load local runtime environments. Use `--no-remote-control` when a bound
  checkout needs them.
- Check VPN rules and TLS access to ChatGPT before retrying a failed connection.

**Native daemon.** The Codex managed daemon and agent-box's server share one Remote
Control identity, which can give `HTTP 409 Conflict`. With the setting enabled,
host config apply runs `codex app-server daemon disable-remote-control`. To get the
daemon back, turn the setting off and run
`codex app-server daemon enable-remote-control`.

**Notifications.** When Telegram notices are configured or opted out, local Codex
launches use `--no-daemon`, so there is no phone connection through the shared
daemon. For it, run `codex` directly, or turn off **Host → Notifications** and
start `agent-box codex` with Remote Control off, outside Herdr Desktop and without
notification flags or `AGENT_BOX_NOTIFY_OFF`. `--remote-control` instead starts a
private server that keeps your notification settings. With
[Telegram session control](telegram.md#session-control), a tmux session also takes
follow-up text and sends approval and question pictures (approvals handled by
automatic review stay silent).

## Antigravity CLI

agent-box checks CLI support and Google OAuth sign-in (`agy login --status`), adds
`--remote-control` and you follow the pairing instructions. Gemini API-key billing,
resumed conversations, explicit settings and remote-agent launches behave as
usual. `agy remote-control` also passes through. Keep the original Herdr pane for
live reattach.

## MiniMax Code

MiniMax [Remote Control](https://agent.minimax.io/docs/code/automation/remote-control.md)
needs the Desktop app, which is unavailable on Linux, and CLI 0.8.8 rejects
`--remote-control`. `agent-box --remote-control mcode` prints a local-only notice
and starts normally; use `agent-box attach` or `agent-box --host attach` from
another terminal on the same machine.
