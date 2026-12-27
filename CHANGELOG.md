# Release notes

## 0.7.0

- Under **Agents**, each supported CLI now has a separate global **Bypass
  permissions (--host)** switch. Commands can run with your host permissions. Claude
  Code and Antigravity skip permission prompts. Codex skips approvals and
  sandboxing, which can prevent remote `/resume`. MiniMax Code has separate
  host and container switches for `exec --permission full` only. Its TUI
  has no bypass flag. Freehand already runs without sandboxing or approval
  prompts. All new switches default to off. Existing container choices stay
  independent, explicit permission options win and managed roles keep their
  policies. See [CLI permissions](docs/configuration.md#defaults).
- Opt in to [Shared memory (Funes)](docs/integrations/funes.md) under
  **Agents → General** to let all five CLIs search local history across
  projects on the host and in workspace boxes. Ordinary launches index
  Claude Code, Codex and Antigravity CLI sessions in the background.
  New indexes use a multilingual model. Existing unbound local databases
  keep their data and model. Install `jq` on the host, save the setting
  and reopen host sessions. Run `agent-box stop` and relaunch affected boxes.
- Antigravity workflow launches in verified linked worktrees now correct a
  zero Bash umask so `git add` can leave the index safe for the next launch.
  Git sharing settings still apply. Reopen host sessions or run `agent-box stop`
  and relaunch boxes. For custom shells or an index already writable by others,
  follow the [recovery steps](docs/integrations/antigravity.md#recover-a-linked-worktree).

## 0.6.8

- Fixed a regression in 0.6.7 that could cause an HTTP 400 error on the first
  request in an interactive Codex workflow session, even if you never launched
  a subagent. agent-box now leaves the reserved `spawn_agent` schema to Codex.
- You can still choose Fast or standard speed for a Codex subagent. If
  `spawn_agent` lacks `service_tier`, the coordinator uses the printed
  `managed_retry` command to launch the subagent at your chosen speed.
- After updating agent-box, reopen host sessions. For running boxes, save
  your work, run `agent-box stop` and relaunch each box to pick up the fix.

## 0.6.7

- **Keep a managed review running if the waiting command exits.** Use
  `agent-box workflow review TASK --keep-running`. If the connection drops,
  run `agent-box workflow inspect TASK` and follow the result command to
  retrieve the verdict without launching another review. Ctrl+C still
  cancels a foreground review. If the provider fails after disconnection,
  detailed diagnostics may be unavailable.
- **Set speed per Codex subagent.** In new workflow sessions, a native Codex
  subagent can run Fast while the coordinator runs at standard speed, or vice
  versa. If the spawn tool lacks `service_tier`, the coordinator retries with
  a managed launch.
- **Choose speed for any workflow model, provider or named API.** The menu,
  session pins and `--model` accept `inherit` (the default), `standard` (turn
  Fast off) and `fast` (request Fast). Changing models keeps your speed choice.
- Codex and Claude Code can request either speed through named APIs. Claude
  Code needs a managed launch for explicit speed. Freehand supports both
  speeds with OpenAI Responses and named OpenAI Chat endpoints. The CLI and
  endpoint determine availability and cost.
- When a CLI cannot set the requested speed, agent-box warns you and runs
  the same model at its default speed. This applies to MiniMax Code,
  Antigravity CLI and Freehand's Anthropic API route. Saved settings and
  session pins stay unchanged. The coordinator keeps your chat choice until
  you change it or end the session. Each `--model` applies to one launch.
  [Models and routing](docs/integrations/workflow.md#models-and-routing)
- **Freehand 0.2.0.** For managed Freehand roles on the host, install
  `freehand-ai==0.2.0`. The next new box automatically rebuilds a stale
  workspace image even if Freehand is disabled. To rebuild ahead of time,
  run `agent-box build`.
- No configuration reset is needed. Current sessions keep running. When you
  finish, reopen host sessions and run `agent-box stop` before relaunching
  existing workspace boxes.

## 0.6.6

- **Use Fast with new Codex and Claude models.** You can now save Fast for
  any built-in model ID. The provider determines availability and cost.
- **Ask for Fast in chat.** For example, ask for GPT-6.3 Astra with xhigh
  effort and Fast for reviews. The coordinator keeps that choice for the
  session until you change it. Switching to standard speed keeps the model
  and effort.
- Workflow `--model` and the `--worker`, `--scout`, `--reviewer` and `--sync`
  launch options accept a speed suffix with or without effort, such as
  `codex:gpt-6.3-astra:xhigh:fast` or `claude:opus:standard`. Both speeds
  run managed. Omit speed to inherit it.
- If a model ID itself ends in `:fast`, `:standard` or `:inherit`, append
  `:default` to keep that suffix literal, as in `codex@lab:org/model:fast:default`.
- No configuration reset is needed. Reopen host sessions and use
  `agent-box stop` before relaunching existing workspace boxes.

## 0.6.5

- **Work continues when a model fails.** The next model in the list takes over the
  worker, scout, review or plan sync, keeping edits and tracker updates already
  made. This works with every provider. A model you name yourself and the final
  reviewer still have no substitute.
- **Fewer refusals, more next steps.** agent-box now does the obvious thing itself:
  - `workflow begin` starts a task from Backlog, continues your own In progress
    task and moves to a separate worktree when the checkout has other edits.
  - `workflow validate` merges a moved base branch in a managed worktree when there
    are no conflicts.
  - A launch retries when a box, cluster or host session is just starting or
    stopping. `config apply`, MiniMax Code and Antigravity launches retry when
    another program saves the same settings file, and keep that edit.
  - Optional parts such as link forwarding, notifications or a locked `glab`
    keyring no longer stop a launch. A warning says what is missing.
  - `workspaces rm` skips a workspace in use and removes the others.
  - Setup for another tracker provider works in a repository that is already bound.
  - `--links` in a running box without link forwarding warns and joins it.
  - `--help` works for every command and starts nothing.
- **Reviews, scouts and plan sync use your session's own subagent more often.**
  Antigravity or Freehand elsewhere in the model list no longer forces a separate
  process: only the selected model matters. A model you name for a review or plan
  sync, or set at launch with `--reviewer` and similar options, runs on the
  subagent too when it is set up for that model. Reordering a list no longer turns the
  subagent off in open sessions.
  [Models and routing](docs/integrations/workflow.md#models-and-routing)
- **Commands are faster.** Tracker and workflow commands ask the server and Git
  fewer questions: `workflow inspect` took 1.9 seconds instead of 3.4 on our
  machine, `config show` 0.4 instead of 0.7.
- **A new workspace box starts sooner.** It was ready in 4.4 seconds instead of 7.2
  on our machine, mostly because agent-box now asks Podman for host details once.
- **Searching finished tasks on GitHub is faster.** On a slow connection it took 21
  to 28 seconds instead of 41 to 81.
- **A failed tracker search no longer discards a finished plan sync.** The result is
  accepted with a warning. Failed reads of tasks and comments still reject it. A
  tracker call may now take 10 minutes instead of 90 seconds; Freehand allows
  only about 2.
- **Shorter documentation and agent instructions.** The pages, skills and role rules
  are about half as long, match the code and no longer contradict each other.
- An exhausted Antigravity limit is reported as a limit, so other models can take
  over where that is safe. A refused Freehand request shows the HTTP status.

- The workspace image is rebuilt once after the update.
- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions.

## 0.6.4

- **MiniMax and Antigravity logins from the host work in every new box.** Sign in
  once on the host or in a box. This is on by default, so every process in a box
  can use these logins. Conversations, databases and settings stay separate for
  each workspace. A different Antigravity account chosen inside a box is kept.
  The `--mcode-state` and `--agy-state` options are gone: remove them from your
  commands and aliases.
  [MiniMax Code](docs/usage.md#minimax-code),
  [Antigravity CLI](docs/usage.md#antigravity-cli)
- **Name a model for any role during a session.** Ask the coordinator to use a
  model for workers, scouts, reviews or plan sync, and it does so until you change
  it. Your configuration stays as it is.
  [Switching models](docs/integrations/workflow.md#switching-models-during-a-session)
- **MiniMax and Antigravity workers can run commands and tests.** They now work
  with ordinary file and command tools, like Codex and Claude, and no longer need
  `--write-path`. Pass it only to restrict a worker to certain files. Freehand
  keeps its limited file tools and can now edit the whole checkout without it.
- **You choose what happens when the final reviewer cannot run.** The first PASS is
  kept, and you can try again later, name another model or accept the work
  yourself.
- **Reorder lists with the Left and Right arrows.** In `agent-box config`, they move
  the selected model or Usage item right in the list. The move actions inside
  items are gone. Press Esc to leave these lists.
- Managed workers are told about the time limit and get a notice 10 minutes before
  it, so they can finish with a report.
- A finished worker or scout answer is no longer lost because of an unexpected
  detail in the CLI's output. If a run fails after writing an answer, the error
  says where that answer is saved.
- A review rejected only for the form of its findings gets one request to restate
  them instead of being discarded.

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions.

## 0.6.3

- A Telegram reply is sent even if the session draws the pasted text up to
  4 seconds late, for example on a busy computer. Before, it could stay unsent in
  the editor.
- **The bot's command list updates itself.** When session control connects in a
  private chat, the bot sets the list to `/menu`, `/usage` and `/help` and
  removes entries left by other tools. `agent-box notify menu` is gone.
  [Telegram session control](docs/integrations/telegram.md#session-control)
- **Choose an Antigravity model and effort separately.** The model picker shows
  each model from `agy models` once, and the effort menu offers the levels listed
  for it. Saved IDs that include a level keep working. If the list does not tell
  a model's levels, every level stays available.
- A coordinating Antigravity session now gets advice on when to use its own
  subagents, `/swarm` and `run_workflow`, and when `agent-box workflow` commands
  work better. [Orchestration in Antigravity](docs/integrations/antigravity.md#orchestration-in-antigravity)

## 0.6.2

- **Send Telegram replies during a turn.** Text goes straight to the session
  instead of waiting in the bot's queue, so a finished background task can no
  longer discard it. Claude, Codex, MiniMax and Freehand take it into the running
  turn. Antigravity runs it next. The queue and its **Cancel** button are gone.
  Open dialogs and local drafts still refuse text. If the bot cannot confirm that
  the text was sent, it says so: tap **Screen** to check the editor.
  [Telegram session control](docs/integrations/telegram.md#session-control)
- A reply to a picture of a working session still arrives if the turn ends first.
- **Esc** on an old picture no longer interrupts a turn started after it.
- **Connect to chosen personal browser profiles without a click.** Enable
  **Connect without confirmation** globally or for one project. It starts off
  and requires no extra setup. Use **Profiles** to limit which signed-in profiles
  sessions can act in without a click. agent-box reads only the Playwright
  extension's token from local storage on the host and never saves it. The
  browser receives the token on its command line. If the token cannot be read,
  the consent page opens with a 45-second deadline. After rotating a
  token, allow about a minute for agent-box to see the new one. Turn off the
  checkbox for new sessions and disconnect current clients.
  [Setup, limits and revocation](docs/integrations/browser.md#connect-without-confirmation)
- **Playwright MCP 0.0.88.** The browser image moves from 0.0.83. Tabs can be
  isolated from each other by name, find results can be limited, and request
  history survives navigation. Long sessions keep at most 1,000 requests per tab.
  Through the personal browser extension, agents can no longer change browser-wide
  data such as cookies. The first launch downloads the new image. Keep the
  extension up to date: the connection now uses its protocol version 3.

## 0.6.1

- **Answer every dialog from Telegram.** With session control on, permission
  requests, questions and forms of Claude, Codex, Antigravity and MiniMax arrive
  as a picture of the terminal with keys under it: arrows, Enter, Tab, Space, Esc,
  PgUp and PgDn. A tap goes to the terminal and updates the same message. If the
  screen has changed since the picture, an answer is held back and the picture is
  refreshed. The keys replace the **Allow** and **Deny** buttons and the
  `/allow` and `/deny` commands.
  [Telegram session control](docs/integrations/telegram.md#session-control)
- Reply with text to a dialog picture to fill its text field, then tap **Enter**.
- Local Codex sessions now report their dialogs too, including those that fall
  back from Remote Control. Open `/hooks` in Codex and trust the new agent-box
  hooks once.
- `/menu` lists your sessions as buttons and opens the picture of the one you tap.
  **Refresh** updates a picture and tells whether the agent is working or idle.
  `/sessions`, `/select`, `/status` and `/screen` are gone. Run
  `agent-box notify menu` to refresh the command list of your private chat.
- Notices name the kind of event, the CLI, the project and the session at a glance.
- Text sent after you declined a request or interrupted a turn no longer waits in
  the queue forever.
- Antigravity no longer reports "Sign-in required" at every start.

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions.

## 0.6.0

Changes that need your attention:

- The personal browser setting `host.personal_browser.profile` is now the list
  `host.personal_browser.profiles`. The old value is ignored, so choose your
  profile again in `agent-box config`; until then, the last-used profile is used.
- `agent-box config ai` is gone. Open a session in the project and ask the agent
  to "set up agent-box here".
- Skills for Kubernetes, containers, AWS and Yandex Cloud are installed with
  their tools, and `ab-setup` with any saved settings. Turn off **Host → Tool
  skills** (`host.tool_skills`) if you do not want the tool skills.
- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions. The first new box rebuilds the image; with the `aws`
  tool group this also makes `aws help` work.

New:

- **Several browser profiles.** An agent can use several of your Chrome and
  Chromium profiles in one session: tick them in the menu, or choose all.
  agent-box finds the profiles and shows their names. The agent names a profile
  for each action, each profile asks for its own consent, and a missing
  Playwright extension can be installed during the session. With one profile the
  tools stay as they were.
  [Several profiles](docs/integrations/browser.md#several-profiles)
- **Personal settings for one project.** `agent-box config --personal` keeps
  your own choices for a project on this host, outside the repository. They can
  narrow or widen what you set globally, such as browser profiles, credentials,
  tools or the workflow.
  [Personal project settings](docs/configuration.md#personal-project-settings)
- **Setup by asking.** The `ab-setup` skill goes through every group of settings,
  proposes values for your goals, previews the changes and asks before it writes.
  `agent-box config describe` now lists each external API once, with commands for
  its settings and models.
  [Project setup](docs/configuration.md#set-up-a-project-with-an-agent)
- **Tool skills.** Short skills tell agents what they get wrong with these tools
  inside agent-box: which cluster or account a command reaches, how a local image
  gets into the project's cluster, what nested Podman cannot do.
  [Tool skills](docs/integrations/skills.md#tool-skills)
- **Parallel tasks without delegation.** With worktrees on and worker delegation
  off, the coordinator implements one task itself and can give the others to the
  configured workers. [Workflow](docs/integrations/workflow.md#git-worktrees)
- **Fixes go to the worker.** With delegation on, a review result with findings
  names the command that hands them to the worker, and the agent edits directly
  only within one stated limit: one production file and about ten lines. Merge
  conflicts follow the same rule.
  [Workflow](docs/integrations/workflow.md)
- **Dismissing findings.** `workflow.review.dismiss` (off by default) lets the
  coordinator dismiss a LOW or MEDIUM review finding with a recorded reason. HIGH
  and CRITICAL stay with the reviewer and you.
  [Reviews](docs/integrations/workflow.md#review)

Fixed:

- After an accepted review, a small fix no longer needs a new round only because
  it touches several files, such as the code and its test. Line limits and
  sensitive paths still apply.
- MiniMax Code works from version 0.8.8 on, without an upper limit. Before,
  updating to 0.9 made agent-box skip it.
- The latest review result of every task is kept. Before, the rounds of one task
  could remove the results of others.
- A finished Codex answer is no longer lost when one of its reads has no recorded
  end.
- A box opened from a linked worktree gets the repository's Git directory, so Git
  works there. A task worktree also sees the main checkout's project settings and
  tracker binding, read-only.
- Repository paths that contain a comma no longer stop a box from starting.

## 0.5.6

- A managed reviewer that opens an image or another file it cannot read as text
  no longer loses its verdict. Before, the finished review was discarded as
  `invalid-report` and counted toward the two-failure stop. The reviewer now
  names the file in its coverage note and judges the rest of the change. Damaged
  review pages still leave only INCONCLUSIVE.
  [Reviews](docs/integrations/workflow.md#review)

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions.

## 0.5.5

- Cleanup after finish and landing now reads `workflow.cleanup_ignored_paths`,
  `workflow.cleanup_local_branches` and `workflow.cleanup_remote_branches` from
  the project settings in the main checkout. Before, it used the task branch's
  copy, so branches created before you changed a setting ignored the change.
  If the main checkout has no `.agent-box.json`, the task's settings still
  apply. If that file is invalid, or cleanup cannot confirm that it is absent
  (for example, a box cannot see it), the worktree and branches are kept with
  the reason.
  [Managed checkout cleanup](docs/integrations/workflow.md#landing)

- `agent-box version`, `-v` and `-V` now print the agent-box version, as
  `--version` does. Before, `-v` and `-V` started the default agent, and
  `version` was refused. To ask an agent for its version, name it:
  `agent-box codex --version`. [Usage](docs/usage.md)

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions.

## 0.5.4

- Finished task worktrees are now removed from inside a workspace box too.
  Before, a box always left the checkout behind and asked for a retry on the
  host. Workflow locks still protect agent-box work running elsewhere, but a box
  cannot see a terminal or editor open in the checkout on the host.
  [Managed checkout cleanup](docs/integrations/workflow.md#landing)

- New setting `workflow.cleanup_ignored_paths` (empty by default) lists globs of
  ignored files your project can always regenerate, such as `target/**`. Cleanup
  may delete them with a finished worktree, as it already does with tool caches,
  installed dependencies and files identical to the main checkout. Other ignored
  files still preserve the worktree. Set it globally or in `.agent-box.json`.
  [Settings](docs/integrations/workflow.md#settings)

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes and
  reopen host sessions. Do this before adding the new setting to
  `.agent-box.json`, because older versions refuse unknown project fields.

## 0.5.3

- Unfinished task branches are now backed up to origin. With
  `workflow.auto_push` on (default), `workflow validate` pushes the task branch
  before running checks, in both merge modes. Finishing a subtask also pushes
  its parent. A failed push is only a warning, except that in GitHub mode with
  GitHub integration and `auto_push` on, finish still requires the parent push
  to succeed. Branches become visible to everyone who can read the repository,
  and a push can start CI configured for every branch. Turn `auto_push` off
  globally or in a project to disable these backups. Turn
  `workflow.cleanup_remote_branches` on to delete them after integration.
  [Settings](docs/integrations/workflow.md#settings)

- `workflow.pause_push` is removed. Pause follows `workflow.auto_push`, and
  `--push` or `--no-push` still decides for one pause. Global settings that
  contain the old option still load without it. Remove it from a repository's
  `.agent-box.json`, where it is now refused.

- With `workflow.cleanup_remote_branches` on (off by default), cleanup deletes
  a finished subtask's branch once the published parent or base contains it.
  When origin fetches from where it pushes, cleanup also removes the local
  `refs/remotes/origin/` ref that made a deleted branch look alive.

- Subtask commands warn when the parent branch has drifted from the base and
  name the conflicting files.

- agent-box commits its own `AGENTS.md` updates. In local merge mode, a host
  launch on the base branch commits only the managed block. With `auto_push` it
  also publishes the commit, and waits for a later launch if origin differs from
  the local base or cannot be reached. In GitHub mode, the update is the first
  commit of a new parent branch. Your own edits and staged files stay as they
  are. An older agent-box leaves newer guidance alone when its own version is
  already in the history of `AGENTS.md`. `tracker setup --apply` in local mode
  commits its files when Git allows it and otherwise lists them to commit.
  [Engineering guidance](docs/integrations/workflow.md#engineering-guidance)

- Text selected in agents under tmux reaches the desktop clipboard when the
  terminal accepts OSC 52 writes. [Clipboard](docs/integrations/clipboard.md)

- Worker lists that mix Codex or Claude Code with MiniMax, Antigravity or
  Freehand launch without `--write-path`. The candidates that need grants are
  skipped and named in the result, and the others keep their usual tools.
  Workers and scouts also run natively when the selected candidate can.

- When implementation is delegated to workers, the coordinator makes only small,
  understood changes itself. When `workflow inspect` reports the worker route as
  `self`, it implements everything, including review fixes.

- Relaunch to adopt the update: run `agent-box stop` for workspace boxes. Close
  all host sessions that share a tmux server before reopening them, or the
  clipboard setting stays old.

## 0.5.2

- Project edits in task worktrees keep the inherited tracker binding and
  check for conflicts with global settings. Global proposals keep changes
  to settings missing from a session and refuse credential forwarding.
  `config apply` names invalid settings before changing integrations.
  Tracker-only setup leaves repository instructions untouched.

- Workflow checks branches and subtask eligibility before starting a parent.
  Inspect points to unfinished subtasks and interrupted integrations.
  Retry finish or landing without losing acceptance. A failed validation
  now withdraws the earlier success. GitHub retries leave merged branches
  deleted and cleanup can check more than 1,000 pull requests.

- `workflow inspect` and `review` point to a saved verdict before another
  paid round. Stopping a managed run stops fallback. Refused private reads
  keep the completed answer with a diagnostic. Plan sync recovery names
  the relevant commit and command.

- Box launches check networking and k3s before building or updating integrations.
  Failed host checks and image pulls leave the running cluster intact. Purge
  lists shared volumes, and stop continues after browser cleanup errors.
  Doctor, agent help and version queries start no session browser and pull no image.

- Review acceptance can carry over a proven clean merge or rebase onto a newer
  base. Validate the new head and follow `workflow inspect`. Overlapping files
  and small fixes after findings get focused reviews, including final review.
  Use `workflow review TASK --whole-diff` for a fresh whole round. Earlier
  receipts without a recorded fork cannot shorten a review.

- Antigravity sends one Telegram completion notice after background work
  finishes. Replies to a busy session now queue across model calls. Claude
  and Antigravity accept text at background pauses and keep replies to the
  current screen and latest report valid. Stop and relaunch notification-enabled
  sessions and their workspace boxes to load the updated host service and
  hook handlers. [Agent comparison](docs/integrations/telegram.md#notifications)

- Tracker `ready` and `next` skip closed candidates and share dependency reads.
  Failed creates and batches report completed work. Jira checks transitions
  before comments or assignments. Vikunja enforces repository scope, refuses
  global label deletion and checks imports before writing. Inspect interrupted
  imports first. Checkpoints without a server are no longer reused.

- With Git worktrees enabled, coordinators now work on unblocked tasks in
  parallel by default. **Workflow → Parallel tasks** (`workflow.parallel_tasks`,
  default 3) sets how many. It is advice and never blocks a command. Inspecting
  a parent and finishing a subtask list the subtasks that can start now.

- The Telegram bot answers `/usage` with the remaining limits of every enabled
  subscription and script, with fill bars and reset times. Run
  `agent-box notify menu` on the host to add it to the bot menu.

- The [status line](docs/usage.md#status-line) keeps the last known limits
  until reset, marks values with `~` after 10 minutes and refreshes
  enabled Antigravity pools in the background. Named scripts keep their last
  successful output for up to an hour. Plain single-provider usage commands
  now report lookup failures on stderr.

## 0.5.1

- Freehand is available as an agent on the host and in workspace boxes
  (`agent-box freehand`; enable **Workspace box → Image tools → Freehand CLI**
  for boxes), including ChatGPT sign-in and named external API connections
  (`agent-box ext NAME freehand`). After the update, the first host launch
  adds agent-box's own entries to an existing `~/.freehand/config.json`: with
  Telegram notices, the `post_turn` hook and `notify: off` unless you set
  `notify`; with `box.browser.enabled` set globally, the isolated browser MCP
  server. Skills and the delegation grant follow the workflow settings. Your
  own settings stay. Run `agent-box config apply` on the host after enabling
  the image group. [Setup](docs/usage.md#freehand)

- Telegram notices report top-level results and foreground prompts. Codex now
  uses a native `Stop` hook. Review and trust the agent-box hook with `/hooks`
  after applying the update. The official Claude Telegram channel integration
  has been removed. For fresh setup, close old CLI sessions that poll your bot
  and disable any independently installed pollers, including Claude's optional
  Telegram plugin, in their own settings. Configure **Host → Notifications**
  and run `agent-box notify test`. Restart running workspaces to adopt the
  updated launcher and mask the existing Claude Telegram credential directory.
  [Setup](docs/integrations/telegram.md#notifications)

- Telegram delivery uses one on-demand host service for agent-box sessions.
  Bot credentials stay on the host. The service tracks detached sessions and
  exits after the last session and queued deliveries finish. Nested `--host`
  launches in a managed workspace can send notices while their parent session
  lives. Launch separately from a host terminal for independent detach and
  delivery. Stop running workspace boxes and `--host` sessions before
  relaunching to adopt the new event transport.

- Telegram session control has a separate default-off switch under
  **Host → Notifications**. With numeric chat and user IDs configured, relaunch
  eligible sessions to list them, view a pane and reply to a recent report.
  [Setup and supported prompts](docs/integrations/telegram.md#session-control)

- Local interactive Codex uses `--no-daemon` where supported when Telegram
  notices are configured or the launch opts out. Those conversations are
  unavailable through the shared daemon's phone connection. For native daemon
  access, run `codex` directly or use an ordinary agent-box launch with
  notifications disabled globally and no notification override. Use
  `agent-box --remote-control codex` to pair through a private app-server
  with your current notification settings.
  [Codex Remote Control](docs/integrations/remote-control.md#codex)

- Each built-in usage indicator has a distinct default color. MiniMax limits
  appear in raspberry pink. Explicit usage queries ask the native CLI to
  renew expired Token Plan logins. Status-line redraws remain read-only
  with respect to credentials.

- **Usage** opens on the display order with enabled indicators, disabled
  indicators and group members. Add rotation groups and named scripts from
  that screen. Set up to nine scripts in any mix of one-line output and
  multi-value output, with up to nine identified values per multi-value script.
  The display lives in the top-level `usage` section in global format 4.
  All older global formats are refused. Move the old `config.json` out of
  its active path and keep it as a private backup, then recreate your settings
  in `agent-box config`. Changing the version alone leaves the old format intact.
  Stop and relaunch sessions for the new layout. Terminal and panel turns use
  separate cursors. Full and status-line reads show every enabled value.
  Status-line redraws refresh enabled scripts in either mode when the
  60-second cache is missing or expired.
  [Usage limits and panel setup](docs/usage.md#usage-limits-and-the-status-line)

- Local reviewer handoffs now instruct reviewers to continue through remaining
  changed code areas after finding a defect, consolidate duplicate symptoms by
  root cause, disclose inspected and uninspected scope after the verdict, and
  require a reachable failure path and violated contract for blocking runtime
  findings. The shared verdict parser now accepts backtick-wrapped locations
  and line ranges (`path:start-end`) without weakening malformed-finding checks.

- Local reviews start at `nav/index-000001.txt` and follow direct file and
  hunk links. Each page fits 8,192 UTF-8 bytes, 150 lines and 1,000 bytes per
  line. Agent-box streams hash-bound verification, and clipped reads can
  resume with narrower slices in the same round. The pages replace
  `diff-index.txt`, `diff-text.txt` and `diff-lines.txt`.
  [Review text delivery](docs/integrations/workflow.md#text-delivery)

- Run Claude Code Plan sync through the managed tracker tool so long descriptions
  and journal entries bypass Bash permission limits. Preserve safe refusal
  diagnostics and available report evidence during interrupted sync recovery.

- **Workflow → Git worktrees** lets `workflow begin TASK --worktree` and
  `workflow resume TASK --worktree` create or reuse an isolated task checkout.
  The setting defaults to off. With it on, unblocked siblings can run in
  parallel in their own worktrees. Workflow commands (validate, review,
  delegate, sync, approve, finish, PR and land) find the task's checkout from
  any checkout of the repository and report the one they used. Fast-forwards
  preserve the checked-out branch in clean target checkouts and leave dirty or
  diverged checkouts untouched. Pause keeps a task worktree, resume recreates
  a missing one, `workflow inspect` lists them, and finish or land removes a
  clean, integrated, idle worktree; worktrees with local changes, unknown
  ignored files or a live session are kept with a hint.
  [Git worktrees](docs/integrations/workflow.md#git-worktrees)

- Workflow task records (validation evidence, review budgets and state, review
  inputs, results and streams, Plan sync receipts) are now shared by every
  checkout of a repository. Records under the former checkout-scoped keys stay
  on disk but are no longer read: tasks in progress at upgrade need a fresh
  `workflow validate` and review. Stop running workspaces and relaunch to adopt
  the change.

- Codex opens the terminal promptly while Remote Control connects. Host
  config apply with Codex Remote Control enabled disables phone access on
  the native Codex daemon to avoid a conflict. To restore native phone
  access, turn off the agent-box setting and run
  `codex app-server daemon enable-remote-control`.
  [Codex Remote Control](docs/integrations/remote-control.md#codex)

- Bundled host and workspace tmux sessions now retain up to 1,000,000 lines of
  scrollback per pane (up from 20,000). Existing tmux servers and panes keep
  their startup limit; end sessions with `agent-box --host stop` or
  `agent-box stop` and relaunch to adopt the new limit. See
  [detach and reattach](docs/usage.md#detach-and-reattach).

- Host and workspace launches now refuse to turn retained k3s data into
  disposable storage. Existing volumes without proof of disposable creation
  are protected too. Keep `box.k3s.persistent_data` enabled to reuse them.
  See [cluster storage](docs/integrations/k3s.md#lifetime-and-data) before
  choosing a fresh cluster.

- Launch MiniMax Code with `agent-box mcode` or use your installed CLI with
  `agent-box --host mcode`. Workspaces keep separate profiles and sign-in data.
  The image now pins 0.8.9. Workspace launches, managed roles and native
  scouts accept 0.8.x starting at 0.8.8, including newer patch releases.
  Compatible workspaces need no rebuild. To install the new image, run
  `agent-box build`, save active work, run `agent-box stop` and relaunch.
  [Launch and account setup](docs/usage.md#starting-agents)

- Use MiniMax Code for [managed workflow roles](docs/integrations/minimax.md#managed-workflow-roles)
  with a built-in account or a [named API connection](docs/integrations/external-providers.md#launch).
  For built-in MiniMax roles in a workspace, pass `--mcode-state` at first
  launch if another CLI or a named MiniMax connection coordinates the work.
  Grant each writable path with `--write-path PATH` when MiniMax is a possible
  worker, including as a fallback. End new directories with `/`. These grants
  apply to every candidate. Managed Plan sync uses scoped tracker tools and
  records confirmed task and comment IDs across all three CLIs.

- MiniMax Code can run a [native read-only scout](docs/integrations/minimax.md#native-scout).
  Save a built-in model with explicit effort in `workflow.scout.models`.
  Launch the coordinator with the same model and effort, `--advisor off`
  and `--no-ptc`. Other roles and unverified sessions use managed execution.
  After switching to MiniMax, recover a recorded native review with
  `agent-box workflow review-result ID --round=ROUND --reconcile`.
  Submit a pending raw answer from the original Claude or Codex session.

- Before upgrading, check [named connections](docs/integrations/external-providers.md#native-codex-options).
  Move `shell_environment_policy` from named Codex connections to native
  Codex settings. Move XDG directory overrides, `HERDR_APP_HOME`,
  `MINIMAX_DATA_DIR`, `MAVIS_DATA_DIR` and `MINIMAX_PROFILE` from endpoint
  or model `env` to the launch environment. Agent-box rejects these settings
  in connections because sessions in one checkout must share workflow locks.

- In `workflow.balance.weights` and `--author`, use `@mcode`, `@codex`,
  `@claude` or `@unknown` for an external connection with that reserved
  name. A bare `mcode` weight now selects built-in MiniMax. A bare
  `unknown` weight fails validation. Keep `--author unknown` for code of
  unknown provenance. Connection names and model pins stay unchanged.
  [Vendor selection](docs/integrations/workflow.md#models-and-routing)

- Coordinators verify affected entry points before review and reassess the
  affected flow when findings recur. Each role uses one maintained set of
  instructions. Remove any `workflow.behavior_version` override from
  `.agent-box.json` before using the updated workflow in that project. The
  same obsolete key in global settings is ignored and can be removed manually.
  Start a new session to pick up the updated guidance.

- Run your usual Claude Code or Codex command in Herdr Desktop to get live
  status and session recovery automatically, on the host or in a rootless workspace.
  After updating, start a new host session or stop and relaunch the workspace
  box to use the new runtime. Narrow workspace and browser binds that cover
  reserved host paths, including a bind of the entire home directory. This
  restriction also applies with Herdr disabled. [Herdr Desktop](docs/integrations/herdr.md)

- Native delegates receive their full role instructions once. The sync agent can read
  the tracker journal to recover an uncertain write.
- Local landing hints show the command that checks whether a task can merge.
- Managed Claude usage includes reasoning tokens when the CLI reports a complete
  breakdown by model.

- Launch Antigravity CLI with `agent-box agy` in a workspace or
  `agent-box --host agy` on the host. Use `--agy-state` to opt in to persistent
  Antigravity state when starting a workspace with another agent or shell.
  Run `agent-box build`, then stop and relaunch existing workspace boxes to
  use the bundled CLI. Antigravity supports native permissions and status-line
  setup, temporary isolated and personal browser MCP grants, Telegram notices,
  Google OAuth Remote Control, and Herdr live reattachment and exact recovery.
  [Antigravity CLI](docs/usage.md#antigravity-cli)
- Use Antigravity for managed workers, scouts, reviewers and Plan sync. Bare
  `agy` now identifies the built-in workflow vendor. If you have an external
  connection named `agy`, change its `workflow.balance.weights` key to `@agy`
  and pass `--author @agy` when attributing changes to that connection.
  [Managed Antigravity roles](docs/integrations/workflow.md#managed-antigravity-roles)
- Configure an optional shared HTTP proxy under **Agents → HTTP proxy** for
  Claude Code, Codex, MiniMax Code and Antigravity CLI in workspace and host mode.
  Existing sessions keep their launch environment. [Proxy settings](docs/usage.md#http-proxy-for-agent-clis)
- Review results identify the answering reviewer in `route`.
  `final_review.candidate_at_launch` replaces `final_review.round_reviewer`.
- Apply standing transfer permissions consistently to workflow delegates.
  [Delegation approvals](docs/integrations/workflow.md#delegation-approvals)
- Agent-box Codex reviewer profiles and managed reviews disable automatic memories. With an empty reviewer
  list, native Codex requires the installed `ab-reviewer-project` profile. Outside
  a detected session, pass `--provider codex|claude`. After updating, start a
  new host session or stop and relaunch an existing workspace box. New local
  Codex sessions in a bound checkout also get writable workflow handoff storage.

## 0.4.1

- In interactive Claude Code sessions with external models, `/effort` can now
  change the initial reasoning level. An explicit launch option such as
  `--effort high` still pins the level. For models with no compatible level,
  agent-box keeps Claude from sending an effort value. Claude's native menu can
  show levels the provider rejects.
  [External model settings](docs/integrations/external-providers.md#model-settings)
- Codex now cites your standing permission on the first approval request for
  an external review. You can authorize the configured reviewer across projects,
  including future providers and selected fallbacks, in `~/.codex/AGENTS.md`.
  The host still evaluates the request.
  [External review permissions](docs/integrations/workflow.md#review)
- After upgrading, stop and relaunch existing workspaces to use the updated
  runtime. The first host launch refreshes the installed review instructions.

## 0.4.0

- Choose **Sync all models from API** (press **S** in an external provider's
  **Models** menu) to fetch its complete catalog. The draft adds new IDs,
  updates published settings and removes IDs the provider no longer lists,
  including manually added IDs. Incomplete responses leave the draft intact.
  Choose **Save and apply** to keep the changes.
- Set **Model defaults** per connection for context window, output limit, input
  types and reasoning effort. Published model values take precedence over these
  defaults. A manual model setting takes precedence over both and survives
  catalog sync. Values saved in 0.3.0, including those imported through
  **Add from provider list**, also count as explicit settings. Press **R** on
  each field you want to inherit from the API or connection defaults.
  Interactive Codex can still send a personal profile's effort when agent-box
  leaves it unset, and a provider may reject that value.
  [Provider model lists and settings](docs/integrations/external-providers.md#provider-model-lists)
- `tracker get REFERENCE --context` includes pages of directly linked task
  descriptions and document references. Workflow behavior v4, the new default,
  directs coordinators to check this evidence before recommending a design.
  Saved explicit versions keep their existing guidance.
- Project-selected Codex reviewers can run natively when the session supports
  the selected model and effort. Managed review now tries the next configured
  candidate when a Claude account hold prevents a review.
- After upgrading the package, the first host agent launch refreshes configured
  integrations. Use `agent-box config apply` to refresh them immediately.
  Stop and relaunch existing workspaces to adopt the new runtime.

## 0.3.0

- Paste PNG images with Ctrl+V in local interactive container Codex and Claude
  sessions. Install `wl-clipboard` on Wayland or `xclip` on X11, then launch
  or reattach with the updated host launcher.
  [Clipboard setup and limits](docs/integrations/clipboard.md)
- Add a subscription usage reserve (default 5%) and optional weighted vendor
  balancing for workflow launches. Balancing starts off. A managed worker that
  hits quota can try the next candidate when its working tree is clean.
- Select a worker or scout model for one launch with `workflow delegate --model`.
  Turn off `workflow.worker.delegate` or `workflow.scout.delegate` to work in
  the coordinator session while retaining saved models. Both switches default
  to on. A session pin or one-launch model choice still delegates.
- Return a native handoff when the selected model exactly matches an intact
  installed profile for the session CLI, including after reserve filtering.
  Claude safe-mode sessions and overrides that would change the Claude profile
  keep the managed route. Use `--managed` to retry a failed native spawn.
  [Model selection and routing](docs/integrations/workflow.md#models-and-routing)
- Show the starting commit and integration target for task branches. Resume
  reports a recorded parent change when Git can prove the task branch is
  missing the selected parent tip, including in shallow repositories where
  the available history proves the result.
- Let Codex Plan sync save long task descriptions using writable temporary
  storage while keeping project files read-only. Tracker updates now refuse
  an empty description.
- Default to Workflow behavior v3, which asks agents to offer distinct viable
  choices and state a settled choice directly. Explicitly saved versions stay
  in effect. Select `v3` under Workflow → Behavior to adopt it.
- Download yq and resolve the Helm release through their direct release
  endpoints so workspace image builds avoid GitHub REST API rate limits.
- After the package upgrade, the first host launch refreshes configured
  integrations. Run `agent-box config apply` to refresh them immediately.
  Stop and relaunch existing workspaces to adopt the updated runtime and image.

## 0.2.0

- Put forwarded registry and Helm credentials at their standard tool paths,
  preserving selected-only copies, read-only directory mounts and atomic refresh.
  Use standard Git/gh/glab config locations, kubectl and Bun caches, and
  mise's state directory. Git pins its standard XDG snapshot to protect host
  config files even with a whole-home mount. Built-in k3s uses `~/.kube/k3s.yaml` through
  `KUBECONFIG`; a selected host file with that name is refused rather than hidden.
  An explicit mount at or below a managed kubeconfig, registry or Helm
  directory is refused rather than replacing the forwarded copies. Forwarded
  registry logins keep nested Podman's overlay storage configuration.
  Rebuild the workspace image and explicitly stop/relaunch to adopt the new paths;
  existing runtimes and prior persistent caches are left untouched. Existing mise
  trust records remain shared through the same private host state.

- Add glab to workspace images with opt-in configuration copies through
  `credentials.gitlab.config` or `--glab-config`, including saved GitLab hosts
  and file-stored tokens. Include host keyring access/job tokens in these copies.
  Host glab and an unlocked keyring are required for keyring-backed hosts; no
  D-Bus or host keyring is mounted. OAuth refresh tokens are omitted to preserve
  independent host sessions. Explicitly stop/relaunch a workspace to seed the
  new snapshot; OAuth access copies expire without renewal.

- Add `--personal-browser-profile PROFILE` to select a desktop browser profile
  for one launch without changing saved settings. Browser access still requires
  its own opt-in; start a new session to adopt a different profile.

- Tolerate a process exiting while native host k3s ownership is read, so stale
  owners do not cause a false state error. Unreadable live ownership still
  refuses cleanup.

- Keep full changed-path inventories outside initial reviewer assignments, alongside
  the saved diff. Large moves and renames no longer exhaust the assignment budget
  solely through path listings; reviewers retain the complete hash-bound evidence.
  The reviewed task's text and the author notes still count toward the unchanged limit.

- Deliver related task descriptions (parent or every subtask), repository
  instructions and recorded validation to reviewers as one exact, hash-bound
  required reading in 4 KiB pages beside the round's evidence, read in full
  before any verdict. A parent review no longer fails `workflow.text_max_bytes`
  as its subtasks accumulate; required reading has its own fixed 256 KiB bound
  and refuses before a round is reserved. A pending native round opened by an
  earlier package cannot record its result; start a new round.

- Accept a single standalone Plan sync outcome anywhere in its report, including
  bold or inline-code formatting. Preserve malformed native reports with precise
  format diagnostics and require verified recovery before another executor run.

- Preserve exact external-model context sizes and pass them to Claude's supported
  custom-ID context setting instead of rounding to 200K/1M or adding `[1m]`.
  Recognized Claude IDs retain native window rules; select `[1m]` explicitly
  when that model requires it. Restart Claude when switching models with
  different launch limits.
- Discover optional output ceilings, use conservative Claude output budgets,
  preserve native env overrides, and leave routing-alias capabilities unknown.
  Existing current-format model entries need no conversion; refresh provider
  fields explicitly in the menu if desired. Running workspace runtimes require
  explicit stop/relaunch.

## 0.1.0

- Restart the product as **experimental 0.x** under the existing `agent-box-tool`
  distribution and `agent-box` command. Interfaces, configuration and stored
  formats have no compatibility guarantees. The former 1.x–4.x line is
  unsupported; reinstalling and configuring again may be necessary.
- Remove historical browser and shared-cache conversions, their parser/session
  aliases and old-release migration fixtures. Keep the generic schema/storage
  machinery, current schema identities and non-destructive refusal of unsupported
  data. No migration bridge or supported upgrade path is provided.
- Publish the Arch package with `epoch=1` so its ordinary version ordering can
  represent the reset; Python artifacts remain plain `0.1.0`. Keep package
  identity, source hash and recipe validation. GitHub publication explicitly
  marks the new release as Latest. Earlier GitHub Releases were removed;
  Git tags and historical notes remain. PyPI releases are yanked only after
  the new artifacts are published and verified.
- **Breaking:** remove whole-host `/tmp` sharing:
  `box.host_tmp`, `--host-tmp` and `--no-host-tmp` no longer configure workspace,
  browser or k3s mounts. Remove these flags from launch commands. Containers
  keep their own `/tmp`; existing explicit `--mount` behavior is unchanged.
  There is no replacement setting, fallback or migration. An old `host_tmp`
  field is ignored by normal configuration parsing. Running immutable runtimes
  keep their existing mounts until explicit stop/relaunch; host temporary files
  are not changed or cleaned up.
- Keep the general tool cache at its usual path in new workspace containers'
  writable filesystem by default, without an extra mount or volume. Enable
  **Workspace box → Keep tool cache between boxes** to retain it on the host.
  Installed tools remain persistent. Historical cache defaults are not migrated.
  Global schema 3 and workspace creation policy format 2 remain independent of
  package numbering. Changing the current setting requires stop/relaunch and
  never deletes old cache data.
- Share immutable runtime copies between workspace and browser launchers. Retire
  unused copies created by the new retention protocol after seven days, preserving
  legacy copies, recent/live copies and
  failing closed when references cannot be inventoried. Rotate abandoned atomic
  write staging older than one day using writer locks; add no cache-clean command.

## 4.0.0

- **Breaking:** Vikunja `board init` and `adopt boards`
  now inspect metadata by default. Replace bare `--apply` with an explicit
  lifecycle `--mapping FILE`, review the saved plan, then use `--plan FILE --apply`.
  Renames keep column/card IDs; plans set order and default/done buckets and reject
  changed boards. Setup/adopt propose meanings from names without reading cards;
  separately requested inexpensive-scout samples read one bounded bucket page.
  The previous automatic additive initializer is removed. Repository bindings
  and existing native boards need no stored-data migration.

- **Breaking:** workflow deliveries now default
  to 65,536 UTF-8 bytes (`workflow.text_max_bytes`). Oversized supplemental notes
  and managed reports use the configured scout for one labelled summary, retaining
  originals and outcome/finding identity. This may add a managed scout call; an
  unavailable scout, invalid summary or oversized authoritative input stops delivery
  and requires user notification. Limits never rise automatically.
- Keep diffs out of every role's initial assignment. Supply change boundaries,
  changed paths and separately saved evidence for source/diff inspection on demand.
  Mandatory repository instruction imports count toward the initial input budget.
- Add temporary `text write`/`text locate` storage, 4 KiB pages and seven-day default
  retention in the existing shared workflow directory. Native roles receive generated
  file paths; managed input and native final answers keep their direct transport.
  `workflow delegate --native` uses the same assignment builder as managed execution;
  `delegate` and `sync --output reference` can deliver large captured reports as pages.
- Require an explicit `workflow behavior --role coordinator|worker|reviewer|scout|sync`.
  This command first appeared after published v3.0.2; correcting its unpublished
  default does not itself require a major release or stored-data migration.
- Add Workflow behavior versions: v2 defaults to proportionate impact analysis,
  reuse and evidence-based disagreement; select v1 to retain prior guidance.
  The choice follows project overrides and reaches local, managed and GitHub
  review assignments without changing permissions, models or review budgets.
- Refresh intact managed AGENTS.md guidance lazily when a bound project is opened
  with an updated package. Preserve user edits and expose refresh diagnostics to
  the agent through its session. Existing immutable runtimes require relaunch.
  Stored configuration schemas are unchanged; omitted behavior selection uses v2.

Upgrade directly from any earlier public release through the installer that owns
the package. Existing configuration, boards, cards and explicit settings are
preserved; no new stored-data conversion or intermediate release is required.
For Vikunja board preparation, replace bare `--apply` with `--mapping FILE` to
save a plan, review it, then apply that same file with `--plan FILE --apply`.
Before sending large workflow inputs, configure the scout route and a deliberate
positive global `workflow.text_max_bytes`, or reduce assignment scope. Missing
settings use 65,536 bytes and seven-day temporary-text retention. Set
`workflow.behavior_version` to `v1` to retain the previous engineering guidance;
otherwise new assignments use v2. Stop/relaunch existing immutable workspaces to
adopt the new runtime and shared text mount; active sessions and workspace data
are retained until that explicit restart.

## 3.0.2

- Retry uv's exact-version-not-found resolution failure with refreshed index
  metadata instead of relying on a separate JSON readiness request. Retries are
  bounded, healthy installs incur no wait, and integrity or selftest failures
  still stop publication.
- Start native Arch checks from the checked source artifact in parallel with
  Python release checks and publication. AUR publication waits for both checked
  metadata and GitHub Release; standalone recovery reuses the same jobs.
- Shorten version-only release preparation by relying on Release CI for the full
  test matrix, build and installer checks. Clarify automatic publication and
  scoped post-publication runtime acceptance. Include the reusable workflows in
  source archives so native packaging tests can validate their contracts.

This patch changes release tooling, CI and documentation. Application runtime and
stored formats are unchanged from 3.0.1; no new migration or user action is needed.

## 3.0.1

- Wait for checked release files to appear in the installer-facing Simple index
  before verifying uv/pipx installs. This tolerates publication lag after release
  metadata becomes visible, while retaining hash checks and bounded failures.
- Avoid duplicate CI on release tags and PR branch pushes. Keep automatic checks
  on `main` and pull requests, with manual dispatch for other branches. Pin CI
  actions and use the same Ruff version in CI and Release, running release lint
  once instead of once per Python version.

This patch updates release tooling and CI; application runtime and stored formats
are unchanged from 3.0.0. Direct upgrades retain the existing compatibility rules.

## 3.0.0

- **Breaking:** container Claude and Codex no longer bypass CLI permissions
  automatically. In **Agents → Claude/Codex**, **Bypass permissions (container)**
  controls `agents.claude.bypass_permissions` and
  `agents.codex.bypass_permissions` independently, both off by default even for
  older configurations. Enable either explicitly to restore its former flag.
  Provider-native settings and explicit user CLI arguments still apply;
  `--host` and managed workflow role policy are unchanged. Keeping Codex bypass
  off removes agent-box's explicit-permission conflict with remote `/resume`;
  authenticated remote resume and phone acceptance need their own verification.
  The global JSON schema stays at 2; no saved data conversion is needed.
  Stop/relaunch running immutable workspaces to adopt the new runtime.

Upgrade directly from any 1.x or 2.x release through the installer that owns
the package. Missing bypass settings now mean off; no saved configuration is
migrated into full permissions. To restore the previous behavior, enable
**Bypass permissions (container)** separately for each agent in the host
configuration menu and save/apply. Existing native provider settings and explicit
CLI permission arguments still apply. Running sessions keep their immutable
runtime until explicitly stopped and relaunched; workspace data is retained.
The local remote-TUI check and isolated tests do not prove phone pairing or
authenticated Remote Control acceptance.

## 2.0.0

- **Breaking:** `box.k3s.enabled` now also selects the managed project cluster
  in native `--host` sessions. Both modes share one rootless-Podman sidecar,
  kubeconfig and creation policy. Host use requires local Podman and kubectl;
  remote Podman and nested host-k3s are unsupported. User kubeconfig files stay
  unchanged. To retain ordinary host Kubernetes access, stop project sessions
  and recreate with `--no-k3s` or disable the saved setting. Joining sessions
  cannot choose a conflicting cluster policy. Stop/relaunch old runtimes before
  sharing; no existing volume is migrated or deleted by upgrading. Host owners
  have an independent version-1 runtime record; future schemas are refused.
  Container stop, workspace removal and uninstall refuse while native sessions
  remain; end them with `agent-box --host stop` first.

- Give each native browser MCP process its own container identity. Overlapping
  Codex thread starts/resumes no longer collide or remove each other's browser.
  Restart the agent-box launcher to adopt the fix in existing sessions.

- Add separate off-by-default personal Chrome/Chromium access through the official
  Playwright extension and the existing pinned container runtime. Configure
  **Host → Personal browser** or use `--[no-]personal-browser` for one session.
  Browser consent remains required; profiles and cookies are never copied.
  Enabled host and workspace launches now check extension registration and open
  its store page in the selected profile when absent, with installation/relaunch
  guidance. Disabled or unverifiable registrations get distinct diagnostics.

- Reconcile workspace images automatically before new launches using a fingerprint
  of build inputs. Builds retain layer cache, serialize with explicit build commands
  and preserve the previous image on failure. Running workspaces remain unchanged.

- Move the opt-in isolated browser to a pinned Playwright MCP/Chromium container
  for both workspace and native `--host` sessions. Configure **Workspace box →
  Browser**; `--no-browser` works in both modes. No native browser stack is installed.
- Migrate global/project schema 1 directly to schema 2, preserving
  `box.tools.browser` as `box.browser.enabled`, including explicit project false.
  Running immutable workspaces need an explicit stop/relaunch to adopt the update.
- **Breaking image contract:** new workspace images no longer provide
  `playwright-mcp`, Chromium or `agent-box-browser-smoke`. Use the per-session
  `agent_box_browser` MCP integration, or install direct browser scripting tools
  in the project.

- Add off-by-default host `/tmp` sharing through `box.host_tmp` for workspaces
  and their sidecars, with checks against the actual creation-time mount.
  This broadens host access and must be selected explicitly in host settings.
- Add the optional AWS CLI v2 image group and selected AWS profile forwarding
  under **Credentials → Cloud CLI profiles → Amazon Web Services (aws)**.
  Preserve profile names, role-source chains and referenced SSO/login caches;
  diagnose unsupported or missing dependencies. No profile is selected on upgrade.
- Wait for the Codex Remote Control transport before showing pairing readiness;
  allow Ctrl-C to cancel startup. Transport readiness does not prove phone pairing.
- Fix the reusable AUR workflow secret handoff and include workflow contract
  fixtures in source archives.

Upgrade directly from any 1.x release through the installer that owns the package.
Global and project configuration migrate from schema 1 to 2 while preserving
saved settings and explicit disabled choices. Browser tooling in custom scripts
needs the replacement described above. Stop/relaunch existing sessions to adopt
the new immutable runtime and browser/k3s policy; active runtimes and workspace
volumes are retained. New personal-browser, host-tmp and AWS access stay opt-in.
Automated release checks cover packages and migrations; successful cloud login,
personal-browser consent and phone pairing require their own live acceptance.

## 1.1.0

- Add opt-in workspace TCP/UDP publication, selected host-service forwarding
  through pasta, and explicit host networking. Configure them under
  **Workspace box → Network** or with `--publish`, `--host-port`, `--network`,
  `--no-publish` and `--no-host-ports`. Running boxes require matching network
  authorization; temporary host access is never silently inherited.
- Extend `box.k3s.ports` with explicit IPv4/IPv6 bind addresses and UDP while
  preserving existing loopback TCP mappings. Move its editor to Network without
  changing its saved key. Projects can publish only on loopback.

- Add `workflow pause` and `workflow resume` to preserve unfinished task work,
  return to the base and recover existing branches without guessing. Pause
  never changes lifecycle, ownership, priority or blocker relations; decisions
  to defer/block work require the user's agreement.
- Add off-by-default `workflow.pause_push` and per-pause `--push`/`--no-push`
  for verified remote checkpoints, independent of delivery `auto_push`.

- Exclude moved Jira issues from project search and exact-title resolution
  after rereading stale Cloud search results.
- Add an opt-in Jira tracker adapter for Cloud email/API-token authentication
  and Server/Data Center personal access tokens, with native issues, subtasks,
  workflow transitions, links, comments, assignees and checklist revisions.
- Keep existing URL/token accounts compatible; Jira Cloud adds an optional
  username field. Server/DC has local live validation; Cloud has isolated
  contract tests and still awaits live acceptance.
- Automate stable Arch/AUR publication after verified PyPI and GitHub releases.
  Keep development tests in Arch CI rather than user installation, preserve
  packaged runtime resources and show backend build output only on failure.

This MINOR release adds compatible functionality without changing persisted
schema versions. Direct upgrades from 1.0.0 and 1.0.1 retain saved settings;
missing networking and pause-publication settings keep their safe defaults.
Running workspaces retain their immutable runtime: explicitly stop/relaunch
them to use the new runtime. Update through the installer that owns the package.

## 1.0.1

- Fix documentation and license links in the PyPI description: use absolute
  GitHub URLs pinned to the release tag.
- Pin the Documentation and Changelog project links to the same release, so
  they work before its changes reach the default branch.
- Generate package links from the version and repository settings during the
  build, keeping relative links in source documentation. Validate the built
  description and project URLs before upload and after registry publication.
- Create GitHub Releases automatically after PyPI verification, using the
  matching changelog entry and the same checked distribution files.

No runtime behavior or persisted data formats changed.

## 1.0.0

First public release of **agent-box**, distributed on PyPI as `agent-box-tool`.
The command remains `agent-box`; Python 3.11+ and Linux are required, with no
Python runtime dependencies. Workspace containers require rootless Podman 5+.

- Run Claude Code and Codex CLI in reusable per-project workspaces, with
  detachable sessions, selected host mounts and opt-in credential forwarding.
- Configure owned integrations, skills, native agent profiles and portable
  tracker/workflow support from the built-in configuration interface.
- Install through uv tool or pipx from PyPI or the public Git repository.
- Use SemVer and direct forward data migrations across all later releases,
  including major versions. This release establishes the first supported
  public data formats and regression fixtures.
- Refresh configured integrations automatically on the first host launch after
  a package update. Failed application remains retryable; `config apply` is
  available for manual edits and recovery.
- Preserve running workspaces on their immutable runtime until explicit
  stop/relaunch. Package upgrades preserve saved choices and workspace data.

See [installation](docs/installation.md) and
[compatibility](docs/compatibility.md) for the supported upgrade boundaries.
AUR packaging is separate follow-up work.
