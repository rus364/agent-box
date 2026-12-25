---
name: ab-review
description: Review a task or complete parent diff in fresh context, native on the configured profile when available, otherwise managed.
---

# ab-review

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

## Before a new round

1. Check that earlier evidence still applies; note gaps in an English note for the reviewer (`--brief FILE`, outside the tree). Read `tracker checklist ID`; checkmarks alone are not evidence, and an item only the user can close does not hold the round.
2. The reviewer gets the full descriptions of the task and its parent (for a parent, of every subtask) but no comments, so move decisions into descriptions. It judges only the repository.
3. `workflow inspect ID` gives route, triggers, budget and any pending round. After a sibling lands, validate again: `workflow validate` merges a conflict-free parent in the managed worktree (conflicts, or your own checkout: ab-work). Then inspect: with `review.carried`, open no round; on overlap, review the interaction.
4. Commit, then start `workflow validate ID -- COMMAND ARGS` and the required local review together, in the background.

Polling a cloud request, reusing an unchanged native assignment and reconciling a saved result need none of this.

## Choose the route

Read `execution.reviewer` for every round. With `authors-required`, rerun inspect with `--author VENDOR...` for every vendor that wrote the code, including you and every worker (`codex`, `claude`, `mcode`, `agy`, `freehand` or an external API name, `@`-prefixed if it matches a CLI name or `unknown`; `unknown` if you cannot tell).

- `cloud`: see Cloud.
- A model the user named: `workflow review ID --model SPEC [--final]` runs one local round with only that model, native or managed. If it cannot run, report its reason; never substitute.
- `for_this_session: native`: see Native, with `native.<your provider>`.
- `managed`, `balanced`, or no key for your provider in `native`: run the `managed` command as given, without `--native`, even if your session lists an agent of that name. It may still return `launch: native`; then follow Native with its `profile`, `message` and `result_command`.
- `native` (empty reviewer list): a fresh independent reviewer, never yourself. With `native_limitation`, configure reviewer candidates first.
- Never skip the first candidate for a later native profile; a thread-limit error from another launch proves nothing.

`workflow review ID [--brief FILE]` applies the off/auto/always policy (SKIPPED is not PASS) and incremental review, and runs the first available reviewer.

Codex project profile: before an empty-list round, confirm the spawn tool offers `ab-reviewer-project` with fresh context. For a configured project pick add `--project-native MODEL EFFORT` for each supported `project_spawn_options` pair. If inspect names that profile and the opening pair is unsupported, run without `--native`.

## Native

1. `workflow review ID --native [--author VENDOR...] [--provider PROVIDER] [--brief FILE]`. No `message` means no round opened: do not spawn.
2. Spawn a fresh read-only reviewer on `profile` (`fork_turns="none"` or `fork_context=false` in Codex) with `message` as its whole prompt and both `spawn_options` as arguments when present.
3. Save its final message unchanged outside the tree and submit it with that launch's `result_command`, naming the actual reviewer and effort; keep `--round=ROUND`.
4. If it cannot be spawned, tell the user and run `managed_retry`; if a started reviewer becomes unavailable, run `fallback_command` when present. Do not loop spawns.

After switching to MiniMax or Antigravity, apply a recorded answer with `review-result --reconcile`.

## Read the result

1. One `Verdict: PASS|NEEDS_WORK|INCONCLUSIVE` line and findings `- [SEVERITY] path:line — text`; LOW notes on PASS are optional.
2. An unreadable form gets one free repair: send a native `repair` once to the same reviewer and resubmit with the same `result_command`. Never edit an answer.
3. Tell the user before acting, in a status block in the user's language, including all labels: bold header with task number, round number and limit, verdict and reviewer from `route`; one bullet per finding with severity, location, essence and your assessment; PASS notes separately; next action in bold.
4. `reconciliation.status`: `applied` recorded it (an initial PASS may advance to the final reviewer); `stale`, `superseded`, `invalid_input` accept nothing; for `saved`, `error` or `blocked` fix the branch, tree or tracker and run `workflow review-result ID --round=ROUND --reconcile` (free).
5. Read `report_text` pages to the end; open `stream_path` only to diagnose a failure. Never publish private answers or streams, edit workflow state or restore refs to revive acceptance.

## Findings and follow-ups

1. Verify each finding by the coordinator's cause and neighboring-path checks. Reject taste, quota-driven and hypothetical blockers; a complexity finding needs a location, a real cost and a simpler alternative.
2. Journal valid findings in the tracker language, uncheck only contradicted items, `tracker claim ID --resume`, fix by ab-work, commit, answer each finding in `--brief` and review again.
3. The first round covers the whole diff; later ones usually the fixes, and a `focused` PASS covers the head. `--whole-diff` requests a whole round.
4. With incremental review on and Final review off, dismiss a finding within `review.dismiss` that the code contradicts, that is outside the task or that the task records as an accepted limit: `workflow review-dismiss ID --finding N --reason TEXT --round=ROUND` (N from `numbered_findings`). Never dismiss a valid finding to save a round.
5. Escalate material disagreement or no progress; never award yourself PASS.

## Failures and budget

- Failed candidates are replaced automatically; cancellation or three runs without a usable answer stop the launch. A cancelled round is not charged.
- `max_rounds` counts received verdicts. Two rounds in a row ending with an invalid answer (a verdict without the required reading is invalid unless INCONCLUSIVE), or a spent budget, stop review. Ask the user; only on their decision run `workflow review-budget ID --reason TEXT [--limit TOTAL]` (TOTAL = used + extra). Keep budget history out of briefs.
- Final review: follow `review.route` and `final_review.stage` (`final` keeps that reviewer, `complete` is done). On `final_reviewer_unavailable`, offer the reported choices (rerun later, `--model SPEC`, `workflow approve ID --reason TEXT`), choose nothing for the user and continue other tasks; a model they named for this case in advance is their choice.
- `workflow approve ID --reason TEXT` records the user's acceptance of the head.
- When the base already contains the work, review the whole implementation; unclear scope is INCONCLUSIVE.

## Cloud

`workflow review PARENT` posts the task descriptions, brief and dismissal reasons to the PR once per head, so approval covers GitHub and the PR's readers (Claude may get one format repair comment). The PR needs the current head (ab-pr first). Rerun to poll, keeping the brief and `--author`. After `wait_seconds` it returns `fallback: local` at no cost: report it, run `local_command` at once if the approval scope covers the local route and its fallbacks (replace `--author unknown` when known), else ask; without `local_command`, report the missing setting. `--managed` reviews locally. Subtasks are always local. Never bypass a host refusal.

Never paste a diff into an assignment. Without a configured scout, shorten your own notes by the reported bytes and read oversized reports as pages. A text failure opens no round.
