---
name: ab-pr
description: Open one GitHub PR for a validated parent task whose configured route lands through GitHub.
---

# ab-pr

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

Only for `workflow.merge_mode: github` (local mode lands by ab-land). Open the PR without asking; ask only about a blocker or disputed scope.

1. Run `agent-box workflow inspect PARENT`. Read the parent and subtasks, complete diff, validation and review evidence. Confirm all subtasks are integrated and Done and the validated parent is In review. One PR per parent, none per subtask.
2. Use `configuration.engineering_language` for title and body. Write the body to a file outside the tree using any repository template. Include the problem and resulting behavior, task link, acceptance evidence, validation and limits. With a GitHub Projects tracker use `Refs #N`, not closing keywords, in PRs and commits.
3. On a clean task branch run `agent-box workflow pr PARENT --title TITLE --body-file FILE [--draft]`. It checks merged history before pushing and reuses an open PR. Retry after a partial publication. With GitHub Projects it rewrites closing keywords in a new body; for an existing PR it prints a `gh pr edit` command for the owner. Never overwrite their body, force-push or retarget.
4. Report the link. Review by ab-review along `review.route` and `review.final_review.stage` from inspect, then ab-land.
