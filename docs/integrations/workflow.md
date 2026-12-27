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
   reviewer for local rounds.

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
`agent-box workflow --help` and `agent-box tracker --help` work even with
invalid project settings.

### Git worktrees

**Workflow → Git worktrees** (`workflow.worktrees`, off by default, can be set
per project) lets tasks run in isolated checkouts under
`<main checkout>/.agent-box/worktrees/<task id>-<slug>`. The workflow writes a
self-ignoring `.agent-box/.gitignore` and leaves your ignore files alone.

- `agent-box workflow begin TASK --worktree` or `resume TASK --worktree` works
  from any checkout of the repository. With worktrees enabled, plain `begin`
  isolates a new task if this checkout has tracked edits or belongs to another
  managed task. Otherwise a normal switch keeps unrelated untracked files and
  stops on tracked edits or collisions, even with ignored files. A child can
  start from a parent branch checked out elsewhere.
- `validate`, `approve`, `review`, `review-result`, `review-dismiss`, `review-budget`,
  `sync`, `delegate`, `finish`, `pr`, `land` and `pause` find the managed checkout.
  Without one, `validate`, `review`, `review-dismiss`, `review-result --reconcile`
  and `land inspect|merge` also find a unique user checkout of the task branch.
  Check it out first for validation or review.
- Use the path from `workflow inspect TASK` for direct edits and Git. Inspect
  lists managed checkouts with branch, path, status and work lock (operation,
  start time, launcher and, when known, task and child PID). Check acceptance
  from the task checkout. Scoped tools see only their assigned checkout.
- Validation, review history, limits and branch provenance are shared by all
  checkouts of the repository. Acceptance still needs the recorded head and
  base. Routed commands use the task checkout's settings and binding with the
  session's launch options. A managed checkout without `.agent-box.json`
  inherits it from the main checkout (first in `git worktree list`).
- To move running work into a managed checkout, commit or save local changes and
  free the branch in its old checkout first. A branch checked out in a
  user-owned worktree stays there.
- A detached managed checkout (rebase, bisect) is still recognized by the task ID in its
  directory name. Finish the Git operation before validating. If directory and
  branch name different tasks, reconcile them.
- Turning the setting off stops creating and recreating checkouts. Existing ones
  still pause, resume, finish and land.

**Recovery.** Reconnect a moved checkout with `git worktree repair PATH`. If the
directory is gone and Git still registers it, run
`agent-box workflow resume TASK` on the host; it recreates the checkout from the
task branch unless the retained index has staged changes. `resume TASK --worktree`
and `begin TASK --resume --worktree` use the same recovery checks. To discard
staged work deliberately, run
`git worktree remove --force -- OLD_PATH`, then
`agent-box workflow resume TASK --worktree`. Without a registration, plain
`resume` cannot find the missing checkout. Inspect any Git worktree lock first.

**In a box.** A box opened from a linked worktree also mounts the common Git
directory, writable like the project. A managed worktree also mounts an
inherited `.agent-box.json` read-only. Your own mounts keep their mode. If the
host replaces an individually mounted file, run `agent-box stop` and relaunch.
`config set --project` copies inherited settings into a local file. A box does
not prune worktrees during Git maintenance because it cannot see other
checkouts; a `gc.worktreePruneExpire` in the repository, a Git config passed
with `--env GIT_CONFIG_GLOBAL=…` or an explicit `git worktree prune` still can,
so prune on the host. To edit the main checkout's settings or branches, use a
host session or `--mount /path/to/main`. Creating task worktrees and updating a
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
   implements or delegates, commits, runs validation and any required review,
   then `finish` integrates the subtask and marks it Done.
4. **Parent review.** With all subtasks Done, the whole parent diff is validated
   and reviewed as required. `finish` moves the parent to In review.
5. **Landing** merges the parent into the base (local fast-forward or GitHub
   pull request) and marks it Done.

