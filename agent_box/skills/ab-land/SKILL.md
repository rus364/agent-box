---
name: ab-land
description: Bring a reviewed parent through its configured GitHub or local merge route and complete its tracker task.
---

# ab-land

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

Land an accepted task by its configured route without asking. Ask only about a blocker or disputed scope; unattended runs return needs-human. Never bypass branch protection or force-push.

## Inspect

1. In the task checkout read the parent and run `agent-box workflow inspect PARENT`: it gives the effective merge mode, scope and triggers. Never guess the route from host config inside a box. Run `agent-box workflow land PARENT inspect`. Both inspect and merge can find a unique task checkout elsewhere in the repository.
2. On GitHub confirm PR identity and head. Check CI, threads, comments, mergeability and branch protection. Default-branch drift is advisory unless Final review detects a changed merge base.
3. Local inspection uses `refs/remotes/origin/HEAD` without Git transport. Before another review record a missing default with `git remote set-head origin BRANCH` after verifying it; restore a missing local base at its verified tip; if `origin/BRANCH` has commits the local base lacks, check live origin, `git fetch origin` and reconcile first; for a missing object, fetch it online or use a complete clone.

## Review and fix

1. Run every round by ab-review along `review.route`, cloud included.
2. Verify feedback and answer prior findings in `--brief FILE`. Escalate material disagreements or scope changes before another round. To fix, `agent-box tracker claim PARENT --resume`, fix by ab-work and journal progress in the tracker language. Reviewers only read: you answer and resolve GitHub threads after verifying, in `configuration.engineering_language`.
3. Commit. Run `agent-box workflow validate PARENT -- COMMAND ARGS` and required local review together unless the local base diverged. In that case validate first as under Merge and inspect the merged head. Return to In review via `agent-box workflow finish PARENT`. For cloud review push via ab-pr first. A current human APPROVED on this head can satisfy ordinary review if `land … merge` records it before merging. SKIPPED, app approvals and reactions never count. An active final stage needs its PASS even below thresholds unless the user accepts via `agent-box workflow approve PARENT --reason TEXT`.
4. Check backup warnings (`auto_push` may start CI) and the shared local/cloud verdict and failure counts. CI failure, stale review, unaddressed threads, uncertainty, timeout or repeated findings without progress prevent merge. Keep a short iteration summary in the tracker.

## Merge

1. `agent-box workflow land PARENT merge [--method squash|merge|rebase]`.
   - GitHub pins the head and squashes by default; a queued merge is not Done. Verify the merged PR’s head, base and merge identity.
   - Local fast-forwards the local base to the accepted head; `--method merge` only adds a warning and still fast-forwards. A dirty or diverged base checkout is preserved. With `auto_push`, publication alone can land the head. After divergence, origin must still point to the reviewed fork or already contain the head. Otherwise reconcile first.
2. After a failure check the refs and tracker, resolve the cause and rerun the command. It resumes without merging twice. Never force-repair a remote.
3. A refusal names what is missing:
   - Open items of the parent or a subtask: all must be closed now, manual ones too.
   - No acceptance for this head (for example on a new clone): use the managed checkout from `workflow inspect PARENT`, or the parent branch, validate and review (or approve), then merge.
   - Base already contains the head: review the complete implementation or take explicit acceptance; an empty diff is not a PASS.
   - Diverged local base: preserve both branches, check conflict paths and run `agent-box workflow validate PARENT -- COMMAND ARGS`, which merges a conflict-free base in a clean managed worktree before testing. For conflicts or an ordinary checkout, merge it into the task branch by ab-work, then validate. Follow `next_step` (a carried acceptance costs no attempt). A subtask targets the parent branch. Handle default-base drift on the parent.
   - Changed default or base tip: verify origin, `git fetch origin`, reconcile and run `git remote set-head origin BRANCH` for a changed default. Inspect again.

## After

1. Handle the plan sync request with ab-sync before dependent work.
2. Report `cleanup` separately from merge and Done. Leave the task checkout and run `agent-box workflow land PARENT cleanup` to retry, on the host if origin is inaccessible. Save local data before any suggested forced removal. Cleanup never republishes the base. Local and remote branch deletion default off. Do not enable them just to finish. If the project always regenerates some ignored files, suggest `workflow.cleanup_ignored_paths` in the main checkout's configuration, never for local data.
