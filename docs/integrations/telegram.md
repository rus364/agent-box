# Telegram

Agent-box sends Telegram notices and can control opted-in sessions from the
same chat. For access through a provider app or web interface, see
[Remote Control](remote-control.md).

## Notifications

For fresh setup, close any CLI sessions polling the bot and disable independently
installed bot pollers in their own settings, including Claude's optional Telegram
plugin. Do this for host and external-provider CLI launches as well. Agent-box
masks Claude's existing Telegram credential directory when starting a box. Stop
running boxes before setting up a separate host poller.

1. Under **Host → Notifications** in `agent-box config`, enable them and set
   the bot token and chat ID (`host.notifications.*`).
2. Save, then run `agent-box notify test` from the host to check bot delivery.
3. In Codex, open `/hooks` and review and trust the agent-box `Stop` hook when
   prompted. `agent-box config check` reports notification configuration.

| Agent | You are notified when |
| --- | --- |
| Claude | A foreground permission or input dialog opens, or a top-level turn finishes or fails |
| Codex | A top-level turn with a transcript path finishes after you trust the native hook |
| MiniMax | The terminal needs permission or a top-level turn finishes |
| Antigravity | A turn finishes or fails, or the interactive session requests permission, input or sign-in |

Completion notices include sanitized, size-limited assistant text when available.
An oversized report can be replaced by a short notice. Managed workflow roles,
native subagents, Codex turns without a transcript (such as ambient suggestions),
Codex background threads identified by their transcript header and Claude's
generic idle notifications are silent. An unreadable or unfamiliar Codex
transcript keeps the notice.