With a [cloud reviewer](#cloud-review-in-the-pull-request) the parent's order is
validate → `finish` → `pr` → `review` → `land merge`.

```bash
agent-box workflow inspect TASK          # branch, acceptance, budget, next step
agent-box workflow begin TASK            # claim and create or continue the branch
agent-box workflow delegate TASK --role worker --brief /path/outside/brief.md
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
Integrations into one branch take turns. A conflict stays in its task
worktree, so other targets can still integrate.
Set 1 to work on one task at a time. While one waits for validation, review or a
worker, another continues. `parallel` gives advice in `begin`, `inspect` and a
subtask's `finish`. Counts and lists are per task tree, the limit spans all
your work. Inspect `can_resume` tasks before continuing existing branches.

| `workflow.worker.delegate` | Worker models | Who implements parallel tasks |
| --- | --- | --- |
| on | configured | Workers, each task |
| off | configured | The coordinator one, workers the others |
| any | none | The coordinator, all |

With delegation off, inspect shows `mode: self` and, when worktrees are on, the
limit is above 1 and the task has worker models, the route under
`execution.worker.parallel`. Without that route, a worker needs a session pin
or an explicit `--model`. Routes come from the task checkout's settings.
`mode: unavailable` says why they cannot be read.

### Begin, inspect and validate

- `begin` starts from Ready or Backlog (via Ready if required). Agents ask
  first if you deferred the task. It continues existing work In progress
  assigned only to you. Heed the warning about another session. A held lock
  or tracked edits on that branch block it. In an ordinary checkout, check
  ownership before using `begin TASK --resume` to keep new files there.
  Reopening a task or parent In review also needs `--resume`. A separate
  `tracker claim` counts as a first start without a branch or saved evidence.
- If the task's recorded root differs from its tracker root and its branch lacks
  the selected parent's tip, `begin` and `resume` stop (inspect:
  `resume_blocker`). If the parent already contains the task head, check the
  work is all there, keep the branch and run `finish`. If the branch was empty
  or work must continue, start from the selected parent. If they diverged,
  rename the old branch outside `ab/` and replay only the task's commits.
- `inspect` accepts `tracker get` references and works read-only even before
  `begin`, on another branch or with local edits. It derives `next_step` from
  what is recorded for the current head. `base` is the default branch,
  `integration_target` receives the work, `branch_start` and
  `parent_branch_start` preview `branch`, `from_branch` and `commit`. `begin`
  reports actual starts. For an existing branch see `task_branch_head`. For
  subtasks, `parent_base_change` reports parent drift and known conflicts. A
  saved answer awaiting application takes precedence over a new round; an
  unanswered round for an older head is `outdated`. With review disabled, an
  integrated head needs your approval after validation.
- **Validation** needs a clean checkout. In a clean managed worktree it first
  merges a diverged base on a clean preview (parent branch for a subtask, local
  default for a locally landed parent). A merge commit stays even if tests fail.
  Move any ignored files in the way first. For conflicts, an unavailable preview
  or an ordinary checkout, merge the diverged base yourself. Inspect the merged
  head before review. Validate each head and base pair once. Use focused tests
  while fixing. A rerun withdraws the earlier success until it passes. Exit 0
  records success if tracked files, head and base stay unchanged. It lists up to
  ten untracked outputs. Move or remove them before the next clean-tree check.
  Its limit is `workflow.timeout_seconds`.
- **Acceptance belongs to the code.** Validation, review and your approval name
  the head and base commits. A changed scope needs validation, and review can
  [carry over](#base-moves-and-fixes). Editing a task changes no evidence, so
  put every decision that matters into the description: the reviewer reads it,
  never comments or conversation.
- Workflow Git operations and validation ignore local `git replace` refs and
  `info/grafts`. Restore the original tree before validating.

## Roles

| Role | Does | Never |
| --- | --- | --- |
| Coordinator | Your session: requirements, lifecycle, branches, commits, pushes, GitHub | Reviews its own work |
| Worker | Edits assigned project files, reports in Markdown | Changes `.agent-box.json`, branches, commits, tracker or GitHub |
| Scout | Answers one research question with sources | Changes anything |
| [Sync](#plan-sync) | Updates task descriptions and journal comments | Changes files, Git, lifecycle or dependencies |
| Reviewer | Reads task and diff in fresh context, returns findings and a verdict | Changes anything |

The rules are a contract, not credential isolation: a native subagent inherits
the session's workspace and credentials. Each assignment requests a fresh agent
without conversation history; its English brief (goal, scope, paths, decisions,
limits) stays outside the working tree. The coordinator checks the answer
against the code and commits only what it accepts.

```bash
agent-box workflow delegate TASK --role scout --brief /path/outside/brief.md
```

A managed delegate prints the answer on stdout and JSON with the route,
diagnostics and private archive path on stderr. A worker needs the task branch.
Validation runs in the task checkout. CLI file arguments resolve where you
invoke the command.

**Worker write access.** By default every candidate works in the task checkout
with ordinary file and command tools; Freehand, which has no file tools of its
own, gets scoped file tools for the whole checkout. `--write-path PATH` (repeat
for several, relative to the checkout) restricts a worker to those files or
subtrees: all candidates and fallbacks then run managed, with scoped file tools
and no command execution, even with `--native`. End a new directory with `/`;
other new paths and existing files grant exactly that file even after a move.
Use `.` for project-wide scoped work.

**Scoped tools.** Continue `inspect_path` (1–2000 lines) with the returned start
line and character offset. `edit_file(entry, old, new)` replaces one exact,
nonempty UTF-8 fragment, preserving permissions. Include line endings, reread
on a miss, add context for duplicate matches and use empty `new` to delete.
Both refuse multiply linked files in the live tree. `save_file(entry, text)`
creates or replaces a file but cannot clear a nonempty one. Use
`remove_file(entry)` to delete or `move_file(entry, destination)` to move
between writable paths to an unused name.

Paths are normalized before access checks. Correct a bad path, page or history
request in the same run. Refused reads of private or unassigned paths give a
hint and no reading credit. See `tool_diagnostics` for refusals and
`provider_tool_issues` for CLI issues. Unauthorized tools, uncertain writes
and failed integrity checks reject the answer.

**Time limit.** Managed runs are limited by `workflow.timeout_seconds` (default
3600, 30-86400; **Workflow → Delegation**). A worker is told the limit and, ten
minutes before it (or one sixth of the limit if shorter), to leave files
consistent and report finished work, remaining work and checks skipped. This
notice can be delayed until the next tool call or model invocation, and a CLI
update can break its delivery without stopping the run. At the limit its
processes stop, its edits stay, and the error names the setting: check the edits
and continue with a new assignment. Native workers have no agent-box limit.

**Concurrency.** Use one coordinator per checkout and separate worktrees for
parallel coordinators. A checkout's work lock serializes managed workers,
validation, begin, pause, resume, finish, landing and approval among sessions
that share the workflow state (`AGENT_BOX_WORKFLOW_STATE`). Native worker
handoffs check the lock only when issued: the coordinator must keep its own
edits and Git commands out until they finish. Scoped reviewers and sync read the
recorded commit. Native and unscoped roles can see later edits, so verify
against that commit. Scouts may read a changing checkout.

**Native profiles.** `config apply` manages Claude and Codex profiles
`ab-worker`, `ab-scout`, `ab-reviewer` and (Codex only) `ab-sync`. Each pins
its CLI's first eligible saved candidate, with `-N` variants for nonempty
tiers. Codex also has `ab-worker-unpinned`, `ab-scout-unpinned` and
`ab-reviewer-project`. Follow the
handoff for profile and spawn arguments. agent-box removes its own profiles that
are no longer defined and keeps files you own or edited.

- Host and box share profile directories. If a writer or another apply blocks a change,
  close the editor and rerun `agent-box config apply`; the next launch retries
  and managed roles work meanwhile.
- If uninstall reports a profile it cannot clean, resolve it and uninstall
  again. Before retrying `--purge`, move reported roles and recovery files out
  of agent-box state. Even renamed directories are checked for `agent.md`,
  `ab-*.md`, `ab-*.toml` and their markers. Independent rendered credentials
  are still removed. Close editors first. A concurrent save can interrupt
  removal after other files or volumes were deleted.
- Without leases MiniMax uses managed scouts. Claude and Codex keep displaced
  files under reported `.saved` names; inspect them before deleting. A
  concurrent save can also leave `.agent-box-retire-*` or `.agent-box-edit-*`
  copies; inspect both.
- After the MiniMax observer exits, select the same account, run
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
text summaries still use them). With no local reviewer configured, use
`review TASK --native` on Codex or Claude Code. MiniMax, Antigravity and
Freehand need a managed reviewer. Plan sync needs a candidate.

**Failures.** A failed managed run continues on the next candidate in the same
launch with the same assignment, grants and evidence. A worker is told which
edits or commits are already there; a sync agent gets the recorded tracker
writes. Failed attempts appear under `failures`. The launch stops when another
model could not safely help: it was cancelled; a worker used its whole time
limit (the task is too big for one run); a worker left edits with an unusable
answer or a denied operation; three candidates ran to the end without a usable
answer; or a sync agent's last tracker write is unconfirmed (rerun the sync: it
checks the task lock and rereads). A continuation too large to deliver also
stops the launch.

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
  Zero or missing weights still allow fallback. One eligible vendor opens
  without a turn, none leaves list order. Rotation persists per role and tier
  across repositories and resets on changed eligible weights. Inspect spends
  no turn and reports `balanced: true` or
  `for_this_session: balanced`: then run the shown `managed` command without
  `--native`.
- **Session pins** `--worker`, `--scout`, `--sync`, `--reviewer`
  `PROVIDER[@API]:MODEL[:EFFORT][:SPEED]` override the lists for a session and bypass
  balancing. The parser reads a trailing speed first, then an effort. To keep a
  literal suffix in the ID, append `:default` (`mcode@lab:org/model:max:default`
  or `codex@lab:org/model:fast:default`). Other
  suffixes such as `:free` stay in the ID, except for Antigravity, where any
  suffix left after speed must be a supported effort. Antigravity Gateway connections ignore a
  pinned effort.
- **Task tiers:** with `workflow.use_tiers` on, a task labelled `ab:tier:1`-`3`
  uses the non-empty `tiers.N` list for worker, sync and reviewer. Scouts have
  none.
- **Another vendor reviews first:** `workflow.review.other_vendor_first` moves
  authors' vendors to the end of configured lists. Balance among usable
  non-authors first. Name the authors with `--author VENDOR...` (`unknown` if
  unsure). Pins, empty lists and cloud review bypass this ordering.
- **Speed** defaults to `inherit`. Choose `standard` to turn Fast off or `fast`
  to request it. Every model and provider accepts all three choices, including
  named APIs. Changing the model keeps speed. If the CLI or adapter lacks a
  speed control, agent-box warns at launch and runs the same model at its
  default speed. The endpoint, effort and saved or session choice stay the
  same. The route shows `requested_speed` and `speed: inherit` in this case.
  Use `inherit` to accept the default without a warning. The provider determines
  availability and cost.
- **Scouts** share `workflow.scout.limit` (1–16, default 3) with automatic
  summaries. Count native and managed scouts until completion. Native handoffs
  only check capacity at issue. To enforce the limit across sessions sharing
  a checkout and workflow state, use `--managed` for all scouts.
- Interactive agent-box Codex launches with workflow on set native capacity to
  that limit (V2 adds one coordinator slot). `agents.codex.native_agent_wait`
  defaults to `enabled: true` and `interval_seconds: 1680` (10–3600). V2 uses
  that default timeout for `wait_agent`. Existing sessions keep their settings.

| CLI | Explicit speed for a role |
| --- | --- |
| Codex | A native child can use a different speed from the coordinator when Codex offers `spawn_agent.service_tier`. Otherwise use the printed `managed_retry` before spawning. Managed runs also support speed, including named APIs. |
| Claude Code | Children inherit the session setting. An explicit speed uses a managed run with `fastMode`, including named APIs. [Bedrock, Foundry and Claude Platform on AWS](https://code.claude.com/docs/en/fast-mode) use their default speed with a warning for Fast. |
| Freehand | The private role profile passes a tier for ChatGPT and named OpenAI Chat endpoints. The Anthropic API key route warns and uses its default speed. |
| MiniMax Code and Antigravity | Both warn and use their default speed. Antigravity's Flash and Pro options select models. |

**Native or managed.** The plain command (`delegate`, `review`, `sync` without
`--native` or `--managed`) chooses after reserve and balancing, and returns a
`launch: native` [handoff](#text-delivery) when the session's CLI can run the
chosen built-in candidate on a verified profile with the requested model,
effort and speed. Other candidates run managed. Only the chosen candidate matters,
including a reserve fallback. Configured native reviewers and sync need explicit
effort. Codex workers and scouts prefer a matching pinned profile, then an
unpinned one with explicit effort. A handoff gives `message` and
`result_command`. Configured picks add `profile` and `managed_retry`. Pass only
`message` in fresh context (Codex `fork_turns="none"`). Pass every field of
`spawn_options` as a tool argument, including `service_tier` when supplied. If the tool lacks an
argument or spawning fails before work starts, use the printed `managed_retry`
if available. For configured lists, its `--managed --retry-model SPEC` keeps
the selected model, effort and speed without spending another balancing turn.
The candidate must still be in the list. CLI availability, usage reserve and
ordered fallbacks still apply. A plain `--managed` makes a new selection.

Picks also run managed for Claude Code plan sync, undetected or
`ext` sessions, Claude sessions with nonempty `CLAUDE_CODE_EFFORT_LEVEL` or
`CLAUDE_CODE_SUBAGENT_MODEL`, sessions in `--safe-mode`, and missing, edited or
stale profiles. For a configured native route outside a detected session pass
`--native --provider codex|claude`; without `--native`, `--provider` is ignored
except with `review --result`.

For a project Codex reviewer without a matching shared profile, `inspect` lists
`project_spawn_options`; the coordinator passes `--project-native MODEL EFFORT`
for each pair its spawn tool supports, using `ab-reviewer-project`. An
empty-list Codex review needs that profile; restore it with
`agent-box config apply` (move a custom one aside) and a new session. Codex
reviewer profiles and managed Codex reviews disable automatic memories.
Explicit reads still use session permissions. Rename overriding custom roles
and restart Codex, or use configured candidates with `review TASK --managed`.

### Switching models during a session

Ask in the conversation for a model, effort and optionally speed for any role.
For example, “Use gpt-6.3-astra with xhigh and Fast for reviews” translates to
`workflow review TASK --model codex:gpt-6.3-astra:xhigh:fast`. The coordinator
repeats the choice on matching launches until you change it. Asking for standard
speed keeps that model and effort. “A, then B when A runs out” works too.
Chat choices leave the saved configuration alone. If a launch reports a
speed warning, tell the user which speed was requested and that the CLI used
its default. Keep the choice for subsequent launches.

| Role | Command |
| --- | --- |
| Worker, scout | `workflow delegate TASK --role worker\|scout --brief FILE --model SPEC [--managed]` |
| Reviewer | `workflow review TASK --model SPEC [--final] [--managed]` |
| Plan sync | `workflow sync TASK --model SPEC [--managed]` |

`SPEC` is `PROVIDER[@API]:MODEL[:EFFORT][:SPEED]`. Effort and speed are
independent, so `claude:opus:fast` uses the default effort.
It replaces the role's candidates for that launch, overriding pins and tiers,
skipping balancing, reserve and author ordering, with no fallback, even with an
empty list. If it cannot run, correct the reported model, effort or API problem.
`--managed` forces managed execution. Budget, evidence, scope and role limits
stay. Omit `--native` to use a matching session profile when available and
run managed otherwise. Explicit `--native` requires a match. Oversized text
summaries keep their scout route.

When a round is required, `--model` selects one local reviewer at any stage,
bypassing a cloud opener. With final review enabled, `stage=final` or `--final`
makes its PASS complete the review. Otherwise an initial PASS from a different
reviewer advances to the final one.
The results record `model_choice` and `chosen_by_user` (and `chosen_reviewer`
for a final one). A user-named reviewer has no `fallback_command`. `--model` is refused
with `--round` and `--effort`; with `--result` it names the native reviewer that
ran. Sync records `chosen_by_user` and refuses `--model` with `--result` or `--reconcile`.

### Managed Antigravity roles

Use `agy` in any role list, tier or pin. Needs Antigravity CLI 1.5.30 or newer
on the host or in the image; each run has a fresh private profile, and agent-box
installs no native Antigravity roles (see
[Antigravity orchestration](antigravity.md#orchestration-in-antigravity)). The
picker uses levels from `agy models` (all if unknown). Native aliases are not
available to managed runs, so use a named `agy@NAME` route with the underlying
ID. Orchestrator models are refused. For an ID with the effort in its name use
`default`. Explicit efforts are `none`, `low`, `medium`, `high`, `xhigh`, `max`
if the model supports them. Explicit speed requests produce a warning and the
CLI uses its default speed. `--mode` is unavailable.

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

Named routes use the connection key and skip Google sign-in. Gateway runs
get a distinct `x-opencode-session` per run. New boxes mount workspace
Antigravity state and can copy a host login without replacing an account
chosen in the box. For a missing mount, save work, run `agent-box stop` and
relaunch.

A worker without `--write-path` runs in the task checkout with commands, file
reads and writes, private `HOME` and the user's tool and Git environment.
Delegation helpers, URL and MCP tools are denied. With
`--write-path`, and for scout, reviewer and sync, the role uses only the `scope`
tools via `call_mcp_tool` with `ServerName: "scope"`, a bare `ToolName` and
JSON object `Arguments`. Only workers edit granted files and only sync writes
the tracker. Shell, native edits and delegation are disabled. An unauthorized operation or
unfinished write invalidates the answer. Keep raw captures private. Usage
counters do not confirm billing.

### Managed Freehand roles

`freehand[@NAME]:MODEL[:EFFORT][:SPEED]` works for any role.
Requires exactly Freehand 0.2.0 on the host or in the
[image](../usage.md#freehand). Install it outside the checkout, or preflight
skips it for a worker whose grants cover the executable, symlink target,
script directory or installation prefix. Efforts as for Antigravity. Omit
effort or use `default` to leave it unset. Managed roles exclude `persistent`
and its hosted clock.

- **ChatGPT plan:** `agent-box --host freehand login` or
  `agent-box freehand login` (in a box start with `freehand` or
  `--freehand-state shell`). For `openai-responses`, a loopback broker hands
  each run a fresh access token and a per-run secret instead of the refresh
  token, which only Freehand rotates. Cancelling a role leaves a refresh
  running. No quota data or reserve.
- **Named connection:** `freehand@NAME` bills the
  [connection](external-providers.md#launch) through its key and
  `openai-completions` MiniMax endpoint, else Claude, without login or broker.

Each run starts in an empty directory with a private `FREEHAND_HOME` and no
inherited history, hooks, skills or MCP servers. Its only model tool is Bash, limited by a
`pre_bash` hook to:

```text
freehand mcp tools scope [TOOL]
freehand mcp call scope TOOL ['JSON']
freehand mcp call scope TOOL - <<'DELIM'
JSON
DELIM
```

Use bare tool names, single spaces and a JSON object. In one-line arguments,
JSON-escape apostrophes, shell operators, dollar signs and backticks. In a
here-document only JSON escaping applies. The delimiter matches
`[A-Za-z_][A-Za-z0-9_]*`. Quote it as shown and put it alone, unquoted, on
the closing line and never earlier. Only one optional newline may follow. Other
commands are refused and counted as `refused_commands`. Requesting another
server or an out-of-scope tool invalidates worker and sync evidence. A scout
or reviewer can continue after a confirmed refusal. Unconfirmed operations
invalidate evidence for every role. The private profile leaves compaction off
by default. If a context overflow triggers a summary call missing from the
event stream, the usage counts disagree and invalidate the report.
A worker without `--write-path` uses scoped tools for the whole checkout.
A worker or plain scout can still return a [completed answer with
warnings](#text-delivery). Otherwise, invalid evidence or malformed output
fails the run and the next candidate continues unless edits were left.
Cancellation stops Bash, MCP and tracker descendants and the broker.

### Delegation approvals

Check consent before launch or recovery for role, repository, materials,
recipients, pins, fallbacks, sync writes and [scout summaries](#text-delivery).
Use existing session permissions. If the host requests approval, cite matching
grants. Obtain missing consent. Report a refusal, retry only with the missing
authorization and stop on another refusal. Never switch providers to bypass it.
`workflow sync TASK --native` reads the tracker and saves the assignment;
spawning the agent gives it access.

New local interactive Codex sessions that agent-box launches in a bound checkout
get writable handoffs and shared task records in the workflow state (outside the
checkout, on both host and box). The family grant covers new managed
worktrees too. Codex workspace-write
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
`box.tools.freehand` is on. Claude use depends on permission mode. It changes
no sandbox or permission setting. Start a
new session to pick it up. Saving, `config apply` or the first launch after an
update refreshes it. To revoke, turn the setting off (even with workflow
disabled) or uninstall; only the managed block is removed. If you used several
homes, apply once per home combination. In-box apply leaves personal
instructions alone. Reconcile edited, duplicate or malformed blocks by hand.

For narrower consent leave it off and write your own instruction naming
projects, roles, providers, fallbacks and materials; apply warns about
overlapping grants and leaves them in force even after revocation. The managed block says:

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

`workflow.review.policy` defaults to `auto`. It triggers at `max_files` files
(default 5) or `max_lines` changed lines (default 200), on a `sensitive_paths`
match or on a task label (`workflow.review.label`, default `ab:review`). Each
counted binary contributes a billion lines. `always` requires review for every
subtask and the parent diff. `off` skips review. Changes only in `ignored_paths`
do not count. Sensitive paths beat ignores.
`agent-box config describe workflow.review.sensitive_paths` shows the defaults.
Keep `**/AGENTS.md` if instruction changes need review. A refresh confined to
the current managed block is exempt from counting. A rename is ignored only if
both names match. Ignores never trim the patch. Submodule ignore settings cannot
hide changes from clean checks, review or plan sync. The patch shows commit IDs
only. SKIPPED, INCONCLUSIVE and provider errors are not PASS. Review launches
follow [delegation approvals](#delegation-approvals).

### Keeping a managed review running

For a long review in a shell or agent that might time out, use
`agent-box workflow review TASK --keep-running`. The command still waits and
returns its usual JSON. The flag leaves routing unchanged. It takes effect only
for a local managed reviewer. Ctrl-C still cancels the review.

If the waiting command exits or its process group receives SIGTERM, an active
reviewer can finish under its existing time limit and save a validated answer.
Once the waiter is gone, no new reviewer, repair or fallback starts. Keep the
workspace running. Stopping the box or killing the supervisor can still lose
an unfinished review.

1. Run `agent-box workflow inspect TASK` before launching another review.
   Check `review.pending_round` and `review.last_result`. Wait while the round
   is `running`.
2. For a saved answer, run the matching `review.result_command` or
   `agent-box workflow review-result TASK --round=ROUND --reconcile`. Repeating
   this command costs no extra review attempt. A changed revision cannot
   inherit the verdict. A large report may need a summary scout.
3. An abandoned round or `ended_without_response` has no saved verdict.
   Inspect the failure and budget before requesting a new round. Raw streams
   and provider output files are diagnostics only.

### Base moves and fixes

For diverged branches follow [validation](#begin-inspect-and-validate) and route
any conflict through
[ab-work step 2](../../agent_box/skills/ab-work/SKILL.md#2-implement). For a
GitHub parent, follow PR mergeability and branch protection. If the result
matches Git's clean merge and neither side changed the same file (after
`ignored_paths`), `review.carried` names the earlier round or approval: no new
round, including threshold acceptance. Later moves are compared with that
original acceptance. Overlap needs a focused interaction review; conflicts,
extra edits, retired acceptance or an unprovable comparison need review. Check
`review.reasons` and follow `next_step`. A GitHub approval still needs the exact
head.

The first review covers the whole task. After NEEDS_WORK, answer each finding in
the English `--brief FILE`; the next round normally covers the findings, the fix
and its effects, factoring out base movement. The full patch stays available. A
focused PASS covers the new head. `workflow review TASK --whole-diff` overrides
focus and incremental exemption (with an existing focused PR request on this
head add `--managed` or `--native`). INCONCLUSIVE, unusable history, a changed
production binary, a new production path or net fixes beyond a third of the last
whole round's lines (tests excluded) also restore a whole round. In a pull
request Claude can review fixes when its previous answer is public there; Codex
always reviews the whole PR. A missing or changed saved receipt is reported with
the command that starts a whole round.

### Final reviewer

**Workflow → Review → Final review** (global) requires a PASS from one selected
reviewer on required rounds. On first enable the menu chooses the second
candidate if available. Open a candidate under **Models** or **Models by tier** and choose
**Use as final reviewer**; it must be in a global reviewer list, and reordering
keeps it. Projects and tiers still change the ordinary list.

Review runs as usual, and a PASS from another reviewer advances to the final one
(if the final reviewer answers first, that already counts as the final round).
Its PASS is required unless you approve the work. Verdict and failure budgets
are shared, incremental acceptance is disabled, and carry and focus rules apply.
`inspect` shows stage and route. Once started, staged review continues even
below thresholds. A cloud bot may give the first review; the final one is local.
Before a GitHub merge agent-box compares the PR's merge base with the locally
validated scope. If that merge base changed, also during the merge or queue, the
task stays In review until the merged scope is accepted. This fork check also covers exempt
diffs. A GitHub approval can satisfy branch protection. For staged acceptance
use `workflow approve` after validation to accept both head and fork. If a fetch
hid the diff, inspect, validation and local review can recover the merged fork
from GitHub.

If the final reviewer cannot run (quota, reserve, sign-in, no key, CLI missing
or unsupported, outage, crash, timeout), nothing is switched: `review` fails,
keeps the first PASS, spends no attempt, shows any reset time and lists
`final_reviewer_unavailable` choices with exact commands: rerun later, one final
round with `--model SPEC` from the offered list, or
`workflow approve TASK --reason TEXT`. The coordinator presents them and neither
picks a model nor approves for you; a model you named in advance counts as your
choice. Alternatives come from the effective reviewer list and mark the first
PASS. Interruption, invalid answers, findings, INCONCLUSIVE and a spent budget
do not offer that switch. A `--model` final round that returns NEEDS_WORK or
INCONCLUSIVE keeps the configured final reviewer next.

### Verdicts and acceptance

- **Verdicts** are PASS, NEEDS_WORK or INCONCLUSIVE with findings
  `- [LOW|MEDIUM|HIGH|CRITICAL] path:line — problem`. PASS may carry LOW notes
  (under `notes`); NEEDS_WORK needs a finding; a missing line number leaves the
  location unknown. The parser rejects ambiguous reports: keep the single
  `Verdict:` line and findings outside tables, quotes, code blocks, HTML and
  link titles, collapsible or hidden elements (including `inert`, `aria-hidden`
  and inline styles). Use one severity bullet per line. Numbered lists work
  directly after the verdict. After prose start at one or leave a blank line.
  Reserve uppercase bullet prefixes, severity headings and `Severity:` fields
  even in examples. Quote entire examples as inline code and wrap paths with
  severity bullets, fields or dash separators in backticks. Avoid uppercase
  or bracketed higher severities inside PASS notes.
- **Required reading.** Managed reviewers read required pages in order with
  `inspect_path(entry=...)`, then the inventory or index and relevant ranges
  of each nonempty assigned patch. Read changed lines or binary, mode or path
  changes. Headers and context alone earn no credit. Missing reads or damaged
  navigation allow only INCONCLUSIVE. Name unreadable or non-UTF-8 project
  files in Coverage and judge the rest. These checks establish delivery only.
- **Format repair.** A report rejected only for form gets one free request to
  restate it: send the returned `repair` to the same native reviewer and submit
  the reply with the same `result_command`; managed and PR reviews ask
  automatically. A managed repair uses a fresh request to that candidate.
  Another invalid answer may permit fallback. Check the original on error.
- **Budget.** `workflow.review.max_rounds` (default 3) counts received verdicts
  per task. Two failed rounds with invalid answers (including managed PASS
  or NEEDS_WORK without required reading) also stop review. A verdict resets
  the count. Quota, timeouts, interruptions, unavailability and abandoned
  rounds change neither. If native review becomes unavailable, use
  `fallback_command` when offered (`managed_retry` if spawning failed).
  Only you authorize more:
  `agent-box workflow review-budget TASK --reason TEXT [--limit TOTAL]`
  clears failures and optionally sets the total ceiling (used plus extra).
- **Incremental review** (`workflow.review.incremental`, off, or a severity):
  after an applied PASS or NEEDS_WORK with remaining findings at or below it,
  judge cumulative changes since that round with all triggers except
  `max_files`. This needs a descendant head, same base, usable receipt and Final
  review off. A delta that triggers nothing is *accepted by the delta
  threshold*, enough to finish, never a PASS. It never applies to a parent's
  first review.
- **Dismissing a finding.** With incremental review on and Final review off,
  `workflow.review.dismiss` (`LOW` or `MEDIUM`) lets the coordinator dismiss a
  finding the code contradicts, that is outside the task or that the task
  records as an accepted limit:
  `workflow review-dismiss TASK --finding N --reason TEXT [--round=ROUND]`
  (`numbered_findings` of the latest NEEDS_WORK). Reasons are journaled, shown
  by inspect and given to the next reviewer. Repeat to replace a reason. A
  dismissal allowed by current policy permits an empty delta. It records no
  PASS. `always` and the label still require review. HIGH and CRITICAL cannot
  be dismissed.
- **Your approval.** `workflow approve TASK --reason TEXT` accepts the current
  head instead of a review. It needs successful validation and carries over a
  proven base move.
- **Open checklist items.** Landing checks every item on the parent and all
  subtasks. An item only you can close (such as a check outside a box) can
  stay open until then.

### Cloud review in the pull request

With `workflow.review.github_provider` `codex` or `claude` in GitHub merge mode
(`auto` and `local` review locally), the parent's review happens in its PR:
`finish` defers the opening review, `ab-pr` opens the PR, and
`workflow review PARENT` posts one `@codex review` or `@claude review` comment
per scope with task descriptions, brief and dismissal reasons. Approval must
cover the bot, GitHub and PR readers. Rerun to poll against the same budget.
After a base change, Codex needs a new head or local review.
`github_model` and `github_effort` are refused when
the bot cannot honor them (Codex accepts neither; Claude only what its Action
already sets). Claude may get one follow-up asking for a readable verdict; a
failed repair post is retried only if `gh` could not start or GitHub returned
4xx. Poll again after a failure. Otherwise wait for the existing post to appear.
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
| `paths` | `auto` after-events run on matching changes (default `docs/**`, `*.md`) or an unknown change range |
| `scope` | `project` (default) or `parent` tree |
| `references` | Maintain `path#heading` reference sections (default on) |
| `models`, `tiers.N` | Sync candidates (empty by default) |

```bash
agent-box workflow sync TASK                  # manual, even with the policy off
agent-box workflow sync TASK --event plan     # as the policy decides
```

The coordinator handles requests from `begin`, a subtask's `finish` and landing
with `ab-sync`. Disabled events skip without blocking. Auto matches both names
of a rename and skips intact managed workflow block changes alone. A run reads
HEAD at dispatch, or the requested commit if HEAD lacks it. Instructions come
from that commit. Missing imports stop the launch. Local edits leave the
snapshot intact. A later automatic request queues behind a pending
run of the same task, and a removed task checkout can be synced from another one
while its recorded commit is available. A run ends `UPDATED`, `UNCHANGED`,
`BLOCKED` (a decision is needed) or `ERROR`, on one standalone `Sync: STATUS`
line, plain, bold or inline code, outside tables, quotes, code blocks, link
titles and HTML comments. Leave a blank line after tables. Avoid tab indentation
next to indented lines. A missing, malformed or repeated line fails the report.

**What it can do.** Managed sync gets only a private server for reading the
project at that commit, Git history and the bound tracker. Use the supplied
tools even on shell-based Freehand. Tracker calls use coordinator transport
settings, separate from model proxy overrides. Native Codex sync uses the
session shell with temporary writes in `$TMPDIR` and `/tmp`. Neither route may
edit project files or delegate.

Search is confined to the assigned project or parent tree. Direct links from
the source or assigned parent can supply read-only evidence. For Unknown,
verify the task is open independently of search results. Update descriptions
by canonical ID and revision. Preserve checklist length, checkbox states in
order, completed text and its headings, list labels (even a pending parent)
and referenced link definitions. Pending items can be clarified.

- On an ambiguous managed read verify the intended ID even if only one is
  visible. Retry each with `canonical_id=true` or its URL, `retry_for` set to
  the original reference and comments if originally requested. Failed task
  and journal reads block writes until resolved. Retry a failed search once.
  Unresolved searches warn that tasks may be missing.
- Correct a refused write before dispatch by rereading. If the intended text
  is already present, skip the write and journal. After an update, verify with
  `get ID --canonical-id` (tool `canonical_id=true`) and journal once. If the
  reply or reread confirmed the text before a later change, finish the journal
  and confirm the edit remains. An unconfirmed write stops further writes.

**Scoped access.** File tools exclude known private paths and case variants,
including launcher settings, runtime snapshots, dedicated CLI profiles,
credential and settings files in shared homes, workflow storage and resolved
targets of selected kubeconfigs, YC credentials and AWS login and SSO caches.
Scoped patches and recorded reads exclude blobs known under private paths
even on another branch. Review refuses a diff containing them. Modified copies
can escape detection. Keep secrets out of history and evidence.

`history` lists commits. Use `base` or `head` for a range, `commit` for a patch.
Use lowercase hex IDs or unique prefixes of at least four digits. `HEAD` and
omitted ends mean the recorded commit. Only ancestors of the checkout HEAD,
branches, remote-tracking refs, tags or recorded commit are available,
including those tips. Administrative and replacement refs grant no access.

**Recovery.** The record keeps which updates were `confirmed_updates`,
`outstanding_updates` (`updated` needs verification, `verified` needs a
journal, `conflict` lacks confirmation in reply and reread) and an
`unconfirmed_write`; `tool_diagnostics`, `provider_tool_issues` and `warnings`
(for example unresolved searches) describe problems. `inspect` shows them even
after launcher loss. Samples may be incomplete. Check live tasks and comments.
Tool diagnostics give names and codes for refused, failed or unfinished calls
without arguments, task references, journal text or raw streams.

- Failed candidates hand over to the next one with the recorded writes. All
  unavailable after reads only: `REQUIRED`; restore a provider and rerun. Failure
  after possible writes: `ERROR`; rerun, and the next agent rereads and
  completes them. A surviving child can hold the task lock. Wait for it before
  retrying, even if the run still says RUNNING and no receipt survived.
- A native agent holds no lock, so a plain rerun is refused while its answer is
  pending: submit it with `--result FILE` while the task's checkout is at the
  dispatch head or recorded commit, or, if the agent never started or stopped,
  run the handoff's `managed_retry`. If the checkout moved, verify the tasks and
  reconcile.
- To close a pending run yourself, await the agent, check tasks and journals and run
  `workflow sync TASK --reconcile FILE` with checked writes, resolved and
  remaining issues and one outcome line;
  `REQUIRED` also allows another run after checking partial writes. It records
  locally. Do not rerun an agent only to fix a report's format. A damaged record
  is reported and needs `--reconcile`.
- An unresolved record without a tracker binding cannot be reconciled here.
  Stop or await its agent and verify writes and comments on the original
  tracker. Only then archive the named file privately outside `plan-sync`.

A rejected report is kept with its diagnostic, and the stored status governs
even if the report claims success. Inspect reuses saved delivery. Missing,
expired or changed pages can produce `report_delivery_error` without losing
status or the original. A managed recovery can send the new report to a scout.
It gets the full delivery budget. `original_report_omitted` means both reports
would not fit together and the earlier one remains private.

## Landing

`workflow.merge_mode` chooses how the parent reaches the base. With a managed
worktree `finish`, `pr` and `land` find it from anywhere; `land` can also use a
unique user checkout holding the task branch for `inspect` or `merge`. These
commands and `sync` accept provider ID aliases and report `resolved_from` and
`canonical_id`.

```bash
agent-box workflow land PARENT inspect    # refs and blockers
agent-box workflow land PARENT merge      # retry after resolving a failure
agent-box workflow land PARENT cleanup    # retry cleanup
```

**GitHub** (default). `ab-pr` opens one PR for the parent, found later by head
and base. `pr` checks merged history before pushing. Retry after partial
publication. `ab-land` handles CI, comments and threads, gets acceptance for the
current head and merges with `--match-head-commit`; `--method` picks squash
(default), merge or rebase. A queued merge is not Done. Branch protection is
never bypassed. With a GitHub Projects tracker `pr` turns closing keywords into
`Refs` in new bodies (`body_rewrites`); an existing body needs the owner's edit.
With GitHub integration and `auto_push`, finishing a subtask requires publishing
the parent before Done. If that fails keep both branches, fix publication and
rerun `finish`. A current human APPROVED on this head can satisfy ordinary
review if `land … merge` records it before merging. App approvals and reactions
never count. With Final review, the validated merge base must also match.

**Local.** `land PARENT merge` fast-forwards the local base to the accepted head
(`--method merge` only warns; squash and rebase are unavailable), pushes exactly
that commit to the base when `auto_push` is on, then marks Done. Unrelated
untracked files stay. Tracked edits or obstructing files can prevent updating a
separate base checkout. With `auto_push`, publication alone can land the head
and report the lag. If the local base diverged after acceptance, origin must
still point to the reviewed fork or already contain the head, even if inspect
reports local divergence. Without publication, resolve local blockers first.
Finish any rebase or bisect in the target checkout.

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

After a default or tip change, verify origin, fetch, reconcile and inspect
again. Use `git remote set-head origin --auto` only with matching fetch and push
destinations. After interrupted publication or Done, keep the branch, check
the refs and tracker, fix the cause and repeat the command. It skips completed
integration and publication, never force-repairs a remote and reports tracking
issues separately in `publication.tracking`. Tracking requires one matching
fetch mapping and an unchanged ref. Without acceptance for the head (a new clone, another
machine) validate and review again, or approve. If the base already contains the
work, only a review of the complete implementation or your approval completes it
(an empty diff is never a PASS).

**Task branch backups.** With `auto_push`, validation attempts to back up the
exact head before testing while task and parent are open. Subtask finish backs
up the parent unless publication is required above. Backup is skipped without
origin. Check `backup` and warnings after transport failures or timeouts. Work
continues, and a live branch with another name for the task, a strictly ahead or
unfamiliar head is preserved. A rebased branch may replace its earlier tip
proven by the reflog, with an exact lease. A push can start CI.

**Managed checkout cleanup** follows finish and landing when the branch is
integrated and the checkout clean and idle; Git worktree locks, work locks,
scout slots, open sessions, hidden changes and a running sync can protect it (a
box sees only its own processes, not a host terminal). It may delete ignored
tool caches and dependencies (`__pycache__`, `.pytest_cache`, `node_modules`,
`.venv`, …), ignored files identical to the main checkout's, and paths matching
`workflow.cleanup_ignored_paths` (use a trailing `*` for a nested repository;
never for local data). This list and the branch cleanup settings are read from
the main checkout’s configuration or, if none exists, the task’s. Hidden or
invalid configuration preserves the checkout. Other ignored files keep it. Up to
ten are listed with the exact `git worktree remove --force` command to run after
saving them. Leave the checkout and retry with `land PARENT cleanup`, or
`finish TASK` for a subtask.

**Branch cleanup** (`workflow.cleanup_local_branches`,
`workflow.cleanup_remote_branches`, off) deletes integrated branches: the parent and Done
descendants in the live task tree after landing, a subtask at finish. Local
and remote deletion are independent. Checked-out, ambiguous, symbolic, moved
and base refs stay. Each deletion needs integration proof. A finished subtask's
remote head must be in the published parent or base. Tracking cleanup needs a
matching fetch mapping and proof even if the remote branch is gone.
Check `cleanup`, including `descendants_error` and `remote.tracking`, for
skips and failures. They never undo integration or Done. If origin's path is
unreachable in a box, repeat cleanup on the host.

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
| `workflow.worker.models`, `worker.tiers.N`, `scout.models` | empty | Candidates |
| `workflow.worker.delegate`, `scout.delegate` | on | Off: the coordinator does it, models stay saved |
| `workflow.scout.limit` | 3 | Parallel scouts |
| `workflow.review.policy` | `auto` | `off`, `auto`, `always` |
| `workflow.review.models`, `review.tiers.N` | empty | Reviewer candidates |
| `workflow.review.max_files`, `max_lines` | 5, 200 | Auto thresholds (inclusive) |
| `workflow.review.sensitive_paths`, `ignored_paths` | defaults, `[]` | Globs that always trigger or never count (`*` crosses `/`) |
| `workflow.review.label` | `ab:review` | Task label that forces review under `auto` |
| `workflow.review.max_rounds` | 3 | Verdicts per task |
| `workflow.review.incremental`, `dismiss` | `off` | Delta up to LOW, MEDIUM, HIGH or CRITICAL. Dismiss up to LOW or MEDIUM |
| `workflow.review.final_review`, `final_reviewer` | off, empty | [Final reviewer](#final-reviewer) (global) |
| `workflow.review.other_vendor_first` | off | Prefer another vendor's reviewers |
| `workflow.review.github_provider` | `auto` | `auto`, `local`, `codex`, `claude` |
| `workflow.review.github_model`, `github_effort` | empty | Expected Claude Action values |
| `workflow.review.wait_seconds` | 3600 | Wait for a cloud reviewer |

`enabled`, `delegation_grant`, `reserve_percent`, `balance`, `text_max_bytes`,
`text_retention_days`, `review.final_review` and `review.final_reviewer` are
global. The rest can be set in `.agent-box.json`. Use `--review`, `--rounds`,
`--merge`, `--[no-]tiers` and `--[no-]push` for one
[session](../usage.md#session-options).

## Text delivery

Native handoffs use a short `message` naming
pages; `workflow delegate ... --native` prepares the same full requirements,
brief, repository guidance and role behavior as managed runs. Read one page per
call through `END OF TEXT`, following each page's next sibling; never combine
pages, infer completeness or reopen an unbounded original, and report a missing,
changed or truncated page. Pages hold at most 4,096 bytes of text (1,800 by
default on MiniMax) plus up to 2,048 bytes of metadata. `--page-bytes`
accepts 256–4,096. Managed assignments go directly to the CLI.

```bash
agent-box text write < input.txt          # UTF-8 stdin; prints ID and first page
agent-box text locate ID                  # checked location, no content
agent-box text write --page-bytes 1024 < input.txt
agent-box workflow delegate TASK --role scout --brief brief.md --output reference
agent-box workflow sync TASK --output reference
```

Texts stay in shared workflow state after the session. Read pages with your
file tool. `text locate` verifies integrity, expiry and the current size limit.
In a box without that mount, stop and relaunch with tracker or workflow enabled.

**Answers.** `--output reference` on delegate and sync keeps up to a page
inline. Read larger answers via `response_text` (delegate) or `report_text`
(sync). Managed review automatically pages large answers under protection.
`result_path` is the original receipt. For native Claude Code and Codex workers
and scouts pass the unchanged reply on stdin to `result_command` from the
launching checkout; for a MiniMax scout pass the whole `task_call` unchanged to
one foreground `task`, then run `result_command` without stdin from the same
session and directory. For native review or sync save the unchanged reply
outside the tree and run `result_command` with that file. Name the actual
review provider and model, plus effort for a configured reviewer.

If delivering a delegate answer fails, the printed command
reads the archive (up to 20 per checkout for seven days). Never rerun the
delegate for delivery. New local Codex launches prune even retired checkout
archives and retry busy ones later. A successful managed worker or plain scout
can return its answer with stream or tool `warnings`, even after a late timeout.
Inspect the edits. On failure look for private redacted text in
`last_answer_path`. Review, sync and summary evidence checks stay strict.

**Limits.** `workflow.text_max_bytes` covers a whole assignment, ordinary
text or managed report delivery. Pages and fallbacks share that budget.
Required text stays exact. Root `AGENTS.md` and `CLAUDE.md` imports count once
(up to four hops, excluding code examples). Keep imports inside the checkout,
outside Git metadata, private inputs and workflow storage, with no symlinks or
hard links. A local review's required reading (related
descriptions, instructions, validation, previous findings) has its own fixed
262,144-byte limit. If previous findings put it over, workflow retries
preparation as a whole round. If that also exceeds it, no round opens. You
choose how to shrink the scope. Missing validation at launch is a limitation
and alone never requires INCONCLUSIVE. Keep diffs out of briefs. Reviewers get commit
boundaries, a change summary and hashed evidence with a page index
(`navigation.entry`), each page at most 8,192 bytes, 150 lines and 1,000 bytes
per line. These limits cover individual pages only. A local review refuses
known private integration paths even in deletions and either side of a rename.

**Summaries.** A configured scout (`--scout` pin first) can summarize oversized
notes and managed reports once, including during native preparation or managed
recovery. Only that scout reads the temporary source pages (up to 4 MiB), in
order. Assignment and summary must fit the normal limit. Invalid summaries or
provider failure stop delivery. Check claims against the retained original.
Its verdict, findings and outcome govern.

Without a scout, shorten your notes yourself. Oversized managed reports arrive
in full as pages in either output mode, up to 4 MiB. Native answers bypass the
summary limit. A verified MiniMax scout reply is paged in full (4 MiB transcript
limit). Keep the returned page and archive paths. GitHub review has a separate
comment limit and receives no local evidence paths. On
`TEXT_LIMIT_EXCEEDED` or `TEXT_SUMMARY_FAILED` for your brief, cut at least the
reported bytes; if the required text alone exceeds the limit, a shorter brief
cannot help. Never truncate requirements or split a delivery; only you raise the
limit. A text's expiry is fixed when it is written (`text_retention_days`); reading
never prunes. Writes and coordinator preparation remove expired owned texts.
An issued path can stay readable until cleanup even if you lower the limit.
`text write` keeps exact UTF-8 input without consulting a model and stops at
the limit plus one byte, so a reported size may be a lower bound. These are
delivery limits, independent of repeated reads, session tokens and cost.

## Engineering guidance

The coordinator reads `agent-box workflow behavior --role coordinator` before
advice, planning, implementation or a review round; delegates get their role's
text in the assignment (`--role worker|reviewer|scout|sync` prints it).
For existing work, recommendations start with `tracker get REFERENCE --context`.
Before review the coordinator checks likely regressions at the entry point,
records evidence and limits, and checks fixes on neighboring paths too.

In local merge mode, a host launch on the bound base checks tracked
`AGENTS.md`. It commits just a needed managed block update, preserving other
edits and staged changes. Publication needs `auto_push` and origin's live
base at the old tip. With HEAD already current, a stale intact working block
can be repaired without changing the index. Check `startup_guidance` for
commits, repairs and deferrals. Resolve staged edits, damaged markers or
symlinks and relaunch. If the installed block predates the project's current
block, update agent-box. Help, diagnostics, shells and running sessions skip
refresh. In GitHub mode `workflow begin` can put guidance first on a new parent
branch. On deferral it warns and keeps the original starting point.

`tracker setup --apply` writes guidance explicitly and tries to commit setup
files locally in local mode. Retry after concurrent edits. Check
`commit_deferred` and commit files listed under `commit_on_branch`.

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

Pause needs a clean checkout and existing local branches. It verifies the heads,
keeps lifecycle, assignment and dependencies, journals the reason and condition
and keeps the task branch (and a subtask's parent branch). An ordinary checkout
returns to the default base (rerun from the base to finish a partial pause;
release a worktree that occupies the base first); a managed one stays. It
follows `auto_push`;
`--push` requires a verified remote copy, `--no-push` keeps it local; a failed
automatic backup reports `local-only` with a warning. After a failure check Git
and the journal before retrying.

A work lock blocks pause. Also check warnings about workers that may leave
uncommitted edits in related checkouts. A managed Codex worker normally exits within
seconds after its launcher dies; then inspect the files and resume.

Pause and resume require unambiguous branches and sole ownership of task and
parent. `resume` checks live origin, even in a new clone. It can recover a
remote branch or recognize a pre-rebase tip in the local branch's reflog.
A stale tracking ref alone, unknown divergence or an ahead remote blocks it.
With worktrees enabled and the branch free, `--worktree` isolates untracked
files or recreates a checkout on the host. Agents ask before resuming
a task you deferred. Then read the journal, run
`inspect`, handle plan sync and repeat any validation or review it asks for.

## When something goes wrong

Inspect the saved state before retrying. Worker answers are archived, but
only the coordinator decides which edits to keep.

- **A worker failed or was interrupted:** check the working tree, keep or revert
  its changes and delegate again with the current state in the brief.
- **A task or branch is held:** wait for the named operation and any managed child
  that outlived its launcher; leave the lock file. Then check Git and the tracker.
- **A review command disappeared.** [Check the round](#keeping-a-managed-review-running)
  before starting another review.
- **A landing command stopped halfway.** Rerun `finish`, `pr`, `land merge` or
  `land cleanup` to continue from what already happened.
- **Review stopped** (two failed rounds with invalid answers since the last
  verdict, or verdict budget used): decide, then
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
