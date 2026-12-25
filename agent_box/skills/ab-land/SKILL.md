---
name: ab-land
description: Bring a reviewed parent through its configured GitHub or local merge route and complete its tracker task.
---

# ab-land

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

Land an accepted task by its configured route without asking. Ask only about a blocker or disputed scope; unattended runs return needs-human. Never bypass branch protection or force-push.

## Inspect

1. Read the parent and run `workflow inspect PARENT`: it gives the effective merge mode, scope and triggers. Never guess the route from host config inside a box. `workflow land PARENT inspect` and `merge` work from any checkout.
2. GitHub: confirm PR identity and head; check CI, threads, comments, mergeability and branch protection. Default-branch drift is advice.
3. Local, before another review: record a missing default with `git remote set-head origin BRANCH` after verifying it; restore a missing local base at its verified tip; if origin's base has commits the local one lacks, `git fetch origin` and reconcile first; for a missing object, fetch it online or use a complete clone.

## Review and fix

1. Run every round by ab-review along `review.route`, cloud included.
2. Verify feedback before another round. To fix, `agent-box tracker claim PARENT --resume`, fix by ab-work and journal progress in the tracker language. Reviewers only read: you answer and resolve GitHub threads after verifying, in `configuration.engineering_language`.
3. Commit, then run validation and required local review together; a cloud round needs the pushed head first. A person's GitHub APPROVED review of the current head can satisfy ordinary review; SKIPPED, app approvals and reactions do not. A final stage still needs its PASS. `workflow approve PARENT --reason TEXT` records the user's acceptance.
4. CI failure, stale review, unaddressed threads, uncertainty, timeout or repeated findings without progress prevent merge. Keep a short iteration summary in the tracker.

## Merge

1. `workflow land PARENT merge [--method squash|merge|rebase]`.
   - GitHub pins the head and squashes by default; a queued merge is not Done.
   - Local fast-forwards the local base to the accepted head; `--method merge` only adds a warning and still fast-forwards. A dirty or diverged base checkout is preserved. With `auto_push`, the accepted head is still published (a diverged base only while origin is at the reviewed fork) and the lag reported; without it, both block.
2. After any failure run the same command again: it continues, never merges twice and publishes only the accepted head. Never force-repair a remote.
3. A refusal names what is missing:
   - Open items of the parent or a subtask: all must be closed now, manual ones too.
   - No acceptance for this head (for example on a new clone): use the managed checkout from `workflow inspect PARENT`, or the parent branch, validate and review (or approve), then merge.
   - Base already contains the head: review the complete implementation or take explicit acceptance; an empty diff is not a PASS.
   - Diverged base: run `workflow validate`, which merges a conflict-free base in a clean managed worktree before testing. For conflicts or an ordinary checkout, merge it into the task branch by ab-work, then validate. Follow `next_step` (a carried acceptance costs no attempt). A subtask's base is the parent branch.
   - Changed default or base tip: verify origin, `git fetch origin`, refresh the recorded default and inspect again.

## After

1. Handle the plan sync request with ab-sync before dependent work.
2. Report `cleanup` separately from merge and Done. `workflow land PARENT cleanup` retries it; leave the task checkout first. Branch cleanup settings are off by default; do not enable them just to finish. If the project always regenerates some ignored files, suggest `workflow.cleanup_ignored_paths` in the main checkout's configuration, never for local data.
