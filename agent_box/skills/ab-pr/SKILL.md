---
name: ab-pr
description: Open one GitHub PR for a validated parent task whose configured route lands through GitHub.
---

# ab-pr

Before coordinating work, read `agent-box workflow behavior --role coordinator`; follow its effective instructions and startup guidance notice. Assigned delegates use the behavior in their assignment.

Open the pull request the configured route calls for without asking; ask the user only about a blocker or disputed scope. Read the parent and its subtasks. Confirm the subtasks are integrated and the validated parent is In review. Inspect the actual complete diff and validation/review evidence. Do not create a PR per microtask.

Use this skill only when `workflow.merge_mode` is `github`. Local mode rejects PR creation without contacting GitHub and lands through ab-land instead.

Write a concise title and body in the `configuration.engineering_language` that `workflow inspect` reports, else English, leading with the concrete problem and resulting behavior. Include the tracked parent link, acceptance evidence, validation and material limitations. Use an existing repository template when present. Put multiline content in a temporary file outside the working tree; PR preparation requires a clean task branch.

With a GitHub Projects tracker write no closing keywords (`Closes`, `Fixes`, `Resolves #N`) in the body or commit messages: linking moves the task back to In progress and automatic closure on merge can preempt `workflow land` recording Done. `workflow pr` refuses such a body. Name the task by link or `#N` alone.

Follow `workflow inspect PARENT` to the parent checkout and run `workflow pr PARENT --title TITLE --body-file FILE [--draft]` there. It resolves the parent branch from Git and the base from origin's default branch, then safely pushes only the parent. Existing matching PRs are reused; later commands find the PR on GitHub by head and base, so nothing records its number. Do not force-push, retarget, overwrite a user's PR body or bypass repository policy.

Report the PR link and continue with ab-land. Use the current `review.route` and optional `final_review.stage` from `workflow inspect PARENT` to run ab-review. A configured PR bot can supply the opening verdict. When inspect advances to the local final reviewer, continue there.
