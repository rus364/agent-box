# Tracker

The tracker integration gives agents one command, `agent-box tracker`, for
reading and maintaining tasks in an external tracker, in host and container
sessions alike. Providers are **Vikunja** (API v2), **GitHub Projects**, and
**Jira Cloud / Server / Data Center** (REST v2).

The tracker is the source of truth. Lifecycle comes from the board's own
columns, branches and pull requests from Git and GitHub; agent-box stores no
copy of either, and comments are a human journal with nothing machine-readable
in them. The [workflow](workflow.md) builds on this integration.

## Enabling it

Tracker integration is off and no provider is selected by default. A saved
connection does not select its provider. Choose a global default or let each
repository select its own provider in `.agent-box.json`.

1. In `agent-box config`, enable **Tracker**, choose the provider and fill its
   connection under **connections**: the server URL and a token. Credentials
   stay in the global configuration and reach a session only through its
   private snapshot; see the provider sections below for what each needs.
2. Enable **Workflow** if you want workflow skills and repository instructions.
3. In each repository, ask the agent “set up agent-box here” to bind it to its
   tracker project. You can also use the tracker commands directly.

```bash
agent-box tracker status                           # account, binding, lifecycle columns
agent-box tracker projects                         # projects visible to the token
agent-box tracker setup --project 12               # preview
agent-box tracker setup --project 12 --apply       # save the binding
```

`setup` previews, for every project in scope, the board it resolved and the
lifecycle columns it recognized. `--apply` saves the binding in `.agent-box.json`
and preserves your other overrides. With Workflow off, setup leaves repository
instructions untouched. With Workflow on, setup also maintains a block at
the start of `AGENTS.md` and an import in an existing `CLAUDE.md`. It preserves
your text and refuses to replace edited blocks. Commit the binding so a clone
on another machine needs only a matching global connection.

