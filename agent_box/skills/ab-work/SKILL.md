---
name: ab-work
description: Execute a tracked task with verified ownership, isolated branches, delegation and acceptance evidence.
---

# ab-work

Before coordinating, read `agent-box workflow behavior --role coordinator` and check `startup_guidance` for a commit or deferral. In GitHub mode a new parent may start with a guidance commit. Assigned delegates use the behavior in their assignment. Follow each command's `next_step` and errors.

## 1. Start

- `agent-box tracker get REFERENCE` (`--context` when linked evidence matters); use its canonical `id` everywhere. `tracker ready` only chooses work.
- `agent-box workflow inspect ID` gives effective settings, merge mode, branch, acceptance and budget. Check ownership and stop on ambiguous branches or unexplained divergence. Surface parent drift in `parent_base_change`.
- Only the coordinator runs `workflow begin ID`. Start Backlog or Ready work (ask first if the user deferred it), or continue In progress work assigned solely to you. Check its other-session warning. Use `--resume` after verifying interrupted work or to reopen a task or parent In review.
- A normal switch keeps unrelated untracked files and stops on collisions. With worktrees enabled, begin isolates new work beside tracked edits or in another managed task's checkout. Preserve tracked edits first if already on the task branch. Only keep new files there with `--resume` after verifying ownership in an ordinary checkout. Edit and run Git where inspect directs. Workflow routes commands to managed checkouts.
- Worktrees off: one task at a time. On: `workflow begin ID --worktree` for each unblocked requested task up to `configuration.parallel_tasks` (tasks waiting for subtasks do not count), and continue another while one waits. The limit is advice; the user may exceed it.
- Handle plan sync requests with ab-sync. Reread the task, relevant history, repository guidance and references. Resolve missing anchors and contradictions.

## 2. Implement

1. First apply the coordinator's verification guidance; ask about material open choices and update affected tasks and relations once. Assign cross-task acceptance to the right task before implementation.
2. Use `execution.worker` for every file change, including review fixes and conflicts. Run one worker per checkout.
   - `delegate`: a worker. Edit yourself only for an understood change within one production file and about ten lines, plus its test and documentation line, counting all planned edits together (all findings of a round, all conflicts). Follow an explicit user preference. For conflicts, start the merge, let the worker edit, then commit.
   - `self` with `parallel`: while implementing another task, delegate this one by that route under the same rules.
   - `self` otherwise: work here unless the user named a model (step 4). Never use a general-purpose subagent.
   - Route substantial research by `execution.scout` (`self` or `delegate`). Count native and managed scouts together against `workflow.scout.limit` through completion.
3. Write the English brief for the worker or scout in `handoff_directory`, else outside the tree: goal, scope, paths, decisions and limits (one question for a scout). The worker assignment includes `Working language` from `configuration.engineering_language`. No diffs, conversation, tracker comments or agent history. Each assignment gets a fresh agent.
4. Run `workflow delegate ID --role worker|scout --brief FILE --output reference`. Never spawn from inspect alone.
   - For a user-named worker or scout add `--model SPEC` without `--native`. Include the requested speed as the last suffix, e.g. `codex:gpt-6.3-astra:xhigh:fast`. Follow the returned route. It overrides `self`, pins, tiers, balancing and reserve. Never substitute another model.
   - Otherwise add `--native` for `for_this_session: native` (`--native --provider PROVIDER` when undetected and offered). The plain command applies reserve and balancing and may also return a native handoff.
   - Workers have ordinary file and command tools, except Freehand gets scoped file tools for the whole checkout. With `--write-path PATH` all workers run managed with file tools and no commands. Repeat for checkout-relative paths. End new directories with `/`, otherwise new paths grant one file. Use `.` for checkout-wide scoped writes.
5. `launch: native`: give only `message` to `profile` in fresh context (Codex `fork_turns="none"`), with every supplied `spawn_options` field (including `service_tier`), and pass the unchanged reply on stdin to `result_command` from the issuing checkout. Instead, a `task_call` goes unchanged to one foreground `task`; then run `result_command` without stdin in the same session and directory. If spawn arguments are unsupported or spawning fails before work starts, run `managed_retry` as printed. Never rebuild an assignment.
6. Read long answers (`--output reference`) through the last page. Recover a failed delivery with the reported command, never a rerun. On `TEXT_LIMIT_EXCEEDED` or `TEXT_SUMMARY_FAILED`, shorten your brief by at least the reported UTF-8 bytes. If required text alone is too large, report size and limit. Never truncate or split it. Only the user raises the limit.
7. Managed fallbacks continue from any edits. On error check them before retrying. Never publish private diagnostics.
8. Verify the answer against the code. Commit accepted changes and undo only rejected delegate edits. Only you commit, switch branches, manage lifecycle and write GitHub. Never stash, reset or adopt unrelated changes. Write commits, code comments, docstrings and documentation in `configuration.engineering_language`, else English. Verify regression tests fail for the intended reason.

