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
   token under **connections**. Credentials stay in the global configuration and
   reach a session only through its private snapshot.
2. Enable **Workflow** for the workflow skills and repository instructions.
3. In each repository, ask the agent "set up agent-box here", or run:

```bash
agent-box tracker status                           # account, binding, lifecycle columns
agent-box tracker projects                         # projects the token can see
agent-box tracker setup --project 12               # preview boards and columns
agent-box tracker setup --project 12 --apply       # save the binding
```

The binding stores the provider, project, `recursive` flag and connection URL in
`.agent-box.json` (see
[project configuration](../configuration.md#project-configuration)) and keeps
your other overrides. Commit it: a clone elsewhere needs only a global
connection with the same URL. With Workflow on, setup also maintains a block at
the start of `AGENTS.md` and an import in an existing `CLAUDE.md`, keeping your
text and refusing to replace an edited block.

## Lifecycle

Every bound board needs exactly these states, matched by name ignoring case and
read live:

| State | Meaning |
| --- | --- |
| Backlog | Requirements or scheduling are not ready. Starting moves it to In progress |
| Ready | Specified; dependencies and ownership are checked before starting |
| In progress | Claimed by the token's user |
| In review | The parent is finished; landing is pending |
| Done | Integrated, or closed with a reason |

A renamed or deleted column is an error. A task whose state cannot be read reads
as `Unknown`, with `state_reason`. Stopping work changes nothing by itself: the
coordinator asks before changing state, ownership, priority or blockers, and
[workflow pause](workflow.md#stopping-and-resuming-work) keeps all of them.

## Everyday commands

Output is JSON. `get` accepts a visible number (`"#21"`), an exact title or a
task URL; other commands take the canonical `id` it returns. Plan sync writes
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
  indented. The checklist revision covers wrapped and nested lines of an item.
  Code and raw HTML blocks are skipped.
- **`--context`** adds tasks linked one hop away with relation, state and full
  description, three per page (`--context-page N`). Unread sources appear in
  `discovery_errors` (retry from page 1), `comments_error` or the entry. For
  unlinked decisions search with `--include-done`.
- **Claiming** checks state, blockers and assignees, then assigns you and moves
  the task to In progress (`state 123 "In progress"` does the same). Assignment
  is a cooperative lock: coordinate when machines share an account.
- **Updates** that change nothing return `unchanged: true`. Stale revisions and
  empty descriptions fail.
- **Done** follows verified integration: `workflow finish CHILD` marks a subtask
  Done, `finish PARENT` moves the parent to In review, `land PARENT merge` marks
  it Done. `state ... Done --reason` closes tasks never implemented and refuses
  while the `ab/<id>-` branch holds unintegrated commits.
- **Priority:** `--priority N` on `create` or `update` (0 unset, 1 low to
  5 immediate). **Tiers:** `tier ID N`, which also repairs a `tier_error`.
- **Relations:** `parent`, `child`, `blocks`, `blocked-by`, `related`,
  `duplicate`. Only blockers gate work.
- **Search** matches one substring of title or description, ignoring case, not
  comments.

## Failures and retries

A read is repeated up to twice on a connection error or HTTP 502, 503 or 504. A
write is sent once, because a lost reply does not show whether it applied.
Errors carry `category` and `retryable`.

- `transport`: the repeats failed too. Check the connection.
- `unknown-outcome`: a write may have applied. Reread the task (or
  `comments ID`) first; after an uncertain `create`, search by title with
  `--include-done` instead of creating another.
- `conflict`: what you read changed. Read again, then write.

If `create` fails but names the new task, inspect it and finish the missing
steps (including the tier); do not create it again. A failed batch reports
`batch.changed`, `unchanged`, `untouched` and `failed`; inspect `failed` first,
since its comment, assignment or write may have applied.

## Vikunja

**Connection:** server URL and API token. A box reaches a loopback URL through
`host.containers.internal`.

**Projects and boards.** A binding names a project ID, root only unless set up
with `--recursive` (rerunning setup keeps the saved scope unless you pass
`--recursive` or `--no-recursive`). Recursive projects are searched together,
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
column is deleted or merged and no card moves. Apply refuses if the board
changed: make a new plan, also after a partial failure or unknown outcome, and
edit in a quiet window. Keep plans outside the repository. To investigate
disputed column meanings, ask explicitly: a scout reads a small sample
(`board sample 12 --bucket 101 --limit 3`).

**Moving and cleanup.** `tracker move TASK... --project P` moves tasks with
their subtrees to another project of the binding (IDs stay, visible numbers
change). `tracker delete-project P` deletes an emptied subproject, never the
root.

**Product extensions** (`tracker provider vikunja --help`): projects, labels,
views, buckets, raw fields, bulk updates and CSV or JSON plan imports. Imports,
bulk updates and board init preview until `--apply`; other commands act at once.
Writes need a binding, except creating projects, preparing boards and
`import plan --create-root` before setup. The bound root is never deleted, and
labels are shared, so detach with `labels remove LABEL --task ID`. Prepare
boards before importing rows that name a bucket. Before resuming an interrupted
import inspect existing tasks: checkpoints are per server, plan and `--project`,
and older ones without a server are ignored.

**Adopting an existing project.** `ab-adopt` normalizes a copy of the tree,
then at cutover renames the original to `TITLE — backup ID` and binds the
repository to the copy. Each step previews before `--apply` and resumes on
rerun. Pause other edits meanwhile; the report names outside relations needing
your decision.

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
staging IDs, never source IDs.

## Jira

**Connection:** the site base URL with any context path, without
`/rest/api/2`, and:

- **Server/Data Center:** a personal access token in `token`, `username` empty.
- **Cloud:** the account email in `username` and an unscoped (classic) API token
  in `token`. Scoped tokens and OAuth are unsupported. Cloud is tested only
  offline, not against a live account.

```bash
agent-box tracker --provider jira projects
agent-box tracker --provider jira setup --project PROJ            # then --apply
agent-box tracker get PROJ-123
```

- **IDs** are issue keys (`PROJ-123`); `#123` resolves in the bound project.
  Other projects are readable by key only. No recursion.
- **Lifecycle uses workflow statuses:** every issue type needs the five names,
  one status ID each; `ready` and `next` refuse until Jira administration fixes
  missing or ambiguous ones. Other statuses read as `Unknown`. A state change
  needs exactly one available transition.
- **Creation** uses `Task`, or `Sub-task` with `--parent`. No reparenting; extra
  required fields need defaults. One assignee.
- **Text** is plain REST v2; structured descriptions are refused.
- **Links:** `blocks` (incoming ones gate readiness), `relates to`,
  `duplicates`; each link type must be unique.
- **Priority:** Lowest/Low 1, Medium 2, High 3, Highest/Urgent 4, Immediate 5.
- **Cloud search is
  [eventually consistent](https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/)**,
  so an empty search does not prove an uncertain create failed.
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

- **Tasks** are this repository's issues on the board; other repositories'
  issues are read-only (`owner/repo#N`). Pull requests are never tasks, nor are
  drafts until converted (`tracker provider github drafts list`,
  `drafts convert ITEM`).
- **Done is a closed issue;** agent-box closes and reopens it. An open issue in
  Done reads as `Unknown`. `state ... Done --reason` closes as not planned.
- **Relations** are GitHub sub-issues, dependencies, *relates to* and *duplicate
  of* (which closes the issue). `relation` accepts `owner/repo#N`.
- **Priority** is the board field Immediate to Low; tiers and normalization are
  labels (`ab:tier:N`, `ab:normalized`).
- `move`, `delete-project` and staging adoption do not apply.

**Preparing the board.** Board init plans the Status and Priority options,
renaming the template's `Todo` and `P0`-`P2` without losing card values:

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

The connection is rendered into the session's private snapshot; the box never
sees `config.json`. Disabling the tracker removes the connection secrets even
with Workflow on. See the [tracker design notes](../design/tracker.md).