The binding stores `tracker.provider`, `tracker.project`, `tracker.recursive`
and the connection URL; see
[project configuration](../configuration.md#project-configuration). The global
connection must match that URL.

## Lifecycle

Every bound project needs exactly these five states on its board:

| State | Meaning |
| --- | --- |
| Backlog | Requirements or scheduling are not ready. Starting the task moves it to In progress |
| Ready | Specified; dependencies and ownership are checked before starting |
| In progress | Claimed by the token's user and being worked on |
| In review | The parent's work is accepted locally; landing is pending |
| Done | Integrated and validated, or closed with a reason |

Columns are matched by their exact names, ignoring case, and read live on every
command, so a renamed or deleted column becomes an error rather than a misplaced
card. A task whose state cannot be read — a broken board, a card outside every
column — reads as `Unknown`, with `state_reason` saying why.

Stopping work does not change lifecycle or create a blocker automatically.
The coordinator asks you before deferring/blocking work or changing ownership
or priority for that reason. [Workflow pause](workflow.md#stopping-and-resuming-work)
preserves the work and returns to the base without altering these fields.

## Everyday commands

Output is JSON. `get` accepts what a user would type: a visible number such as
`"#21"`, an exact title or a task URL. Other task commands take the canonical
`id` that `get` returns. Plan sync writes also recognize provider ID aliases and
report the submitted `resolved_from` and the `canonical_id` used for the write.

```bash
agent-box tracker ready                            # Ready tasks you may claim
agent-box tracker get "#21"                        # full task, with comments
agent-box tracker get "#21" --context              # add directly linked task descriptions
agent-box tracker get 123 --no-comments
agent-box tracker search "login" --include-done    # open tasks; --include-done adds finished ones
agent-box tracker claim 123                        # assign yourself and enter In progress
agent-box tracker checklist 123                    # revision and checklist items
agent-box tracker check 123 1 3 --revision REV     # tick items 1 and 3
agent-box tracker comment 123 --file progress.md   # append a journal comment
agent-box tracker create --title "..." --description-file task.md --parent 120
agent-box tracker relation 124 blocked-by 123
agent-box tracker state 123 Done --reason "Superseded by #130"
```

For portable checklists, start each requirement on its own line with
`- [ ]` or `- [x]`. Indent nested items under their parent's content.
The tracker also recognizes ordered markers and stacked markers such as
`- - [ ]`, which some renderers display as literal brackets in a nested list.
Use fenced code blocks for examples. The checklist, review, Plan sync and
landing checks share one reader that skips code and raw HTML blocks.

With `--context`, the root and its neighbors carry their ID, project, number, URL,
title, lifecycle and full description. Use ordinary `get`
for write metadata such as revision. Each `context` page
contains up to three distinct neighbors, in parent, duplicate original, blocked-by, child, blocks, related,
then duplicated-by order, sorted by canonical ID as text within each group.
GitHub exposes the original on a duplicate issue. A linked GitHub duplicate
names that original in its closure reason, or reports an unavailable reference. Jira and Vikunja also expose
the reverse link on the original. A task reached by multiple links
appears once with all its relation types. Each entry carries the source ID, URL,
state and full description, including document references. Failed neighbor reads
carry their error. A readable neighbor whose lifecycle lookup fails keeps its
description and source, with the cause in `state_reason`. Its state is `Unknown`
unless the issue itself establishes closure.
The current task journal follows the usual `--no-comments`
setting. Read a neighbor's journal with `tracker comments ID`.
Use `--context-page N` with the returned `next_page` for more evidence.
Pages reflect the current links at read time. If supplemental discovery fails
after resolving the root, `discovery_errors` identifies each unavailable source, `total` is
null and `known_total` counts the links read so far. Page numbers and
`next_page` then cover those known links. Retry from page 1 to obtain a complete
graph. A failed supplemental root journal is reported in `comments_error`.
An unresolved or ambiguous root still fails the command. The traversal follows
one hop.
For unlinked decisions, search by a relevant term with `--include-done`.

- **Ready and next** search open tasks and reuse parent and dependency reads
  within the command. A transport failure during these checks or a claim
  stops the command.
- **Claiming** checks state, dependencies and assignees, then assigns you and
  moves the task to In progress. Outside staging, `state 123 "In progress"`
  runs the same checks and reports `action: claim`. Coordinate when several
  machines share one account because assignment is a cooperative lock.
- **Updates** that supply only matching titles or descriptions return
  `unchanged: true` and preserve the revision. An explicit `--priority` always
  goes to the provider. Stale revisions and empty description input still fail.
- **Done** follows verified integration. `agent-box workflow finish CHILD` marks
  a subtask Done after integrating it into its parent. `agent-box workflow finish PARENT`
  moves the parent to In review. `agent-box workflow land PARENT merge` marks it
  Done after merge into the base. `state ... Done --reason` closes tasks that were never
  implemented, and refuses while a task's `ab/<id>-` branch still holds commits
  that were not integrated.
- **Priority** is a field, not text: `create --priority N` or
  `update ID --priority N`, with 0 unset, 1 low, 2 medium, 3 high, 4 urgent,
  5 immediate.
- **Tiers** with conflicting or invalid labels appear as `tier: null` with a
  `tier_error` on that task. Audit and workflow routing still reject the labels.
  Use `tier ID N` to repair them. GitHub and Vikunja confirm the new label before
  removing old tiers and verify the final labels.
- **Relations** are `parent`, `child`, `blocks`, `blocked-by`, `related` and
  `duplicate`. Only blockers gate work: a blocked task cannot be claimed.
- **Search** matches one case-insensitive substring of the title or
  description, not comments; search distinct terms separately.

## Failures and retries

A read that fails on the connection or with HTTP 502, 503 or 504 is repeated up
to twice. A write is sent once, because a lost reply does not show whether it was applied. Every error
carries a `category` and a `retryable` hint about the failed request.

- `transport` on a read: the repeats failed too. Check the connection.
- `unknown-outcome`: a write may have been applied. Reread the task (or
  `comments ID`) before writing again; after an uncertain `create`, search by
  title with `--include-done` instead of creating a second task.
- `conflict`: what you read has changed, for example a checklist item was
  added or reworded. Read again, then write.

If `create` returns an error naming a newly created task, inspect that ID
and finish the missing steps, including any requested tier. Do not create it
again. For a failed batch, `batch.changed` lists completed changes,
`batch.unchanged` lists any completed no-ops and `batch.untouched` lists
IDs still waiting. Inspect `batch.failed` before continuing. It can already
have a reason comment, an assignment or a write whose reply was lost.

## Vikunja

**Connection:** the server URL and an API token. A loopback URL is reached
from the box through `host.containers.internal`.

**Projects and boards.** A binding names a project ID and may be
`--recursive`, covering every project under it. A new binding is root only;
rerunning `setup` without `--recursive` or `--no-recursive` keeps the saved
scope. With `--recursive` the projects are searched together and each resolves
its own board. `audit --recursive` also checks children of a root-only binding
without changing write access. Projects outside the subtree stay
readable and are never changed. Each project needs exactly one Kanban view with
manually managed buckets named after the five states; the view's done bucket is
Done. Prepare columns through `ab-setup` or `ab-adopt`: the agent first reads
names, order, default/done settings and available counts, then proposes meanings
and a concrete plan for you to confirm or correct. It does not read cards merely
because a title is uncertain. No hardcoded template aliases determine meaning.

`board init` without a mapping or plan returns metadata only. For one project,
write a mapping JSON with exactly the five state names, each mapped to an existing
bucket ID or `null` to create a column. For example, **after choosing these IDs**:

```bash
agent-box tracker provider vikunja board init 12 --recursive
# mapping.json: {"Backlog":101,"Ready":null,"In progress":102,"In review":null,"Done":103}
agent-box tracker provider vikunja board init 12 --mapping mapping.json > plan.json
agent-box tracker provider vikunja board init 12 --plan plan.json       # read-only preview
# After the user confirms this exact plan:
agent-box tracker provider vikunja board init 12 --plan plan.json --apply
```

The plan shows reuse, rename, create, positions and default/done changes. Lifecycle
columns come first in the agreed order; retained columns follow in their previous
relative order. Renames retain IDs, cards and WIP limits. No columns are deleted,
merged or recreated, and no cards are moved. A mapping that leaves another column
with the same canonical title is refused. Filter-built or unresolved views need
an explicit decision before planning. Changing the done bucket does not reconcile
existing task done flags; subsequent moves use the new designation.

Apply checks the plan's instance, project, view and board snapshot before writes;
it does not infer a different plan from live names. Changed metadata or counts
requires a new proposal. A fully achieved plan is a no-op. A partial failure or
unknown write outcome requires inspection and a fresh plan, never a blind retry.
The check is optimistic: it cannot close the race with a concurrent remote writer;
use a quiet editing window. Save temporary plans outside the repository, never as
column overrides in `.agent-box.json`.

Only a separate request to investigate meanings enables a configured inexpensive
scout with a small sample of disputed columns. `board sample 12 --bucket 101 --limit 3`
reads one filtered page, up to ten tasks, without comments/expansions or the
unpaginated whole-board endpoint. It is never part of initial discovery. If no
supported scout route is available, the skill asks you to clarify rather than
silently using the coordinator or another model. Standalone board preparation does
not require staging adoption.

**Moving and cleanup.** `tracker move TASK... --project P` moves tasks, each
with its whole subtree, into another project of the binding; IDs stay and
visible numbers change. `tracker delete-project P` deletes an emptied
subproject of the binding, never the root or a project that still holds tasks.

**Product extensions** (`agent-box tracker provider vikunja --help`): project
and label management, board views and buckets, raw task fields, bulk updates,
and structured imports of a CSV or JSON plan. Imports, bulk updates and board
init preview by default and write with `--apply`; the other commands act
directly.

Task writes and provider edits require a binding. Before setup you can create
projects, prepare boards and use `import plan --create-root` for a new tree.
With a binding, create projects only under a recursively bound parent.
Even `projects delete --force` refuses the bound root. Labels are shared
across projects, so use `labels remove LABEL --task ID` to detach one.
Global label deletion is refused.

Import checks each project, existing task reference, assignee and bucket before
writing. Prepare projects and manual boards first for rows naming a bucket.
A checkpoint belongs to the server, plan and optional `--project` target.
Older checkpoints without a server are left untouched. Inspect existing tasks
before continuing an interrupted import. Maintain imported tasks directly
in the tracker.

**Adopting an existing project.** `ab-adopt` brings a project that already
holds tasks into the workflow without touching the original: it copies the tree
with Vikunja's native duplication, normalizes the copy, audits it, and at
cutover renames the original to `TITLE — backup ID` and binds the repository to
the copy. Each step previews before `--apply`, and an interrupted step is
resumed by rerunning it. The steps share a receipt that `clone` creates in
agent-box's workflow state and reports; `boards` and `cutover` find it on their
own, and ordinary tracker commands work on the staging copy with
`--adoption RECEIPT`:

```bash
agent-box tracker provider vikunja board init 12 --recursive   # metadata first
agent-box tracker adopt clone --project 12 --apply     # reports the receipt path
agent-box tracker adopt boards --receipt RECEIPT      # staging metadata
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --mapping mapping.json > plan.json
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --plan plan.json
# After confirming the concrete plan; repeat for each staging project:
agent-box tracker adopt boards --receipt RECEIPT --project STAGING_ID --plan plan.json --apply
agent-box tracker --adoption RECEIPT audit
agent-box tracker adopt cutover --apply
```

Inside a workspace box the receipt must stay in workflow state, which outlives
the box; omit `--receipt` to keep the default.

Do not reuse source IDs in a staging plan. `adopt boards --project STAGING_ID`
selects only a project from the verified staging tree and uses the same planner
as setup. An explicitly requested scout sample uses `--sample BUCKET_ID --limit 3`
on this command, retaining the staging boundary. Adoption audits and task
normalization read card content for their own purpose after board preparation.

Pause other edits to the project while adopting; there is no incremental sync.
Relations to tasks outside the tree are carried over where Vikunja allows it,
and the report names every one that needs a human decision.

## Jira

Use the Jira site base URL, including its context path when present, without
`/rest/api/2`. Choose `jira` and set its connection in `agent-box config`:

- **Server/Data Center:** `url` and a personal access token in `token`; leave
  `username` empty. Requests use Bearer authentication.
- **Cloud:** `url`, the account email in `username`, and an unscoped/classic
  API token in `token`. Requests use Basic authentication. Scoped gateway
  tokens and OAuth are outside this adapter's scope.

The token and email stay in the global account and private session snapshot;
the repository contains only the URL and project key. Tracker exposure stays
off by default. No MCP server or additional Python dependencies are needed.

```bash
agent-box tracker --provider jira projects
agent-box tracker --provider jira setup --project PROJ
agent-box tracker --provider jira setup --project PROJ --apply
agent-box tracker get PROJ-123
agent-box tracker get '#123'
```

Canonical IDs are native issue keys (`PROJ-123`), never Jira's numeric database
IDs. A visible number resolves within the bound project. Exact titles must be
unique; issue URLs must belong to the configured site and project. Other
projects stay readable by canonical key for dependency inspection, but writes
require the bound project. Jira has no recursive project hierarchy.

Cloud search is [eventually consistent](https://developer.atlassian.com/cloud/jira/platform/search-and-reconcile/).
The adapter rereads each returned issue and excludes issues that have moved out
of the selected project. New or moved-in issues may still be absent until the
search index catches up; use their canonical keys when known. An empty search
does not prove that an uncertain create failed.

Lifecycle comes from **native workflow statuses**, rather than an agile board's
columns. Every issue type in the project must expose the five lifecycle names
above, ignoring case, with one status ID per name shared across issue types.
Additional statuses read as `Unknown`. Setup reports missing/ambiguous statuses, and `ready` and `next` refuse until they are fixed;
configure workflows in Jira administration before applying the binding. State
changes require exactly one currently available transition to the requested
status. Before posting a reason or assigning a claim, the command checks the
transition for every target. Jira permissions, screens and validators still apply. Automatic workflow
creation, status renaming and board provisioning are unsupported.

Task creation selects the native `Task` type (or the sole non-subtask type).
`create --parent PROJ-123` selects `Sub-task` (or the sole subtask type) and
creates a native subtask. Existing issues cannot be reparented through this
adapter. Extra required fields without defaults must be configured in Jira.
One assignee is supported; Cloud uses `accountId`, Server/DC uses username.
Descriptions and comments use REST v2 text; unexpected structured descriptions
are refused instead of converted lossily. Checklists remain plain text.

Links match Jira's outward descriptions: `blocks`, `relates to`, `duplicates`.
`blocked-by` reverses `blocks`; incoming block links gate readiness. The link
type must be unique. Duplicate links do not close issues. Tier/normalization
use native labels. Priorities read `Lowest`/`Low` as 1, `Medium` as 2, `High`
as 3, `Highest`/`Urgent` as 4 and `Immediate` as 5; unknown names read as 0.
Writes select Low/Medium/High/Urgent/Immediate, with Highest as the fallback
for Urgent. Creation with 0 keeps Jira's default; updating to 0 requests a
cleared priority and may be rejected by Jira's field requirements.

Project move/delete/adoption, imports, attachments and provider-specific bulk
commands are unsupported. Optimistic rereads detect stale tasks and comments;
they are not atomic compare-and-swap. Lost write replies are never retried
automatically. A partially initialized create reports its issue key so it can
be inspected before creating another issue.
`get --no-comments` omits the journal from output; Jira still reads comment
pages to compute the task revision, including edits to older comments.

Server/DC was exercised on the authorized local Jira 10.7.4 test instance:
project/task reads, parent/subtask creation, links and removal, tier/labels,
comments, stale-update refusal, checklists, assignment and the full lifecycle
including reopening. Cloud has isolated contract/transport tests against the
official REST v2 interface, including enhanced cursor search; it has **not**
been tested against a live Cloud account. This is not a claim of live Cloud
acceptance. See `tests/test_tracker_jira.py` for offline checks.

## GitHub Projects

**Connection:** the API URL (`https://api.github.com`, or
`https://HOST/api/v3` for GitHub Enterprise Server) and a **classic** token
with the `repo` and `project` scopes, or `gh auth token` with those scopes.
Fine-grained tokens cannot reach projects of a personal account. This token is
separate from **Credentials → GitHub**, and it can also push code, so enabling
the tracker gives the box that access.

**Binding.** A binding names a user or organization project, as `owner/number`
or the project's URL (for example `octo-org/5`), plus this repository, which
is read from origin. GitHub projects have no subprojects, so bindings are never
recursive.

- **Tasks are this repository's issues on the board.** The issue number is
  the task ID. Issues of other repositories on the same board are read-only
  (`owner/repo#N`), useful as blockers. Draft items are not tasks:
  `tracker provider github drafts list` shows them and
  `drafts convert ITEM` turns one into an issue in the same column. Pull
  requests are never tasks.
- **Done is a closed issue.** agent-box moves the card and closes or reopens
  the issue itself; an open issue in the Done column reads as `Unknown` until
  one of the two is fixed. `state ... Done --reason` closes the issue as not
  planned.
- **Relations are GitHub's own:** sub-issues for parent and child,
  issue dependencies for blockers, *relates to*, and *duplicate of* — which
  closes the issue as a duplicate. This runs the same branch check as
  `state ... Done --reason`. Both endpoints of `relation` accept the local
  issue number or `owner/repo#N`, including when removing a link.
- **Priority** is the board's Priority field with the options Immediate,
  Urgent, High, Medium and Low, highest first. Tier and normalization markers
  are repository labels (`ab:tier:N`, `ab:normalized`).
- `move`, `delete-project` and staging adoption (`adopt clone` / `cutover`)
  do not apply. Existing projects are normalized in place, as described below.

**Preparing the board.** Board init plans the Status options (Backlog, Ready,
In progress, In review, Done) and the Priority options. It renames the Board
template's `Todo` to Backlog and `P0`–`P2` to Urgent, High and Medium, keeping
option IDs so existing cards keep their values:

```bash
agent-box tracker provider github board show octo-org/5
agent-box tracker provider github board init octo-org/5            # dry run
agent-box tracker provider github board init octo-org/5 --apply
```

**Turn off two project workflows.** Under the project's **Workflows**, disable
*Pull request linked to issue* and *Pull request merged*: they move cards when
a pull request links or merges, before agent-box has proved anything.
`tracker status` and `setup` warn while either is on. For the same reason
`workflow pr` rewrites closing keywords such as `Closes #N` to `Refs #N` in a
new body and reports each change. An existing body stays untouched. The error
gives the owner a `gh pr edit` command for the complete corrected body.

**Adopting an existing project** happens in place: run board init, then
`ab-normalize` to process the tasks already there.

## Normalizing tasks

`ab-normalize` processes tasks in a bound project that have not been handled
yet. A processed task carries the `ab:normalized` label, which means
processed, not Ready or Done; remove it, or run
`tracker normalized ID --undo`, to request another pass.
`tracker normalized --done` marks every completed task in scope at once.

## In the box

An enabled tracker renders its connection into the session's private snapshot;
the box never sees `config.json`. Disabling the tracker removes the connection
secrets from the rendered files even while the workflow stays enabled. How the
contract is implemented — reference resolution, write checks, adoption
receipts — is recorded in the [tracker design notes](../design/tracker.md).
