# Telegram

agent-box sends Telegram notices and can control opted-in sessions from the same
chat. For a provider app or web interface, see [Remote Control](remote-control.md).

## Notifications

Before setup, close CLI sessions that poll the bot and disable other bot pollers,
including Claude's Telegram plugin, on host and external-provider launches too.
agent-box masks Claude's Telegram credential directory in new boxes. Stop running
boxes before starting a separate host poller.

1. In **Host → Notifications**, enable them and set the bot token and chat ID
   (`host.notifications.*`).
2. Save and run `agent-box notify test` on the host.
3. In Codex open `/hooks` and trust the agent-box `UserPromptSubmit` and `Stop`
   hooks (and `PermissionRequest` and the question `PreToolUse` hook for dialog
   notices). Do this before headless use. `agent-box config check` reports problems.

| Agent | Notices | Dialogs and text |
| --- | --- | --- |
| Claude | Start, `Stop` after background tasks, or `StopFailure` | Permission, question and MCP form pictures. Reply to fill the text field |
| Codex | Start and top-level `Stop` | Local and private Remote Control dialogs have pictures with session control |
| MiniMax | Start and top-level `Stop` (completion only when headless) | Permission notices. The first row allows matching actions for the whole conversation. Clear drafts before sending |
| Antigravity | Start and `Stop`; waits for background work, errors report, cancellations are silent | Permission, question and sign-in notices |
| Freehand | No start notice; success or failure at turn end, without reply text | No permission prompts; text needs an empty visible prompt |

Start notices are silent and carry no prompt text. A notice shows the CLI, project,
the session's short ID and, when available, a size-limited, sanitized piece of the
answer. Reports over eight messages can be shortened. Managed roles, native
subagents, Codex turns without a transcript path or with a recognized background
transcript, and Claude's idle notifications are silent.

From a host terminal outside a session, `--notify` restores enabled, configured
notices for one launch despite an inherited `AGENT_BOX_NOTIFY_OFF`. Inside a
session or without configured notices, agent-box warns and ignores `--notify`.
Any nonempty `AGENT_BOX_NOTIFY_OFF` suppresses notices.
`--env AGENT_BOX_NOTIFY_OFF=` clears it, while
`--no-notify` or `--env AGENT_BOX_NOTIFY_OFF=1` keeps notices off.

For configured notices or opt-outs, local interactive Codex gets
`--no-daemon` only on versions advertising it. Otherwise the daemon can reuse
another client's hook environment. With Codex `--remote`, the server's hooks
apply. Agent-box warns and continues with `--notify`. It refuses an opt-out
because the server could still send replies to Telegram. Turn notices off on
the server and drop `--no-notify` or clear `AGENT_BOX_NOTIFY_OFF` (including
inherited values), or omit `--remote`. Local Codex launches without
confirmed isolation and Codex external API launches send notices only.

Saving or `agent-box config apply` writes hooks into `~/.claude/settings.json` and
`~/.codex/hooks.json`, so native CLI launches notify too while `agent-box` is on
PATH. Disabling or uninstalling removes unchanged hooks; edited ones stay and can
still run, and a custom Codex `notify` setting can send its own notice. MiniMax
sessions started by agent-box get temporary hooks in the profile.
Antigravity runs `agent-box notify agy` from its own hooks and keeps your groups in
`~/.gemini/config/hooks.json`. Freehand uses `hooks.post_turn` in
`~/.freehand/config.json`. Run `agent-box config apply` on the host. It sets
`notify` to `off` only if absent to avoid a second local alert.

**Delivery and privacy.** The bot token and chat ID stay in the host configuration.
The first eligible launch starts a host service that serves host and box sessions
and ends after the last one. Detaching or pausing a box keeps the route.
An unresponsive tmux gets a minute to recover. If the service stops,
running launchers restore their routes, but a detached session must be
relaunched. A direct launch notifies only while it runs. Delivery uses the host's
**Agents → HTTP proxy** setting, otherwise the launcher's `HTTPS_PROXY` and
`NO_PROXY` (lowercase wins). One poller per bot token keeps the first controlled
launch's proxy. Conflicting chat or user IDs suspend control. Every box started
from the host can receive the event route later without a restart. Nested `--host`
agents inside a box can notify only while the parent session lives. Management
commands, setup and managed roles send nothing.

## Session control

1. Set up [notifications](#notifications) with a private chat (a shared chat
   exposes the replies to its members). Send the bot `/start` and, before the
   poller runs, read your chat and user IDs from `message.chat.id` and
   `message.from.id` in [getUpdates](https://core.telegram.org/bots/api#getupdates).
2. In **Host → Notifications**, enable **Telegram session control**
   (`host.notifications.telegram_control`) and set **Telegram user ID**
   (`host.notifications.telegram_user_id`). The numeric chat ID and positive
   numeric user ID must match on every action.
   Run `agent-box config check`.
3. Relaunch sessions. After turning control off or changing IDs, close existing
   sessions to revoke their grants. Use one poller per bot token.

In a private chat the bot replaces its command list with `/menu`, `/usage` and
`/help`.

- **`/menu`** or `/start` lists sessions (20 per page, ✓ on the selected one);
  tap one to select it and see its pane.
- **`/usage`** shows every enabled limit with time to reset, as
  `agent-box usage all` does; it can take seconds. It uses the saved proxy, not
  your shell's, and the default configuration directory. In a group everyone sees
  the answer.
- **Screen** shows the originating pane without changing selection. Failed image
  delivery can expose pane text instead. **PgUp**/**PgDn** read earlier
  output and **Refresh** returns to the live view and says whether the agent is
  working. Arrows, **Enter**, **Tab**, **Space** and **Esc** go to the terminal
  and update the message. A changed pane normally only refreshes the picture.
  Checks ignore status and animated rows. Leave copy mode or unlock the pane
  first. With an open editor **Enter** submits the draft and **Esc** interrupts
  the pictured turn (in Antigravity and Codex **Esc** also interrupts from a dialog).
- **Text.** Send text to the selected session, or reply to the latest turn report
  or a later screen to target that session; an unknown or stale reply never goes
  to the selected one. Claude, Codex, MiniMax and Freehand take a follow-up into the
  running turn; Antigravity queues it. Text starting with `/` or `!` is reserved
  for commands.
- **Dialogs.** Reply to a dialog picture to fill its field, then tap **Enter**. If
  a menu offers Tab to amend (Antigravity), tap **Tab** first. In a Claude MCP form
  use **Enter** to reach **Accept**, then again. If the dialog closed, nothing was
  sent and a new reply goes as a message.
- **Delivery.** 👍 means delivered, 👎 refused. If unconfirmed, check **Screen**
  before retrying. For terminal input the bot types only into an empty editor and
  may withhold **Enter**: the text can still be there. Clear drafts and leave copy
  mode first. If tmux does not report bracketed paste, send one line; if it is off,
  type in the terminal. Codex private Remote Control needs one loaded user
  conversation without open dialogs. It sends directly, even multiline, keeps
  terminal drafts and never retries an unconfirmed send.

Claude and Antigravity sessions requesting [Remote Control](remote-control.md)
allow selection, screens and dialog keys and replies. Follow-up text stays
disabled even on local fallback. Use the provider app or relaunch with
`--no-remote-control` and no native remote flags (`--remote-control`, Claude's `--rc`).
Direct launches, standalone hooks and nested `--host` send notices without
control. Polling stops with the last controlled session. After a restart or
reconnect the bot discards queued commands and buttons and, if it found one from
you, tells you once: send it again.
