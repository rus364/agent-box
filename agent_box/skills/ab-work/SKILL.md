---
name: ab-work
description: Execute a tracked task with verified ownership, isolated branches, delegation and acceptance evidence.
---

# ab-work

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment. Follow each command's `next_step` and errors.

## Start

1. `agent-box tracker get REFERENCE` (`--context` when linked evidence matters); use its canonical `id` everywhere. `tracker ready` only chooses work.
2. `agent-box workflow inspect ID` is authoritative for config, branch, acceptance and budget. Only you run `workflow begin ID`: it starts a Backlog or Ready task and continues your own In progress one (heed its warning about another session). It stops over uncommitted or new files on the task branch, or when earlier work has no branch here: if that work is yours and safe, add `--resume`, which a parent In review also needs. Ask before starting a task the user deferred.
3. With tracked edits here, or in another task's worktree, begin uses a task worktree (needs `workflow.worktrees`). Edit and run Git in the path inspect reports.
4. Worktrees off: one task at a time. On: `workflow begin ID --worktree` for each unblocked requested task up to `configuration.parallel_tasks` (tasks waiting for subtasks do not count), and continue another while one waits. The limit is advice; the user may exceed it.
5. Handle a plan sync request with ab-sync, then reread the task and its references and resolve contradictions.

## Implement

1. First apply the coordinator's verification guidance; ask the user about material open alternatives and record the decision in the task.
2. `execution.worker` decides who changes files, review fixes and merge conflicts included; one worker per checkout.
   - `delegate`: a worker. Edit yourself only an understood change within one production file and about ten lines, plus its test and documentation line, counting all planned edits together (all findings of a round, all conflicts). A user's preference wins. For conflicts, start the merge, let the worker edit, then commit.
   - `self` with `parallel`: you may delegate this task by that route while implementing another.
   - `self` otherwise: do it in this session, never with a general-purpose subagent.
   - Substantial research goes by `execution.scout`, counting native and managed scouts against `workflow.scout.limit`.
3. Write the English brief for the worker or scout in `handoff_directory`, else outside the tree: goal, scope, paths, decisions and limits (a scout gets one question; a native worker also `Working language: VALUE` from `configuration.engineering_language`). No diffs, conversation, tracker comments or agent history. Each assignment gets a fresh agent.
4. Run `workflow delegate ID --role worker|scout --brief FILE` as inspect's `managed` shows; never spawn from inspect alone.
   - `for_this_session: native`: add `--native` (CLI undetected: `--native --provider PROVIDER`, only for your key in `native`). The plain command applies reserve and balancing and may also return a native handoff.
   - A model the user named: `--model` (no fallback; see behavior).
   - Candidates have ordinary file and command tools (Freehand: scoped file tools for the whole checkout). `--write-path PATH` restricts a worker: all run managed with file tools and no commands. End a new directory with `/`.
5. `launch: native`: give only `message` to `profile` in fresh context, with both `spawn_options` (`model`, `reasoning_effort`) when present, and pass the unchanged reply on stdin to `result_command`. A `task_call` goes unchanged to one foreground `task`; then run `result_command` without stdin in the same session and directory. If spawning fails before work starts, run `managed_retry`. Never rebuild an assignment.
6. Read long answers (`--output reference`) through the last page. Recover a failed delivery with the reported command, never a rerun. On a text limit, cut your brief by the reported bytes; never truncate or split required text, and ask only to raise the limit.
7. Failed models are replaced automatically; after an error check the kept edits first.
8. Verify the answer against the code, commit what you accept and revert the rest. Only you commit, switch branches, manage lifecycle and write GitHub. Never stash, reset or adopt unrelated changes. Write commits, comments and documentation in `configuration.engineering_language`, else English. Validate after your own edits.

MiniMax Code: only `ab-scout` runs natively; discard inline summaries and unverifiable replies, retrying managed only if the task never started.

Antigravity coordinating: configure a managed reviewer. Its helpers (`invoke_subagent`, `swarm`, `run_workflow`) are for reading, since the checkout lock does not cover them; changes go through workers. While a helper edits at the user's request, nothing else writes there.

## Waiting

- Native Codex agents with `configuration.native_agent_wait`: do independent work, then `wait_agent` without a timeout, again if it times out; no short waits, `list_agents` or sleep.
- Managed runs: start once, in the background when your CLI supports it, and read on completion. No sleep loops or `pgrep -f` polling.
- After a managed Codex worker's launcher dies, wait for the work lock (keep the lock file) and reconcile its edits first.

## Accept and finish

1. Read `tracker checklist ID` and match every acceptance and validation item to evidence; the full run stays pending until it passes. Close items about tracker state or operator actions yourself with evidence; move cross-task integration criteria to the right task before implementing. Never check an item to pass a gate. An item only the user can close stays open and blocks only landing. Record tracker progress in the tracker language.
2. Run focused tests while fixing. Commit, then start `workflow validate ID -- COMMAND ARGS` (the one full run per head) and any required local review (ab-review) together, in the background. Note which vendors wrote the commits for `--author`.
3. Handle findings by ab-review; fix by Implement step 2 with a fresh worker, then repeat.
4. `workflow approve ID --reason TEXT` records the user's explicit acceptance of the head; a request to avoid subagents is not acceptance. Never invent a PASS, call the tracker adapter directly or merge by hand around a refusal.
5. `workflow finish ID` integrates a subtask and marks it Done. After the base moved, run `workflow validate` again: in a clean managed worktree it merges a conflict-free base before testing. Only for conflicts, or in your own checkout, merge the base yourself (Implement step 2), then validate. If `review.carried` names a source, skip review; overlap needs an interaction review. Preserve a dirty or diverged parent checkout. When asking host approval, name the task and transition. With `auto_push`, validation backs up the head and finish publishes the parent, which can start CI. Handle plan sync before more work there.
6. With all subtasks Done, validate and review the complete parent diff as inspect says. `workflow finish PARENT` moves it to In review (a local review comes before, a cloud review after ab-pr). Then follow the route without asking: ab-pr and ab-land for GitHub, ab-land for local. Ask only about a blocker or disputed scope.

## Stop and resume

- Stopping does not authorize deferring or blocking: propose the lifecycle, assignment, priority or blocker change with the reason and wait, unless already agreed. A failed check is not a blocker. Accepted code may stay In review while an external item is open.
- Commit intended work without stash or reset, then `workflow pause ID --reason TEXT --resume-when TEXT` (`--push`, `--no-push` override `workflow.auto_push`). Report remote-verified or local-only and every warning; after a failure check Git and the journal. Never delete unfinished refs.
- Resume: read the task and journal, inspect, wait for a free work lock, `workflow resume ID` (`--worktree` to isolate untracked files or, on the host, recreate a missing checkout). A task the user deferred needs their decision. Handle plan sync and repeat stale validation or review. Never recreate lost work with begin.
