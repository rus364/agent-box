# Task workflow

The workflow turns tracked tasks into reviewed, merged work. Your Claude Code,
Codex CLI, MiniMax Code, Antigravity CLI or Freehand session coordinates it with
the `ab-*` skills: it clarifies and plans the task, implements it on a task
branch, validates, gets an independent review and lands the change. The
[tracker](tracker.md) records the lifecycle; Git and GitHub hold the code. The
reasons behind the guarantees are in the
[design notes](../design/workflow.md).

## Enabling it

1. Set up a [tracker connection](tracker.md) in `agent-box config`.
2. Enable **Workflow** there. Saving installs the skills and native agent
   profiles; the first host launch after an upgrade refreshes them, and
   `agent-box config apply` retries. The default GitHub merge mode also needs
   **Credentials → GitHub** (see [Git and GitHub](git.md)) to push and open
   pull requests; the tracker's token does not cover that. Local merge mode
   needs only working Git transport.
3. Ask the agent "set up agent-box here" to bind the repository and install the
   workflow instructions. See
   [project setup](../configuration.md#set-up-a-project-with-an-agent).
4. Optionally configure [models](#models-and-routing) for delegated roles.
   MiniMax, Antigravity and Freehand coordinators need a configured managed
   reviewer.

| Skill | Use it to |
| --- | --- |
| `ab-setup` | Configure a project and bind its tracker |
| `ab-adopt`, `ab-normalize` | Bring existing tasks into the workflow |
| `ab-interview` | Settle open decisions and write acceptance |
| `ab-plan` | Make a checklist or a parent with subtasks |
| `ab-work` | Implement: branch, delegate, validate, review, finish |
| `ab-review` | Get an independent review of a task or parent |
| `ab-sync` | Run [plan sync](#plan-sync) |
| `ab-pr`, `ab-land` | Open the parent's pull request and land it |
| `ab-tracker` | Read and maintain tasks (also installed with the tracker alone) |

Drive it in plain language: "interview #14", "plan it", "take the next task".

### Git worktrees

**Workflow → Git worktrees** (`workflow.worktrees`, off by default, can be set
per project) lets tasks run in isolated checkouts under
`<main checkout>/.agent-box/worktrees/<task id>-<slug>`. The workflow writes a
self-ignoring `.agent-box/.gitignore` and leaves your ignore files alone.

- `agent-box workflow begin TASK --worktree` or `resume TASK --worktree` works
  from any checkout of the repository. Plain `begin` uses the current checkout,
  and a task worktree when this one is another task's managed worktree or has
  uncommitted tracked changes. Untracked files stay behind; files Git would
  overwrite, or tracked changes with worktrees off, stop it.
- `validate`, `approve`, `review`, `review-result`, `review-budget`, `sync`,
  `delegate`, `finish`, `pr` and `land` find the task's managed checkout from
  anywhere in the repository and report it. Without one, `validate`, `review`
  and `review-result --reconcile` use a unique user checkout of the task
  branch; check the branch out first if none holds it.
- Use the path from `workflow inspect TASK` for direct edits and Git. Inspect
  lists managed checkouts with branch, path, status and work lock.
- Validation, review history, limits and branch provenance are shared by all
  checkouts of the repository. Acceptance still needs the recorded head and
  base. A managed checkout uses its own `.agent-box.json`, or the main
  checkout's if it has none.
- To move running work into a managed checkout, commit or save local changes and
  free the branch in its old checkout first. A branch checked out in a
  user-owned worktree stays there.
- A detached checkout (rebase, bisect) is still recognized by the task ID in its
  directory name. Finish the Git operation before validating. If directory and
  branch name different tasks, reconcile them.
- Turning the setting off stops creating and recreating checkouts. Existing ones
  still pause, resume, finish and land.

**Recovery.** Reconnect a moved checkout with `git worktree repair PATH`. If the
directory is gone and Git still registers it, run
`agent-box workflow resume TASK` on the host; it recreates the checkout from the
task branch unless the retained index has staged changes. To discard those, run
`git worktree remove --force -- OLD_PATH`, then
`agent-box workflow resume TASK --worktree`. A Git worktree lock needs
inspection first.

**In a box.** A box opened from a linked worktree also mounts the common Git
directory, writable like the project, and the main checkout's
`.agent-box.json` read-only when the worktree has none (mounts you requested
keep their own mode). After the host replaces that file, `agent-box stop` and
relaunch. `config set --project` writes the worktree's own file. A box does not
prune worktrees during Git maintenance because it cannot see other checkouts;
a `gc.worktreePruneExpire` in the repository, a Git config passed with
`--env GIT_CONFIG_GLOBAL=…` or an explicit `git worktree prune` still can, so
prune on the host. To edit the main checkout's settings or branches, use a host
session or `--mount /path/to/main`. Creating task worktrees and updating a
branch checked out there also need access to that checkout's files.

### Pausing a task in a worktree

Commit the task's work, keep unrelated edits, then run
`agent-box workflow pause TASK --reason TEXT --resume-when TEXT`. A managed
checkout keeps its branch and other checkouts are untouched. See
[stopping and resuming](#stopping-and-resuming-work) for the rest.

## How work flows

A **parent task** is a deliverable; its **subtasks** are steps that can each be
implemented and tested in one go. Small work stays one task with a checklist.

1. **Interview** settles decisions with you and records them in the task.
2. **Plan** creates subtasks with acceptance and dependencies and marks them
   Ready.
3. **Work** claims the parent and creates `ab/<id>-…` from origin's default
   branch. Each subtask gets a branch from the parent. The coordinator
   implements or delegates, commits, runs validation and any required review
   together, then `finish` integrates the subtask and marks it Done.
4. **Parent review.** With all subtasks Done, the whole parent diff is validated
   and reviewed; `finish` moves the parent to In review.
5. **Landing** merges the parent into the base (local fast-forward or GitHub
   pull request) and marks it Done.

With a [cloud reviewer](#cloud-review-in-the-pull-request) the parent's order is
validate → `finish` → `pr` → `review` → `land merge`.

```bash
agent-box workflow inspect TASK          # branch, acceptance, budget, next step
agent-box workflow begin TASK            # claim and create or continue the branch
agent-box workflow delegate TASK --role worker --brief brief.md
agent-box workflow validate TASK -- python3 tests/run_suite.py
agent-box workflow review TASK           # may run alongside validation
agent-box workflow finish TASK           # subtask: integrate, Done; parent: In review
agent-box workflow pr TASK --title T --body-file pr.md     # GitHub mode
agent-box workflow land TASK merge       # land the parent, mark it Done
```

### Parallel tasks

With worktrees on, the coordinator runs your unblocked tasks in parallel: each
started with `begin TASK --worktree`, up to `workflow.parallel_tasks` (tasks
waiting for their subtasks do not count), one implementation worker per
checkout. The limit is advice: nothing refuses more, and you can ask for more.
A merge conflict stays in its task worktree, so other tasks can still integrate.
Set 1 to work on one task at a time. While one waits for validation, review or a
worker, another continues. `begin`, `inspect` and a subtask's `finish` report
how many more can start under `parallel`, including tasks you can resume
(`can_resume`).

| `workflow.worker.delegate` | Worker models | Who implements parallel tasks |
| --- | --- | --- |
| on | configured | Workers, each task |
| off | configured | The coordinator one, workers the others |
| any | none | The coordinator, all |

With delegation off, inspect shows `mode: self` and, when worktrees are on, the
limit is above 1 and the task has worker models, the route under
`execution.worker.parallel`. Otherwise `workflow delegate` refuses. Routes come
from the task checkout's settings; `mode: unavailable` says why they cannot be
read.

### Begin, inspect and validate

- `begin` starts a Backlog or Ready task (agents ask first if you deferred it)
  and continues your own In progress one with a warning about other sessions. It
  stops over uncommitted or new files on the task branch and names `--resume`;
  an active command on the task also stops it. A task or parent In review needs
  `--resume`. A separate `tracker claim` on a new child counts as its first
  start.
- If the task's recorded root differs from its tracker root and its branch lacks
  the selected parent's tip, `begin` and `resume` stop (inspect:
  `resume_blocker`). If the parent already contains the task head, check the
  work is all there, keep the branch and run `finish`. If the branch was empty
  or work must continue, start from the selected parent. If they diverged,
  rename the old branch outside `ab/` and replay only the task's commits.
- `inspect` is read-only, works before `begin`, and derives `next_step` from
  what is recorded for the current head. `base` is the default branch,
  `integration_target` receives the work, `branch_start` and
  `parent_branch_start` preview new branches, `parent_base_change` reports the
  parent's drift and conflicting paths. A saved answer awaiting application
  takes precedence over a new round; an unanswered round for an older head is
  `outdated`. With review disabled, an integrated head needs your approval after
  validation.
- **Validation** needs a clean checkout. In a clean managed worktree it first
  merges a conflict-free moved base (the parent branch for a subtask; with
  local landing, the default branch for a parent) and tests the merged head. It
  stops if the merge would replace an ignored local file. In your own checkout,
  or on conflicts, merge the base yourself. It is the one full project run per
  head; use focused tests while fixing. A rerun withdraws the earlier success
  until it passes. Exit 0 records success if tracked files, head and base stay
  unchanged. It warns about new untracked files: move or remove them before the
  next clean-tree check. Its limit is `workflow.timeout_seconds`.
- **Acceptance belongs to the code.** Validation, review and your approval name
  the head and base commits. A new head needs new validation, and review can
  [carry over](#base-moves-and-fixes). Editing a task changes no evidence, so
  put every decision that matters into the description: the reviewer reads it,
  never comments or conversation.
- Workflow Git operations ignore local `git replace` refs and grafts.

## Roles

| Role | Does | Never |
| --- | --- | --- |
| Coordinator | Your session: requirements, lifecycle, branches, commits, pushes, GitHub | Reviews its own work |
| Worker | Changes project files from a brief | Commits, switches branches, writes the tracker or GitHub |
| Scout | Answers one research question with sources | Changes anything |
| [Sync](#plan-sync) | Updates task descriptions and journal comments | Changes files, Git, lifecycle or dependencies |
| Reviewer | Reads task and diff in fresh context, returns findings and a verdict | Changes anything |

The rules are a contract, not credential isolation: a native subagent inherits
the session's workspace and credentials. Every assignment gets a fresh agent
with no conversation history; its English brief (goal, scope, paths, decisions,
limits) stays outside the working tree. The coordinator checks the answer
against the code and commits only what it accepts.

```bash
agent-box workflow delegate TASK --role worker|scout --brief brief.md
```

**Worker write access.** By default every candidate works in the task checkout
with ordinary file and command tools; Freehand, which has no file tools of its
own, gets scoped file tools for the whole checkout. `--write-path PATH` (repeat
for several) restricts a worker to those files or subtrees: all candidates and
fallbacks then run managed, with scoped file tools and no command execution,
even with `--native`. End a new directory with `/`; other new paths and existing
files grant exactly that file. Use `.` only for project-wide scoped work.

Scoped tools: `inspect_path` reads (1-2000 lines per call), `edit_file(entry,
old, new)` replaces an `old` string that matches exactly once, `save_file`
creates or replaces a file (it cannot empty a non-empty one), `remove_file` and
`move_file` need write access to both paths. They refuse files with several hard
links. A wrong path, page or history request can be corrected in the same run
and earns no reading credit; refusals of unassigned or private paths return only
a hint and appear under `tool_diagnostics`. Unauthorized tools, refused or
uncertain writes and failed integrity checks reject the answer.

**Time limit.** Managed runs are limited by `workflow.timeout_seconds` (default
3600, 30-86400; **Workflow → Delegation**). A worker is told the limit and, ten
minutes before it (or a sixth of a shorter limit), to stop starting work, leave
files consistent and report. The notice arrives only between tool calls, so a
long step delays it; a CLI update can break its delivery without stopping the
run. At the limit its processes stop, its edits stay, and the
error names the setting: check the edits and continue with a new assignment.
Native workers have no agent-box limit.

**Concurrency.** Use one coordinator per checkout and separate worktrees for
parallel coordinators. A checkout's work lock serializes managed workers,
validation, begin, pause, resume, finish, landing and approval among sessions
that share the workflow state (`AGENT_BOX_WORKFLOW_STATE`). Native workers are
not locked: the coordinator must keep its own edits and Git commands out until
they finish. Managed reviewers and sync read the recorded commit; native and
other managed agents can see later edits, so verify against that commit. Scouts
may read a changing checkout.

**Native profiles.** `config apply` installs `ab-worker`, `ab-scout`,
`ab-reviewer` and `ab-sync` (Codex only), each with the model of its CLI's first
eligible saved candidate, plus `-N` variants for tiers, the Codex
`ab-worker-unpinned`, `ab-scout-unpinned` and `ab-reviewer-project`. Follow the
handoff for profile and spawn arguments. agent-box removes its own profiles that
are no longer defined and keeps files you own or edited.

- If a profile update or removal is blocked by an open file or another apply,
  close the editor and rerun `agent-box config apply`; the next launch retries
  and managed roles work meanwhile.
- If uninstall reports a profile it cannot clean, resolve it and uninstall
  again; `--purge` waits until reported role and recovery files are moved out of
  agent-box state. Close editors first: a save during removal can stop it after
  other data was deleted.
- On mounts without file leases, displaced files stay under the reported
  `.saved` names; inspect them before deleting. A concurrent save can also leave
  `.agent-box-retire-*` or `.agent-box-edit-*` copies; inspect both.
- For MiniMax scout leftovers, select the account, run
  `agent-box config check mcode`, restore or move the files listed under
  `.agent-box-scout-recovery`, remove the note and run `config apply`.

## Models and routing

Each role has an ordered candidate list under **Workflow**:
`workflow.worker.models`, `workflow.scout.models`, `workflow.sync.models` and
`workflow.review.models`, all empty at first. A candidate names a CLI (`codex`,
`claude`, `mcode`, `agy`, `freehand`), model, effort, speed and optionally an
[external API](external-providers.md#workflow). A project list in
`.agent-box.json` replaces the global one entirely.

MiniMax runs [managed roles](minimax.md#managed-workflow-roles) and, in eligible
sessions, a [native read-only scout](minimax.md#native-scout).

**Order of use.** With balancing off, the first available candidate runs and the
rest are fallbacks, used when a CLI or model is unavailable, subscription usage
is at the reserve or a managed run fails. An empty worker or scout list means
the coordinator does that work itself; `workflow.worker.delegate` or
`workflow.scout.delegate` off does the same and keeps the models (inspect shows
`self` with the reason; parallel tasks, session pins, `--model` and oversized
text summaries still use them). An empty reviewer list uses a fresh native
reviewer on Codex or Claude Code; MiniMax, Antigravity and Freehand need a
managed one. Plan sync needs a model list.

**Failures.** A failed managed run continues on the next candidate in the same
launch with the same assignment, grants and evidence. A worker is told which
edits or commits are already there; a sync agent gets the recorded tracker
writes. Failed attempts appear under `failures`. The launch stops when another
model could not safely help: it was cancelled; a worker used its whole time
limit (the task is too big for one run); a worker left edits with an unusable
answer or a denied operation; three candidates ran to the end without a usable
answer; or a sync agent's last tracker write is unconfirmed (rerun the sync: it
waits and rereads).

- **Usage reserve** (`workflow.reserve_percent`, global, 0-99, default 5): a
  subscription candidate is skipped when a shared or model window has that
  percentage or less left and a future reset. 0 skips only exhausted windows.
  Session pins and external API candidates bypass it. `--native` checks the
  opener before creating a handoff and, at the reserve, names the managed
  command to use instead.
- **Vendor balancing** (global, off by default): set `workflow.balance.mode` to
  `weighted` and `workflow.balance.weights`, for example
  `{"claude": 3, "codex": 1}`. Keys are CLI or external API names (prefix an
  external name that matches a CLI or `unknown` with `@`; `codex@mcode` and
  `claude@mcode` are vendor `@mcode`). Weights are nonnegative whole numbers with
  at least one positive. Usable vendors take turns by weight; the winner's first
  usable model opens and every other usable one stays a fallback in list order.
  Rotation is kept per role and tier across repositories and restarts when the
  eligible weights change. Inspect reports `balanced: true` or
  `for_this_session: balanced`: then run the shown `managed` command without
  `--native`.
- **Session pins** `--worker`, `--scout`, `--sync`, `--reviewer`
  `PROVIDER[@API]:MODEL[:EFFORT]` override the lists for a session and bypass
  balancing. A last segment matching an effort is the effort; for a model ID
  ending in one, append `:default` (`mcode@lab:org/model:max:default`). Other
  suffixes such as `:free` stay in the ID, except for Antigravity, where any
  suffix must be a supported effort. Antigravity Gateway connections ignore a
  pinned effort.
- **Task tiers:** with `workflow.use_tiers` on, a task labelled `ab:tier:1`-`3`
  uses the non-empty `tiers.N` list for worker, sync and reviewer. Scouts have
  none.
- **Another vendor reviews first:** `workflow.review.other_vendor_first` moves
  reviewers of the code's authors to the end. Name the authors with
  `--author VENDOR...` (`unknown` if unsure).
- **Speed:** `inherit` (default), `standard` or `fast`. An explicit speed runs
  managed. `fast` is accepted only for models known to support it; MiniMax,
  Antigravity, Freehand and external APIs take only `inherit`.
- **Scouts** run in parallel up to `workflow.scout.limit` (default 3), counting
  native and managed ones per coordinator. To enforce it across sessions use
  `--managed`.

**Native or managed.** The plain command (`delegate`, `review`, `sync` without
`--native` or `--managed`) chooses after reserve and balancing, and returns a
`launch: native` [handoff](#text-delivery) when the session's CLI can run the
chosen built-in candidate on a verified profile (same model and effort,
inherited speed); otherwise it runs managed. Only the chosen candidate matters,
not the rest of the list. A handoff gives `profile`, `message`, `result_command`
and `managed_retry` (and `task_call` for a MiniMax scout; `spawn_options` for an
unpinned Codex profile). Pass only `message` to the profile in fresh context,
with `spawn_options` when present. If the spawn tool lacks an argument or fails
before work starts, run `managed_retry` as printed. Picks also run managed for
Claude Code plan sync, undetected or `ext` sessions, Claude sessions with
`CLAUDE_CODE_EFFORT_LEVEL` or `CLAUDE_CODE_SUBAGENT_MODEL` set or in
`--safe-mode`, and missing, edited or stale profiles. Outside a detected session
pass `--native --provider codex|claude`; without `--native`, `--provider` is
ignored except with `review --result`.

For a Codex reviewer whose shared profile pins another model, `inspect` lists
`project_spawn_options`; the coordinator passes `--project-native MODEL EFFORT`
for each pair its spawn tool supports, using `ab-reviewer-project`. An
empty-list Codex review needs that profile; restore it with
`agent-box config apply` (move a custom one aside) and a new session. Codex
reviewer profiles disable automatic memories; rename any custom role that
overrides a profile name and restart Codex.

### Switching models during a session

Ask in the conversation for a model for any role; the coordinator passes it on
every matching launch until you change it ("A, then B when A runs out" works
too). Nothing is saved.

| Role | Command |
| --- | --- |
| Worker, scout | `workflow delegate TASK --role worker\|scout --brief FILE --model SPEC [--managed]` |
| Reviewer | `workflow review TASK --model SPEC [--final] [--managed]` |
| Plan sync | `workflow sync TASK --model SPEC [--managed]` |

`SPEC` is `PROVIDER[@API]:MODEL[:EFFORT]`, for example
`codex:gpt-6.1-sol:high`. It replaces the role's candidates for that launch,
overriding pins and tiers, skipping balancing, reserve and author ordering, with
no fallback, even with an empty list. A model that cannot run reports why and how
to fix it, and nothing else runs. Budget, evidence, scope and role limits stay.
It runs on the session's subagent when an installed profile runs exactly it,
else managed; `--native` refuses with a command when no profile can. Oversized
text summaries keep their scout route.

A review with `--model` is one local round at any stage (a cloud opening round
is not used). At `stage=final`, or with `--final`, its PASS completes the
review; without them a PASS at the initial stage goes on to the final reviewer.
The results record `model_choice` and `chosen_by_user` (and `chosen_reviewer`
for a final one). A native round has no `fallback_command`. `--model` is refused
with `--round` and `--effort`; with `--result` it names the native reviewer that
ran. Sync refuses it with `--result` and `--reconcile`.

### Managed Antigravity roles

Use `agy` in any role list, tier or pin. Needs Antigravity CLI 1.5.30 or newer
on the host or in the image; each run has a fresh private profile, and agent-box
installs no native Antigravity roles (see
[Antigravity orchestration](antigravity.md#orchestration-in-antigravity)). The
picker lists levels from `agy models`; native custom model aliases are not
available to managed runs, so use a named `agy@NAME` route with the underlying
ID. Orchestrator models are refused. For an ID with the effort in its name use
`default`. Explicit efforts are `none`, `low`, `medium`, `high`, `xhigh`, `max`
if the model supports them. Speed is `inherit`; `--mode` is unavailable.

- **Google sign-in:** `agent-box --host agy login` or `agent-box agy login`.
  The subscription reserve applies to the model's quota pool.
- **Gemini API key:** set `"modelProvider": "gemini"` in that host's or box's
  native settings and supply `GEMINI_API_KEY` (for a box `--env GEMINI_API_KEY`
  before the agent; separate from `--api-keys`). No reserve.
- **Named Gateway:** `agy@openrouter:openrouter/free` or
  `agy@opencode:subq-savant-1.4-free`, using the
  [connections](external-providers.md#launch); with `agy.url` empty the
  connection's `openai-completions` MiniMax URL, key and models.
- **Named Gemini endpoint:** an explicit `agy.url` takes precedence; use a plain
  ID such as `agy@lab:gemini-test:low`.

Named routes skip Google sign-in. Every new box mounts the workspace's
Antigravity state and receives the host login; for an older box run
`agent-box stop` and relaunch.

A worker without `--write-path` runs in the task checkout with commands, file
reads and writes allowed; delegation helpers, URL and MCP tools are denied. With
`--write-path`, and for scout, reviewer and sync, the role uses only the `scope`
tools: only a worker edits granted files, only sync writes the tracker, and
shell, native edits and delegation are disabled. An unauthorized operation or
unfinished write invalidates the answer. Keep raw captures private.

### Managed Freehand roles

`freehand:MODEL[:EFFORT]` or `freehand@NAME:MODEL[:EFFORT]`, for any role.
Needs Freehand 0.1.6 on the host or in the
[image](../usage.md#freehand); install it outside the checkout, or preflight
skips Freehand for a worker whose write grants cover it. Efforts as for
Antigravity; speed is `inherit`.

- **ChatGPT plan:** `agent-box --host freehand login` or
  `agent-box freehand login` (in a box start with `freehand` or
  `--freehand-state shell`). A loopback broker hands each run a fresh access
  token and a per-run secret instead of the refresh token, which only Freehand
  rotates. No quota data, so no reserve.
- **Named connection:** `freehand@NAME` bills the
  [connection](external-providers.md#launch) through its key and
  `openai-completions` or Claude endpoint, with no login.

Each run starts in an empty directory with a private `FREEHAND_HOME` and no
history, hooks, skills or MCP servers. Its only model tool is Bash, limited by a
`pre_bash` hook to:

```text
freehand mcp tools scope [TOOL]
freehand mcp call scope TOOL ['JSON']
freehand mcp call scope TOOL - <<'DELIM'
JSON
DELIM
```

The here-document form is for file contents and quote-heavy arguments: the
delimiter matches `[A-Za-z_][A-Za-z0-9_]*`, is single-quoted, stands alone on the
closing line and never earlier; nothing may follow it except one newline. Other
commands are refused (counted as `refused_commands`) without failing the run;
a refused command naming another MCP server or tool outside the role fails it.
A worker without `--write-path` uses scoped tools for the whole checkout.
Invalid evidence or malformed output fails the run and the next candidate
continues unless edits were left. Cancellation stops Bash, MCP and tracker
descendants and the broker.

### Delegation approvals

Delegates use the session's existing permissions. If the host asks for approval,
cite the task authorization or standing grant covering the role, repository,
files and recipients, including fallbacks and
[scout summaries](#text-delivery); ask for consent for anything uncovered.
`workflow sync TASK --native` reads the tracker and saves the assignment;
spawning the agent gives it access.

New local interactive Codex sessions that agent-box launches in a bound checkout
get writable handoffs and shared task records in the workflow state (outside the
checkout; managed worktrees use the family's directory). Codex workspace-write
can still ask for approval for Git metadata writes such as `git worktree add`,
or protected review text. Remote Control, resumed, relocated and independent
sessions keep their own permissions.

**Standing delegation grant.** **Workflow → Delegation → Delegation grant**
(`workflow.delegation_grant`, off by default, global) covers all projects and the
current and future providers your workflow selects, including fallbacks, scout
summaries and the sync agent's tracker updates. It excludes credentials,
unrelated material and other destinations; a cloud review still needs GitHub and
the PR audience checked. Review project overrides and session pins before
opting in.

Host apply keeps one marked block in `~/.codex/AGENTS.md` (read by Codex
auto-review) and `~/.claude/CLAUDE.md` (following `CODEX_HOME` and
`CLAUDE_CONFIG_DIR`), and in `~/.freehand/AGENTS.md` if that profile exists or
`box.tools.freehand` is on. It changes no sandbox or permission setting; start a
new session to pick it up. Saving, `config apply` or the first launch after an
update refreshes it. To revoke, turn the setting off (even with workflow
disabled) or uninstall; only the managed block is removed. If you used several
homes, apply once per home combination. Apply inside a box changes nothing.
Reconcile an edited or malformed block by hand.

For narrower consent leave it off and write your own instruction naming
projects, roles, providers, fallbacks and materials; apply warns about
overlapping grants and leaves them. The managed block says:

> I authorize agent-box to share relevant task requirements, repository
> instructions, code, diffs, assignment notes and validation evidence with
> current or future providers my effective workflow selects for the reviewer,
> worker, scout and sync roles, including their configured fallbacks.
> Scouts may read relevant notes and managed reports for automatic summaries.
> The sync agent may read relevant commits, documentation, and the bound tracker's
> task descriptions and comments. It may update affected open task
> descriptions and append journal comments with the tracker CLI. This covers
> all my projects. Exclude credentials, unrelated material and other destinations.

## Review

`workflow.review.policy`: `off` never, `always` every subtask and the parent
diff, `auto` (default) when a change reaches `max_files` files (default 5) or
`max_lines` lines (default 200), touches a `sensitive_paths` glob, changes a
binary or the task has the review label (`workflow.review.label`, default
`ab:review`). Changes only in `ignored_paths` do not count. Sensitive paths beat
ignores, and the default list includes `**/AGENTS.md`; keep it in a custom list
if instruction changes need review. Submodule pointer changes are reviewed as
commit IDs. SKIPPED, INCONCLUSIVE and provider errors are not PASS. Review
launches follow [delegation approvals](#delegation-approvals).

### Base moves and fixes

When the base moved, run `workflow validate` again: in a managed worktree it
merges a conflict-free base first. In your own checkout or on conflicts, merge
the base yourself ([ab-work](../../agent_box/skills/ab-work/SKILL.md#implement)),
then validate. If the result matches Git's clean merge and neither side changed
the same file (after `ignored_paths`), `review.carried` names the earlier round
or approval: no new round, including threshold acceptance. Later moves are
compared with that original acceptance. Overlap needs a
focused interaction review; conflicts, extra edits, retired acceptance or an
unprovable comparison need review. Check `review.reasons` and follow
`next_step`. A GitHub approval still needs the exact head.

The first review covers the whole task. After NEEDS_WORK, answer each finding in
the English `--brief FILE`; the next round normally covers the findings, the fix
and its effects, without base movement. A focused PASS covers the new head.
`review TASK --whole-diff` asks for a whole round (with an existing focused PR
request on this head add `--managed` or `--native`). INCONCLUSIVE, unusable
history, a new production path or fixes beyond a third of the last whole round's
lines (tests excluded) also restore a whole round. In a pull request Claude can
review fixes when its previous answer is public there; Codex always reviews the
whole PR. A missing or changed saved receipt is reported with the command that
starts a whole round.

### Final reviewer

**Workflow → Review → Final review** (global) requires a PASS from one selected
reviewer. Open a candidate under **Models** or **Models by tier** and choose
**Use as final reviewer**; it must be in a global reviewer list, and reordering
keeps it. Projects and tiers still change the ordinary list.

Review runs as usual, and a PASS from another reviewer advances to the final one
(if the final reviewer answers first, that counts). Its PASS is required unless
you approve the work. Verdict and failure budgets are shared, incremental
acceptance is disabled, and carry and focus rules apply. `inspect` shows stage
and route. A cloud bot may give the first review; the final one is local. Before
a GitHub merge agent-box compares the PR's merge base with the locally validated
scope, and if the base moved during the merge or queue the task stays In review
until the merged scope is accepted.

If the final reviewer cannot run (quota, reserve, sign-in, no key, CLI missing
or unsupported, outage, crash, timeout), nothing is switched: `review` fails,
keeps the first PASS, spends no attempt, shows any reset time and lists
`final_reviewer_unavailable` choices with exact commands: rerun later, one final
round with `--model SPEC` from the offered list, or
`workflow approve TASK --reason TEXT`. The coordinator presents them and neither
picks a model nor approves for you; a model you named in advance counts as your
choice. A `--model` final round that returns NEEDS_WORK or INCONCLUSIVE keeps the
configured final reviewer next.

### Verdicts and acceptance

- **Verdicts** are PASS, NEEDS_WORK or INCONCLUSIVE with findings
  `- [LOW|MEDIUM|HIGH|CRITICAL] path:line — problem`. PASS may carry LOW notes
  (under `notes`); NEEDS_WORK needs a finding; a missing line number leaves the
  location unknown. The parser rejects ambiguous reports: keep the single
  `Verdict:` line and findings outside tables, quotes, code blocks, HTML and
  hidden elements, one finding per line with one severity bullet, no
  `Severity:` fields or standalone severity headings; quote examples as inline
  code, and wrap a path containing a severity bullet or dash separator in
  backticks.
- **Required reading.** Managed reviewers must read every required page, the
  path inventory and relevant patch ranges, else only INCONCLUSIVE is accepted
  (also for damaged evidence). An unreadable or non-UTF-8 project file is named
  in Coverage and does not limit the verdict. This proves delivery, not quality.
- **Format repair.** A report rejected only for form gets one free request to
  restate it: send the returned `repair` to the same native reviewer and submit
  the reply with the same `result_command`; managed and PR reviews ask
  themselves. If it still fails, the next candidate runs and the error names the
  original answer.
- **Budget.** `workflow.review.max_rounds` (default 3) counts received verdicts
  per task. Two rounds in a row ending with an invalid answer (including a PASS
  or NEEDS_WORK without the required reading) also stop review; a verdict resets
  the streak. Quota, timeouts, interruptions, unavailability and abandoned
  rounds change neither. A native reviewer that became unavailable is skipped by
  the launch's `fallback_command` (a spawn that never started uses
  `managed_retry`). Only you authorize more:
  `agent-box workflow review-budget TASK --reason TEXT [--limit TOTAL]`.
- **Incremental review** (`workflow.review.incremental`, off, or a severity):
  after a round with only findings at or below it, a small fix is judged by the
  delta with the same triggers except `max_files`. A delta that triggers nothing
  is *accepted by the delta threshold*, enough to finish, never a PASS. It never
  applies to a parent's first review.
- **Dismissing a finding.** With incremental review on and Final review off,
  `workflow.review.dismiss` (`LOW` or `MEDIUM`) lets the coordinator dismiss a
  finding the code contradicts, that is outside the task or that the task
  records as an accepted limit:
  `workflow review-dismiss TASK --finding N --reason TEXT [--round=ROUND]`
  (`numbered_findings` of the latest NEEDS_WORK). Reasons are journaled, shown by
  inspect and given to the next reviewer. It records no PASS; `always` and the
  label still require review; HIGH and CRITICAL need another round or your
  approval.
- **Your approval.** `workflow approve TASK --reason TEXT` accepts the current
  head instead of a review. It needs successful validation and carries over a
  proven base move.
- **Open checklist items.** An item only you can close (for example a check
  that cannot run in a container) blocks only landing.

### Cloud review in the pull request

With `workflow.review.github_provider` `codex` or `claude` in GitHub merge mode
(`auto` and `local` review locally), the parent's review happens in its PR:
`finish` needs only validation, `ab-pr` opens the PR, and
`workflow review PARENT` posts one `@codex review` or `@claude review` comment
for that head with the task descriptions, brief and dismissal reasons, so
approval must include GitHub and everyone who reads the PR. Rerun to read the
answer into the same budget. `github_model` and `github_effort` are refused when
the bot cannot honor them (Codex accepts neither; Claude only what its Action
already sets). Claude may get one follow-up asking for a readable verdict; a
failed post is retried only if `gh` could not start or GitHub returned 4xx.
After `wait_seconds` (default 3600) the poll returns `fallback: local` with a
`local_command` when available, at no cost. The coordinator reports it and runs
it at once if your approval covers the local route and fallbacks (with the
authors in place of `--author unknown`), otherwise asks; without a command,
`next` names the setting to configure. `--managed` reviews locally at any time.
With [final review](#final-reviewer) the bot's PASS starts the local final
stage. Subtasks are reviewed locally.

## Plan sync

A sync agent updates stale descriptions and references in open tasks to match
decisions and merged code. It runs on demand or on events.

| Setting (`workflow.sync.`) | Behaviour |
| --- | --- |
| `policy` | `off` (default), `auto`, `always` |
| `events` | `plan` (after planning or a decision) and `after` (integration), default; `before` optional |
| `paths` | For `auto` after-events: run only when changes match (default `docs/**`, `*.md`) |
| `scope` | `project` (default) or `parent` tree |
| `references` | Maintain `path#heading` reference sections (default on) |
| `models`, `tiers.N` | Sync candidates |

```bash
agent-box workflow sync TASK                  # manual, even with the policy off
agent-box workflow sync TASK --event plan     # as the policy decides
```

`begin`, a subtask's `finish` and landing return a sync request that the
coordinator runs with `ab-sync`; a disabled event is recorded without blocking.
The agent reads the recorded commit (repository instructions included), so
later commits and local edits do not affect it, and sync can run beside work on
another task. A later automatic request queues behind a pending run of the
same task, and a removed task checkout can be synced from another one while its
recorded commit is available. A run ends `UPDATED`, `UNCHANGED`, `BLOCKED` (a decision is
needed) or `ERROR`, on one standalone `Sync: STATUS` line, plain, bold or inline
code, outside tables, quotes, code blocks and comments.

**What it can do.** Managed sync gets only a private server for reading the
project at that commit, Git history and the bound tracker; no shell and no file
writes, whichever CLI runs it. Native sync (Codex only) uses the session shell:
its profile allows writes to `$TMPDIR` and `/tmp` only, and managed Codex runs
have a private `TMPDIR` and no shell. It searches only the assigned project or
parent tree (linked evidence is read-only), writes only open tasks, needs the
current revision for descriptions, rereads what it saved and journals each
change. It cannot change checklist states, completed item text or the headings
around them. A sync agent cannot start another sync.

The scoped tools never expose launcher configuration, runtime snapshots, CLI
homes, credentials or kubeconfigs, case variants included, nor files with several
hard links, and history reaches only commits of this checkout's branches, tags
and the recorded commit. Scoped patches exclude blobs stored at known private
paths, and a review refuses a diff containing them. Copied credentials under
other names are not detected: keep secrets out of Git history and evidence.

**Recovery.** The record keeps which updates were `confirmed_updates`,
`outstanding_updates` (saved but not journaled, or unverified) and an
`unconfirmed_write`; `tool_diagnostics`, `provider_tool_issues` and `warnings`
(for example unresolved searches) describe problems. `inspect` shows them even
after the launcher was killed (possibly incomplete).

- Failed candidates hand over to the next one with the recorded writes. All
  unavailable after reads only: `REQUIRED`; restore a provider and rerun. Failure
  after possible writes: `ERROR`; rerun, and the next agent rereads and
  completes them. A run that is still held waits for its child.
- A native agent holds no lock, so a plain rerun is refused while its answer is
  pending: submit it with `--result FILE` while the task's checkout is at the
  dispatch head or recorded commit, or, if the agent never started or stopped,
  run the handoff's `managed_retry`. If the checkout moved, verify the tasks and
  reconcile.
- To close a run yourself, check the affected tasks and run
  `workflow sync TASK --reconcile FILE` with your evidence and one outcome line;
  `REQUIRED` also allows another run after checking partial writes. It records
  locally. Do not rerun an agent only to fix a report's format. A damaged record
  is reported and needs `--reconcile`.
- A record from a tracker-less earlier version blocks new runs: stop or await its
  agent, verify the tasks on its tracker, then move the named file out of
  `plan-sync`.

A rejected report is kept with its diagnostic, and the stored status governs
even if the report claims success.

## Landing

`workflow.merge_mode` chooses how the parent reaches the base. With a managed
worktree `finish`, `pr` and `land` find it from anywhere; `land` can also use a
user checkout holding the task's branch. These commands and `sync` accept
provider ID aliases and report `resolved_from` and `canonical_id`.

```bash
agent-box workflow land PARENT inspect    # refs and blockers
agent-box workflow land PARENT merge      # rerun after any failure
agent-box workflow land PARENT cleanup    # retry cleanup
```

**GitHub** (default). `ab-pr` opens one PR for the parent, found later by head
and base. `ab-land` handles CI, comments and threads, gets acceptance for the
current head and merges with `--match-head-commit`; `--method` picks squash
(default), merge or rebase. A queued merge is not Done. Branch protection is
never bypassed. With a GitHub Projects tracker `pr` turns closing keywords into
`Refs` in new bodies (`body_rewrites`); an existing body needs the owner's edit.
With `auto_push`, finishing a subtask must publish the parent before marking it
Done; if that fails, keep both branches and rerun `finish`. A person's GitHub
APPROVED review on the current head counts as acceptance; app approvals and
reactions do not. Base drift shown by inspect is advice.

**Local.** `land PARENT merge` fast-forwards the local base to the accepted head
(`--method merge` only warns; squash and rebase are unavailable), pushes exactly
that commit when `auto_push` is on, then marks Done. A dirty or diverged base
checkout is preserved: with `auto_push` the head is still published (a diverged
base only while origin is at the reviewed fork) and the local lag reported;
without it landing stops. Only the base branch is published. Finish any rebase
or bisect in the target checkout first.

**Before reviewing a local parent**, run `land PARENT inspect`:

- Missing or wrong recorded default: verify origin's default, then
  `git remote set-head origin BRANCH`.
- Missing local base: restore it at its verified tip.
- Origin's base has commits the local one lacks: `git fetch origin` and
  reconcile (also after an interrupted merge).
- Missing object: fetch it online or use a complete clone. Inspect uses no Git
  transport and runs no clean or process filters, so check files it cannot
  judge yourself.
- Diverged base: `workflow validate` merges a clean, conflict-free one in a
  managed worktree; otherwise merge it in the task worktree. Commits reach your
  own checkout only when you merge them there. Then follow
  [base moves](#base-moves-and-fixes).

If origin's default changed, verify it, run `git fetch origin` and
`git remote set-head origin --auto`, and inspect again; do the same after the
live base tip moves. If local refs moved, inspect them. If publication or the Done write fails after
integration, keep the branch and rerun the same command: acceptance stays valid,
nothing is merged twice, only the accepted head is pushed and the remote is
never force-repaired. Without acceptance for the head (a new clone, another
machine) validate and review again, or approve. If the base already contains the
work, only a review of the complete implementation or your approval completes it
(an empty diff is never a PASS).

**Task branch backups.** With `auto_push`, validation backs up the exact head
before testing and a subtask finish backs up the parent. Failures warn and the
workflow continues; a live branch with another name for the task, a strictly
ahead or unfamiliar head is preserved. A rebased branch may replace its earlier
tip, always with an exact lease. A push can start CI.

**Managed checkout cleanup** follows finish and landing when the branch is
integrated and the checkout clean and idle; Git worktree locks, work locks,
scout slots, open sessions and a running sync protect it (a box sees only its own
processes, not a host terminal). It may delete ignored tool caches and
dependencies (`__pycache__`, `.pytest_cache`, `node_modules`, `.venv`, …),
ignored files identical to the main checkout's, and paths matching
`workflow.cleanup_ignored_paths` (use a trailing `*` for a nested repository;
never for local data). This list and the branch cleanup settings are read from
the main checkout's configuration. Other ignored
files keep the checkout, listed with the exact `git worktree remove --force`
command to run after saving them. Leave the checkout and retry with
`land PARENT cleanup`, or `finish TASK` for a subtask.

**Branch cleanup** (`workflow.cleanup_local_branches`,
`cleanup_remote_branches`, off) deletes integrated branches: the parent and Done
subtasks after landing, a subtask at finish. Each deletion needs proof of
integration (a finished subtask's remote head must be in the published parent or
base) and an unchanged head; the matching tracking ref goes too unless it holds
other commits. Everything else is kept with a reason, and a failure never undoes
the merge or Done. If a box cannot reach origin's path, run cleanup on the host.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `workflow.enabled` | off | Install and allow the workflow (global) |
| `workflow.delegation_grant` | off | [Standing delegation grant](#delegation-approvals) (global) |
| `workflow.worktrees` | off | Allow managed task checkouts |
| `workflow.parallel_tasks` | 3 | 1-16, advice for parallel tasks |
| `workflow.merge_mode` | `github` | `github` or `local` |
| `workflow.auto_push` | on | Back up task branches; publish the accepted base on local landing |
| `workflow.cleanup_local_branches`, `cleanup_remote_branches` | off | Delete integrated branches |
| `workflow.cleanup_ignored_paths` | `[]` | Regenerable ignored files cleanup may delete (globs) |
| `workflow.use_tiers` | off | Task tiers select model lists |
| `workflow.reserve_percent` | 5 | Skip subscriptions at or below, 0-99 (global) |
| `workflow.balance.mode`, `balance.weights` | `off`, `{}` | Vendor balancing (global) |
| `workflow.language` | empty | [Engineering language](../configuration.md#project-languages); tracker fallback. Empty means English engineering |
| `workflow.tracker_language` | empty | Tracker text; empty inherits `language`, then the task's own |
| `workflow.timeout_seconds` | 3600 | Limit for managed runs and validation |
| `workflow.text_max_bytes` | 65536 | UTF-8 bytes per delivery (global) |
| `workflow.text_retention_days` | 7 | Expiry of temporary texts (global) |
| `workflow.worker.models`, `scout.models`, `tiers.N` | empty | Candidates |
| `workflow.worker.delegate`, `scout.delegate` | on | Off: the coordinator does it, models stay saved |
| `workflow.scout.limit` | 3 | Parallel scouts |
| `workflow.review.policy` | `auto` | `off`, `auto`, `always` |
| `workflow.review.models`, `tiers.N` | empty | Reviewer candidates |
| `workflow.review.max_files`, `max_lines` | 5, 200 | Auto thresholds (inclusive) |
| `workflow.review.sensitive_paths`, `ignored_paths` | defaults, `[]` | Globs that always trigger or never count (`*` crosses `/`) |
| `workflow.review.label` | `ab:review` | Task label that forces review under `auto` |
| `workflow.review.max_rounds` | 3 | Verdicts per task |
| `workflow.review.incremental`, `dismiss` | `off` | Judge small fixes by delta; highest dismissable severity |
| `workflow.review.final_review`, `final_reviewer` | off, empty | [Final reviewer](#final-reviewer) (global) |
| `workflow.review.other_vendor_first` | off | Prefer another vendor's reviewers |
| `workflow.review.github_provider` | `auto` | `auto`, `local`, `codex`, `claude` |
| `workflow.review.github_model`, `github_effort` | empty | Expected Claude Action values |
| `workflow.review.wait_seconds` | 3600 | Wait for a cloud reviewer |

`enabled`, `delegation_grant`, `reserve_percent`, `balance`, `text_max_bytes`,
`text_retention_days`, `review.final_review` and `review.final_reviewer` are
global; the rest can be set in `.agent-box.json`, and `--review`, `--rounds`,
`--merge` and `--no-push` override for one
[session](../usage.md#session-options).

## Text delivery

Long material travels as files. Delegates receive a short `message` naming
pages; `workflow delegate ... --native` prepares the same full requirements,
brief, repository guidance and role behavior as managed runs. Read one page per
call through `END OF TEXT`, following each page's next sibling; never combine
pages, infer completeness or reopen an unbounded original, and report a missing,
changed or truncated page. Pages hold at most 4,096 bytes of text (1,800 by
default on MiniMax) plus metadata.

```bash
agent-box text write < input.txt          # UTF-8 stdin; prints ID and first page
agent-box text locate ID                  # checked location, no content
agent-box text write --page-bytes 1024 < input.txt
agent-box workflow delegate TASK --role scout --brief brief.md --output reference
agent-box workflow sync TASK --output reference
```

Texts live in workflow state, readable from host and box; an old or unmounted
session fails explicitly.

**Answers.** `--output reference` replaces an answer longer than a page with
`response_text` (`report_text` for sync and review) to read. For native Claude
Code and Codex pass the unchanged reply on stdin to `result_command` from the
launching checkout; for a MiniMax scout pass the whole `task_call` unchanged to
one foreground `task`, then run `result_command` without stdin from the same
session and directory. If delivering a delegate answer fails, the printed command
reads the archive (each checkout keeps 20 for seven days); never rerun it. A
managed worker or plain scout that wrote a final answer but had stream problems
still returns it with `warnings`; a run without one saves any text and names it in
`last_answer_path`.

**Limits.** `workflow.text_max_bytes` covers assignments and report deliveries;
required task and repository instructions are never truncated, and `AGENTS.md`
and `CLAUDE.md` imports must exist, stay inside the checkout (no symlinks or hard
links) and nest at most four deep. A review's required reading (related
descriptions, instructions, validation, previous findings) has its own fixed
262,144-byte limit; if a whole round exceeds it, the round stops and you decide
how to shrink the scope. No diff is put into an assignment: reviewers get commit
boundaries, a change summary and hashed evidence with a page index
(`navigation.entry`), each page at most 8,192 bytes, 150 lines and 1,000 bytes
per line. A review refuses changes to known private integration paths.

**Summaries.** A configured scout (`--scout` pin first) summarizes oversized
notes and managed reports once, keeping the original; verdicts, findings and
outcomes are taken from the original, so check claims there. Without a scout,
reports arrive in full as pages and you shorten your own notes. On
`TEXT_LIMIT_EXCEEDED` or `TEXT_SUMMARY_FAILED` for your brief, cut at least the
reported bytes; if the required text alone exceeds the limit, a shorter brief
cannot help. Never truncate requirements or split a delivery; only you raise the
limit. A text's expiry is fixed when it is written (`text_retention_days`); reading
never prunes. `text write` keeps the exact input and refuses input over the
limit.

## Engineering guidance

The coordinator reads `agent-box workflow behavior --role coordinator` before
advice, planning, implementation or a review round; delegates get their role's
text in the assignment (`--role worker|reviewer|scout|sync` prints it).

After a package update, a host launch in local merge mode with the base checked
out commits the updated managed block of `AGENTS.md`, leaving other edits and
staged changes, and publishes it with `auto_push` only when origin's base is at
the old base. In GitHub mode `workflow begin` puts it in the first commit of a new
parent branch. `startup_guidance` in the coordinator behavior reports commits,
repairs and deferrals; resolve the reason and relaunch. A newer block already in
history means updating agent-box; staged, edited, malformed or symlinked
guidance defers the refresh. Help, diagnostics, shell launches and running sessions skip
it, and installing the block alone does not trigger review.
`tracker setup --apply` writes the block explicitly; commit files it lists
under `commit_on_branch`.

## Stopping and resuming work

Stopping never defers or blocks a task by itself: the coordinator proposes the
change to lifecycle, assignment, priority or blockers and waits for you (unless
you already agreed). A failed check is not a reason. Accepted code may stay In
review while an external item keeps it from landing.

```bash
agent-box workflow pause 123 --reason "Waiting for a test network" \
  --resume-when "The owner can run phone pairing" --push
agent-box workflow resume 123
```

Pause needs committed work (it never stashes, resets, commits or deletes),
keeps lifecycle, assignment and dependencies, journals the reason and condition
and keeps the task branch (and a subtask's parent branch). An ordinary checkout
returns to the default base (rerun from the base to finish a partial pause;
release a worktree that occupies the base first); a managed one stays. It
follows `auto_push`;
`--push` requires a verified remote copy, `--no-push` keeps it local; a failed
automatic backup reports `local-only` with a warning. After a failure check Git
and the journal before retrying.

A work lock blocks pause. Also check warnings about workers that may leave
uncommitted edits in related checkouts. A managed Codex worker exits within
seconds after its launcher dies; then inspect the files and resume.

`resume` reuses the existing branches (also in a new clone), or a branch rebased
from an earlier reflog tip, and refuses missing work, stale tracking refs,
unknown or ahead remote heads and foreign ownership. `--worktree` isolates
untracked files or recreates a checkout on the host. Agents ask before resuming
a task you deferred. Then read the journal, run
`inspect`, handle plan sync and repeat any validation or review it asks for.

## When something goes wrong

Workflow commands continue from what is recorded and refuse rather than guess,
so most can be rerun. A delegated worker records nothing.

- **A worker failed or was interrupted:** check the working tree, keep or revert
  its changes and delegate again with the current state in the brief.
- **A task or branch is held:** wait for the named operation and any managed child
  that outlived its launcher; leave the lock file. Then check Git and the tracker.
- **A command stopped halfway:** run it again; `finish`, `pr`, `land merge` and
  `land cleanup` continue from what already happened.
- **Review stopped** (two rounds in a row with invalid answers, or budget used): decide, then
  `workflow review-budget TASK --reason TEXT [--limit TOTAL]`.
- **A late native answer:** submit with the original `result_command` and its
  `--round=ROUND` so it is rejected; without it the only pending round takes it.
- **An answer could not be applied** (dirty tree, wrong branch, tracker error):
  restore the branch and run
  `workflow review-result TASK --round=ROUND --reconcile`, which spends no
  attempt. A missing summary may run a scout.
  A plain `review-result TASK` reads the saved answer even without the checkout.
- **Plan sync stopped:** see [recovery](#plan-sync). For BLOCKED settle the
  decision with `ab-interview` first.
- **A branch pushed from another machine:** `begin` adopts `origin/ab/<id>-…`
  when there is no local branch; diverged branches resume only if the live head
  is an earlier tip in the local reflog.
