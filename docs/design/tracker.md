# Tracker design notes

For contributors: how the contract in [the tracker guide](../integrations/tracker.md)
is kept, and why.

## Principles

- **Derived, not stored.** Views, columns, Status options and IDs are read live,
  so a renamed column is an error instead of a silently moved card. There is no
  per-repository column override and no runtime synonym (`To-Do`, `Doing`,
  `Todo`): a board that does not say what its columns mean is fixed in the
  tracker. Preparation proposes meanings, the user confirms, and a
  snapshot-bound plan applies them.
- **Comments are a human journal** with nothing machine-readable. Coordinator
  text follows the tracker language (`workflow.tracker_language`,
  `workflow.language`, then the task's own); new tasks without one use the
  user's language, and fixed diagnostics may be English.
- **Roles** are a contract, not credential isolation, the same for native and
  managed runs. Checkboxes record evidenced progress, never review acceptance.
- **Scope.** A recursive binding makes every project under the root mutable;
  readable tasks outside it keep their own board's state.

## References and search

- A visible number, exact title or task URL resolves across the binding. Only a
  missing-task response counts as absence; duplicates are shown for the user to
  choose. There is no fallback to description text or global IDs, and URLs
  outside scope are never redirected to adopted copies.
- A bare number that is both a canonical ID and another task's visible number is
  refused. Plan sync also checks IDs outside the binding, since linked tasks can
  supply evidence, and offers only authorized IDs.
- Search returns compact open tasks after reading every page. A substring match
  finds candidates, never the user's intended task. `--exclude-label` limits
  agent context, not API traffic.

## Writes

- **No write retries.** Reads are repeated on connection failures and HTTP 502,
  503 and 504 within twice the request timeout, never on certificate errors; a
  lasting failure is `transport`. A lost write reply or invalid success response
  is `unknown-outcome`, not retryable, and earlier writes of the same command
  may have applied.
- **Optimistic checks are not compare-and-swap.** The adapter rereads and
  compares before editing. The tested Vikunja returns ETags but ignores
  `If-Match` on PATCH, so the last race stays open.
- **Checklist revisions** digest the item texts in order, with their wrapped and
  nested lines, so a comment, a title change or a ticked box does not stop
  `check`. The task revision is accepted too.
- **Claims** check state, blockers and assignees, assign, move, reread, under a
  local lock. Assignment plus column is not a distributed lock. `tracker claim`
  needs `--resume` for the caller's own In progress task because it cannot see
  the checkout; `workflow begin` checks locks and checkout itself and continues
  with a warning unless work there is uncommitted or the task's branch is gone.
- **Closing unimplemented work** judges every named task before moving any, and
  asks origin itself for `ab/<id>-` branches because `refs/remotes/*` is only as
  fresh as the last fetch. An unfetched commit asks for a fetch.

## Vikunja

- `board init` never infers names: an explicit mapping builds a plan, `--plan`
  applies exactly that plan, and a changed board refuses. Lifecycle columns are
  ordered first; bucket updates keep title, position and limit; no task moves,
  merges or deletions happen. Discovery fetches no cards. API contract:
  [v2 OpenAPI](https://try.vikunja.io/api/v2/openapi.json), checked 2026-10-21.
- **Move** takes whole subtrees, because a parent and its subtasks share a
  project. Vikunja drops a moved card into the default column, so a second write
  restores the state, recorded in workflow state first; a rerun finishes an
  interrupted move and other moves wait.
- **Delete project.** Vikunja deletes tasks with the project, unconditionally and
  without undo, so the command archives it (refusing new tasks), checks it is
  empty, deletes, and unarchives on refusal, under the move lock.
- **Import** links rows to tasks only through a local checkpoint per server and
  target; a matching title proves nothing.
- Loopback URLs become `host.containers.internal`; a DNS name resolving to the
  host keeps its URL for TLS and gets a Podman host mapping.

## Vikunja adoption

- The receipt records repository, server, source and new project IDs, names, the
  previous binding and intentionally removed relations, never tracker state. A
  staging `relation --remove` records the intent before the API call, so only
  that edge is excluded from preservation checks.
- Clone uses native project duplication once per project (checked on v2.5.0),
  matching tasks by per-project index; there is no custom deep copy. A
  `clone.pending` entry marks an uncertain duplicate: verify it in the provider,
  record it under `clone.projects` and never retry automatically. After the first
  staging move (recorded in `clone.tasks`) clone cannot be rerun, because visible
  numbers change. Deleted staging subprojects are recorded in `clone.removed`.
- Attachment and comment counts, assignments and internal relations are checked
  before normalization and before cutover. Labels are global, so adoption never
  renames or deletes them. History, webhooks, reactions and subscriptions are not
  migrated.
- External relations are best effort; outgoing `blocking`, external
  parent/subtask, `copiedfrom`/`copiedto` and unknown kinds are reported as
  `manual` with a short staging comment.
- Cutover renames the original to `TITLE — backup ID`, then writes the new
  binding atomically; a rerun continues from actual names and binding. Nothing is
  deleted. Plan sync runs only afterwards, since it reads the current binding.

## GitHub Projects

- The binding names a project; the repository is origin's, because a stored copy
  could only disagree with it.
- A closed issue is Done whatever its column, since GitHub keeps issue and card
  apart; an open issue in Done reads as `Unknown`.
- Writing Done moves the card, then closes the issue: a failure between leaves a
  visible `Unknown` that a rerun finishes, while the other order would leave a
  closed issue reading as Done in an old column. Board workflows can overwrite a
  write seconds later, so transitions are reread and written once more.
- A duplicate is a closing reason, so marking one runs the unintegrated-work
  check. Option IDs are read per process and never persisted.

## Jira

REST v2 text fields on both deployments: Cloud uses cursor `/search/jql`,
Server/DC offsets. Cloud search only returns keys and issues are read through
v2, because enhanced search can return ADF that must not be flattened into
checklists. Lifecycle comes from project statuses checked for every issue type;
a status ID is never assumed to be a transition ID. Comments contribute to
checklist revisions even when the issue timestamp does not change.

Atlassian's MCP server targets Cloud only, and neither it nor
`sooperset/mcp-atlassian` provides the lifecycle, scope, revision and
uncertain-write contract, so direct REST avoids a server process and runtime
dependencies.

## Live checks

The suite never touches a real tracker. Two opt-in scripts create and remove
their own data:

```bash
PYTHONPATH=. python3 tests/live_vikunja_adoption.py --run
PYTHONPATH=. python3 tests/live_github_tracker.py --run --project OWNER/N --repository OWNER/REPO
```

## Container access

Connections and policy are rendered into an immutable snapshot under
`runtime/tracker/workspaces/<id>/sessions/<session>/config.json` (0700/0600). A
box gets only its workspace's directory, read-only. Workflow evidence, locks,
counters and import checkpoints use their own writable state mount. Secrets
never enter Podman argv.
