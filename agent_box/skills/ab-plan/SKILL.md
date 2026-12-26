---
name: ab-plan
description: Plan a tracked deliverable into a useful checklist or parent task with subtasks, reusing existing code and libraries.
---

# ab-plan

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

1. Read the task, repository guidance, dependencies and decisions. Search other tasks (`--include-done` for past ones) when overlap is plausible. Use ab-interview only for material open choices.
2. Inspect existing code to reuse. For a material dependency choice check maintained libraries and stable versions in official sources. Record choice, version, date and constraints.
3. Keep quick lookups here. For substantial reading follow `execution.scout` of `agent-box workflow inspect ID`. Count native and managed scouts against `workflow.scout.limit` until finished. Never spawn from inspect or duplicate work.
   - For a user-named scout use `--model SPEC` with any requested speed (e.g. `codex:gpt-6.2-sol:medium:fast`) without `--native` even on `self`. Otherwise keep `self` here. To delegate, write the scout's English brief outside the tree (goal, question, paths, scope, limits). Run `workflow delegate ID --role scout --brief FILE --output reference` with ab-work's routing flags and follow the returned route.
   - On `launch: native`, send only `message` to a fresh `profile` (Codex `fork_turns="none"`) with every supplied `spawn_options` field (including `service_tier`). Send the exact reply on stdin to `result_command` in the issuing checkout. For MiniMax pass `task_call` unchanged to one foreground task, then run `result_command` without stdin in the same session and directory. Discard unverifiable results. Use `managed_retry` if a required argument is unavailable or spawning failed before work started. Read all answer pages.
4. Small work stays one task with a checklist. Larger work becomes subtasks in the same project, each testable in one context; no project per spec, no setup or test pseudo-tasks. Write new descriptions as `##` sections Goal, Context, Acceptance, Validation in the tracker language, with `- [ ]` items for Acceptance and Validation. Implementation tasks name reference documents as `path#heading` with purpose: verify them, keep the reference heading and location, else add it under Context. A missing decision needs a question, not an invented link.
5. Tier 1-3 is optional: it selects worker, sync and reviewer lists only with `workflow.use_tiers`. Scouts have no tier. The user’s tier wins. Otherwise set one only with tiers enabled, a configured `tiers.N` list and clearly different difficulty or risk from ordinary `models` work (higher is harder). Never infer it from pins, list contents or readiness.
6. Set priority from evidence (ab-tracker). Add real dependencies: a blocker only when a task needs another's result, never for ordering or file overlap. Ask about material unresolved alternatives, then update the affected tasks once. Prefer a few behavioral regression tests.
7. Mark a fully specified subtask Ready at once. Blockers still gate starting. Use one parent branch and, in GitHub mode, one PR. With `workflow.worktrees` plan independent subtasks in parallel up to `configuration.parallel_tasks`, one worker per checkout. Otherwise run serially. Then run `workflow sync PARENT --event plan` by ab-sync.
