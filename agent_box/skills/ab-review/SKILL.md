---
name: ab-review
description: Review a task or complete parent diff in fresh context, native on the configured profile when available, otherwise managed.
---

# ab-review

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

## Before a new round

1. Apply coordinator verification before every new round, including managed retries. Check existing evidence against each acceptance item and confirm child integration for a parent; note gaps in an English note for the reviewer (`--brief FILE`, outside the tree). Read `tracker checklist ID`; checkmarks alone are not evidence, and an item only the user can close does not hold the round.
2. The reviewer gets the full descriptions of the task and its parent (for a parent, of every subtask) but no comments, so move decisions into descriptions. It judges only the repository. Close tracker and operator checks yourself with evidence.
3. `workflow inspect ID` gives route, triggers, budget and any pending round. If the parent branch or local landing base diverged, run `workflow validate ID -- COMMAND ARGS` first. A clean managed checkout merges it on a clean preview. Otherwise merge it via ab-work step 2 and validate. Inspect the new head. With `review.carried`, open no round. Review overlaps as directed.
4. For ordinary edits commit first. Start validation for each new scope and required local review together, in the background when supported.

Polling a cloud request, reusing an unchanged native assignment and reconciling a saved result need none of this.

## Choose the route

Read `execution.reviewer` for every round. For configured routes with `authors-required`, rerun inspect with `--author VENDOR...` for every vendor that wrote the code, including you and every worker (`codex`, `claude`, `mcode`, `agy`, `freehand` or an external API name, `@`-prefixed if it matches a CLI name or `unknown`; `unknown` if you cannot tell).

- For a user-named model run `workflow review ID --model SPEC [--final]` locally without `--native`. Include any requested speed in the launch spec, e.g. `codex:gpt-6.3-astra:xhigh:fast`. Follow the returned route. Report failures without substitution.
- `cloud`: see Cloud.
- `for_this_session: native`: see Native, with `native.<your provider>`.
- For configured `managed`, `balanced` or no matching `native` key, run the `managed` command without `--native`. Any launch returning `launch: native` continues at Native step 2.
- `native` (empty list) needs `--native` and a fresh independent reviewer, never yourself. Follow the recovery in `native_limitation` if present.
- Never skip the first candidate for a later native profile; a thread-limit error from another launch proves nothing.

`workflow review ID [--brief FILE]` applies off/auto/always and incremental review policy. SKIPPED is not PASS.

For long managed reviews where the shell or waiting agent may disappear, append `--keep-running`. The command still waits. Ctrl-C cancels. After loss or SIGTERM, a started request can finish and save its answer. No new repair or fallback starts without the waiter.

If the command disappears, run `workflow inspect ID` before retrying. For a managed `review.pending_round` marked `running`, wait. Apply a saved verdict with `review.result_command` (`workflow review-result ID --round=ROUND --reconcile`) without another review attempt. An abandoned round or `ended_without_response` has no verdict. Never infer one from raw captures.

Codex project profile: before an empty-list round, confirm the spawn tool offers `ab-reviewer-project` with fresh context. For a configured project pick add `--project-native MODEL EFFORT` on either launch form for each supported `project_spawn_options` pair. If inspect names that profile and the opening pair is unsupported, run without `--native`.

## Native

1. `workflow review ID --native [--author VENDOR...] [--provider PROVIDER] [--brief FILE]`. Use `--provider` for an undetected CLI. Without `message` do not spawn.
2. Spawn a fresh read-only reviewer on `profile` when supplied (`fork_turns="none"` or `fork_context=false` in Codex) with `message` as its whole prompt and every supplied `spawn_options` field (including `service_tier`) as a tool argument.
3. From Claude Code or Codex submit the unchanged final message saved outside the tree with that launch's `result_command`, naming the actual reviewer and configured effort. Keep `--round=ROUND` to reject late answers. Otherwise the sole pending native round takes it, even under staged review. A mismatch leaves it pending. Use the assigned profile or the printed managed retry.
4. If spawning or required arguments fail before work starts, tell the user why and run `managed_retry` as printed. With an empty list, restore the profile and restart or configure candidates. If a started reviewer becomes unavailable, run `fallback_command` when present. Do not loop spawns.

After switching CLIs, recover a recorded answer as below.

## Read the result

