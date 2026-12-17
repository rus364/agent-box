# Telegram

Agent-box sends outbound Telegram notices. To follow and drive a session from
its provider app or web interface, see [Remote Control](remote-control.md).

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
| Codex | A top-level turn finishes after the native hook has been trusted |
| MiniMax | The terminal needs permission or a top-level turn finishes |
| Antigravity | A turn finishes or fails, or the interactive session requests permission, input or sign-in |

Completion notices include sanitized, size-limited assistant text when available.
An oversized report can be replaced by a short notice. Managed workflow roles,
native subagents and Claude's generic idle notifications are silent.

`--notify` enables configured notifications for one launch from the host,
even when the shell or saved environment sets `AGENT_BOX_NOTIFY_OFF=1`.
`--no-notify` or an explicit `--env AGENT_BOX_NOTIFY_OFF=1` on that launch
keeps them off. Each launch reevaluates the shell environment and saved settings.
For interactive Codex launches with configured notifications or an opt-out,
agent-box uses `--no-daemon` when the installed CLI supports it. The shared
Codex server can otherwise reuse the first client's environment for later
Stop hooks. This also applies when a Remote Control launch falls back to the
local terminal. See [Codex phone access](remote-control.md#codex) for launch options.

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
to prompts in the terminal. Phone control is unavailable with MiniMax Code
0.8.8 on Linux.

Antigravity uses the `agent-box notify agy` command from its native `Stop`
hook. Canceled turns are silent. Interactive terminal status reports also send
one notice per blocked episode. Herdr Desktop forwards the same OSC 7501 status
to Desktop. Both kinds of notice use the launch's host event route.
A standalone native `agy` session can use the configured host credentials.
Existing custom groups in `~/.gemini/config/hooks.json` are preserved.

**Delivery and lifetime.** The bot token and chat ID stay in the host
configuration. The first eligible agent-box launch starts an outbound-only
host service. Other launches reuse it across host and workspace sessions,
including Herdr Desktop. A detached tmux session keeps its route until that
session closes. If tmux temporarily fails to answer, the service keeps the route
for up to a minute while it retries. A confirmed paused box keeps its routes
until it resumes or closes. A direct launch can deliver notices while its
launcher is running. The service exits after its last registered session ends and its
queued notices finish. Standalone host hooks and `agent-box notify test` can
send from the host configuration.

Each launch and `agent-box notify test` use the host's **Agents → HTTP proxy**
setting, including its bypass list. With that setting disabled, they use the
launcher's `HTTPS_PROXY` and `NO_PROXY` (the lowercase variables take
precedence). The launcher resolves whether to bypass the proxy for
`api.telegram.org` and gives the service its choice privately. Other sessions
and workspace environment overrides cannot change it.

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
