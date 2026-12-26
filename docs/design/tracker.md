# Tracker design notes

For contributors: how the contract in [the tracker guide](../integrations/tracker.md)
is kept, and why.

## Principles

- **Derived, not stored.** Commands read board metadata live and can reuse it,
  so missing or ambiguous states can stop writes before a card is misplaced. There is no
  per-repository column override and no runtime synonym (`To-Do`, `Doing`,
  `Todo`): a board that does not say what its columns mean is fixed in the
  tracker. Vikunja applies confirmed, snapshot-bound mappings. GitHub keeps
  template option IDs so cards retain their values.
- **Comments are a human journal** with nothing machine-readable. Coordinator
  text follows the tracker language (`workflow.tracker_language`,
  `workflow.language`, then the task's own); new tasks without one use the
  user's language, and fixed diagnostics may be English.
- **Roles** govern native and managed runs even when credentials are shared.
  The coordinator owns tracker writes. Only sync may also correct in-scope
  descriptions and journal changes. Checkboxes record evidenced progress,
  never review acceptance.
- **Scope.** A recursive binding makes every project under the root mutable;
  readable tasks outside it keep their own board's state.

## References and search

- `resolve` matches visible numbers, exact titles or task URLs in scope.
  Only a missing-task response counts as absence. Ambiguity needs a choice.
  URLs never redirect to adopted copies.
- Vikunja `get` accepts bare IDs but rejects a number naming two in-scope
  tasks. Plan sync checks outside IDs too for linked evidence and offers
  only authorized IDs.
- Search returns compact open tasks after reading every page. A substring match
  finds candidates, never the user's intended task. `--exclude-label` limits
  agent context, not API traffic.

## Writes

- **Only reads get transport retries.** Reuse a live HTTPS connection after a full
  reply. Retry connection failures and HTTP 502, 503 and 504 while elapsed time
  is below twice the request timeout, never certificate verification failures.
  A lost write reply or invalid success response is `unknown-outcome`.
  Earlier writes may have applied.
- **Optimistic checks are not compare-and-swap.** Field updates reread and
  compare. Relations reuse both scope-checked endpoints. Vikunja returned
  ETags but ignored `If-Match` on PATCH, so the last race stays open.
- **Checklist revisions** digest the item texts in order, with their wrapped and
  nested lines, so a comment, a title change or a ticked box does not stop
  `check`. The task revision is accepted too.
- **Claims** reread state, blockers and assignees independently of the readiness
  search because that snapshot can already be stale. Assign, move and verify
  under a local lock when writable. Assignment plus column is not a distributed
  lock. `tracker claim` needs `--resume` for your own In progress or In review
  task because it cannot see the checkout. `workflow begin` can check locks
  and continue an existing In progress branch with a warning. No branch
  and no evidence can mean a fresh tracker claim.
- **Closing unimplemented work** judges every named task before moving any, and
  asks origin itself for `ab/<id>-` branches because `refs/remotes/*` is only as
  fresh as the last fetch. An unfetched commit asks for a fetch.

## Vikunja

- `board init` never infers names: an explicit mapping builds a plan, `--plan`
  previews it, `--apply` writes exactly that plan, and a changed board refuses. Lifecycle columns are
  ordered first. Bucket updates keep the ID and limit and apply the planned
  title and position. No card moves, column merges or deletions. Discovery
  fetches no cards. API contract:
  [v2 OpenAPI](https://try.vikunja.io/api/v2/openapi.json), checked 2026-10-21.
- **Move** takes whole subtrees, because a parent and its subtasks share a
  project. Vikunja drops a moved card into the default column, so a second write
  restores the state, recorded in workflow state first; a rerun finishes an
  interrupted move and other moves wait.
- **Delete project.** Deletion includes contents without undo. Under the move
  lock, check the leaf is empty, archive to block additions and recheck.
  Undo a new archive on pre-delete refusal. After a failed DELETE retry by ID.
- **Import** links rows to tasks only through a local checkpoint per server and
  target; a matching title proves nothing.
- Outside host networking, localhost and host IPs become
  `host.containers.internal`. DNS names resolving to the host keep their URL
  for TLS and get a Podman host mapping.

## Vikunja adoption

- The receipt records repository, server, source and new project IDs, names, the
  previous binding and intentionally removed relations, never tracker state. A
  staging `relation --remove` records the intent before the API call, so only
  that edge is excluded from preservation checks. Adding it back clears the
  exception. Other missing internal edges block cutover.
- Clone uses native project duplication once per project (checked on v2.5.0),
  matching tasks by per-project index; there is no custom deep copy. A
  `clone.pending` entry marks an uncertain duplicate: verify it in the provider,
  record the verified ID under `clone.projects`, then clear `clone.pending`.
  Never infer a copy from its title or retry an uncertain duplication. After the first
  staging move (recorded in `clone.tasks`) clone cannot be rerun, because visible
  numbers change. Deleting a staging subproject records `clone.removed` before the
  write. If it still exists, repeat deletion before cutover.
- Attachment and comment counts, assignments and internal relations are checked
  before normalization and before cutover. Labels are global, so adoption never
  renames or deletes them. History, webhooks, reactions and subscriptions are not
  migrated.
- External relations are best effort; outgoing `blocking`, external
  parent/subtask, `copiedfrom`/`copiedto` and unknown kinds are reported as
  `manual` with a short staging comment. Eligible links can add an inverse on
  the external task. A `comment_warning` covers only that attempt.
- Cutover renames the original to `TITLE — backup ID`, renames staging to
  `TITLE`, then writes the recursive binding atomically; a rerun continues from
  actual names and binding. Nothing is deleted. Plan sync runs only afterwards,
  since it reads the current binding.

## GitHub Projects

- The binding names a project; the repository is origin's, because a stored copy
  could only disagree with it.
- A closed issue is Done whatever its column, since GitHub keeps issue and card
  apart; an open issue in Done reads as `Unknown`.
- Done moves the card before closing the issue so an interruption leaves a
  visible `Unknown`. Board workflows can undo a transition. The adapter retries
  a confirmed state mismatch once and propagates transport failures. Before
  repeating a command, check state and journal. `state … Done --reason` may
  already have posted the reason.
- A duplicate is a closing reason, so marking one runs the unintegrated-work
  check. Option IDs stay local to the command.

## Jira

REST v2 text fields on both deployments: Cloud uses cursor `/search/jql`,
Server/DC offsets. Cloud search only returns keys and issues are read through
v2, because enhanced search can return ADF that must not be flattened into
checklists. Lifecycle comes from project statuses checked for every issue type;
a status ID is never assumed to be a transition ID. Comments contribute to the task
revision even when the issue timestamp does not change. The separate checklist
revision depends only on item text.

Atlassian's MCP server targets Cloud only, and neither it nor
`sooperset/mcp-atlassian` provides the lifecycle, scope, revision and
uncertain-write contract, so direct REST avoids a server process and runtime
dependencies.

## Live checks

The offline suite never touches a tracker. The opt-in Vikunja script creates
and removes its own fixtures. Use a dedicated sandbox for GitHub. The script
creates and closes issues and lands commits on the supplied repository's
default branch. Add `--merge-mode github` to open and merge a PR, or
`--gh-token` to use the authenticated CLI account.

```bash
PYTHONPATH=. python3 tests/live_vikunja_adoption.py --run
PYTHONPATH=. python3 tests/live_github_tracker.py --run --project OWNER/N --repository OWNER/REPO
```

## Container access

Connections and policy are rendered into an immutable snapshot under
`runtime/tracker/workspaces/<id>/sessions/<session>/config.json` (0700/0600). A
box gets only its workspace’s directory, read-only and shared by sessions there.
Workflow evidence, locks, counters and import checkpoints use their own writable
state mount. Secrets never enter Podman argv.