MiniMax Code: only `ab-scout` runs natively; discard inline summaries and unverifiable replies, retrying managed only if the task never started.

Antigravity coordinating: configure a managed reviewer. Its helpers (`invoke_subagent`, `swarm`, `run_workflow`) are for reading, since the checkout lock does not cover them; changes go through workers. Helper reviews never count. While a helper edits, nothing else writes there.

## Waiting

- Native Codex agents when `configuration.native_agent_wait.enabled` is true: do independent work, then `wait_agent` without a timeout, again if it times out; no short waits, `list_agents` or sleep.
- Managed runs: start once, in the background when your CLI supports it, and read on completion. No sleep loops or `pgrep -f` polling.
- After a managed Codex worker's launcher dies, wait for the work lock (keep the lock file) and reconcile its edits first.

## 3. Accept and finish

1. Before the final implementation commit or any review dispatch, read `tracker checklist ID` and match every acceptance and validation item to evidence; the full run stays pending until it passes. Verify tracker and operator actions yourself. Mark proven items with `tracker check ID INDEX... --revision REV` (`--undo` to retract). Resolve missing work first. Never check an item to pass a gate. Leave user-only checks open. They block landing. Record tracker progress in the tracker language.
2. Run focused tests while fixing. Commit, inspect again and start clean. If the parent or local landing base diverged, validate first as in step 5, then inspect the merged head before review. Run `workflow validate ID -- COMMAND ARGS` (one full run per head and base pair) and required local review (ab-review) together, in the background when supported. Preserve or remove untracked output before the next clean-tree check. Note which vendors wrote the commits for `--author`.
3. Handle findings by ab-review; use the step 2 route for fixes, with a fresh worker if delegated. Repeat.
4. `workflow approve ID --reason TEXT` records the user's explicit acceptance of the head; a request to avoid subagents is not acceptance. Never invent a PASS, call the tracker adapter directly or merge by hand around a refusal.
5. `workflow finish ID` integrates a subtask and marks it Done. If the parent or local landing base diverged, validate again. A clean managed checkout merges it on a clean preview before testing. Otherwise merge on the task branch via step 2, then validate. Inspect the merged head. If `review.carried` names a source, skip review; overlap needs an interaction review. Preserve a dirty or diverged parent checkout. If cleanup preserves a subtask checkout, leave it and repeat `workflow finish ID` after resolving the cause. When asking host approval, name the task and transition. With `auto_push`, validation backs up the head before testing and finish attempts parent publication. Both can start CI. Backup failures warn. In GitHub mode with GitHub integration and `auto_push`, keep both branches, resolve publication failures and repeat `finish`. Handle plan sync before more work there.
6. With all subtasks Done, validate and review the complete parent diff as inspect says. `workflow finish PARENT` moves it to In review (a local review comes before, a cloud review after ab-pr). Then follow the route without asking: ab-pr and ab-land for GitHub, ab-land for local. Ask only about a blocker or disputed scope.

## Stop and resume

- Stopping does not authorize deferring or blocking: propose the lifecycle, assignment, priority or blocker change with the reason and wait, unless already agreed. A failed check alone does not justify a tracker blocker. Accepted code may stay In review while an external item is open.
- Commit intended work without stash or reset. From a clean checkout run `workflow pause ID --reason TEXT --resume-when TEXT` (`--push`, `--no-push` override `workflow.auto_push`). Pause keeps managed checkouts on task branches and returns a regular one to base. Check related-worker warnings. Report remote-verified or local-only and every warning; after a failure check Git and the journal. Never delete unfinished refs.
- Resume: read the task and journal, inspect, wait for a free work lock, `workflow resume ID` (`--worktree` to isolate untracked files or, on the host, recreate a missing checkout). Verify live origin and ownership. Free the task branch before moving it. A task the user deferred needs their decision. Handle plan sync and repeat stale validation or review. Never recreate lost work with begin.
