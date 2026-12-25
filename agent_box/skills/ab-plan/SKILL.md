---
name: ab-plan
description: Plan a tracked deliverable into a useful checklist or parent task with subtasks, reusing existing code and libraries.
---

# ab-plan

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

1. Read the task, repository guidance, dependencies and decisions. Search other tasks (`--include-done` for past ones) when overlap is plausible. Use ab-interview only for material open choices.
2. Inspect existing code to reuse. Research libraries from official sources only for a material dependency choice and record choice, version and date.
3. For research needing substantial reading, follow `execution.scout` of `workflow inspect ID`: `self` stays here; `delegate` runs `workflow delegate ID --role scout --brief FILE --output reference` (the scout's English brief: goal, one question, scope, limits). A native handoff gives `task_call` or `message`, and `result_command`; handle it as in ab-work. Count all scouts against `workflow.scout.limit`; never spawn from inspect.
4. Small work stays one task with a checklist. Larger work becomes subtasks in the same project, each testable in one context; no project per spec, no setup or test pseudo-tasks. Write new descriptions as `##` sections Goal, Context, Acceptance, Validation in the tracker language, with `- [ ]` items. Implementation tasks name reference documents as `path#heading` with purpose: verify them, keep an existing reference section where it is, else add it under Context. A missing decision needs a question, not an invented link.
5. Tier 1-3 is optional: it selects worker, sync and reviewer lists only with `workflow.use_tiers`. The user's tier wins. Otherwise set one only when that tier's list is configured and difficulty or risk clearly differs, never to pass readiness or from pins or list contents.
6. Set priority from evidence (ab-tracker). Add real dependencies: a blocker only when a task needs another's result, never for ordering or file overlap. Ask about material unresolved alternatives, then update the affected tasks once. Prefer a few behavioral regression tests.
7. Mark a fully specified subtask Ready at once. Use one parent branch and PR; with `workflow.worktrees` plan independent parts as separate subtasks. Then run `workflow sync PARENT --event plan` by ab-sync.