`--notify` enables configured notifications for one launch from the host,
even when the shell or saved environment sets `AGENT_BOX_NOTIFY_OFF=1`.
`--no-notify` or an explicit `--env AGENT_BOX_NOTIFY_OFF=1` on that launch
keeps them off. Each launch reevaluates the shell environment and saved settings.
For interactive Codex launches with configured notifications or an opt-out,
agent-box uses `--no-daemon` when the installed CLI supports it. The shared
Codex server can otherwise reuse the first client's environment for later
Stop hooks. This also applies when a Remote Control launch falls back to the
local terminal. Telegram control requires a local Codex launch using
`--no-daemon`. Local launches without confirmed isolation, API/external
provider launches, and Codex phone-control launches can still send outbound
notices. See [Codex phone access](remote-control.md#codex) for launch options.

When you pass Codex's `--remote` to connect to an existing server, that server
runs the Stop hook with its own environment. Agent-box rejects the connection
if you pass `--notify` or opt out of notifications for that launch. To connect,
clear the launch overrides and manage notifications on the server.

Saving or running `agent-box config apply` registers Claude hooks in
`~/.claude/settings.json` and the Codex `Stop` hook in `~/.codex/hooks.json`.
This also covers native CLI launches with `agent-box` on PATH. For headless
Codex, review the hook in the interactive CLI first. Disabling notifications
or uninstalling removes unchanged agent-box hooks. Customized Claude handlers
stay in place and can still run. Apply and uninstall also remove the
previous marked Codex TOML block when unchanged. A custom Codex `notify` setting
can still send separately.

MiniMax registers temporary `PermissionRequest` and `Stop` commands in the
selected profile's `hooks.json` for agent-box sessions. Headless launches
register completion only. With `mcode exec --cwd`, the notice shows the
selected project's name. Disabled hooks stay disabled. The local observer
receives events from its own MiniMax process and removes unchanged commands
after the last launch exits. It keeps the bot
credentials out of the MiniMax process, browser and hook settings. Respond
to MiniMax dialogs in the terminal. Telegram can send follow-up text after
a supported turn. MiniMax Code 0.8.8 on Linux has no native phone control.

Antigravity uses the `agent-box notify agy` command from its native `Stop`
hook. Canceled turns are silent. Interactive terminal status reports also send
one notice per blocked episode. Herdr Desktop forwards the same OSC 7501 status
to Desktop. Both kinds of notice use the launch's host event route.
A standalone native `agy` session can use the configured host credentials.
Existing custom groups in `~/.gemini/config/hooks.json` are preserved.

**Delivery and lifetime.** The bot token and chat ID stay in the host
configuration. The first eligible agent-box launch starts the host
service. Polling starts only with [session control](#session-control) enabled.
Other launches reuse the service across host and workspace sessions,
including Herdr Desktop. A detached tmux session keeps its route until that
session closes. If tmux temporarily fails to answer, the service keeps the route
for up to a minute while it retries. A confirmed paused box keeps its routes
until it resumes or closes. A direct launch can deliver notices while its
launcher is running. The service exits after its last registered session ends and its
queued notices finish. Standalone host hooks and `agent-box notify test` can
send from the host configuration.

Launches and the host commands `agent-box notify test` and `agent-box notify menu`
use the host's **Agents → HTTP proxy** setting, including its bypass list. With
that setting disabled, they use the launcher's `HTTPS_PROXY` and `NO_PROXY`
(the lowercase variables take
precedence). The launcher resolves whether to bypass the proxy for
`api.telegram.org` and gives the service its choice privately. Other sessions
and workspace environment overrides cannot change a launch's delivery proxy.
For session control, one poller serves each bot token and keeps the first
control-enabled launch's proxy for the poller's lifetime. Launches with the same
chat and user IDs can join through different delivery proxies. Conflicting chat
or user IDs suspend control until only one identity remains.

Every workspace box started from the host gets its own read-only event
directory. It starts empty, so you can opt in on a later launch without
restarting that box. The service publishes a socket there while the workspace
has at least one live grant, including grants retained by detached panes.
Each eligible launch gets its own grant. The host launcher selects the
destination and records the originating session. A nested `--host` agent in a managed
workspace can send outbound notices only while its parent session lives, even
if the nested agent has its own tmux pane. Launch separately from a host
terminal for independent detach and delivery. Management commands, guided
setup for MiniMax and Antigravity, and managed workflow roles have no event
grant. Stop all existing workspace boxes and `--host` sessions before
relaunching to adopt the new transport and clear the old notification environment.

## Session control

1. Set up [notifications](#notifications) and use a private chat with your bot
   for terminal contents. Send the bot `/start`. Before launching the poller,
   read your chat ID and user ID from `message.chat.id` and `message.from.id`
   in [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates).
   Keep the bot token private. A shared chat can expose responses to its members.
2. In **Host → Notifications**, enable **Telegram session control**
   (`host.notifications.telegram_control`) and set **Telegram user ID**
   (`host.notifications.telegram_user_id`). Control requires a numeric chat
   ID and a positive numeric user ID. Both must match on every action.
   Run `agent-box config check` after saving.
3. Relaunch your sessions to pick up the grant. Stop and relaunch workspace
   boxes started before host event routing was available. Close existing
   control-enabled sessions to revoke their grants after turning control off
   or changing the IDs. Use one poller per bot token.

Optionally run `agent-box notify menu` on the host. It requires session control
and a positive private chat ID equal to your user ID. Telegram stores the menu
for that chat across restarts. It adds any missing entries for `/sessions`,
`/status`, `/screen` and `/help` to the first nonempty unlocalized menu found
for the chat, private chats or the bot default, in that order. It removes
the reply-only commands `/send`, `/allow` and `/deny` from the chat menu.
Other commands and their descriptions stay intact. Run the command again
to refresh an existing menu.

Send `/help` or `/sessions`. The list shows up to 20 sessions per page and
includes commands for adjacent pages, such as `/sessions 2`. Tap a session or
send `/select 7e28d91c052a` using its ID. Use `/status` to check the selection.

Tap **Screen** or send `/screen` to see the selected session's visible pane.
Agent-box renders a PNG with the terminal's columns, colors and bold text,
without the cursor or scrollback. Open the photo and zoom in to read wide lines.
The embedded public-domain X11 misc-fixed 9×15 font needs no installation.
Missing glyphs appear as boxes. Images outside Telegram's photo limits arrive
as PNG files. If rendering or upload fails, the bot sends the last part of the
pane as text.

Tap **Screen** on a notice or reply to it with `/screen` to see its origin
without changing the selection. Screens requested from an earlier turn are
read-only. A reply to any part of a recent report goes to that report's
session, including when another session is selected.

For a follow-up, detach the terminal before the turn finishes. Reply with your
proposed text to the completion notice or to a screen that invites a preview.
The bot shows the exact stored proposal under **Text to send** and the full
snapshot under **Current pane**. Verify the text and check that the editor is
empty and idle, then tap **Send** or reply `/send` to that preview within 45
seconds. Send a new reply to the notice or screen to change the proposal.
Return to the terminal if the preview is too large or you see a draft or dialog.

You have up to five minutes after completion to submit text. The pane must
stay detached, out of copy mode and accepting input, with no local activity or
newer turn. The preview is valid for the captured frame and the most recent
proposal. A successful send consumes the turn. A stale confirmation cannot
refresh its preview. If the frame changes, review the pane before proposing
the text again. Return to the terminal for an expired or used turn, local
activity, or an unsupported prompt.

If tmux reports bracketed paste enabled, the bot accepts multiple lines. If
tmux leaves the paste state unreported, as tmux 3.6 does, use one line. If it
reports bracketed paste disabled, enter text in the terminal. Text starting
with `/` or `!` is reserved for commands. Send `/help` for the command list.
Unquoted text and commands sent without a required reply get a short hint.

Claude and Antigravity launches that request [provider Remote Control](remote-control.md),
including native `--remote-control` and Claude's `--rc`, allow selection, screen
capture and eligible Claude hook responses. Codex phone-control launches send
outbound notices only. A phone can start a turn before tmux or the Stop hook
reports any activity. Use the provider app or terminal for follow-up text, even
if provider setup falls back to a local session. For Telegram text, relaunch
with `--no-remote-control` and omit native remote-control flags.

When a Claude permission notice offers **Allow** and **Deny**, tap a button
or reply `/allow` or `/deny` to that notice. A native Claude MCP form requesting
one unconstrained string can receive a text reply.

For one single-choice Claude question, tap the option you want on its notice.
Use **Screen** and answer in the terminal for multiple questions, multiple
selections, an option named **Screen** or choices too large to show in full.
Complex forms and sign-in also need the terminal.

Claude waits up to 35 seconds for each supported request, including delivery
time. A button can answer only the pending request on its original pane.
After a timeout or cancellation, check **Screen** and respond in the terminal
if needed. Use `agent-box attach`, `agent-box --host attach` or Herdr Desktop
to return.

The Claude Code 2.1.353 probe confirmed that a `PreToolUse` hook matching
`AskUserQuestion` can skip the terminal menu by returning
`permissionDecision: "allow"` with the original tool input in `updatedInput`
and an `answers` mapping from question text to option label. Without a valid
selection the hook prints nothing, leaving the terminal menu in charge.

Direct launches, independently launched hooks, nested `--host` and
reports from a different CLI can deliver notices without a controllable
reply target. Desktop panes support screen capture and native decisions while
attached. Text entry needs a detached completion and a confirmed preview.
Polling stops when the last control-enabled session closes. At startup and
after a connection failure the bot discards queued commands, replies and
button presses, including updates for deleted messages. When it finds a
queued update from the authorized user, it sends one offline notice for that
batch. Resend the commands or tap again. Old buttons keep their original expiry.
