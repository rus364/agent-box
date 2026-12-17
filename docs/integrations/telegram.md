# Telegram

Two separate things share the name, and both are off by default:

- **Control** — driving a live Claude session from your phone — is Anthropic's
  official `telegram@claude-plugins-official` plugin. agent-box only starts
  Claude with it and keeps two sessions from fighting over one bot.
- **Notifications** — one-way messages when an agent session needs you
  or finishes — are agent-box's own.

For native remote access to Claude or Codex without Telegram, see
[Remote Control](remote-control.md).

## Control: the official Claude channel

1. Install and configure the plugin from inside Claude:

   ```text
   agent-box claude
   /plugin install telegram@claude-plugins-official
   /telegram:configure <BOT_TOKEN>
   ```

2. Enable **Agents → Claude → Telegram channel**
   (`agents.claude.telegram_channel`) in `agent-box config`. The menu refuses
   to save it before the plugin and its token exist, and shows the missing
   prerequisites with setup instructions. Press `?` to read and scroll the
   complete instructions if they do not fit on screen.
3. Start a new Claude session and pair your account:

   ```text
   /telegram:access pair <code>
   /telegram:access policy allowlist
   ```

`agent-box config check` verifies agent-box's side: the setting, the installed
plugin, the bot token and which session owns the channel. Pairing and the
access policy live in the plugin and are not checked.

Only one Claude session can poll a bot at a time. agent-box tracks the owner; a
session started while another owns the channel starts normally, just without
Telegram. `--no-remote-control` also keeps one launch off Telegram.

## Notifications

1. Under **Host → Notifications** in `agent-box config`, enable them and set
   the bot token and chat ID (`host.notifications.*`).
2. Save, then try it: `agent-box notify test`.

| Agent | You are notified when |
| --- | --- |
| Claude | It waits for input, needs a permission, completes or fails |
| Codex | A turn completes, with the final assistant message |
| MiniMax | A permission is requested or a turn finishes, with project name and status only |
| Antigravity | A turn finishes or fails, or the interactive session requests permission, input or sign-in |

Claude and Codex messages include sanitized, length-limited text. Code with
ambiguous link, table or fence boundaries can show escaped markup. An oversized
message is replaced by an explicit notice. While a Claude session owns the
Telegram channel, its interaction notifications are suppressed (the channel
already relays them), but completion and failure still arrive. Notifications are
one-way: nothing is read back from Telegram.

`--notify` enables configured notifications for one launch from the host,
even when the shell or saved environment sets `AGENT_BOX_NOTIFY_OFF=1`.
`--no-notify` or an explicit `--env AGENT_BOX_NOTIFY_OFF=1` on that launch
keeps them off. The next launch uses its own environment and saved settings.

**What is installed.** Saving or `agent-box config apply` adds agent-box's
hooks to Claude's `~/.claude/settings.json` and a marked
`notify = ["agent-box", "notify", "codex"]` block at the top of
`~/.codex/config.toml`. This covers `codex`, `agent-box --host codex` and boxes
that load that configuration, provided `agent-box` is on the host's PATH. An
existing different Codex `notify` setting is kept with a warning. Disabling or
uninstalling removes only agent-box's own hooks and its unchanged block.
Managed workflow delegates run Codex without your user configuration and send
no notifications.

MiniMax registers temporary `PermissionRequest` and `Stop` commands in the
selected profile's `hooks.json` for agent-box sessions. Disabled hooks stay
disabled. The local observer receives status from that process only and
removes unchanged commands after the last launch exits. It keeps the bot
credentials out of the MiniMax process, browser and hook settings. Respond
to prompts in the terminal. Phone control is unavailable with MiniMax Code
0.8.8 on Linux.

Antigravity uses the `agent-box notify agy` command from its native `Stop`
hook. Canceled turns are silent. Interactive terminal status reports also send
one notice per blocked episode. Herdr Desktop forwards the same OSC 7501 status
to Desktop. For agent-box launches, both kinds of notice require a token and
chat ID passed to the session, including for `--host agy` inside another
agent-box session.
A standalone native `agy` session can use the configured host credentials.
Existing custom groups in `~/.gemini/config/hooks.json` are preserved.

**Where the token goes.** The bot token stays in
`~/.config/agent-box/config.json` (mode 0600). Boxes never see that file; they
receive only the token and chat ID, and only while notifications are usable.
A box pane receives them through a private one-use file, keeping them out
of the shared tmux server. Inside a workspace, a nested `--host` session
can reuse only the complete pair passed to its parent. Environment
overrides cannot supply or redirect it. Help, version and login commands
receive neither value. Managed workflow roles drop both variables.
Use `--no-notify` to disable notices for one launch.
