# MiniMax Code

Sign-in, profiles and storage are in
[MiniMax Code usage](../usage.md#minimax-code). Run `agent-box mcode` for a box or
`agent-box --host mcode` for the host. Workspace launches, managed roles and native
scouts accept **0.8.8 or newer** (the [image](../image.md#the-workspace-image) has
0.8.9; your installer manages the host CLI). Use the same mode, worktree and profile
to return to a session.

- **Permissions.** Set `permissionMode: bypassPermissions` in the private workspace
  profile, type `/permission full`, or pass `--permission full` to `mcode exec`.
  MiniMax has no interactive bypass flag.
- **Status.** `/statusline` offers `context-window` and `context-remaining`;
  `agent-box usage mcode` shows plan limits.
- **Elsewhere.** [Browser](browser.md), [Telegram](telegram.md),
  [Remote Control](remote-control.md#minimax-code), [skills](skills.md),
  [external APIs](external-providers.md#launch).

## Settings and cleanup

`agent-box config check mcode` reports conflicting browser names, disabled or
malformed hooks and a custom skills directory, without reading credentials.
Select a profile with `MINIMAX_PROFILE`. `MINIMAX_DATA_DIR` wins. Checks and
`usage mcode` use saved assignments. Override a saved directory with
`AGENT_BOX_ENV_MINIMAX_DATA_DIR`. Check workspace profiles in the box's shell.

- MiniMax allows 64 handlers and 256 KiB per hook file, and an existing `hooks.json`
  needs `"enabled": true`. Review other handlers before enabling it. The check
  allows for all four agent-box events.
- Close editors on `hooks.json` and `mcp.json` before starting or closing sessions.
  Hidden `.agent-box-*.pending` links and `.agent-box-retire-*` directories mark
  edits waiting for cleanup; look there if an edit seems lost. Your settings, edited
  entries and running sessions are preserved.
- After interruption, relaunch or run `agent-box config apply`. It checks native
  and workspace profiles in this state directory. Select any custom directory
  in that shell. Symlinked workspace profiles are skipped.
- Keep accounts out of agent-box's credential stores (rendered Git, GitHub CLI,
  GitLab CLI, registry, kubeconfig, cloud and tracker copies): login and launches
  refuse them. Workspace removal and purge can delete an account left there.
  Close sessions and move accounts, edited scouts and recovery notes outside
  agent-box state before retrying cleanup.
- Use separate data directories for simultaneous host and box sessions, see
  [one account in both modes](../usage.md#one-minimax-account-in-both-modes).
  Private workspace profiles must be real directories, and do not move a profile
  while MiniMax runs.
- Sessions sharing a profile must use the same skills directory; a conflicting
  launch stops before inference.
- Herdr recovery can stay disabled after a concurrent settings change or a busy
  session database until another event from the same conversation confirms it.

## Managed workflow roles

Use `mcode` in worker, scout, reviewer and sync lists, tiers and pins. Built-in
models are `minimax/MiniMax-M4` and `minimax/MiniMax-M3.1-Flash` (effort default,
low to max, with thinking) and `minimax/MiniMax-M3` (default effort only). MiniMax Code
uses its default speed and warns on explicit speed requests.
[Named connections](external-providers.md#launch) use their own key.

Requirements: `mcode --version` prints a plain `MAJOR.MINOR.PATCH` of 0.8.8 or
newer. For a box, run `agent-box build`, stop and relaunch; for the host, update
`@minimax-ai/code`. Sign in with `mcode login`; `agent-box usage mcode` renews an
expired file login. For API key billing set `minimaxModelSource: minimax_api_key`
and a string `minimax_api.apiKey` in JSON or YAML (quote inline references,
e.g. `minimax_api: {apiKey: "${TEAM_KEY}"}`). `MAVIS_REGION` or the profile sets
the region. Roles never copy refresh tokens. Only Token Plan billing counts
for the [subscription reserve](workflow.md#models-and-routing).

Each role runs in a fresh profile without your MCP servers, hooks or the project's.
Without `--write-path` a worker runs `exec --permission full` in the checkout
with your real home and tool environment. Child agents, skills, web, MCP, advisor
and goal tools are denied. Restricted workers, scouts, reviewers and sync use
[scoped tools](workflow.md#roles) without project commands. These exclude Git
metadata and known credentials. Restricted workers cannot edit `.agent-box.json` or
replace setuid, setgid or capability-bearing files. Use `executable: true`
on save for owner execution. Reviewers and sync read recorded commits. Only
sync may update descriptions and append journal comments. If another writer
interferes, check for `.agent-box-move-*`, `.agent-box-edit-*` and
`.agent-box-retire-*` files before retrying. Keep unrelated secrets out of the
checkout and review inputs.

A confirmed built-in tool refusal can leave an answer usable. An executed
or unfinished forbidden call invalidates it. Invalid profile selection stops
routing. See [fallback rules](workflow.md#models-and-routing).

## Native scout

A MiniMax coordinator can run a read-only scout inside its own session. Set
`workflow.scout.models` to a built-in model with an explicit effort, such as
`mcode:minimax/MiniMax-M4:low`, run the coordinator with the same model and effort,
native tool calls and advisor off. For example, substitute your task ID.

```bash
agent-box mcode exec --model minimax/MiniMax-M4#thinking --effort low --advisor off --no-ptc \
  'Inspect TASK with agent-box workflow inspect TASK and report the scout route.'
```

Use the [handoff from `workflow delegate`](workflow.md#text-delivery).
The scout must read assignment pages one at a time before any research,
even in the same batch. Discard unverified results. Conflicting or linked
scout directories and missing active request evidence keep scouting managed
(`--managed` forces it). Workers, reviewers and sync are always managed.

If `agents/ab-scout` cannot be retired or a directory moved, `agent-box config check
mcode` reports it and names a recovery note directory
(`.agent-box-scout-recovery`): restore or move the files out of agent-box state,
remove the note and run `agent-box config apply` on that account. Do this before purge.
