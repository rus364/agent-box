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
3. In Codex, open `/hooks` and review and trust the agent-box `UserPromptSubmit`
   and `Stop` hooks when prompted. `agent-box config check` reports notification configuration.

Start events are silent and carry no prompt text to Telegram. With
[session control](#session-control), replies to the latest completion notice
and to a current screen follow the same rules as text to the selected session.

| Agent | Start and final notice | Reply while busy / idle | Dialog notices and input checks |
| --- | --- | --- | --- |
| Claude | `UserPromptSubmit` → `Stop` without background tasks, or `StopFailure` | Queue / send | Permission, question and input notices. Terminal text needs an empty editor between two rules. |
| Codex | `UserPromptSubmit` → top-level `Stop` with a transcript path | Queue / send | Local panes need an empty editor. Private Remote Control reports permission and input requests and checks the thread, leaving terminal drafts intact. |
| MiniMax | `UserPromptSubmit` → top-level `Stop` | Queue / send | Permission notices. Answer dialogs in the terminal and clear drafts before sending. |
| Antigravity | `PreInvocation` → `Stop` unless `fullyIdle` is false. Errors always report, cancellations stay silent. | Queue / send | Permission, question and sign-in notices. The busy `esc to cancel` footer requires an empty, framed input with the cursor on it. A list of running background commands may follow the input. |
| Freehand | No start hook. `post_turn` reports success or failure, including interruption or full context. | Refuse / send | No dialog notices. The idle prompt, empty placeholder and shortcuts footer must all be visible. |

Only the Claude and Antigravity hooks tell agent-box when background work
remains. For the other three, waiting for every background task to finish
would require tracking tasks separately. Freehand also lacks a start event
to tie queued text to a running turn. Retry when its prompt is ready.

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
turn hooks. This also applies when a Remote Control launch falls back to the
local terminal. Telegram control supports local Codex launches using
`--no-daemon` and [Codex Remote Control](remote-control.md#codex) sessions
with a private app-server. Local launches without confirmed isolation,
Remote Control fallbacks and external API launches can send outbound notices only.

When you pass Codex's `--remote` to connect to an existing server, that server
runs the turn hooks with its own environment. Agent-box rejects the connection
if you pass `--notify` or opt out of notifications for that launch. To connect,
clear the launch overrides and manage notifications on the server.

Saving or running `agent-box config apply` registers Claude hooks in
`~/.claude/settings.json` and Codex turn hooks in `~/.codex/hooks.json`.
This also covers native CLI launches with `agent-box` on PATH. For headless
Codex, review the hooks in the interactive CLI first. Disabling notifications
or uninstalling removes unchanged agent-box hooks. Customized Claude handlers
stay in place and can still run. Apply and uninstall also remove the
previous marked Codex TOML block when unchanged. A custom Codex `notify` setting
can still send separately.

MiniMax registers temporary `UserPromptSubmit`, `PermissionRequest` and `Stop`
commands in the selected profile's `hooks.json` for agent-box sessions.
Headless launches register completion only. With `mcode exec --cwd`, the notice
shows the selected project's name. Disabled hooks stay disabled. The local observer
receives events from its own MiniMax process and removes unchanged commands
after the last launch exits. It keeps the bot credentials out of the MiniMax
process, browser and hook settings. MiniMax Code 0.8.8 on Linux has no native
phone control.

Antigravity runs `agent-box notify agy` from its native hooks. Interactive
terminal status reports (OSC 7501) send one notice per blocked episode,
including in Herdr Desktop. Both kinds of notice use the launch's host event route.
A standalone native `agy` session can use the configured host credentials.
Existing custom groups in `~/.gemini/config/hooks.json` are preserved.

Freehand 0.1.6 runs `agent-box notify freehand` from `hooks.post_turn`
in the shared `~/.freehand/config.json`. Run `agent-box config apply` on the
host with notifications configured. `replied` and `done` mean success.
Other statuses report failure. The event carries no assistant reply.
If you have no `notify` preference, apply sets it to `off` to avoid a second
local alert on long turns. Disabling Telegram or uninstalling removes only
the unchanged entries agent-box added. Keep `agent-box` on the host PATH.

**Delivery and lifetime.** The bot token and chat ID stay in the host
configuration. The first eligible agent-box launch starts the host
service. Polling starts only with [session control](#session-control) enabled.
Other launches reuse the service across host and workspace sessions,
including Herdr Desktop. A detached tmux session keeps its route until that
session closes. If tmux temporarily fails to answer, the service keeps the route
for up to a minute while it retries. A confirmed paused box keeps its routes
until it resumes or closes. A direct launch can deliver notices while its
launcher is running. If the service stops, running launchers restore their
grants within a few seconds. Until the next turn event the bot accepts text
only when the terminal shows an idle, empty input field, or, under private
Codex control, when the thread reports idle. A detached session has no launcher left, so it loses its route
when the service stops; relaunch it to restore control. The service exits after its last registered session ends and
its queued notices finish. Standalone host hooks and `agent-box notify test` can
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
`/status`, `/screen`, `/usage` and `/help` to the first nonempty unlocalized menu found
for the chat, private chats or the bot default, in that order. It removes
the retired `/send` command and reply-only `/allow` and `/deny` from the chat menu.
Other commands and their descriptions stay intact. Run the command again
to refresh an existing menu.

Send `/help` or `/sessions`. The list shows up to 20 sessions per page and
includes commands for adjacent pages, such as `/sessions 2`. Tap a session or
send `/select 7e28d91c052a` using its ID. Use `/status` to check the selection.

Send `/usage` to see what is left of every enabled subscription limit, with a
bar and the time until reset. It needs no selected session. The bot reads the
same sources as `agent-box usage all`, including your scripts, so the answer can
take several seconds. For built-in providers, `/usage` uses the saved
**Agents → HTTP proxy** settings. The service does not inherit your shell's
`HTTPS_PROXY` and always reads the default configuration directory, not
`AGENT_BOX_CONFIG_DIR`. Limits kept after a failed request show their age. A leading
`~` marks a script value kept from an earlier run. Script text in agent-box's own
format, such as `95/98 · 3h29m/5d14h`, becomes a five-hour and a weekly row. Other
text appears as printed. The answer has
the same indicators in the same order as your other usage displays. Choose
them in **agent-box config → Usage**. In a group chat, everyone can see the bot's
`/usage` replies.

Tap **Screen** or send `/screen` to see the selected session's visible pane.
Agent-box renders a PNG with the terminal's columns, colors and bold text,
without the cursor or scrollback. Open the photo and zoom in to read wide lines.
The embedded public-domain X11 misc-fixed 9×15 font needs no installation.
Missing glyphs appear as boxes. Images outside Telegram's photo limits arrive
as PNG files. If rendering or upload fails, the bot sends the last part of the
pane as text.

Tap **Screen** on a notice or reply to it with `/screen` to see its origin
without changing the selection. Send plain text to the selected session, or
reply to any part of the latest turn report or its screen to target that
session. An unknown or stale reply never falls through to the selection.
Older reports can still show the original pane while the bot remembers them.

You can start the first turn from Telegram. The bot checks for an empty
terminal editor or, for Codex Remote Control, an idle conversation on the
private app-server. If it cannot verify the target, it tells you why.
After a turn finishes or fails, the bot sends text immediately, whether the
session is attached or detached. There is no preview, confirmation or
five-minute deadline.

A Claude `Stop` with a nonempty `background_tasks` list or an Antigravity
`Stop` with `fullyIdle: false` pauses the request. The bot sends one completion
notice at the final stop, even across several background tasks. Each pause
allows queued and new text through and keeps the latest report and current
screen valid for replies. Completion expires those reply targets.
Antigravity calls `PreInvocation` before each model call, including after a
pause. These calls continue the request. A new Claude prompt starts a new
turn and expires screens from the paused turn.

Except for Freehand, the bot queues one message during a turn. Tap **Cancel**
on the acknowledgement to withdraw it. A new accepted message for the same
session replaces it. At the next idle prompt the bot rechecks the target
and tries delivery once. A newer local turn, a reported dialog or session
exit discards the queued text. Queues live in the host service's memory.
If the service missed the start of a running turn, resend when it finishes.
Text starting with `/` or `!` is reserved for commands. Send `/help` for the list.

The bot reacts to your message with 👀 when accepted or queued, 👍 when
delivered and 👎 when refused, cancelled or replaced. It edits its
acknowledgement to show the outcome and remove **Cancel**. A reaction can
be unavailable in your chat without affecting delivery. If input is
unconfirmed, check `/screen` before retrying.

**Codex Remote Control.** The bot checks the private app-server for each new
message and again when queued text is due. It starts a turn only if a single
user conversation is loaded and idle with no active flags. An unconfirmed
message is never retried automatically. The turn appears in the terminal and
leaves any draft intact. Multiline text works independently of tmux paste
support. Use `/screen` to see the pane.

Queued text stays with its original conversation. If Codex still reports it
as busy after the Stop hook, the bot rechecks for up to 10 seconds. You can
still tap **Cancel**. If the conversation stays busy, the message waits for
the next Stop. Switching conversations with `/resume` or `/new` cannot redirect it.

When Codex routes approvals to you, Telegram can answer command and file-change
requests. Tap **Allow** or **Deny** on the notice, or reply `/allow` or `/deny`.
The bot offers only the one-time decisions Codex lists for that request.
If you reply with an unavailable decision, the bot names the available
choice. Use Codex for other decisions. Check the command or file paths
and reason before approving. The buttons expire after 35 seconds including
delivery time. If you answer in the terminal or the ChatGPT app first, the
bot withdraws the buttons. A timeout leaves the Codex dialog open.

If the bot is starting or reconnecting when an approval arrives, the notice
directs you to the terminal or the ChatGPT app. The same applies to permission
grants, questions, MCP forms and approvals the bot cannot show or answer
safely. With `approvals_reviewer = "auto_review"`, Codex sends no approval
requests to the bot.

**Terminal input.** For local Codex and other eligible sessions, the bot
pastes into an empty editor. Clear a draft, close a dialog or leave tmux
copy mode before sending. The bot refuses input if it cannot recognize an
empty editor or the pane changes during delivery. If tmux reports bracketed
paste enabled, the bot accepts multiple lines. If tmux leaves the paste
state unreported, as tmux 3.6 does, use one line. If it reports bracketed
paste disabled, enter text in the terminal.

Claude and Antigravity launches that request [provider Remote Control](remote-control.md),
including native `--remote-control` and Claude's `--rc`, allow selection, screen
capture and eligible Claude hook responses. A phone can start a turn before
the terminal reports any activity. Use the provider app or terminal for
follow-up text, even if setup falls back to a local session. For Telegram
text in these sessions, relaunch with `--no-remote-control` and omit native
remote-control flags.

When a Claude permission notice offers **Allow** and **Deny**, tap a button
or reply `/allow` or `/deny` to that notice. A native Claude MCP form requesting
one unconstrained string can receive a text reply.

For one single-choice Claude question, tap an option or reply to the question
notice with its exact label. The bot ignores capitalization and surrounding
spaces. If several labels match, tap the button. Use **Screen** and answer in
the terminal for multiple questions, multiple selections, an option named
**Screen** or choices too large to show in full. Complex forms and sign-in
also need the terminal.

Claude waits up to 35 seconds for a hook reply, including delivery time.
After that, the same question and permission buttons and replies can still
work. The bot checks the original pane for the question or permission menu
and the numbered option. It sends only that digit. If the pane has changed
or the option cannot be verified, check **Screen**. MCP text replies expire
with the hook.

Claude may ask for permission before showing the question menu. If you get
a separate permission notice with the question and options, **Allow** opens
the menu. Then answer on the original question notice. If the menu is already
visible and the original buttons work, the bot skips the extra notice.
Use `agent-box attach`, `agent-box --host attach` or Herdr Desktop to return
to the terminal if needed.

The Claude Code 2.1.353 probe confirmed that a `PreToolUse` hook matching
`AskUserQuestion` can skip the terminal menu by returning
`permissionDecision: "allow"` with the original tool input in `updatedInput`
and an `answers` mapping from question text to option label. Without a valid
selection the hook prints nothing, leaving the terminal menu in charge.

Direct launches, independently launched hooks, nested `--host` and
reports from a different CLI can deliver notices without a controllable
reply target. Polling stops when the last control-enabled session closes.
At startup and after a connection failure the bot discards queued commands, replies and
button presses, including updates for deleted messages. When it finds a
queued update from the authorized user, it sends one offline notice for that
batch. Resend the commands or tap again. Expired buttons cannot be reused.
