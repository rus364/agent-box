# Tracker

`agent-box tracker` reads and maintains tasks in **Vikunja** (API v2), **GitHub
Projects** or **Jira Cloud / Server / Data Center** (REST v2), on the host and
in boxes. The tracker owns task lifecycle, Git and GitHub own branches and pull
requests, and comments are a human journal. The [workflow](workflow.md) builds
on it.

## Enabling it

It is off by default and no provider is selected; a saved connection does not
select one.

1. In `agent-box config`, enable **Tracker**, choose a global provider (or let
   each repository choose in `.agent-box.json`) and fill its server URL and
   token under **connections**. Credentials are stored in global configuration.
2. Enable **Workflow** for the workflow skills and repository instructions.
3. In each repository, ask the agent "set up agent-box here", or run:

```bash
agent-box tracker status                           # account, binding, lifecycle columns
agent-box tracker projects                         # list projects
agent-box tracker setup --project 12               # preview boards and columns
agent-box tracker setup --project 12 --apply       # save the binding
```

If this checkout selects no provider or another one, name it until the binding is
saved: `agent-box tracker --provider jira projects`, then the same with `setup`.
For an organization's GitHub project pass `owner/number` or its URL to `setup`;
`projects` lists only your own before the repository is bound.

The binding stores the provider, project, `recursive` flag and connection URL in
`.agent-box.json` (see
[project configuration](../configuration.md#project-configuration)) and keeps
your other overrides. Commit it: a clone elsewhere needs only a global
connection with the same URL. With Workflow on, setup also maintains a block at
the start of `AGENTS.md` and an import in an existing `CLAUDE.md`, keeping your
text and refusing to replace an edited block. With Workflow off it leaves
instructions alone. Local mode tries to commit setup files without pushing.
If setup lists `commit_on_branch`, resolve any `commit_deferred` reason and
commit the changes yourself (in GitHub mode, on a branch for a PR).

## Lifecycle

Every bound project needs these five states, read live. Names ignore case.
In Vikunja a set done flag means Done. Otherwise the card's column decides,
with the designated done bucket taking precedence over names. Extra columns may stay.

| State | Meaning |
| --- | --- |
| Backlog | Requirements or scheduling are not ready. Starting moves it to In progress |
| Ready | Specified; dependencies and ownership are checked before starting |
| In progress | Work has started |
| In review | The parent is finished; landing is pending |
| Done | Integrated, or closed with a reason |

Missing or ambiguous states need repair. An unreadable state appears as
`Unknown` with `state_reason`. Stopping work changes nothing by itself: the
coordinator asks before changing state, ownership, priority or blockers, and
[workflow pause](workflow.md#stopping-and-resuming-work) keeps all of them.

## Everyday commands

Output is JSON. `get` accepts a visible number (`"#21"`), an exact title or a
task URL or canonical ID. Use `resolve REF --title` for a numeric title,
`resolve REF --project P` to narrow the search. For a number matching another
task's ID use `"#N"` or a URL. Use `get ID --canonical-id` for an exact ID.
Other task commands take the returned `id`. Plan sync writes
also accept provider ID aliases and report `resolved_from` and `canonical_id`.

```bash
agent-box tracker ready                            # Ready tasks you may claim
agent-box tracker get "#21"                        # task with comments
agent-box tracker get "#21" --context              # plus directly linked descriptions
agent-box tracker get 123 --no-comments
agent-box tracker search "login" --include-done    # open tasks, or finished ones too
agent-box tracker claim 123                        # assign yourself, In progress
agent-box tracker checklist 123                    # revision and items
agent-box tracker check 123 1 3 --revision REV     # tick items 1 and 3
agent-box tracker comment 123 --file progress.md
agent-box tracker create --title "..." --description-file task.md --parent 120
agent-box tracker relation 124 blocked-by 123
agent-box tracker state 123 Done --reason "Superseded by #130"
```

- **Checklists:** one requirement per line as `- [ ]` or `- [x]`, nested items
  indented under the parent's content. Ordered and stacked list markers also
  count. Fence examples. Code and raw HTML blocks are skipped. The checklist
  revision covers wrapped and nested lines. Use `check ... --undo` to untick.
- **`--context`** adds tasks linked one hop away with relation, state and full
  description, three distinct neighbors per page. Follow `context.next_page`
  with `--context-page N`. Links are live. With `discovery_errors`, `total` is
  unknown and pages cover `known_total` only. Retry from page 1. Check each
  entry for errors and the root for `comments_error`. Use `comments ID` for a
  neighbor's journal, ordinary `get` for write revisions and `search QUERY
  --include-done` for unlinked decisions.
- **Claiming** starts a named Backlog or Ready task after checking blockers and
  ownership. It assigns you and enters In progress via Ready if necessary.
  Outside staging `state ID "In progress"` also claims. For your own In progress
  or In review task, check existing work before `claim ID --resume`. Coordinate
  across machines sharing an account. `ready` and `next` select only Ready tasks.
  A transport failure during checks stops the command.
- **Updates** with only matching titles or descriptions preserve the revision
  and return `unchanged: true`. Explicit priorities always go to the provider.
  Use `update ID --revision REV --description-file FILE` to reject stale edits.
  Empty replacement descriptions fail.
- **Done** follows verified integration: `workflow finish CHILD` marks a subtask
  Done, `finish PARENT` moves the parent to In review, `land PARENT merge` marks
  it Done. `state ... Done --reason` closes tasks never implemented and refuses
  while the `ab/<id>-` branch holds unintegrated commits.
- **Priority:** `--priority N` on `create` or `update` (0 unset, 1 low to
  5 immediate). Use `tier ID N` (1–3) to repair a `tier_error`, which leaves
  the tier null and blocks routing and a clean audit.
- **Relations:** `parent`, `child`, `blocks`, `blocked-by`, `related`,
  `duplicate`. A task and its ancestors need all direct and indirect blockers
  Done. A blocker in another tree also needs its root Done.
- **Search** includes Unknown and matches one case-insensitive substring of
  title or description. Search distinct terms separately. Comments are excluded.

## Failures and retries

A read is repeated up to twice on a connection error or HTTP 502, 503 or 504. A
lost write reply is never retried automatically because the write may have applied.
Errors carry `category` and `retryable`.

- `transport`: check the connection or service. Retries depend on the failure.
- `unknown-outcome`: a write may have applied. Reread the task (or
  `comments ID`) first. After an uncertain `create`, search by title with
  `--include-done`. Check GitHub issues too, since the issue may lack a card.
- `conflict`: reread and resolve the mismatch before writing.

Before repeating `state … Done --reason` check state and journal. The comment
goes first. If a failed `create` names the new task, finish missing steps
(including the tier) without recreating it. Partial batches report `batch.changed`,
`untouched`, `failed` and any `unchanged`. Inspect `failed` first.
Its comment, assignment or write may have applied.

## Vikunja

**Connection:** server URL and API token. Outside host networking a box reaches
loopback URLs through `host.containers.internal`.

**Projects and boards.** A binding names a project ID, root only unless set up
with `--recursive`. Rerunning setup for the same provider, server and project
keeps the saved scope unless you pass `--recursive` or `--no-recursive`. Recursive projects are searched together,
each with its own board; `audit --recursive` also checks children of a
root-only binding. Projects outside the subtree are read-only. Each project
needs one manually managed Kanban view with a bucket per state; its done bucket
is Done.

Prepare columns through `ab-setup` or `ab-adopt`, which propose a plan from
board metadata for you to confirm. By hand, the mapping names all five states
with an existing bucket ID, or `null` to create one:

```bash
agent-box tracker provider vikunja board init 12 --recursive   # metadata only
# mapping.json: {"Backlog":101,"Ready":null,"In progress":102,"In review":null,"Done":103}
agent-box tracker provider vikunja board init 12 --mapping mapping.json > plan.json
agent-box tracker provider vikunja board init 12 --plan plan.json          # preview
agent-box tracker provider vikunja board init 12 --plan plan.json --apply  # once confirmed
```

A plan reuses, renames, creates and orders columns and sets default and done; no
column is deleted or merged and no card moves. Renames keep IDs and limits.
Lifecycle columns come first, other columns keep relative order. A changed
done bucket doesn't reconcile old done flags. Resolve filters or ambiguous
views first. A completed plan is a no-op. In a quiet window, inspect changes
(including counts) and make a fresh plan after drift, partial failure or
unknown outcome. Keep plans outside the repository. To investigate
disputed column meanings, ask explicitly: a scout reads a small sample
(`board sample 12 --bucket 101 --limit 3`, one page, maximum ten tasks,
no comments). Without a scout route, clarify the mapping yourself.

**Moving and cleanup.** `tracker move TASK... --project P` moves tasks with
their subtrees to another project of the binding (IDs stay, visible numbers
change). Include the parent. If interrupted, repeat the same command to
restore the remaining states before another move. `tracker delete-project P`
deletes only an empty leaf subproject. If deletion fails, retry by ID.

**Product extensions** (`tracker provider vikunja --help`): projects, labels,
views, buckets, raw fields, bulk updates and CSV or JSON plan imports. Imports,
bulk updates and board init preview until `--apply`; other commands act at once.
Writes need a binding, except creating projects, preparing boards and
`import plan --create-root` before setup. With a binding, create subprojects
only under a recursively bound parent. `projects delete --force` can delete a
subproject **with its tasks and children**, never the bound root. Shared
labels can only be detached with `labels remove LABEL --task ID`.
Imports create tasks and reuse checkpointed rows. Check projects, referenced
IDs, assignees and manual boards for rows naming a bucket. Inspect existing
tasks before resuming. Checkpoints are per server, plan and `--project`.
Older ones without a server are ignored.

**Adopting an existing project.** `ab-adopt` normalizes a copy of the tree,
then at cutover renames the original to `TITLE — backup ID` and binds the
repository to the copy. Preview each step before `--apply`. Pause other edits
throughout. There is no incremental sync. Review outside relations and new
share URLs. Old links and integrations still point to the backup.

```bash
agent-box tracker provider vikunja board init 12 --recursive   # metadata first
agent-box tracker adopt clone --project 12 --apply             # prints RECEIPT
agent-box tracker adopt boards --receipt RECEIPT               # staging metadata
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --mapping mapping.json > plan.json
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --plan plan.json          # preview
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --plan plan.json --apply  # each project
agent-box tracker --adoption RECEIPT audit
agent-box tracker adopt cutover --apply
```

The receipt stays in workflow state (keep that default in a box). Ordinary
commands work on the copy with `--adoption RECEIPT`. Plan staging boards with
staging IDs, never source IDs. For an explicitly requested scout sample, add
`--project STAGING_ID --sample BUCKET_ID --limit 3` to `adopt boards`.
Resume with the same receipt. For an uncertain clone, verify the new project
before [repairing the receipt](../design/tracker.md#vikunja-adoption). After
normalization begins, audit staging or repeat cutover, never clone again.

## Jira

**Connection:** the site base URL with any context path, without
`/rest/api/2`, and:

- **Server/Data Center:** a personal access token in `token`, `username` empty
  (Bearer authentication).
- **Cloud:** the account email in `username` and an unscoped (classic) API token
  in `token` (Basic authentication). Scoped tokens and OAuth are unsupported.
  Cloud is tested only offline, not against a live account.

```bash
agent-box tracker --provider jira projects
agent-box tracker --provider jira setup --project PROJ            # then --apply
agent-box tracker get PROJ-123
```

- **IDs** are issue keys (`PROJ-123`); `#123` resolves in the bound project.
  URLs must match the site and project. Other projects are readable by key only.
  No recursion.
- **Lifecycle** needs the five status names on every issue type, with one shared
  ID per status. Missing or ambiguous statuses block `ready` and `next`.
  Other statuses read as `Unknown`. A state change
  needs exactly one available transition. Jira permissions, screens and
  validators apply. Configure missing statuses or transitions in Jira.
- **Creation** uses `Task`, or `Sub-task` with a top-level `--parent` in the
  same project. A sole type of the right kind also works. No reparenting.
  Extra required fields need defaults. One assignee (Cloud account ID or
  Server/DC username).
- **Text** is plain REST v2. Structured descriptions are refused. Ordinary
  `get --no-comments` still reads comments for the task revision.
- **Links:** `blocks` (incoming ones gate readiness), `relates to`,
  `duplicates`. Each outward description must be unique. Duplicates stay open.
  Tiers and normalization use labels.
- **Priority:** Lowest/Low 1, Medium 2, High 3, Highest/Urgent 4, Immediate 5,
  unknown 0. Writes use Low and prefer Urgent over Highest. Zero keeps the
  default on create and requests clearing on update, which Jira can refuse.
- **Cloud search is
  [eventually consistent](https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/)**,
  so use keys for new or moved issues. An empty search cannot rule out creation.
- Move, delete, adoption, imports, attachments and bulk commands are
  unsupported. Stale writes are detected by rereading, not atomically.

## GitHub Projects

**Connection:** the API URL (`https://api.github.com` or
`https://HOST/api/v3`) and a **classic** token with `repo` and `project` scopes
(or `gh auth token` with them); fine-grained tokens cannot reach personal
projects. It is separate from **Credentials → GitHub** and can push code, so
enabling the tracker gives the box that access.

**Binding:** a user or organization project (`owner/number` or URL) plus this
repository, read from origin. Never recursive.

- **Tasks** are this repository’s issues on the board, by issue number. Other
  repositories’ issues are read-only (`owner/repo#N`). Pull requests are never
  tasks, nor are drafts until converted (`tracker provider github drafts list`,
  `drafts convert ITEM` keeps the column).
- **Done is a closed issue;** agent-box closes and reopens it. An open issue in
  Done reads as `Unknown`. `state ... Done --reason` closes as not planned.
- **Relations** are GitHub sub-issues, dependencies, *relates to* and *duplicate
  of* (which checks for unintegrated commits and closes the issue). Removing a
  duplicate link leaves the issue closed. `relation` accepts `owner/repo#N`
  at either end. Both issues must be on this board in this repository,
  even for `--remove`.
- **Priority** is the board field Immediate to Low; tiers and normalization are
  labels (`ab:tier:N`, `ab:normalized`).
- `move`, `delete-project` and staging adoption do not apply.

**Preparing the board.** Board init plans the Status and Priority options,
renaming `Todo` to Backlog and `P0`–`P2` to Urgent, High and Medium without
losing card values:

```bash
agent-box tracker provider github board show octo-org/5
agent-box tracker provider github board init octo-org/5            # dry run
agent-box tracker provider github board init octo-org/5 --apply
```

**Disable two project workflows** under **Workflows**: *Pull request linked to
issue* and *Pull request merged* move cards before anything is proved (`status`
and `setup` warn). For the same reason `workflow pr` rewrites `Closes #N` to
`Refs #N` in a new body, and gives the owner a `gh pr edit` command for an
existing one.

**Adopting an existing project** happens in place: board init, then
`ab-normalize`.

## Normalizing tasks

`ab-normalize` processes tasks not handled yet. A processed task gets the
`ab:normalized` label, which does not mean Ready or Done; remove it or run
`tracker normalized ID --undo` to request another pass.
`tracker normalized --done` marks every completed task in scope.

## In the box

Sessions share read-only snapshots within a workspace. The host's saved
`config.json` stays outside the box. Disabling Tracker omits connection
secrets from new snapshots even with Workflow on.
See the [tracker design notes](../design/tracker.md).
