---
name: ab-pr
description: Open one GitHub PR for a validated parent task whose configured route lands through GitHub.
---

# ab-pr

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

Only for `workflow.merge_mode: github` (local mode lands by ab-land). Open the PR without asking; ask only about a blocker or disputed scope.

1. Confirm the subtasks are integrated and the validated parent is In review. Read the parent, the complete diff and the validation and review evidence. One PR per parent, none per subtask.
2. Write title and body in `configuration.engineering_language` (else English) to a file outside the tree, using a repository template if present: problem and resulting behavior, task link, acceptance evidence, validation and limits. With a GitHub Projects tracker use `Refs #N`, not closing keywords, in PRs and commits.
3. On a clean task branch run `workflow pr PARENT --title TITLE --body-file FILE [--draft]`. It reuses a matching PR. It rewrites closing keywords in a new body; for an existing PR it prints a `gh pr edit` command for the owner. Never overwrite their body, force-push or retarget.
4. Report the link. Review by ab-review along `review.route` and `final_review.stage` of `workflow inspect PARENT`, then ab-land.