1. One `Verdict: PASS|NEEDS_WORK|INCONCLUSIVE` line and findings `- [SEVERITY] path:line — text`; LOW notes on PASS are optional. A missing line number means unknown location.
2. An unreadable form gets one free repair: send a native `repair` once to the same reviewer and resubmit with the same `result_command`. Managed and PR reviews handle repair themselves. Never edit an answer.
3. Tell the user before acting, in a status block in the user's language, including all labels: bold header with task number, round number and limit, verdict and reviewer from `route`; one bullet per finding with severity, location, essence and your assessment; PASS notes separately; next action in bold.
4. `reconciliation.status`: `applied` recorded it (an initial PASS may advance to the final reviewer); `stale`, `superseded`, `invalid_input` accept nothing; for `saved`, `error` or `blocked` fix the branch, tree or tracker and run `workflow review-result ID --round=ROUND --reconcile` (free).
5. Read `report_text` pages through the final marker. Check summary claims against the original `result_path` from `workflow review-result ID --round=ROUND`. Reconciliation may use a scout if a managed report lacks a usable summary. Read `stream_path` only for failure, INCONCLUSIVE or dispute. Never publish private answers or streams, edit workflow state or restore refs to revive acceptance.

## Findings and follow-ups

1. Verify each finding by the coordinator's cause and neighboring-path checks. Reject taste, quota-driven and hypothetical blockers; a complexity finding needs a location, a real cost and a simpler alternative.
2. Journal valid findings in the tracker language, uncheck only contradicted items, `tracker claim ID --resume`, fix by ab-work, commit, answer each finding in `--brief` and review again.
3. The first round covers the whole diff. Follow-ups usually cover fixes and effects. A `focused` PASS covers the head. INCONCLUSIVE, unusable history, new production paths, changed production binaries or net fixes exceeding a third of the last whole round’s changed lines (tests excluded) restore whole review. `--whole-diff` overrides focus and delta exemption. Threshold acceptance opens no round and records no PASS.
4. With incremental review on and Final review off, dismiss a finding within `review.dismiss` that the code contradicts, that is outside the task or that the task records as an accepted limit: `workflow review-dismiss ID --finding N --reason TEXT --round=ROUND` (N from `numbered_findings`, reason in tracker language). Follow the returned step. Never dismiss a valid finding to save a round.
5. Escalate material disagreement or no progress; never award yourself PASS.

## Failures and budget

- Managed failures move to the next candidate. Three unusable runs stop the launch. Cancellation stops without charge. Wait for a new review request.
- `max_rounds` counts received verdicts. Stop at the limit or after two failed rounds with invalid answers (including failed repairs or managed PASS or NEEDS_WORK without required reading). A verdict clears that count. Quota, timeout and unavailability spend neither. Ask the user; only on their decision run `workflow review-budget ID --reason TEXT [--limit TOTAL]` (clears failures, TOTAL = used + extra). Keep budget history out of briefs.
- For final review inspect `review.required`, `review.route` and `review.final_review.stage` (`final` keeps the configured reviewer after fixes, `complete` is done, including a PASS by a fallback or user-chosen final reviewer). The result’s `round_stage` and `candidate_at_launch` describe the completed round. On `final_reviewer_unavailable`, offer the reported choices (rerun later, `--model SPEC`, `workflow approve ID --reason TEXT`), choose nothing for the user and continue other tasks; run and report a model they named in advance for this case.
- After validation `workflow approve ID --reason TEXT` records explicit acceptance by the user.
- When the base already contains the work, review the whole implementation; unclear scope is INCONCLUSIVE.

## Cloud

Push first (ab-pr). `workflow review PARENT` posts task descriptions, brief and dismissal reasons to the PR once per scope. Approval must cover GitHub and PR readers. Rerun to poll with the same brief and `--author`. Claude may get one format repair comment. Codex cannot review the same head against a new base. The bot must support the configured model and effort. Both budgets apply. Timeout (`wait_seconds`) spends no attempt. Report `fallback: local`. Run `local_command` immediately if approval covers that route and its fallbacks (replace `--author unknown` when known), else ask. Without `local_command`, report the missing setting. `--managed` reviews locally. Subtasks are always local. Never bypass a host refusal.

Never paste a diff into an assignment. Without a configured scout, shorten your own notes by the reported bytes and read oversized reports as pages. A pre-launch text failure opens no round. Report size or summary failures. Never split assignments or raise limits.
