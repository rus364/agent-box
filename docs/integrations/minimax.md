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
Select a profile with `MINIMAX_PROFILE`; `MINIMAX_DATA_DIR` wins over it. To check a
workspace profile run it inside that box's shell.

- MiniMax allows 64 handlers and 256 KiB per hook file, and an existing `hooks.json`
  runs events only with `"enabled": true`. agent-box leaves a disabled file disabled.
- Close editors on `hooks.json` and `mcp.json` before starting or closing sessions.
  Hidden `.agent-box-*.pending` links and `.agent-box-retire-*` directories mark
  edits waiting for cleanup; look there if an edit seems lost. Your settings, edited
  entries and running sessions are preserved.
- Custom directories are cleaned when selected in the shell running
  `agent-box config apply`.
- Keep accounts out of agent-box's credential stores (rendered Git, GitHub CLI,
  GitLab CLI, registry, kubeconfig, cloud and tracker copies): login and launches
  refuse them, and `stop`, `workspaces rm` or purge can delete an account left in a
  snapshot. Uninstall and purge report edited scouts and recovery notes: move them
  out of agent-box state before retrying.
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
low to max, with thinking) and `minimax/MiniMax-M3` (default effort only). Speed
must be inherit. [Named connections](external-providers.md#launch) use their own key.

Requirements: `mcode --version` prints a plain `MAJOR.MINOR.PATCH` of 0.8.8 or
newer. For a box, run `agent-box build`, stop and relaunch; for the host, update
`@minimax-ai/code`. Sign in with `mcode login`; `agent-box usage mcode` renews an
expired file login. For API key billing set `minimaxModelSource: minimax_api_key`
and `minimax_api.apiKey`; `MAVIS_REGION` or the profile sets the region. Only Token
Plan billing counts for the [subscription reserve](workflow.md#models-and-routing).
An older box without the profile mount needs a relaunch.

Each role runs in a fresh profile without your MCP servers, hooks or the project's.
Without `--write-path` a worker has ordinary file and command tools in the checkout,
with your real home and tool environment; child agents, skills, web, MCP, advisor
and goal tools are denied. With `--write-path`, and for scouts, reviewers and sync,
it gets only scoped file tools: it reads project text and review evidence, edits only
granted paths (`.` for all; end a new directory with `/`), cannot run project
commands and cannot reach Git metadata, credential paths or `.agent-box.json`. Only
sync may update the bound task's description and comments. If another writer
interferes, check for `.agent-box-move-*`, `.agent-box-edit-*` and
`.agent-box-retire-*` files before retrying. Keep unrelated secrets out of the
checkout and review inputs.

The runner checks exit status, model, tool calls and answer before accepting it; a
reviewer must give a verdict. A missing CLI or account can select a fallback; an
invalid profile selection stops routing so you can fix it.

## Native scout

A MiniMax coordinator can run a read-only scout inside its own session. Set
`workflow.scout.models` to a built-in model with an explicit effort, such as
`mcode:minimax/MiniMax-M4:low`, run the coordinator with the same model and effort,
native tool calls and advisor off, then ask `agent-box workflow inspect TASK` for the
route:

```bash
agent-box mcode exec --model minimax/MiniMax-M4#thinking --effort low --advisor off --no-ptc
```

Pass the returned `task_call` to `task` and run `result_command` in the same session
and directory. agent-box checks the child's model and tools and the paged reading
before accepting; discard unverified results. Anything that does not match keeps the
scout managed (`--managed` forces it). MiniMax workers, reviewers and sync are always
managed.

If `agents/ab-scout` cannot be retired or a directory moved, `agent-box config check
mcode` reports it and names a recovery note directory
(`.agent-box-scout-recovery`): restore or move the files out of agent-box state,
remove the note and run `agent-box config apply` on that account. Do this before purge.
