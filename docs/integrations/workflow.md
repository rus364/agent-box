# Task workflow

The workflow turns tracked tasks into reviewed, merged work. Your Claude Code,
Codex CLI, MiniMax Code, Antigravity CLI or Freehand session coordinates the
work using the `ab-*` skills shipped with agent-box. It clarifies the task, plans and implements the work
on a task branch, runs validation, obtains an independent review and lands
the changes. The [tracker](tracker.md) records the task lifecycle. Git and
GitHub hold the code and branches.

How the guarantees below are implemented is recorded in the
[workflow design notes](../design/workflow.md).

## Enabling it

1. Set up a [tracker connection](tracker.md) in `agent-box config`.
2. Enable **Workflow** in `agent-box config`. Saving installs the skills and
   native agent profiles. After upgrading through uv/pipx, the next host launch
   refreshes them automatically; `config apply` can explicitly retry application.
   The default GitHub merge mode also needs GitHub access for the session
   (**Credentials → GitHub**, token or configuration, see
   [Git and GitHub](git.md)) to push branches and open pull requests; the
   tracker's own GitHub token does not cover it. Local merge mode needs only
   working Git transport.
3. Ask the agent “set up agent-box here” to bind the repository and install
   workflow instructions. See [project setup](../configuration.md#set-up-a-project-with-an-agent).
4. Configure model lists for the roles you want to delegate (optional, see
   [models and routing](#models-and-routing)). MiniMax, Antigravity and Freehand
   coordinators need a configured managed reviewer for local review.

| Skill | Use it to |
| --- | --- |
| `ab-setup` | Configure a project and bind it to its tracker when enabled |
| `ab-adopt`, `ab-normalize` | Bring existing tasks in line with the workflow |
| `ab-interview` | Resolve open decisions and write implementation-ready acceptance |
| `ab-plan` | Turn a deliverable into a checklist or a parent with subtasks |
| `ab-work` | Implement tasks: branch, delegate, validate, review, finish |
| `ab-review` | Get an independent review of a task or the whole parent |
| `ab-sync` | Run [plan sync](#plan-sync) to keep task descriptions current |
| `ab-pr`, `ab-land` | Open the parent's pull request and land it |
| `ab-tracker` | Read and maintain tasks (installed with the tracker alone) |

You drive it in plain language: "interview #14", "plan it", "take the next
task". The skills call `agent-box tracker` and `agent-box workflow` for every
step that has to be checked.

### Git worktrees

Enable **Workflow → Git worktrees** to allow isolated task checkouts. It is
off by default. A project can override it with `workflow.worktrees`.
Use `agent-box workflow begin TASK --worktree` or
`agent-box workflow resume TASK --worktree` from any checkout in the Git
family or one of its subdirectories. Plain `begin` uses the current checkout.
With worktrees enabled, it defaults to `--worktree` when the current checkout
is another task's managed worktree or has uncommitted tracked changes. A detached or rebranched managed checkout stays reserved.
If a child's parent branch is checked out elsewhere, plain `begin` starts the
child from the parent ref and switches directly to the child branch.
In an ordinary checkout Git carries unrelated untracked files across the
switch. Files Git would overwrite still block it, and so do tracked changes
when worktrees are off.

Run `validate`, `approve`, `review` (including `--result`), `review-result`,
`review-budget`, `sync`, `delegate`, `finish`, `pr` and `land` from any checkout
in the family.
They use the requested task's managed checkout and report its path when they
route there. Native handoffs name it as well. Without a managed checkout,
`validate`, `review` and `review-result TASK --reconcile` also find a unique
user checkout on the task branch.
Check out that branch before validating or starting a review if no checkout
holds it. Use the path from `workflow inspect TASK` for direct edits and Git
commands. Inspect reports the shared
review budget from any checkout. Run it in the task checkout to check
acceptance against its current branch and working tree. Scoped file tools show
only the assigned checkout and give a path hint for another worktree's files.
A plain `review-result TASK` can read the family receipt even if the task
directory is missing. Restore the task checkout before using `--reconcile`.
Use [ab-work step 2](../../agent_box/skills/ab-work/SKILL.md#ab-work) to route
implementation, review fixes and merge conflicts.

The workflow creates or reuses `<main checkout>/.agent-box/worktrees/<task id>-<slug>`.
The main checkout is the first worktree listed by Git. A managed worktree is
registered under that directory with the task's `ab/<id>-` branch checked
out. During a detached HEAD, such as a conflicted rebase or bisect, commands
use the task ID in the registered directory name. Inspect reports the ongoing
Git operation. Finish it and restore the task branch before validating. If
the directory name and branch name claim different tasks, reconcile them
before retrying. A matching branch in a user-owned worktree stays in place. If the parent branch is already in a user checkout, starting a
subtask provisions a managed worktree for the subtask alone. The workflow
creates a self-ignoring `.agent-box/.gitignore` containing `*` and preserves
the user's Git ignore files. When moving ongoing work, first free the task's
branch in its previous checkout and preserve any local changes there. Begin or
resume with `--worktree` continues with the task's validation, review history,
review limits and branch provenance shared across the Git family. Acceptance
still requires the recorded head and base. Earlier checkout-keyed records
remain on disk. Tasks in flight at upgrade need fresh validation and review
evidence.
Routed commands read the task checkout's tracker binding and project settings,
with the session's launch options. If a managed checkout lacks
`.agent-box.json`, they read the main checkout's file. Subtask finish and local
land need access to the integration target's checkout to fast-forward it in
place.

A box opened from a linked worktree, including a task worktree, also mounts the
repository's common Git directory, writable like the project. A managed task
worktree without its own `.agent-box.json` also mounts the main checkout's file
read-only. If a requested mount already covers either path, it keeps its own
access mode. `agent-box config set --project` starts from the inherited settings
and writes the worktree's own `.agent-box.json`. Podman pins the individually
mounted file's inode, so after an atomic replacement on the host, run
`agent-box stop` and relaunch to read the new version.

Creating task worktrees and updating a branch checked out in the main checkout
need separate access to that checkout's working files.

Git in a box does not prune worktrees during automatic maintenance, because it
cannot see the other checkouts. A `gc.worktreePruneExpire` set in the repository
itself still applies, as does a Git configuration you pass instead of the box's
own with `--env GIT_CONFIG_GLOBAL=…`. An explicit `git worktree prune` there
would also unregister them; run it on the host.

For settings and branches of the main checkout, use a host session or mount the
whole checkout with `--mount /path/to/main`.

Turning off **Git worktrees** stops creating or recreating task worktrees. Existing managed
checkouts still support pause, resume, finish and landing. The `worktrees`
field in `workflow inspect TASK` lists the family's managed checkouts with
their branch, path, status and work lock. When held, the lock reports the
task when known, the operation, launcher PID, start time and managed child
PID when available.
If a checkout was moved by hand, verify its location and reconnect it with
`git worktree repair PATH`. If the directory is gone and Git still registers
the managed checkout, run `agent-box workflow resume TASK` on the host.
It recreates the checkout from the verified task branch when the retained
Git index has no staged changes. Explicit `resume --worktree` and
`begin --resume --worktree` use the same recovery checks. If staged work
remains and you want to discard it, run `git worktree remove --force -- OLD_PATH`,
then `agent-box workflow resume TASK --worktree`; without its registration a plain
resume no longer recognizes the managed checkout. A Git worktree lock requires inspection before recovery.

### Pausing a task in a worktree

Commit intended task work in the task checkout and preserve unrelated edits.
Run `agent-box workflow pause TASK --reason TEXT --resume-when TEXT` from
any checkout in the family for a managed task. Pause keeps the worktree on
its branch and leaves other checkouts alone. In a regular checkout it
switches the clean checkout to the base. Lifecycle, assignment and
dependencies stay as they were. Pass `--push` to publish and verify the
checkpoint or `--no-push` to preserve it locally.

A work lock in the task checkout blocks pause.
A worker in a related checkout can leave uncommitted edits outside the
checkpoint. Check any warnings and wait for the worker to finish.
A managed Codex worker normally exits within seconds after its launcher dies.
Once the lock clears, inspect the files and branches, then run
`agent-box workflow resume TASK`. It reuses the managed checkout or recreates a
missing one from verified work; use `--worktree` to request a new managed
checkout for a task without one. After a failed pause, check Git and the
journal before retrying because publication or the comment may already have
succeeded.

## How work flows

A **parent task** is a deliverable; its **subtasks** are steps small enough to
implement and test in one go. Small work stays one task with a checklist.

1. **Interview** settles open decisions with you and records them in the task.
2. **Plan** creates subtasks with acceptance criteria and dependencies and
   moves them to Ready.
3. **Work** claims the parent and creates its branch `ab/<id>-…` from origin's
   default branch, then takes subtasks one at a time, or
   [in parallel](#git-worktrees) with worktrees enabled, each on a branch
   from the parent. For each subtask the coordinator implements or delegates,
   commits, starts validation and any required review together, then finishes
   the subtask. Finish integrates it into the parent branch and marks it Done.
4. **Parent review.** When all subtasks are Done, the complete parent diff is
   validated and reviewed, and `finish` moves the parent to In review.
5. **Landing** merges the parent into the base, by a local fast-forward or a
   GitHub pull request, and marks it Done.

With `workflow.worktrees` enabled, the coordinator works on unblocked siblings
and independent parents in parallel by default, within the work you requested.
It starts each with `workflow begin TASK --worktree`, keeps up to
`workflow.parallel_tasks` in progress and runs one implementation worker at a
time in each checkout. The limit is advice: starting more tasks is never
refused, and you can ask for more. A task waiting for its own subtasks does not count.
Set it to 1 to work on one task at a time.
While a task waits for validation, review or a worker, the coordinator
continues or starts another.

Who implements parallel tasks depends on the worker settings:

| `workflow.worker.delegate` | Worker models | Parallel tasks |
|---|---|---|
| on | configured | Workers implement each task |
| off | configured | The coordinator implements one task and workers take the others |
| any | none | The coordinator implements them all |

With delegation off, inspect keeps `mode: self` and shows the worker route
under `execution.worker.parallel`. That route needs worktrees on, a limit above 1 and
models for the task, from its enabled tier or the worker list. Otherwise it is
absent and `workflow delegate` refuses. Worker and scout routes come
from the task checkout's own settings; `mode: unavailable` names a problem that
keeps them from being read, such as a missing checkout. The coordinator chooses which task to keep;
`self` tasks without the route wait for it.
`begin` and inspecting a task without a parent repeat this advice under `parallel`.
Inspecting a parent and finishing a subtask report `parallel`: the limit and,
within that task tree, subtasks in progress and subtasks that can start now.
Ready subtasks that already have a branch are listed as `can_resume`;
inspect them before continuing that work.
The limit itself covers all the coordinator's tasks. Treat path overlap as an
optional warning. Integrations into the same branch share a target lock.
A conflict stays in its task worktree, so tasks with other targets can continue
through integration.

Use focused tests while fixing. After committing, start `workflow validate`
and any required local `workflow review` together on the same committed head,
both in the background when the CLI supports it. `workflow validate` is the
one full project run per head. Reuse it across review rounds on that scope.
Finish, approval and landing still require successful validation of the exact
head and base.

With a [cloud reviewer](#cloud-review-in-the-pull-request) the parent's review
happens in its pull request, so the order is validate → `finish` → `pr` →
`review` → `land merge`.

The commands behind those steps:

```bash
agent-box workflow inspect TASK          # branch, acceptance, budget and the next step
agent-box workflow begin TASK            # claim and create or resume the branch
agent-box workflow delegate TASK --role worker --brief brief.md
agent-box workflow validate TASK -- python3 tests/run_suite.py
agent-box workflow review TASK           # local review can run alongside validation
agent-box workflow finish TASK           # subtask: integrate and mark Done; parent: In review
agent-box workflow pr TASK --title T --body-file pr.md   # GitHub mode: open the parent's pull request
agent-box workflow land TASK merge       # land the parent and mark it Done
```

`workflow inspect` accepts the same references as `tracker get` and always
derives `next_step` from the current head's evidence. When validation and a
required local review are both outstanding, it names both commands. A saved
answer awaiting application takes precedence over a new round. Reconcile it
with the command shown. An unanswered round for an earlier scope is
`outdated`. After NEEDS_WORK or INCONCLUSIVE, fix or answer the findings
before deliberately requesting another review. With review disabled, an
integrated head that still needs acceptance calls for explicit user approval
after validation. Inspect is read-only and works before `begin`, on another
branch or with uncommitted files.

`base` is the default branch. `integration_target` is the branch that will
receive the work. Inspect previews a new branch in `branch_start` with its
`branch`, `from_branch` and `commit`. It also shows `parent_branch_start` when
begin will create the parent. Begin reports actual starts. For an existing
branch, including one adopted from an origin tracking ref, `branch_start` is
null and `task_branch_head` gives its commit. These observations use the
checkout's local and tracking refs. For a subtask, inspect, begin and resume
report known parent drift from the default base in `parent_base_change`,
including conflicting paths when available. The preview uses the fetched
default tip when it is ahead of or diverged from the local default. In local
mode, conflicts with the local default are reported first. The subtask’s
integration target and acceptance checks use its parent branch.

Inspect a parent with open subtasks to see which to finish first. To start
a new child while its parent is In review, check ownership and use
`agent-box workflow begin CHILD --resume` to reopen the parent.

`workflow begin TASK` starts a Backlog or Ready task and says when it came
from Backlog. Agents ask you before starting a task you deferred. It also
continues a task that is In progress and assigned only to you, with a warning
that another session may still be working on it. An active command on the task
or uncommitted edits in its checkout stop it. A task In review needs
`--resume`.

If a task's recorded root differs from its tracker root and its branch lacks
the selected parent's tip, both resume commands stop before claiming or switching.
Inspect reports the reason in `resume_blocker` and still shows the diff when available.
If the parent already contains the task head, check whether the desired work is
included. If it is, keep the task branch and run `workflow finish TASK` to check
its original acceptance and follow any recovery instructions. If the branch was
empty or work must continue, preserve any existing work and start from the selected
parent. If the branches have diverged, preserve the old branch under a backup name
outside `ab/` and replay only the intended task commits onto the selected parent.
With unknown history, the commands report the two
heads so you can check the tracker relationship and diff.

**Acceptance belongs to the code.** Validation, review and your explicit
approval name the head and base commits. A new scope needs fresh validation.
Inspect checks whether [review can carry over](#base-moves-and-fixes).
Editing the task description changes no code evidence. Put every
decision that matters into the task description, because that is what the
reviewer reads — never comments or conversation.

Start validation in a clean checkout. A rerun withdraws the previous
successful check for that scope until the rerun passes. An exit code of zero records success
if tracked files, the task head and the base fingerprint stay unchanged.
Validation lists up to ten untracked outputs in a warning. Inspect and move
or remove those outputs before the next clean-tree check.

Workflow Git operations and validation commands ignore local `git replace`
overrides and `info/grafts`. The review patch, source reads and ancestry checks use the
original objects. A checkout matching only a replacement tree must be
reconciled with the original commit before validation.

## Roles

| Role | Does | Never |
| --- | --- | --- |
| Coordinator | Your session: owns requirements, lifecycle, branches, commits, pushes and GitHub | Reviews its own work |
| Worker | Changes project files from a brief and answers in Markdown | Commits, switches branches, writes the tracker or GitHub |
| Scout | Answers one research question with facts, sources and uncertainty | Changes anything |
| [Sync](#plan-sync) | Updates task descriptions and journal comments after decisions and merges | Changes project files, Git, lifecycle or dependencies |
| Reviewer | Reads the task and diff in fresh context and returns a verdict with findings | Changes anything |

The native profiles `ab-worker`, `ab-scout`, `ab-reviewer` and `ab-sync`
(Codex only for sync) pin the first eligible saved candidate for their CLI and
role. A managed-only entry can still run first. Codex can also use
`ab-worker-unpinned` or `ab-scout-unpinned` when the selected model or effort
differs. Follow the [launch handoff](#models-and-routing) for the profile
and any required spawn arguments.

Before replacing or retiring native profile files and their ownership
markers, agent-box checks for open writers with a Linux read lease.
Readers can stay open. New permanent profiles use exclusive creation.
If the mount lacks atomic exchange, an update can briefly leave a role
unavailable. An editor saving during that interval keeps the live name.
Temporary MiniMax profiles need lease support for automatic cleanup,
including when a session reuses a profile left by a crash.
The host and workspace share each Claude and Codex profile directory.
If another apply is using it, a file changed or a writer is still open,
let the writer finish and retry `agent-box config apply`.
An automatic refresh warns about blocked roles
and retries at the next launch. Managed roles remain available.
If native profile cleanup fails during uninstall, agent-box reports the
profile, removes independent rendered credentials and defers any requested
purge. Resolve the conflict and repeat the uninstall command.
Move reported roles and recovery files outside agent-box state before
retrying `--purge`. An editor save can outlive both the original directory
name and the marker. Purge therefore stops at `agent.md`, `ab-*.md`,
`ab-*.toml` or their `.agent-box` markers even in a renamed directory.
Rendered kubeconfig and YC credential copies can use those names and
are still removed.
Close editors first. A save during removal can stop the command after
other files or local volumes have already been deleted.
Where leases are unavailable, updates and removal of Claude and Codex
profiles keep displaced files under the reported private `.saved` names.
Close editors and inspect those files before deleting them. MiniMax uses
managed scouts on such mounts. A second concurrent save
can leave a recovery copy in the reported `.agent-box-retire-*` or
`.agent-box-edit-*` directory. Inspect both copies before retrying.
After a MiniMax observer exits, select the same account and run
`agent-box config check mcode` to locate surviving recovery directories
and moved-scout notes under `.agent-box-scout-recovery`. Inspect the
reported path manually, restore or move the surviving files, remove the
note, and run `agent-box config apply` on the same account.

Write the agent's brief in English outside the working tree. Keep it compact
and include the goal, scope, relevant paths, decisions and limitations. Every
assignment gets a fresh agent with no conversation history. The coordinator
checks the answer against the code and commits only what it accepts.

Run the printed worker command with your brief path. Without `--write-path`,
every candidate stays in the configured order and rotation. Codex, Claude
Code, MiniMax and Antigravity workers run with ordinary file and command tools
in the task checkout (Codex and Claude Code can still run natively). Freehand
has only `bash` behind its `pre_bash` gate and receipt-checked `scope` MCP
server, so without `--write-path` it runs with scoped file tools for the whole
checkout while other candidates in the same list keep their ordinary tools.
Pass `--write-path PATH` only to restrict a worker to specific files or
subtrees. Supply one grant per writable file or subtree relative to the
checkout. For example, `--write-path docs --write-path README.md` permits
documentation edits when `docs` is a directory. End a new directory with `/`,
for example `--write-path docs/`. Other new paths and existing files grant
only the exact file, even after a move or deletion. Use `--write-path .` only
for project-wide scoped work. Explicit write paths select managed execution
even with `--native`. Every candidate and fallback uses the same scoped file
tools, with command execution disabled.

Within the write grants, prefer `edit_file(entry, old, new)` for small
changes to an existing UTF-8 file. The non-empty `old` string must match
exactly once, including line endings. If it is missing, reread the file.
For multiple matches, include surrounding context. Either mistake leaves
the file unchanged. An empty `new` deletes the matched fragment. Edits
preserve the rest of the file and its permissions. Like `inspect_path`,
`edit_file` refuses files with multiple hard links.

Use `save_file(entry, text)` to create a file or replace its full contents.
Empty text can create an empty file but cannot clear a non-empty one.
Use `remove_file(entry)` for removal or `move_file(entry, destination)`
to move a file to an unused path. Both paths need write permission.

For scoped source reads, pass a limit of 1 through 2000 lines to
`inspect_path`. Use the returned start line and character offset to continue.
Any role can correct a mistyped path, invalid page or malformed history
request in the same run. The reader returns a hint without recording a tool
issue or granting reading credit. Relative paths such as `docs/../README.md`
are simplified before checking the assignment, private paths and write grants.
A refused read of an unassigned or private path returns only a hint. It
earns no reading credit. The completed answer includes the refusal under
`tool_diagnostics` without exposing the private path. A complete answer can
also include `provider_tool_issues` when the CLI refused a call before dispatch.
Unauthorized tools, refused or uncertain file writes and failed integrity
checks still prevent acceptance. Worker failures include bounded tool names
and refusal codes under `tool_diagnostics` when available. Check the working
tree and reconcile any effects before retrying.

Managed workers and `workflow validate` share `workflow.timeout_seconds`
(default `3600` seconds, 60 minutes; allowed range 30–86400), configured under
**Workflow → Delegation** in `agent-box config`. Every managed worker
assignment states the run limit and asks for a final report listing finished
work, remaining work and checks not run. Native workers have no agent-box time
limit and receive no limit line. Every managed worker receives one wrap-up
notice 10 minutes before the limit (or one sixth of the limit when shorter),
telling it to stop starting new work, leave edited files consistent and
return its final report. Notices arrive only between tool calls or model
invocations, so a long command or reasoning step delays delivery. If a CLI
update breaks one of these ways, the run continues without the notice:

- **Codex:** a `PostToolUse` command hook trusted by its SHA-256 hash only (user hooks stay untrusted).
- **Claude Code:** a second user message on `--input-format stream-json --output-format stream-json --verbose` (stdin closes after `result`).
- **MiniMax Code:** a `PostToolUse` command hook in the private profile's `hooks.json`.
- **Antigravity:** a `PreInvocation` command hook in the private profile's `config/hooks.json` emitting an ephemeral message.
- **Freehand (and any other scoped worker without a hook):** the notice appended once to the next scoped tool result.

When a managed worker hits the limit, agent-box stops its process group, keeps any
file changes in the checkout, and returns a timeout error naming the elapsed
limit, `workflow.timeout_seconds` and `agent-box config > Workflow > Delegation`.
Continue from a partial report, or after reconciling kept edits from a timeout,
with a fresh follow-up assignment.

Use one coordinator per checkout. Use separate worktrees for parallel
coordinators ([#159](https://github.com/rus364/agent-box/issues/159)).
The checkout's `work` lock serializes managed workers, validation,
begin, pause, resume, finish, landing and approval. Native worker handoff
checks lock availability at issuance. Native workers inherit the coordinator's
workspace and credentials, so the coordinator must serialize their work
through completion, including its own edits and Git commands. Locks apply
to sessions sharing the resolved checkout and underlying `WORKFLOW_STATE`
(selected by `AGENT_BOX_WORKFLOW_STATE`). Assigned Antigravity and Freehand
roles always run managed.

Scoped reviewer and sync project reads use the commit recorded for the
assignment. Review evidence pages retain their hash checks. Native agents
and non-scoped managed CLIs can read the live checkout. Use the hash-bound
review evidence and the recorded commit for authoritative source. Scouts
can read a moving checkout alongside workers. The coordinator verifies
their advisory findings. Review uses separate round and result locks.
Validation and review serialize updates to the task's evidence so either can
finish first. [Plan sync](#plan-sync) uses the repository family's task lock.

## Models and routing

Each role has its own ordered **candidate list** under **Workflow** in
`agent-box config`: `workflow.worker`, `workflow.scout`, `workflow.sync` and
`workflow.review`, each with `models`. A candidate names the CLI (`codex`,
`claude`, `mcode`, `agy` or `freehand`), the model, an effort, a speed and optionally an
[external API provider](external-providers.md#workflow). The lists start
empty.

MiniMax uses [managed roles](minimax.md#managed-workflow-roles) and can run
a [native read-only scout](minimax.md#native-scout) in eligible sessions.
For example, pin a built-in scout with `--scout mcode:minimax/MiniMax-M4:high`
or use `--reviewer mcode@lab:org/model:high` with an enabled external API.
MiniMax, Antigravity and Freehand coordinators need a configured managed reviewer.

- **With balancing off, the first available candidate runs**; the rest are fallbacks, used only
  when a CLI or model is unavailable, subscription usage reaches the reserve,
  or an allowed managed-run failure occurs. Every managed role tries the next
  candidate when its CLI shows the provider rejected the first request before
  the agent could act, for example on an expired login or an exhausted quota.
  Pre-existing edits allow a retry when the provider rejected the worker
  before work. After possible work, an unscoped worker can switch on
  unavailability, model unavailability or quota failure with a clean tree.
  With [Freehand](#managed-freehand-roles) in the effective list, every role
  needs evidence of unavailability or rejection before work to switch.
  Scoped workers and scouts also require this evidence, including scouts
  summarizing supplied pages. On lists without Freehand, reviewer fallback
  can also follow quota, timeout, unavailability or an invalid verdict,
  subject to scope and evidence checks.
  Stopping a managed run ends its provider group and stops fallback. An
  interrupted review is abandoned without charging either counter.
  On lists without Freehand, [Plan sync](#plan-sync) can switch after a
  verified read-only failure. Permission and evidence checks still apply to
  every candidate. CLI, reserve and version filtering preserve the effective
  list's retry rules. Managed candidates share the assigned scope across
  fallbacks. Workers retain the same write paths and exclusive worker lock.
  Reviewers retain the evidence directory and recorded head. Ambiguous
  effects stop the chain. Inspect the attempt's diagnostics and reconcile any
  changes before launching again.
- **Usage reserve.** Global `workflow.reserve_percent` accepts whole numbers from
  0 through 99 and defaults to 5. Skip a subscription candidate when any
  applicable shared or model-specific window has that percentage or less
  remaining and a future reset. Set 0 to skip only exhausted windows. The rule
  applies with or without task tiers; session pins and external API candidates
  bypass it. An all-excluded error names the list and reserve. Explicit
  `--native` also checks the configured opener, except a session pin; at the reserve it refuses before
  creating a handoff or starting a review or plan sync run and names the managed command
  to select a fallback. This check consumes no balancing turn. An empty reviewer
  list has no candidate to check.
- **Native handoff at launch.** The plain managed command (`workflow delegate`,
  `workflow review` or `workflow sync` without `--native` or `--managed`)
  selects after reserve filtering and any balancing. When
  the session's CLI can run the selected built-in candidate on a verified
  profile with inherited speed, it returns a
  `launch: native` [handoff](#text-delivery) with `profile`, `message` and
  `result_command`, plus `task_call` for a MiniMax scout. A reserve fallback
  can qualify even after inspection reported `managed`. Use the plain
  command as shown to keep that choice open. Claude Code Plan sync,
  undetected sessions and sessions launched through `ext` use managed execution.
  Inspection and launch check the installed profile against its ownership
  digest and current rendering, ignoring only the candidate's place in the
  list: a running session keeps the list it started with, so reordering must
  not disable its profiles. Without a verified profile the pick runs managed.

  For a Codex worker or scout, an exact pinned profile takes priority.
  Otherwise a non-default effort allows the matching unpinned profile.
  In fresh context, give the returned profile only the generated `message`.
  When `spawn_options` is present, pass both `model` and `reasoning_effort`
  explicitly. If the tool lacks either argument or the spawn fails before
  work starts, run the handoff's `managed_retry` as printed. Every native
  delegate supplies this command. It uses `--managed` to select again and
  preserves a one-launch `--model` choice. For review and Plan sync, follow
  their failure-budget and reconciliation rules.

  A project-specific Codex reviewer can also use the installed
  `ab-reviewer-project` profile when the shared profile pins a different
  choice or no shared profile exists for that list. Inspect lists possible
  pairs in `project_spawn_options`. The coordinator passes one
  `--project-native MODEL EFFORT` per pair the current Codex tool supports on
  that profile in fresh context. The native handoff supplies the selected
  `spawn_options` and a `managed_retry` for a failed spawn. A plain launch
  without a matching option can run the project pick as managed.
  This profile is installed with the other workflow profiles on configuration
  application or the first host launch after upgrading agent-box.
  Claude picks also run managed if `CLAUDE_CODE_EFFORT_LEVEL` or
  `CLAUDE_CODE_SUBAGENT_MODEL` is nonempty because either can override the profile.
  Safe mode hides custom profiles, so Claude picks also stay managed in
  `--safe-mode` sessions launched through agent-box, including print sessions.
  An empty project tier can use a matching saved role profile.
- **Vendor balancing.** Global `workflow.balance.mode` is `off` by default.
  Set it to `weighted` and set `workflow.balance.weights`, for example
  `{"claude": 3, "codex": 1}`, to spread launches in that proportion.
  Keys are `codex`, `claude`, `mcode`, `agy`, `freehand` or configured external API names.
  For weights and `--author`, prefix an external name matching a built-in CLI
  or `unknown` with `@`. For example, `codex@mcode` and `claude@mcode` share
  the vendor `@mcode`. Built-in MiniMax uses `mcode`.
  Values must be nonnegative whole numbers, with at least one positive weight in weighted
  mode. Smooth weighted round-robin chooses among usable vendors, then runs
  the winner's first usable model. All other usable models remain fallbacks in
  list order, including vendors with zero or missing weights. A sole eligible
  vendor opens without consuming a turn; with none, list order stands.
  Counters persist across processes and repositories per role and effective
  tier; changed eligible weights reset that rotation. Route reasons name the
  choice and weights. Inspection consumes no turn and reports `balanced: true`
  when weights can change the opener. For a detected CLI,
  `for_this_session: balanced` means candidate selection waits until launch.
  Run the command shown in `managed` without `--native`. Every configured
  worker candidate enters the rotation; with `--write-path`, every pick runs
  managed with the same scoped file tools.
- **The selected candidate decides between native and managed.** Other
  entries in the list do not matter: a reviewer, scout or sync list can contain
  `agy` or `freehand` and still run its Claude or Codex pick as the session's
  subagent. The same holds for a session pin and a one-launch `--model`. A pick
  runs managed when its CLI differs from the session's, no current profile runs
  its exact model and effort, or a limit above applies. In a list with
  Freehand, a native reviewer that has already started has no `fallback_command`.
- **An empty list means "do it yourself"** for workers and scouts: the
  coordinator does the work in its own session. `workflow.worker.delegate` or
  `workflow.scout.delegate` off does the same while keeping the saved models;
  inspect reports `self` with that reason and `workflow delegate` refuses.
  With `workflow.worktrees` on and `workflow.parallel_tasks` above 1, workers
  still take [the other parallel tasks](#how-work-flows). A
  launch pin or one-launch `--model` still delegates, and oversized-text
  summaries still use the scout models. With an empty reviewer list, Codex
  and Claude Code use a fresh native reviewer in a separate agent. MiniMax,
  Antigravity and Freehand require a configured managed reviewer. On Codex, the empty-list route
  requires the current owned `ab-reviewer-project` profile and leaves model
  and effort unpinned. To restore a missing or stale profile, move any custom
  profile aside, run `agent-box config apply` and start a new session. You can
  also configure reviewer candidates. Outside a detected session, pass
  `--native --provider codex|claude`. For delegate, review and sync, a
  standalone `--provider` is ignored with a warning. Keep it on
  `review --result` to identify the reviewer. Sync needs a configured model list.

  Agent-box Codex reviewer profiles and managed review commands disable automatic
  memories. Native review trusts the role loaded by the active Codex session.
  If a user or project role overrides that name, rename the custom role in its
  TOML definition. Restart Codex after changing a profile. With reviewer
  candidates configured, use `agent-box workflow review TASK --managed` to run
  independently of native role definitions.
  Submit the unchanged native answer with the round's `result_command`
  from Claude Code or Codex. A mismatched reviewer identity leaves the round pending.
  Once workflow has recorded the answer, any coordinator can recover an
  interrupted application with
  `agent-box workflow review-result TASK --round=ROUND --reconcile`.
  If the reviewer never ran, use the assigned profile in the original CLI
  or the configured managed route.
  An intentional file read still follows the session's filesystem
  permissions. Reviewers use the assigned repository files and supplied
  tracker evidence. Other native roles inherit the session setting. Other
  managed Codex roles keep their existing `--ignore-user-config` startup
  without a role-level memory override.
- **Execution follows the selected CLI and API.** Managed candidates run in
  a separate CLI process. Eligible candidates can run as native subagents
  when their profile and built-in API match. Configured candidates run managed from
  an external-API session so built-in picks can restore their API environment.
- **Session pins** override the lists for one session:
  `--worker`, `--scout`, `--sync`, `--reviewer` with
  `PROVIDER[@API]:MODEL[:EFFORT]`. Pins bypass balancing.
  A final segment matching a known effort must be supported by the selected
  CLI and connection. For literal model IDs ending in an effort name, append
  `:default`, for example `mcode@lab:org/model:max:default`. Other suffixes
  such as `:free` remain part of the ID for Claude, Codex, MiniMax and Freehand.
  Antigravity model IDs cannot contain colons, so any suffix after the
  model must be a supported effort for the selected connection.
  Antigravity Gateway connections run every pin at the model's own level:
  agy 1.6.0 rejects `--effort` there, so a pinned effort is not passed.
- **One launch** can name its own model for any role with
  `--model PROVIDER[@API]:MODEL[:EFFORT]`; see
  [Switching models during a session](#switching-models-during-a-session).
- **Task tiers.** With `workflow.use_tiers` on, a task labelled
  `ab:tier:1`–`3` uses that tier's `tiers.N` list for its worker, sync and
  reviewer, when the list is not empty. Scouts have no tiers.
- **Another vendor reviews first.** `workflow.review.other_vendor_first` puts
  reviewers from a vendor other than the code's authors ahead of the authors'
  own, keeping them as the last fallbacks. Balance within the usable non-author
  group; the authors can open a balanced run only if no non-author remains usable.
- **Speed.** Each candidate's speed is `inherit` (default), `standard` or
  `fast`. An explicit speed always runs as a managed process, since native
  subagents inherit the session's speed. Fast is accepted only for models known
  to support it. MiniMax, Antigravity, Freehand and external API candidates require `inherit`.
- **Scouts** may run in parallel up to `workflow.scout.limit` (default 3).
  Each coordinator counts its managed and native scouts together through
  completion. Managed processes hold checkout slots while running. A native
  handoff needs a free slot when issued, then releases it because only the
  coordinator can observe the actual launch and completion. To enforce the
  limit across separate sessions, use `--managed` for all their scouts.

A project can replace any role's list in `.agent-box.json`; a project list
replaces the global one whole.

### Switching models during a session

Ask in the dialogue for a model for any role and the coordinator passes it to
every matching launch until you change it; an order such as "A, then B when A
runs out" is followed the same way. Nothing is saved: global and project
configuration, session pins and task tiers stay as they are, and a launch
without `--model` uses the configured route again.

All four roles take the same option, `PROVIDER[@API]:MODEL[:EFFORT]`:

| Role | Command |
| --- | --- |
| Worker, scout | `workflow delegate TASK --role worker\|scout --brief FILE --model SPEC [--managed]` |
| Reviewer | `workflow review TASK --model SPEC [--final] [--managed]` |
| Plan sync | `workflow sync TASK --model SPEC [--managed]` |

For example, `agent-box workflow delegate TASK --role worker --brief brief.md --model codex:gpt-6.1-sol:high`.

The named model replaces the role's candidates for that launch: it overrides
session pins and task tiers, skips balancing, the usage reserve and `--author`
ordering, and has no configured-model fallback. It also works when the
configured list is empty. External API and model-effort checks still apply. A
model that cannot run reports the reason and the fix before any work starts,
and no other model runs in its place. Budget, required evidence, scope checks
and role limits are those of a configured launch.

Every role uses the session's own subagent when its installed profile runs
exactly the named model: the launch then returns a native handoff, including
Codex `spawn_options` for an unpinned worker or scout profile. Otherwise the
model runs managed. `--managed` forces a managed run. `--native` refuses with
the reason and a command retaining the choice when no profile can run it.
Oversized-text summaries retain their separate configured scout route.

Review runs one local round with that model at any stage; a cloud
opening round is not used. At `stage=final`, or with `--final` at any stage,
that round is the final one and its PASS completes the review. Without
`--final`, a PASS at the initial stage advances to the final stage exactly
like a configured reviewer's PASS. Every round run with `--model` records
`model_choice` with `chosen_by_user` and the model in the review result,
`workflow review-result` and `workflow inspect`; a final one also records
`chosen_by_user` and `chosen_reviewer` under `final_review`. A native round
has no `fallback_command`, since no other model may replace the choice.
`--model` is refused with `--round` and `--effort`; with `--result` it keeps
naming the native reviewer that ran. Sync refuses it with `--result` and
`--reconcile` and records `chosen_by_user` in its result.

### Managed Antigravity roles

Use `agy` in worker, scout, reviewer and Plan sync lists, tiers and pins.
Managed runs require Antigravity CLI 1.5.30 or newer on the host or in the
workspace image. Each run starts a fresh private profile. Agent-box installs
no native Antigravity workflow roles. For using Antigravity's own helpers and
Orchestrator while coordinating, and for the native probe results, see
[Antigravity orchestration](antigravity.md#orchestration-in-antigravity).
The built-in picker queries `agy models` for the selected account or billing
mode and groups the listed levels under one model; choose an effort from that
model's levels. If the catalog does not tell a model's levels, every level
stays selectable.
The private profiles used by built-in managed runs omit native custom model
aliases. The picker filters aliases by their exact IDs, and entering one by
hand fails before execution. Use a named `agy@NAME` route with the underlying
model ID for Gemini or Chat Completions. Standalone Antigravity can use aliases
from its native profile.
Managed roles reject Orchestrator models. For a saved ID with effort already
in its name, use `default` to let the CLI keep that effort. Explicit built-in
levels are `none`, `low`, `medium`, `high`, `xhigh` and `max`, subject to
the model's support. Speed must be `inherit`. Managed Antigravity sets its
own agent and permissions, so `--mode` is unavailable.

- **Google sign-in.** Sign in with `agent-box --host agy login` or
  `agent-box agy login` in the box. Managed execution checks sign-in using
  its isolated profile. Subscription reserve applies to the model's
  reported quota pool.
- **Gemini API key.** Set `"modelProvider": "gemini"` in the native
  Antigravity settings for that host or box, and supply `GEMINI_API_KEY`
  in the environment. Forward the key by name with `--env GEMINI_API_KEY`
  before the agent when launching a box. This opt-in is separate from
  `--api-keys`. Gemini API-key billing has no subscription reserve.
- **Named Gateway.** Use `agy@openrouter:openrouter/free` or
  `agy@opencode:subq-savant-1.4-free` with the
  [OpenRouter and OpenCode Go connections](external-providers.md#launch).
  With `agy.url` empty, Antigravity uses the same connection's
  `openai-completions` MiniMax URL, key and model list. Each managed run
  has its own `x-opencode-session` value, including across retries within
  the turn.
- **Named Gemini endpoint.** An explicit `agy.url` takes precedence.
  Use a plain ID, for example `agy@lab:gemini-test:low`.

Both named routes use a private profile. They require the CLI and a named
key, and skip Google sign-in and native account credentials.

Every new box mounts the workspace's Antigravity state and receives the host
login, whichever agent starts it. For an older box without the mount, save
active sessions, run `agent-box stop` and relaunch.

Without `--write-path`, a managed Antigravity worker runs in the task
checkout with `command(*)`, `read_file(*)` and `write_file(*)` allowed, no
`scope` agent, and the user's tool and Git environment passed explicitly
alongside its private `HOME` (Antigravity derives `~/.gemini` from `HOME`
with no verified environment override). Delegation helpers (`invoke_subagent`,
`swarm`, `run_workflow`), URL tools and MCP tools stay denied.

With `--write-path`, or for a scout, reviewer or sync, assigned roles use
`call_mcp_tool` with `ServerName: "scope"`, `ToolName` set to the bare name
listed in the assignment and `Arguments` as a JSON object. Only a worker can
edit its granted files. Only Plan sync can write to the bound tracker within
its assignment. Shell access, native edits and child delegation are disabled.
A reviewer runs in a fresh process and must read the round's required evidence
before returning a verdict.

The runner checks the CLI's events and terminal result. A permission refusal
can accompany a complete answer. An unauthorized operation or unfinished
write invalidates it even at exit zero. A CLI retry can finish within
the same turn. The [routing rules](#models-and-routing) govern switches
between candidates. Correct unsupported
model/effort combinations before retrying. Failure diagnostics identify
the attempt and point to private captures when available. Keep raw streams
private. Reported usage counters describe the completed call and do not
verify billing.

### Managed Freehand roles

Use `freehand:MODEL[:EFFORT]` or `freehand@NAME:MODEL[:EFFORT]` for a worker,
scout, reviewer or Plan sync. These roles require **Freehand 0.1.6** on the
host or in the [workspace image](../usage.md#freehand). The runner pins the
provider and model on every launch. Choose `none`, `low`, `medium`, `high`,
`xhigh` or `max` if supported. Omit effort or use `default` to leave it unset.
Speed must be `inherit`.

Install Freehand outside the checkout for managed workers. Each MCP call
can import Python modules from the script directory. If a worker's write
grant covers the executable, its symlink target, the script directory or
the installation prefix, preflight stops with a configuration error.
No fallback runs. This check does not apply to scouts, reviewers or Plan sync.

- **ChatGPT plan.** Sign in with `agent-box --host freehand login` or
  `agent-box freehand login`. In a box, start with `freehand` or
  `--freehand-state shell` to mount the shared account. The role uses
  `openai-responses` with the active account's access token. A per-run
  secret replaces the refresh token. A loopback broker checks that secret
  and the client ID, runs `freehand models --provider openai-responses`
  against the shared login so Freehand obtains a current access token, and
  returns it for the same account. Freehand alone rotates the shared refresh
  token under its own lock; cancelling a role never interrupts a refresh.
  Agent-box has no Freehand quota data for subscription reserve.
- **Named connection.** `freehand@NAME` bills the
  [connection](external-providers.md#launch) using its key and
  `openai-completions` MiniMax endpoint, otherwise its Claude endpoint.
  This route needs no shared login or broker.

Each run starts with an empty working directory and a private `FREEHAND_HOME`.
It inherits no session history, hooks, skills or MCP servers. Bash is the only
model tool in 0.1.6. The runner installs the role's `scope` server and a
`pre_bash` hook that permits only these literal forms.

```text
freehand mcp tools scope [TOOL]
freehand mcp call scope TOOL ['JSON']
freehand mcp call scope TOOL - <<'DELIM'
JSON
DELIM
```

Use bare tool names, single spaces and a JSON object for arguments. In the
single-quoted one-line form, use JSON escapes for apostrophes, shell
operators, dollar signs and backticks.

For file contents and other large or quote-heavy arguments, use the quoted
here-document shown in the hook's refusal message. Bash passes the body
literally to stdin. Only JSON escaping applies inside it. Workers can use
`edit_file` to send just the changed fragment of an existing file.

```bash
freehand mcp call scope edit_file - <<'END_JSON'
{
  "entry": "example.txt",
  "old": "placeholder\n",
  "new": "It's \"$HOME\" & `pwd`\n"
}
END_JSON
```

Choose a delimiter matching `[A-Za-z_][A-Za-z0-9_]*`. Single-quote it on the
opening line and put it alone, unquoted, on the closing line. It must never
appear alone on an earlier body line. Only one optional newline may follow
the closing line. The hook refuses `<<-`, unquoted or double-quoted
delimiters and extra commands. When classifying a refusal, the runner skips
the here-document body and checks commands after the first closing line.

Only workers can edit granted paths. Only Plan sync can update the assigned
tracker tasks. Reviewers must receive the required evidence through the
read-only tools. The runner checks tool receipts against the live JSON Lines
stream, model, final result and exit status. The editable transcript cannot
prove delivery.

The hook refuses any other shell command before it runs. Such a refusal does
not fail the run, because models with only a shell often try plain or
compound commands first; the delegate diagnostics count it as
`refused_commands`. A command Freehand itself declines to run, such as one
with an invalid timeout, is ignored. A refused command that names another MCP
server or a tool outside the role fails the run even at exit zero.
A refused path read alone leaves a diagnostic and no reading credit. If
Freehand is in the effective list, switching
candidates requires confirmed unavailability or rejection before work.
Because Freehand 0.1.6 exposes only `bash` behind its `pre_bash` gate and
receipt-checked `scope` MCP server, an ungranted Freehand worker uses scoped
file tools for the whole checkout (`./`) while other candidates in the same
list keep ordinary tools.
Ambiguous activity, invalid evidence and malformed streams stop the chain.
Cancellation stops Bash, MCP and tracker descendants and closes the broker.

### Delegation approvals

Native and managed delegates use the session's existing permissions. If the host
requires approval, cite the task authorization or standing grant covering the
role, repository, files and recipients, including fallbacks and
[automatic scout summaries](#text-delivery). Ask for consent for uncovered
transfers. `workflow sync TASK --native` reads the bound tracker and saves the assignment.
Spawning the sync agent gives it access to that assignment.

New local interactive Codex sessions launched by agent-box in a bound checkout
get writable handoffs under `workspaces/<checkout>` and the shared task
records and locks under `families/<key>` in the workflow state.
Managed task worktrees use `families/<key>/worktrees/<checkout>` for handoffs,
scratch, work locks and scout slots. The main checkout's family grant covers
worktrees created after launch. Its box mount already includes them and their
Git metadata. Handoffs require the host store and its box mount to be outside
the checkout. Box recreation preserves the configured tracker and storage.

Codex workspace-write can require approval for Git metadata writes, including
`git worktree add`, and for protected review text outside the family grant.
Global balancing, external transfers, and provider credentials keep their
existing controls. A local fallback gets the same handoff storage. Connected
Remote Control, resumed, relocated and independent sessions keep their own
permissions.

**Standing delegation grant.** In `agent-box config`, open **Workflow → Delegation**
and enable **Delegation grant** (`workflow.delegation_grant`, off by default).
This global setting covers all projects and the current and future providers
selected by the effective workflow, including configured fallbacks. Review
project overrides and session pins before opting in. The grant includes scout
summaries and scoped tracker updates by the sync agent. It excludes credentials,
unrelated material and other destinations. Check GitHub and the PR audience
separately before a cloud review.

Host apply maintains one marked block in each personal instruction file.
Codex auto-review reads `~/.codex/AGENTS.md` for standing authorization.
Claude Code receives `~/.claude/CLAUDE.md` as your standing instruction in
context. Whether a Claude permission mode consults it depends on that mode.
These two file locations follow `CODEX_HOME` and `CLAUDE_CONFIG_DIR` when set.
Freehand reads the grant in `~/.freehand/AGENTS.md` in both modes. Host apply
includes this profile if it exists or `box.tools.freehand` is on.
The grant leaves sandbox and permission settings unchanged. Start a fresh session
to pick up changes.

Saving the setting, running `agent-box config apply` on the host or launching
after a package update refreshes the block. To revoke it, turn off **Delegation
grant** even if you already disabled the workflow. That change and
`agent-box uninstall` remove only the managed block. For Codex and Claude, apply and
uninstall visit only the current homes. If you used multiple homes, keep the setting off and run `agent-box config apply` on the
host for each combination you used. Apply inside a workspace box leaves
personal instructions untouched.

If a block was edited or its markers are malformed or duplicated, inspect
the reported file and reconcile the markers manually before retrying. Check
each affected file when revoking access.

For narrower consent, leave the setting off and adapt the text below in your
personal instructions. Name the projects, roles, providers, fallbacks and
materials you authorize. Apply warns about possible overlapping hand-written
grants and leaves them intact. Disabling the managed grant cannot revoke those
permissions.

The managed block contains the following authorization.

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

`workflow.review.policy` decides when a review is required:

- `off` — never.
- `auto` (default) — when a change touches `max_files` files (default 5) or
  `max_lines` lines (default 200), touches a `sensitive_paths` glob, carries
  a review label, or changes a binary file. Changes confined to
  `ignored_paths` do not count, so a documentation-only change with
  `["**/*.md", "docs/**"]` needs no automatic review.
- `always` — every subtask and the complete parent diff.

Sensitive paths take precedence over ignores. The defaults include
`**/AGENTS.md`, so instruction changes still trigger review when ordinary
Markdown is ignored. A project's `sensitive_paths` replaces the default list;
keep this pattern in a custom list when instruction changes need review.

Local Git ignore settings for submodules cannot hide a changed checkout
from the clean-tree check or a committed pointer from review and Plan sync.
The parent patch shows the old and new commit IDs without nested source.
Plan sync matches both names of a moved file.

The same policy applies to subtasks and to the parent's complete diff.
SKIPPED, INCONCLUSIVE and provider errors are not PASS.

### Base moves and fixes

Merge the base in the task worktree. Use the parent branch for a subtask and
the current default branch for a parent task. Handle conflicts via
[ab-work step 2](../../agent_box/skills/ab-work/SKILL.md#ab-work).
Run `agent-box workflow inspect TASK` and validate the resulting head.
When the tree matches Git's clean merge and neither side changed the same
file, `review.carried` identifies the original round or user approval.
This includes threshold acceptance. No new round or attempt is needed.
Every later move is compared to the original acceptance.

An overlap after applying `ignored_paths` needs a focused interaction review.
Conflicts, extra edits, retired acceptance or a comparison Git cannot prove
need review. Check `review.reasons` and follow `next_step` before retrying
finish or landing. A GitHub approval still requires the exact PR head.

The first review covers the whole task. After NEEDS_WORK, put your answer
to each finding in the English `--brief FILE`. The next required review
normally covers the findings, the fix and its effects. A base move is factored
out of the delta. A focused result names its source under `focused`, and
its PASS covers the new head. The full patch stays available for reference.
On GitHub, Claude can focus on fixes when the previous answer is public
in the same PR. Private reports stay local. Codex always reviews the whole
PR because its answer cannot signal INCONCLUSIVE.

Use `agent-box workflow review TASK --whole-diff` to request a whole round.
This also overrides an incremental exemption. If a focused PR request already
exists on this head, add `--managed` or `--native` for a local whole review.
INCONCLUSIVE, an unusable source, a new production path or cumulative edits
over one third of the last whole round's changed lines restore whole review.
Tests stay in the patch but do not count toward these limits. See the
[design notes](../design/workflow.md#review-rounds) for the measurement and
Git checks.

If a saved receipt is missing, expired or changed, `review-result` reports
the reason and names the command to start a whole round.

### Final reviewer

In the global configuration, open **Workflow → Review** and turn on **Final
review** in the **Models** group. On first enable the menu selects the second
candidate if available. Open a candidate in **Models** or **Models by tier** and choose
**Use as final reviewer** to change the selection. Reordering the list keeps
the selected reviewer. The selection must appear in at least one global
reviewer list. Projects and task tiers can still change the ordinary list
while using the saved final reviewer.

Every required review starts with ordinary routing and fallbacks. A PASS by
another reviewer advances the task to the final reviewer. If the final
reviewer answers during ordinary routing, its result already counts as the
final round. The selected reviewer's PASS is required unless you explicitly
approve the work. The same carry and focus rules apply to that reviewer.
Both stages share the same verdict and failure budgets.
Incremental acceptance is disabled while final review is enabled.
Local landing and subtask integration fast-forward from the exact validated
base. If the base ref moves, validate and review the current scope as required.
Automatic local publication requires the same fork on origin and fast-forwards
it to the accepted head. A retry can confirm an origin already at that head.
A local retry can use an earlier verdict when the Git reflog proves its guarded
fast-forward. If the branches were integrated elsewhere, review the complete
implementation in the integrated scope or record explicit human acceptance.

`workflow inspect` shows the current stage and route. A recorded result also
identifies the selection used for that round. A Claude or Codex bot configured
for a pull request can perform the initial review. The selected final
reviewer then runs through the local workflow. Before requesting a GitHub
merge, agent-box compares the PR's current merge base with the locally
validated scope, including when the review policy exempts the diff. GitHub's
merge request pins the PR head. If the destination changes the fork during
the merge or queue, the post-merge check keeps the task in review until the
merged scope has its own acceptance. A GitHub approval can satisfy branch
protection. To accept the staged scope explicitly, use `workflow approve`,
which records both the head and fork. When a local
fetch hides the original diff, inspect, validation and local review recover
the merged fork from GitHub. Cloud opening verdicts also check the live fork
and retain their original model and effort pins.

When the configured final reviewer cannot run because of quota, usage reserve,
sign-in, an API connection without a key, a missing or unsupported CLI, an outage, a crash or a timeout, nothing
switches automatically. `workflow review` exits non-zero, keeps the first
reviewer's PASS, spends no attempt, prints any known quota reset time, and
includes the same facts under `final_reviewer_unavailable`. It lists three
choices with exact commands: rerun later with the same flags, run one
final round with `--model PROVIDER[@API]:MODEL[:EFFORT]`, or accept the
head manually with `workflow approve TASK --reason TEXT`. The offered models
come from the task's effective reviewer list (project and tier overrides
included) without the unavailable final reviewer; unavailable alternatives
appear with a short reason and no command, and the model that gave the first
PASS is marked. The coordinator presents the choice and does not pick a
replacement model or approve for the user. A model the user named in advance
for this case counts as their choice. Interruption, invalid answers,
findings, INCONCLUSIVE and an exhausted review budget do not open this choice.

At `stage=final`, `--model PROVIDER[@API]:MODEL[:EFFORT]` runs one
final round with no fallback, balancing, reserve check, or configuration
change; see [Switching models during a session](#switching-models-during-a-session).
Its PASS completes the final stage for that scope (and carries like the
configured final reviewer's PASS), recording `chosen_by_user` and
`chosen_reviewer` in the review result, `workflow review-result`, and
`workflow inspect`. Its NEEDS_WORK or INCONCLUSIVE keeps `stage=final` with the
configured final reviewer next, and moving the head retires the verdict as
usual.

### Verdicts and acceptance

Review launches follow the shared [delegation approval rule](#delegation-approvals).

- **Verdicts.** The reviewer returns PASS, NEEDS_WORK or INCONCLUSIVE.
  Put the verdict and each finding on separate lines outside tables, quotes,
  code blocks, link titles, HTML comments and collapsible `<details>` examples.
  Keep decisions outside elements with `hidden`, `inert`, `aria-hidden`
  or inline `style`. The parser does not evaluate CSS or visibility values.
  Managed reviewers use the same read-only scope tools across CLIs.
  They must fetch every required page in order with
  `inspect_path` using only `entry`. For nonempty changes they must also
  read the index or path inventory and relevant patch ranges from the
  evidence package. Include added or removed lines when the patch has
  text hunks. Otherwise read the binary, mode or path changes. File headers,
  context and line numbers alone do not count. Without those reads only
  INCONCLUSIVE is accepted.
  Damaged navigation evidence also leaves only INCONCLUSIVE. A project file
  that permissions block or that is not UTF-8 text, such as an image, does not
  limit the verdict. The reviewer names it in Coverage and judges the rest.
  Scope violations still stop the run.
  This checks delivery, not how thoroughly a reviewer assessed the changes.
  PASS may include LOW notes. The result keeps these under `notes`, separate
  from findings that require work. A higher severity conflicts with PASS,
  including an uppercase or bracketed MEDIUM, HIGH or CRITICAL inside a note.
  NEEDS_WORK requires at least one finding in the form
  `- [HIGH] path:line — problem`. If the line number is missing, the location
  is unknown and the original Markdown keeps the path and explanation.
  Numbered Markdown lists also preserve severity. Numbering can resume
  immediately after the verdict.
  After ordinary prose, start at one or leave a blank line before the list.
  Use one finding per line with a plain bracketed
  severity. Its explanation may quote other labels. A second severity bullet
  on the same line invalidates the report even if it lacks a source. Put
  complete examples of findings in inline code within prose. A closed
  fenced block can include log levels such as `2026-12-14 [HIGH] quota limit hit`.
  Verdicts, severity fields and finding bullets remain reserved there.
  Ordinary brackets in paths
  are allowed. If a path contains a severity bullet or field, wrap the path
  in backticks, for example ``- [LOW] `notes 2. [HIGH] draft.md`:7 — typo``.
  An uppercase severity at the start of a bullet is reserved even when
  punctuation follows it directly or its source is on the next line. A standalone severity
  heading (including a linked label) or a separate `Severity: HIGH` field makes the report invalid,
  even if the source location appears on the next line.
  Brackets or inline code around the value still count as a severity field.
  Quote the whole example when describing the format.
  The coordinator verifies each finding, fixes what is
  valid, pushes back with evidence on what is not, and journals the outcome in
  the task.
- **Format repair.** An answer rejected only for the form of its verdict or
  findings gets one short request, naming the problem, for a restatement. The
  restated answer passes the same strict check. For native review, send the
  returned `repair` to the same reviewer session and resubmit its reply
  unchanged using the original `result_command`. Managed reviewers get the answer and format rules in a
  fresh request to the same candidate. A still-invalid answer can fall back
  to another candidate. The repair spends no attempt. If it fails, the error
  names the original answer.
- **Budget.** `workflow.review.max_rounds` (default 3) counts received
  verdicts per task. Only rounds ending with a bad answer count toward the
  two-failure stop. This includes a managed PASS or NEEDS_WORK without
  required reading. A verdict clears the streak. Quota, timeouts, interruptions,
  unavailability and abandoned rounds leave both counters unchanged.
  When a native reviewer becomes unavailable after starting, run the launch's
  `fallback_command` if present. It skips that candidate. A spawn failure
  before work still uses `managed_retry`. Only you can authorize another round
  after either stop, using
  `agent-box workflow review-budget TASK --reason TEXT [--limit TOTAL]`.
- **Incremental review.** `workflow.review.incremental` (`off` by default, or a
  severity) lets a small fix after a round with only minor findings be judged
  by the size of the fix instead of the whole diff. The same triggers apply,
  except `max_files`: a fix and its test should not need a round for being two
  files. A fix that triggers nothing is *accepted by the delta threshold* — enough to finish, never a PASS.
- **Dismissing a finding.** With incremental review enabled and Final review
  off, set `workflow.review.dismiss` to `LOW` or `MEDIUM` to let the
  coordinator dismiss a finding that the code contradicts, that lies outside
  the task or that the task records as an accepted limit. Run `agent-box
  workflow review-dismiss TASK --finding N --reason TEXT [--round=ROUND]`
  using `numbered_findings` from the latest applied `NEEDS_WORK` result. A
  repeated dismissal replaces its reason. The task journal, `workflow inspect`
  and the next review assignment show the reasons. While the setting allows
  the dismissed severity, incremental review evaluates the remaining findings
  and can accept the reviewed head with an empty delta. `always` and the
  review label still trigger review. HIGH and CRITICAL require another
  reviewer round or your explicit approval. Dismissal records no PASS.
- **Your approval.** Instead of a required review you may accept the current
  head yourself: `agent-box workflow approve TASK --reason TEXT`. It needs
  successful validation and can carry over a proven base move.
- **Open checklist items.** An item only you can close, such as a check that
  cannot run in a container, never blocks a round or a subtask's finish; it
  blocks only landing.

### Cloud review in the pull request

With `workflow.review.github_provider` set to `codex` or `claude` in GitHub
merge mode, the parent's review defaults to its pull request. Before the
opening round, `finish` asks only for validation. `ab-pr` opens the pull request, and
`workflow review PARENT` posts one `@codex review` or `@claude review` comment
for the exact head, with the task descriptions, any brief and dismissal reasons. Include the bot,
GitHub and everyone who can read the PR in the
[approval scope](#delegation-approvals). Later runs read the bot's answer back into
the same budget. `workflow review PARENT --managed` runs configured local reviewer
candidates in that same budget and saves the local result. With [final review](#final-reviewer)
enabled, the bot's PASS starts the local final stage. Subtasks keep their
local rounds. Antigravity can coordinate either PR review path or act as a
local managed reviewer. The cloud bot options are Codex and Claude.
Claude gets one follow-up comment for missing or repeated verdict lines.
Poll again after a failed post. Polling retries if `gh` could not start or
GitHub refused the post with HTTP 4xx. Otherwise it waits for the comment
because GitHub may already have accepted it.
Codex uses its commit and priority badges.
After `wait_seconds` (default 3600) without an answer, the poll returns
`fallback: local` with a `local_command` when available. If the reviewer list
is empty and native review is unavailable, `next` names the setting to configure.
Replace `--author unknown` with the authors’ vendors when known.
The coordinator reports the switch and runs the command immediately if the
[approval scope](#delegation-approvals) covers the local route and fallbacks.
Uncovered transfers need consent first.
A timeout spends no attempt and adds no failure. With `auto` or `local`,
every round is local.

## Plan sync

During plan sync, the sync agent updates stale descriptions and references in
open tracker tasks to reflect decisions and merged code. Run it on demand with
`agent-box workflow sync TASK` or configure the events below.

| Setting | Behaviour |
| --- | --- |
| `workflow.sync.policy` | `off` (default), `auto` or `always` |
| `events` | `plan` after planning or a decision and `after` integration (default); optionally `before` implementation |
| `paths` | For `auto` after-events: run only when committed changes match (default `docs/**`, `*.md`) |
| `scope` | `project` (default) or the source `parent` tree |
| `references` | Maintain `path#heading` reference sections (default on) |
| `models`, `tiers.N` | Sync model candidates |

`begin`, a subtask's `finish` and the parent's landing return a plan sync
request, which the coordinator runs through `ab-sync`. Linked worktrees
share the receipt and the task lock. If cleanup removes a task checkout,
run its after-event from another checkout in the family. When that
checkout's HEAD lacks the recorded source, sync reads the recorded commit
if it is available locally. Every run takes repository instructions and
their imports from its selected commit. Local changes, deletions and ignored
files have no effect. A missing import in the commit still blocks dispatch.
Sync can run alongside work on another task in the same checkout. A managed
run keeps reading its recorded commit even if another commit lands. For
native sync, `--result FILE` needs the dispatch head or the recorded commit in
the task's own checkout, or in the current one when the task has none. If that
checkout moved, verify the affected tasks and journals and use
`workflow sync TASK --reconcile FILE` to record recovery.
A disabled automatic event leaves its request on file without blocking work.
A run reports
`UPDATED`, `UNCHANGED`, `BLOCKED` (a decision is needed) or `ERROR`.
The report contains exactly one standalone `Sync: STATUS` line, anywhere in
its text. Plain text, whole-line bold (`**Sync: UPDATED**`) or inline code
(`` `Sync: UPDATED` ``) and surrounding whitespace are accepted.
Keep it outside tables, quotes, code blocks, link titles and HTML comments.
Leave a blank line after a table, since even a line without pipes can be a row.
A tab-padded outcome next to another indented line counts as code. Missing,
unknown, malformed or repeated outcomes are format errors; prose is never
used to infer a status.

Automatic summary scouts use a private reader rooted at the
supplied pages. They receive no shell or checkout tool. Managed Codex roles
disable child delegation and goals. Named connections retain transport and
model settings but cannot register extra tools or MCP servers through
endpoint `config`.

Scoped file tools exclude launcher configuration, runtime snapshots and
dedicated CLI profiles inside the checkout. If a CLI home is the checkout
itself, its credential and configuration files remain excluded. This includes
MiniMax `config.yaml`, Codex `config.toml`, Claude Code `settings.json`,
Freehand credentials and settings, and Antigravity's native profile.
Session snapshots retain private path exclusions across account overrides
and nested launches without copying the environment. Selected kubeconfigs,
YC credentials and AWS login and SSO caches retain these exclusions at
their resolved link targets too. Default accounts
and workflow storage remain private when redirected. Private names
also exclude case variants, even on a case-sensitive checkout, since
historical entries may come from another filesystem. A scoped role starts
its tool server from a frozen package copy when the installed package source
is inside the assigned checkout. Managed workers and their follow-up scouts
also keep the pre-edit package for lazy imports and subscription probes.
The reader refuses files with multiple hard links because their other
names may be outside the assignment. Omit all arguments to `history` to list
commits, pass `base` or `head` or both for a range, or pass `commit` for one
patch. Use full lowercase hexadecimal commit IDs or unique prefixes of at
least four hex digits. `HEAD` and a missing range end mean the recorded
commit. Other symbolic names are unsupported. History accepts only commits reachable
from this checkout's HEAD, branches, remote-tracking branches or tags,
including both ends of a range, plus the commit a review or plan sync
assignment recorded and its ancestors, which may be the only route to that
history after a squash landing and branch cleanup. Replacement refs and other administrative
refs do not grant access. Scoped patches and recorded files exclude Git
blobs stored at known private paths anywhere in that history, including
unchanged copies from other branches. A review refuses a diff containing these blobs. This check
cannot identify arbitrary edits to copied credentials.
Keep secrets out of Git history and supplied evidence.

Only Codex supports native Plan sync. Managed candidates use a
private stdio MCP server for project reads at the recorded sync head,
Git history and bound tracker operations. The tracker tool delivers the entire description or journal
entry through stdin, so Bash heredoc length limits do not apply. Managed Codex
runs read-only with shell access disabled.
Tracker calls use the same assignment checks across CLIs,
including when a fallback changes the CLI. Claude Code uses a private working directory,
an empty built-in tool list, disabled setting sources and only this MCP
server. Named Claude endpoints also use `--bare`. The tracker runs with
the coordinator's transport settings. Endpoint proxy overrides stay with
the model process.

Correct a tracker protocol hint in the same run. For example, supply a missing
revision or verify the saved text before journaling. A failed `get` or
`comments` read still requires a successful retry and blocks writes until it
succeeds. A failed `search` asks the agent to retry once and continue; if it
remains unresolved, the finished sync is accepted with a warning in `warnings`
naming the count of unresolved searches, since affected tasks may have been
missed. A write with an unresolved outcome blocks all later tracker writes in
that run. Inspect
`tool_diagnostics` for scoped refusal codes and `provider_tool_issues` for
provider-reported operations outside the assigned tool catalog, allowed
operations that failed or were denied, and operations without a confirmed
completion. MiniMax, Antigravity and Freehand retain these categories on timeout or
interruption from the available event prefix. After launcher loss, inspect the
last saved sample. It may omit later activity, so confirm effects on the tracker.
Diagnostics carry allowlisted tool names, actions and codes. They exclude operation arguments,
including task references, and omit journal text, credentials and raw streams.
Use the separate `confirmed_updates`, `outstanding_updates` and `unconfirmed_write`
records to find the affected tracker tasks. Use the canonical task ID
for writes. A matching description returns `unchanged: true` without a write
or journal entry. For each updated description the scoped tool requires a reread
and a confirmed journal comment on that task. If the update reply or a
reread showed the submitted text, a subsequent edit can surface on another
read or when posting the comment. Finish the journal once and follow the
hint to confirm your edit is still present. The concurrent change alone
does not affect the sync outcome.
The runner stops remaining processes in the managed CLI's group before
checking the result, including when the CLI exits during a tracker operation.
An already dispatched request may still take effect. After an interruption,
inspect `outstanding_updates` in the saved
result. Each entry identifies an update awaiting readback (`updated`),
a verified update awaiting its journal (`verified`), or an update whose
reply and first reread both failed to show the submitted description
(`conflict`). A write with no confirmed result appears as
`unconfirmed_write` in the failure diagnostics. A refusal before dispatch,
such as submitting a stale revision, permits a corrected write
after rereading that task. If the reread confirms the intended change is
already present and no write was dispatched, report `Sync: UNCHANGED`.
An uncertain write requires reconciliation.
Reread affected tasks and comments before reconciliation.
For every managed sync route the tracker CLI checks the assigned checkout,
tracker binding and, for GitHub, the repository owning local issue numbers.
Plan sync records use the same scope and tracker URL normalization as
the assigned connection. An unresolved task-only record
blocks a new run even if a scoped result exists. Its tracker is unknown,
so `--reconcile` cannot attribute it to the current project. Stop or await
the original agent, verify the affected tasks and comments on the original
tracker, then archive the indicated file privately outside `plan-sync`.
Leave it in place if the outcome is uncertain.
On the last read before posting, a change to the description and its
revision is allowed. Other changes to the authorized task still block the
comment. Writes require an open task and description edits require a matching
revision. Updates to one destination task serialize across linked worktrees. A sandboxed native sync that cannot open the lock for writing locks it read-only; where the lock file is missing or NFS refuses that lock, the update relies on the revision check alone. If the revision has
changed, reread the destination before preparing the update again. Edits must preserve checklist
length, checkbox states in order, completed item text, its enclosing
Markdown headings and list labels (including pending parent checkboxes),
and the link definitions they reference. A same-line code example can quote a reference label.
Ambiguous labels across lines remain protected. Pending requirements may
be clarified. Search stays in the assigned project
or parent tree. Direct links from the source or assigned parent also grant
read-only evidence access. Resolve evidence with `get REF`. For verification
use `get ID --canonical-id` (MCP `canonical_id=true`) or the verified URL.
On an ambiguous read the MCP tool lists only IDs within the assigned read
scope. Verify the intended task even if the list contains a single ID.
Retry with an explicit reference, setting `retry_for` to the original
ambiguous reference and including comments when the failed read requested
them. Confirm each ambiguous reference separately.
Native Codex sync uses its session shell and temporary directory for heredocs.
`agent-box config apply` removes intact agent-box-owned Claude sync profiles
and preserves user-owned or edited profiles.

A rejected native or managed report is retained with its diagnostic.
For managed runs this includes a redacted final answer that contradicts
tracker activity, such as a claimed update without a confirmed comment.
The stored status governs recovery even when the answer claims success.
When a managed provider fails after reads alone, the runner can try the next
configured candidate. If all candidates were unavailable or failed after
reads alone, the sync stays `REQUIRED`. A scope violation or uncertain
operation stops the run for inspection. A handled interruption stops
automatic fallback. Restore an
available provider or correct the reported configuration error and rerun the same event.
This includes an unreadable workspace proxy handoff before the CLI starts.
If the CLI failed after possible tracker writes, the sync records `ERROR`.
Managed sync keeps confirmed task and comment IDs in `confirmed_updates`,
unfinished task verification or journaling in `outstanding_updates` and
a write awaiting confirmation in `unconfirmed_write` when available. The
coordinator saves these IDs when the CLI exits, before parsing its answer.
When the provider classifies a tool issue, the failure reason can identify a
failed or incomplete scoped operation, a permission refusal or a tool outside
the role. The reason omits tool inputs and provider error text.
If the launcher is killed while a provider or tracker child is active,
`workflow inspect` can read surviving receipts and safe tool diagnostics.
A missing receipt still leaves the write outcome uncertain and the run stays
`RUNNING`. The family's task lock covers managed runs, native issuance,
result submission and reconciliation for that task. Managed provider and
tracker children retain it after launcher loss. A pending receipt guards
against a rerun after the lock is released. Automatic requests take a short
record lock and queue behind a pending run of the same task. A queued after
request is cleared only by a run whose recorded commit includes the queued
commit. A queued before or plan request reflects task text, so the next run
that starts after it fulfills it, while reconciling an earlier run never does.
Stop or await the sync agent and reread affected tasks before
`workflow sync TASK --reconcile FILE`.
Reconciliation retains diagnostics and any saved final report, including an
available final capture from a lost launcher. Routes with launcher-supplied
credentials keep raw captures anonymous, so their report recovery requires a
saved redacted report.
Recovery requires checked-write evidence plus one standalone outcome line;
`REQUIRED` additionally allows a new run after partial writes have been checked.
Do not restart the sync agent merely to repair its report format.

```bash
agent-box workflow sync TASK                  # manual, even with the policy off
agent-box workflow sync TASK --event plan     # as the policy decides
```

## Landing

`workflow.merge_mode` chooses how the parent reaches the base branch. With
managed worktrees, `finish`, `pr` and `land` find the task checkout from
anywhere in the Git family. `finish`, `pr`, `land`, `sync` and Plan sync writes
resolve provider ID aliases and report `resolved_from` and `canonical_id`.
`land inspect` and `land merge` can also route to
a user-owned checkout holding the unique checked-out branch in the task's namespace.

**GitHub** (default). `ab-pr` opens one pull request for the parent;
`ab-land` handles CI, comments and unresolved threads, gets current-head
acceptance and merges with `--match-head-commit`. Branch protection is never
bypassed. GitHub identifies the pull request by head and base. With a GitHub
Projects tracker, `workflow pr` replaces closing keywords with `Refs` in new
bodies and lists the changes in `body_rewrites`. An existing body with closing
keywords requires the owner's edit. With `workflow.auto_push` on (default)
and GitHub integration enabled in GitHub mode, finish requires publication
of the integrated parent before marking the subtask Done. If publication
fails, keep both branches and rerun `agent-box workflow finish CHILD` after
resolving the failure.
`workflow pr` checks for a merged pull request before pushing the branch.
Parent resume, return from a child and `workflow inspect PARENT` report
known default-branch drift as advice. The pull request's mergeability,
branch protection and reviewed scope still determine whether it can land.

**Local.** `workflow land PARENT merge` fast-forwards the local base to the
accepted head and, with `auto_push` on, pushes exactly that commit to origin
before marking the parent Done. All review rounds are local, and publication
updates only the origin base branch. An explicit `--method merge` also
fast-forwards. Local mode cannot squash or rebase.

**Task branch backups.** In either mode, `workflow.auto_push` backs up the
exact parent or subtask head to the effective origin before validation
starts. Subtask finish also backs up the integrated parent in local mode
and in GitHub mode without GitHub integration. The command reports
`backup` on success and includes the backup outcome when the validation
command fails or times out. A failed backup warns and allows the workflow to
continue. A differently named live branch for the same task prevents the
backup and is named in the warning. Git transport warnings include a short
reason with URLs redacted. A rebased branch can replace a divergent backup
when its local branch reflog proves that the live head was an earlier tip.
Every update uses an exact lease. Origin heads that are strictly ahead or have
unfamiliar histories are preserved. A push can start CI configured for every branch.

From separate task checkouts, subtask finish and local land can advance the
target branch without switching the task checkout. They fast-forward an
occupied target in place. Staged or tracked changes and divergent history
protect the target. Git preserves unrelated untracked files and reports
any paths that would be overwritten. Finish a rebase, bisect or other
active Git operation in the target checkout before retrying.
Finish requires the parent branch to contain the accepted subtask head.
For local landing with tracked changes or an obstructing untracked file in
an otherwise fast-forwardable base checkout, `auto_push` lets the command
publish the accepted head and report that the local base is behind. If the
local base diverged after acceptance while origin still points to the reviewed
fork, `auto_push` publishes the accepted head too, leaves the local branch
untouched and asks you to reconcile it. Run `git fetch origin` before
reconciling the local base, including after an interrupted `land merge`.
With publication off, landing stops in both cases.

Inspect before reviewing the parent. Both local inspect commands use the
default branch recorded directly in `refs/remotes/origin/HEAD`. Other online
workflow commands prefer it and can discover the live default when the ref
is absent. If inspection reports a missing or invalid recorded default, verify
origin's current default and record it explicitly with `git remote set-head origin BRANCH`.
If the local base branch is missing, verify its intended tip and create or restore
that local branch before reviewing. A fetched tracking branch alone cannot
authorize acceptance. Inspection disables Git transport,
including lazy fetch in partial clones, and skips Git clean and process
filters in the project and its submodules. If a filter is needed to determine
whether a file is clean, inspection reports that uncertainty. Check the named
file using your normal Git status command and preserve any changes before
retrying. If Git reports a missing object, materialize it while online or use
a complete clone, then inspect again. Statistics remain unavailable until Git
can read the full diff and any incremental review range.

Local landing inspection lists divergence as a blocker for the local
fast-forward even when publication alone might still succeed.
A diverged base can have a clean integration preview or conflicts reported by
path. The preview can be unavailable when Git reports external attributes,
custom merge settings, or missing objects. When the preview is clean,
`workflow validate` merges the base into a clean managed worktree, names the
merge in its result and validates the merged code. For a subtask the base is
its parent branch. Commits reach your own checkout only when you merge them
there. For conflicts or an unavailable preview, merge the base in the task
worktree and follow [ab-work step 2](../../agent_box/skills/ab-work/SKILL.md#ab-work).
After validation follow the [review decision](#base-moves-and-fixes) before
retrying finish or land. Check
the parent against its own base when you return to it.

Parent resume, return from a child, and both parent inspect commands warn
when the last known `refs/remotes/origin/<base>` contains commits outside the
local base. Check live origin and reconcile the local base before reviewing.
The tracking ref may be stale. The fast-forward gate still uses the local base.

Local merge requires the same recorded default branch as inspection. With
`auto_push` on, it verifies that branch is still the live default before moving
local refs. Publication independently checks the live default and head again.
If the default changed, verify the new default, refresh the recorded
`refs/remotes/origin/HEAD` (for a fetch origin that matches the push destination,
use `git fetch origin` and `git remote set-head origin --auto`), then inspect
again. If local refs moved, inspect the local branches. If the live base tip
changed, fetch and inspect it before retrying. After integration, if publication or the Done write fails, keep the
task branch and retry `agent-box workflow land PARENT merge` or
`agent-box workflow finish CHILD` as shown by inspect. Valid acceptance
of the original diff stays in place. A local publication retry pushes
only the accepted head even if the local base has advanced further.
If live origin already contains that head, the retry
reconciles the tracking ref to the verified live tip without another push.
`publication.tracking` reports the outcome.

```bash
agent-box workflow land PARENT inspect    # derived refs and blockers
agent-box workflow land PARENT merge      # idempotent: rerun after any failure
agent-box workflow land PARENT cleanup    # retry worktree and branch cleanup
```

**Managed checkout cleanup.** After subtask finish or parent landing, the
workflow removes an agent-box-owned worktree when it proves the branch was
integrated and the checkout is clean and idle. Git worktree locks, active
work locks, scout slots and sessions in the checkout protect it. A running
Plan sync for a Done descendant keeps that checkout until the task lock is
available. Cleanup can
remove ignored tool caches and installed dependencies from a built-in list
(such as `__pycache__`, `.pytest_cache`, `node_modules` and `.venv`), plus ignored
regular files that match the bytes of the same file in the main checkout.
A project can add globs for output it always regenerates, such as `target/**`,
in `workflow.cleanup_ignored_paths`. An ignored nested Git repository needs a
glob ending in `*`, so that it covers the repository's contents.
Cleanup reads this list and the two branch settings below from the project
configuration in the main checkout, so a change there also applies to branches
created earlier. Without that file it uses the task checkout's settings.
Other ignored paths preserve the worktree. The result lists up to ten such
paths and gives the exact `git worktree remove --force` command to use after
saving local files. If cleanup preserves a worktree, the result gives the
reason and a retry command. Leave the checkout before retrying. Cleanup works
the same in a workspace box, but there it sees only the box's own processes.
Workflow locks still protect agent-box work running elsewhere; a terminal or
editor open in the checkout on the host does not. Retry parent and Done
descendant worktrees with `workflow land PARENT cleanup`, or a finished
subtask with `workflow finish TASK`.

**Branch cleanup.** `workflow.cleanup_local_branches` and
`workflow.cleanup_remote_branches` (both off by default) delete the parent's
and its subtasks' branches after landing, and a subtask's own branch when it
finishes. Every deletion requires integration proof and an unchanged branch
head. In either mode a finished subtask's remote head must be included in the
live published parent or default base. Local landing cleanup uses the live
published base, and GitHub landing cleanup uses the merged pull request.
When origin fetches from the push destination, cleanup also removes the
matching `refs/remotes/origin/` ref if it points at the deleted head, one of its
ancestors or an earlier tip of the same local branch. A ref with other commits
is kept. If the remote branch is already absent, the tracking head needs its own
integration proof. `remote.tracking` reports `deleted`, `preserved` or `failed`
separately from the live branch status.
A cleanup failure never undoes the merge or Done.
If a workspace box cannot reach a filesystem path used by origin, remote
cleanup reports `skipped`. On the host, run `agent-box workflow land PARENT cleanup`
for the landed task and its descendants, or `agent-box workflow finish TASK`
for a subtask that just finished.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `workflow.enabled` | off | Install and allow the workflow (global only) |
| `workflow.delegation_grant` | off | Maintain the [standing delegation grant](#delegation-approvals) in personal Codex, Claude Code and Freehand instructions for all projects (global only) |
| `workflow.worktrees` | off | Allow `begin --worktree` and `resume --worktree` to create managed checkouts and plain `resume` to restore missing registered ones |
| `workflow.parallel_tasks` | 3 | Tasks a coordinator works on at once with worktrees on, 1 through 16; advice, never a refusal to start more. A limit above 1 also allows workers beside a coordinator with delegation off |
| `workflow.merge_mode` | `github` | `github` pull request or `local` fast-forward |
| `workflow.auto_push` | on | Back up task branches during validation, subtask finish and pause. Publish the accepted base on local landing |
| `workflow.cleanup_local_branches`, `cleanup_remote_branches` | off | Delete integrated task branches |
| `workflow.cleanup_ignored_paths` | `[]` | Globs of regenerable ignored files that managed checkout cleanup may delete, matched like `workflow.review.ignored_paths` |
| `workflow.use_tiers` | off | Let task tiers select model lists |
| `workflow.reserve_percent` | 5 | Skip subscription usage at or below this percentage, 0–99 (global only) |
| `workflow.balance.mode` | `off` | `off` preserves list order; `weighted` spreads workflow launches by vendor (global only) |
| `workflow.balance.weights` | `{}` | Vendor → nonnegative whole weight; weighted mode needs a positive weight (global only) |
| `workflow.language` | — | [Engineering language](../configuration.md#the-configuration-menu) of repository text, commits, PRs and review replies; also the tracker fallback. Empty uses English for engineering |
| `workflow.tracker_language` | — | Tracker tasks, plans, comments, normalization, adoption and plan sync; empty inherits `workflow.language`, then each task's language |
| `workflow.timeout_seconds` | 3600 | Limit for each managed run |
| `workflow.text_max_bytes` | 65536 | Total UTF-8 bytes per complete delivery (global only) |
| `workflow.text_retention_days` | 7 | Creation-time expiry of temporary texts (global only) |
| `workflow.worker.delegate`, `workflow.scout.delegate` | on | Off: the coordinator does that role's work itself; the models stay saved. Workers still take tasks parallel to its own when worktrees are on and the limit is above 1 |
| `workflow.scout.limit` | 3 | Parallel scouts |
| `workflow.review.policy` | `auto` | `off`, `auto`, `always` |
| `workflow.review.max_files`, `max_lines` | 5, 200 | Auto-review thresholds (inclusive) |
| `workflow.review.sensitive_paths`, `ignored_paths` | — | Globs that always trigger or never count |
| `workflow.review.max_rounds` | 3 | Verdicts per task |
| `workflow.review.incremental` | `off` | Judge small follow-up fixes by their delta |
| `workflow.review.dismiss` | `off` | `off`, `LOW` or `MEDIUM`. Highest severity the coordinator can dismiss with a reason |
| `workflow.review.final_review` | off | Require a PASS from the globally selected final reviewer |
| `workflow.review.final_reviewer` | — | Candidate selected in the global review model list |
| `workflow.review.other_vendor_first` | off | Prefer reviewers of another vendor |
| `workflow.review.github_provider` | `auto` | `auto`, `local`, `codex` or `claude` |
| `workflow.review.wait_seconds` | 3600 | How long to wait for a cloud reviewer |

All workflow settings except `enabled`, `delegation_grant`, `reserve_percent`,
`balance`, `text_max_bytes`, `text_retention_days`, `review.final_review` and
`review.final_reviewer` can be overridden per project in
`.agent-box.json`. Session options such as `--review`, `--rounds`, `--merge`
and `--no-push` override them for one session; see
[session options](../usage.md#session-options).

## Text delivery

`workflow delegate TASK --role worker|scout --brief FILE --native` prepares the
same full task requirements, separate assignment scope, repository guidance and
effective role behavior as managed execution. Always get the generated handoff
before spawning. For a [MiniMax scout](minimax.md#native-scout), pass the entire
`task_call` unchanged to one foreground `task`. Its unique description identifies
the response. Run its `result_command` without stdin from the same session and
directory. Follow `response_text.path` through the final page. For Claude Code
and Codex pass only the generated `message` to the specified fresh profile.
Native review and plan sync use the same file bootstrap. Native profiles set the role boundary. Each assignment supplies
the full contract once. The sync agent can read a task journal for missing evidence
or an uncertain write. Restricted Claude readers keep Read/Grep/Glob; no shell permission
is added. Managed processes still receive the canonical text directly on stdin;
MiniMax reads the verified native answer from the child transcript.

```bash
agent-box text write < input.txt          # UTF-8 stdin; generated ID and first path
agent-box text locate ID                 # checked locator; no content or writes
agent-box text write --page-bytes 1024 < input.txt
agent-box workflow delegate TASK --role scout --brief brief.md --output reference
agent-box workflow sync TASK --output reference
```

Callers choose no storage path. Records live under the existing shared workflow
state directory in `texts/` or the session checkout’s `workspaces/<checkout>/texts/`.
IDs locate their pages from either mount, including after the session ends.
Container use requires the existing workflow/tracker bind mount; an old or unmounted
session fails explicitly rather than storing a hidden local copy. `text locate`
checks integrity, expiry and the current limit without cleanup or write privileges.
There is no dedicated read command: use the file tool available to the recipient.

MiniMax sessions default to 1,800 source bytes per page. The built-in `read`
tool can lose a long line while preserving the final marker. Other clients
and managed `inspect_path` evidence pages keep the 4,096-byte default.
Each page contains at most 4,096 source bytes plus at most 2,048 metadata bytes,
identifies the byte range/total and gives the next sibling path or `END OF TEXT`.
Resolve sibling paths in the current page's directory, so shared pages also work
when the host and container mount paths differ. Read one
page per tool call through that final marker. Smaller pages are available for tighter
output budgets. UTF-8 boundaries, CRLF, long lines and an unterminated last line are
preserved. Never combine all pages into one tool output, infer completeness from
line counts or reopen an unbounded original. Missing, changed or truncated content
requires an explicit incomplete-delivery report. Markers and hashes cannot prove
that a model complied with these instructions.

`--output reference` keeps reports up to the reader’s default page size inline. For larger reports
within the total limit it replaces the `response` (delegate) or `report` (sync) text
with a reading instruction and adds `response_text` or `report_text` locator metadata.
A configured scout summarizes oversized managed reports. Without a scout,
both output modes page full worker, scout and sync reports up to the 4 MiB
response bound. Managed reviews use protected pages under the same bound.
For a delegate delivery failure, use the printed command to read the archive.
Do not rerun the delegate.
Each checkout keeps up to 20 original worker and scout replies for seven days. For native Claude and Codex replies, run `result_command` from the launching checkout
with the unchanged answer on stdin. For MiniMax, run it without stdin in the
same session to verify the scout and retrieve the final text from its own turn. A fresh local
agent-box Codex launch prunes each archive independently, including those of retired
checkouts. Busy archives are retried on a later launch. Small reports retain the existing `inline` behavior; a summarized report adds `summary` metadata.
Delegate CLI stdout remains the answer/instruction; metadata stays on stderr.
For workers and non-summary scouts, a finished terminal success with answer text
is returned even if the stream had inconsistencies, unknown events, refused tools
or hit the time limit after writing the final result; `warnings` lists one compact
sentence per issue so the coordinator checks the working tree. Unknown non-tool
event or step types never fail any role by themselves, while reviewer, sync and
pages-only scout evidence stays strict. When a run ends without a terminal success
and produced answer text, the redacted text is saved privately and named in the
failure message and `last_answer_path`; stream failures also record the event type
and sorted field names without values or secrets.
Scoped managed Codex workers discard successful `inspect_path` result content
from the stdout capture as events arrive. The worker still receives the full
tool reply. The capture retains tool identifiers, status, failures, usage and
final answers. Diagnostic `stdout_bytes` measures the retained capture. Per-event
and retained capture limits still apply. Managed review results add protected
`report_text` pages above the reader’s default size. `result_path` keeps
its original receipt meaning. Read the pages for the report instead of the raw receipt.

**Input size and summaries.** Workflow → Delegation has positive global-only
settings `text_max_bytes` (65,536) and `text_retention_days` (7). The limit covers
ordinary stored texts, complete role assignments and managed report deliveries
except for the archived answers described above. Required task text, role
instructions and repository instructions remain exact. Root
AGENTS.md/CLAUDE.md imports are collected recursively, counted once and checked
before launch; missing, symlinked or more than four-hop imports fail explicitly.
Markdown code spans/blocks are examples, not imports.

No role receives a diff in its initial assignment. Reviewers get the reviewed
task's description, commit boundaries, a compact Git change summary and a
hash-bound evidence manifest; only these and the author notes count toward the
limit. Related descriptions (`parent.md` or every `subtask-N.md`), repository
instructions with their imports, recorded validation and any previous findings
form one exact required reading in 4 KiB pages beside the round's evidence, so a
parent's review does not grow its assignment with each subtask. The reviewer reads every page in order
through its end marker before a verdict; workflow rebuilds the pages from the
round's hashed files and refuses changed or missing pages before a managed launch
and when a result is recorded. Required reading has a fixed 262,144-byte bound
that `text_max_bytes` does not change. If adding prior findings exceeds the
bound, workflow prepares a whole round. If the whole round exceeds it too,
the round stops before reservation and the user decides how to reduce the scope.

If the head has no recorded validation when the round opens,
`recorded-validation.json` contains `null`. Reviewers list missing validation
under limitations and do not return INCONCLUSIVE for that reason alone.

Review refuses changes touching known private integration paths, including
deletions and either side of a rename. This includes removed MiniMax profiles
in a home-directory checkout. Repository instruction imports must stay inside
the checkout. They cannot include private inputs, Git metadata, workflow
state, symlinks or hard-linked files. Keep workflow storage distinct from the
checkout root. Submodule patches show the commit change without including
another repository's files.

**Local review navigation.** Native and managed reviewers start at
`navigation.entry` (`nav/index-000001.txt`). Read one page per call. Managed
reviewers use the scoped `inspect_path` tool with only the supplied absolute
page path as `entry`. Native Claude uses `Read` and native Codex uses its file
reader. A complete page has at most **8,192 UTF-8 bytes**, **150 lines** and
**1,000 bytes per line**, including headers, footers, links and escaping. The
budgets reserve room for physical line number prefixes on managed reads.

Resolve sibling links inside `nav/`. In indexed rounds, each changed path
links to its first file patch page (`fNNNN-pNNNNNN.txt`). Each file has up to
eight inline hunk locations or a link to a paged hunk index
(`fNNNN-hNNNNNN.txt`). Unindexed rounds, such as inline or log submodule
patches and patches with unmatched headers, list every path across
`index-NNNNNN.txt` and link to consecutive `patch-NNNNNN.txt` pages. When
section or hunk headers are recognized, `sections-000001.txt` links directly
to those positions. The inventory keeps both sides of renames. The exact
`full.diff` and `changed-paths.txt` originals stay outside `nav/` as hashed
verification artifacts. Focused rounds navigate `delta.diff` and
`delta-paths.txt` instead. For nonempty changes, read the assigned inventory
and relevant patch content before `PASS` or `NEEDS_WORK`, including changed
lines and applicable metadata. When fixes coincide with base overlap, also
read `base-overlap.diff` beside the manifest, even if `delta.diff` is empty.

Page headers identify the recorded base and head. Patch pages give original
line ranges and retain deletions, binary and mode metadata, and submodule
changes. With `encoding: escaped-utf-8`, `\\` represents a literal backslash
and `\xNN` represents a control byte or a byte from invalid UTF-8. Split rows
use `line:offset+\t` for continuing fragments and `line:offset\t` for the last
fragment. Offsets count displayed UTF-8 bytes. Fragments preserve character
and escape boundaries, so consecutive pages reconstruct the patch exactly.

The managed reader verifies the page digest on each read, including recovery
slices. A gap in the physical line numbers shows where a tool clipped rows
from the middle of a page. Check that you have every line through N in
`--- END PAGE (lines 1..N) ---`, including the following `Next:` or `END OF`
marker. If a tool clips a page, use a narrower slice in the same round starting
at the first missing physical line. Use `start` and `limit` in `inspect_path` or
`offset` and `limit` in `Read`. Invalid slice arguments on a valid navigation
page return a bounded diagnostic. Correct the arguments and retry the same page.
If a required page is corrupted or remains unavailable, return `INCONCLUSIVE`
and name the unresolved page and line range.

The page links cover ordinary navigation with fixed read bounds. The
guarantee applies to each emitted navigation page. Independent shell commands,
unrestricted search, arbitrary combined tool calls, lower downstream limits
and model comprehension are outside that guarantee.

The configured scout summarizes oversized supplemental notes and captured
managed reports once. A session `--scout` pin takes precedence over
`workflow.scout.models` and its fallbacks. This step can run while preparing
a native assignment or reconciling a managed result.
Only the scout reads the temporary source pages for summarization.
Each attempt must fetch every complete page in order with `inspect_path`
using only `entry`. The source is capped at the existing 4 MiB managed-response bound. Its own short
assignment and final summary obey the normal delivery limit. No recursive summary
or automatic limit increase is allowed. An empty scout list leaves oversized
supplemental notes for the author to shorten. Provider failure, an oversized
or invalid summary or oversized authoritative input stops delivery.

A summary is explicitly labelled and carries source size/hash, route and usage
metadata where returned. Captured originals keep their existing storage/receipt
meaning. Review verdict and finding bullets and plan sync outcome lines are
preserved; acceptance/status is derived from the original. Summary accuracy still
needs judgment: use the original's relevant sections when verifying a claim.
Inspect and result reads reuse saved summaries. Without a scout, sync also
saves the page ID so inspect can verify the pages against the original
without writing files. Missing, expired or changed pages leave the status
and private report intact and produce `report_delivery_error`.
Explicit review reconciliation may summarize the original managed report.
A verified plan sync recovery gets the full delivery budget and may itself
need a summary or pages. If the previous
report or its saved summary no longer fits alongside it, the response sets
`original_report_omitted`. The original stays in the private record.
Native final answers are exempt from this report guard. The verified MiniMax
answer is paged in full, including when it exceeds `text_max_bytes`. The child
transcript must fit the 4 MiB capture bound. Keep the returned page path and
archive path. A separate `text locate` request still checks the current text limit.

`text write` always preserves exact UTF-8 and refuses excess input; it never calls
a model. Streaming writes read at most limit+1 bytes, so the error may report a
lower bound. Page references and provider fallback do not reset a delivery budget.
GitHub review keeps its separate remote size refusal and never receives local paths.

On `TEXT_LIMIT_EXCEEDED` or `TEXT_SUMMARY_FAILED` for your own brief, shorten it
by at least the reported UTF-8 byte count and retry. The available budget accounts
for required assignment text. If the required text alone exceeds the limit,
shortening the brief cannot help. Read delivered report pages through the end.
Preserve originals and never truncate requirements or split a refused delivery
across IDs. Ask the user only before raising the limit. Defaults and possible
scout calls are part of the [experimental release policy](../compatibility.md#direct-upgrades).

**Retention and limits of enforcement.** Expiry is fixed at publication; setting
changes affect new records. Writes and coordinator preparation prune expired owned texts. New local coordinator launches
also clean up retired checkouts. Reads never prune; unrelated files, unknown formats, symlinks and
review evidence/receipts survive. Expired records cannot produce new locators, but
issued paths remain physically readable until cleanup. Lowering the limit does not
revoke old paths. Ordinary repository exploration, live tracker queries, arbitrary
native final replies, repeated reads/messages and full-session context or cost are
outside this guard. It cannot recover tokens spent generating a refused report.
Byte counts are exact UTF-8 sizes, not token or monetary estimates.

The optional [local CLI transport fixture](../../tools/text_transport_fixture.py)
records actual requests to a dummy local API; it does not call paid models. On
Codex 0.163.0 and Claude 2.1.304, direct stdin/native input and native return preserved
approximately 64 KiB; large shell output was shortened and Claude Read refused a
300,000-byte file. Bounded 4 KiB reads succeeded. These are transport observations,
not universal limits or live semantic acceptance; rerun the fixture after CLI updates.

## Engineering guidance

Coordinators load `agent-box workflow behavior --role coordinator` before
engineering recommendations, planning, implementation or opening a review round.
Delegates receive their role's maintained instructions in native and managed
assignments, including GitHub review requests. To read them directly, specify
`--role worker|reviewer|scout|sync`. Before a material recommendation about an
existing task, the coordinator follows relevant links from
`tracker get REFERENCE --context` and checks the project evidence.

Before implementation, trace the affected user-visible contract across relevant
entry points, modes and failure transitions. Choose plausible regressions and
verify them before the first review, using source or targeted checks at the real
entry points. For a substantive finding, reproduce or verify the cause, then
check a representative neighboring path alongside the fix. If findings recur
in the same contract, reassess that flow from entry through cleanup before
opening another round. Record concise evidence and limits in validation or the
review brief. A narrow change can use one focused check. The existing review
policy and budgets still govern when a round opens. Polling a posted request or
reconciling a saved result uses the original round.

After a package update, the first host launch applies shared integrations. In
local merge mode, a host launch with the base checked out compares the managed
block of tracked `AGENTS.md` in `HEAD` with the installed guidance. It commits
only the block update and preserves surrounding edits and unrelated staged
changes. With `auto_push`, it publishes only when origin's live base equals the
pre-refresh local base. With publication off or no origin, the commit stays local.

The launch snapshot carries commits, checkout repairs and deferrals under
`startup_guidance` in `workflow behavior --role coordinator`. Resolve the
reported condition and relaunch to retry. If `HEAD` is already current, a base
checkout can repair a stale, intact block without a commit or index change.
If the installed block appears in the current commit's history and the current
block is different and intact, update agent-box before retrying. Staged
`AGENTS.md` edits or malformed, edited or symlinked guidance defer a refresh
commit. A host launch can start a host or box session. Help,
diagnostics, shell launches and already-running sessions skip the refresh.

In GitHub merge mode, `workflow begin` includes a needed refresh as the first
commit of a new parent branch. If the refresh is deferred, begin uses the
original source and reports the reason in `warnings`. A change limited to
installing the package's exact workflow block adds no path or line review
trigger. `tracker setup --apply` writes the installed block explicitly and
commits setup files in local mode when Git allows it. If an editor saves a file
during setup, retry after setup reports the conflict. If the result lists
`commit_on_branch`, the coordinator must commit those files. Local mode reports
the reason under `commit_deferred`. GitHub mode uses a branch for a pull request.

Instruction-delivery tests verify which rules are supplied. They do not establish
that every model always follows them; bounded scenario checks provide separate
behavioral evidence.

## Stopping and resuming work

Stopping work does not automatically defer or block a task. The coordinator
must explain and obtain your agreement before changing its lifecycle,
assignment, priority or blocker relations for that reason. A failed check or
repeated difficulty is not permission. Existing agreement for the exact change
does not need to be requested again. Accepted code can wait in **In review**
while an external acceptance item remains open and prevents landing.

Save intended changes as explicit commits first. Pause refuses tracked or
untracked changes; it never stashes, resets, commits, merges or deletes work.

```bash
agent-box workflow pause 123 --reason "Waiting for a working test network" \
  --resume-when "The owner can run phone pairing" --push
agent-box workflow resume 123
```

Pause preserves the task's lifecycle, assignment and dependencies. It keeps the
task branch (and the root parent's branch for a subtask), verifies the saved
heads, and journals the reason and resumption condition. In a single checkout
it switches the clean checkout to origin's default base; it also works from
the base to retry a partially completed pause, and an occupied base worktree
requires releasing it first. A task in a managed worktree keeps that worktree
on its task branch and switches no other checkout; `workflow resume` continues
there. Other task branches are untouched. Foreign ownership and ambiguous
branch names require reconciliation.

Pause follows `workflow.auto_push`. Use `--push` to require a verified remote
checkpoint for this pause or `--no-push` to keep the checkpoint local.
Publication uses exact leases at origin's effective push destination and
rereads its heads before reporting `remote-verified`. If an automatic backup
fails, pause warns and reports `local-only` using the existing local refs.
Remove the retired pause-specific setting from any project overrides and use
`workflow.auto_push` or the command flags for publication policy.

On failure, inspect the reported current branch, Git refs and tracker journal
before retrying: a push or comment may have succeeded despite a lost response.
Pause never rolls back saved work. It does not change the base's commit or pull
new changes. Normal cleanup still requires integration proof for every ref;
even an incorrect Done status cannot authorize deleting unmerged commits.

Resume reads live origin and reuses existing local/remote branches, including
in a fresh clone. A rebased branch can resume when the live head is an earlier
tip in that branch's local reflog. Resume refuses missing work, stale-only
tracking refs, unknown or strictly ahead remote heads, and foreign ownership.
The verified live head takes precedence over a stale tracking tip for that branch.
If untracked files block a plain resume, preserve them or use
`workflow resume TASK --worktree` with worktrees enabled and the task branch free.
Resume claims the task through the normal begin path. Agents ask you before
resuming a task you deferred to Backlog. Read
its journal and run `workflow inspect` afterwards. Follow the reported
validation and review requirements. Handle any returned plan sync request.

## When something goes wrong

Workflow commands continue from what is recorded and refuse rather than
guess, so most can simply be rerun. The exception is a delegated worker,
which records nothing.

- **A delegated worker failed or was interrupted:** it may already have
  changed files. Inspect the working tree, keep or revert its changes, and
  only then delegate again with a brief that describes the current state.
- **Workflow says a task or target branch is held:** wait for the named
  operation and any managed child still running after its launcher exited.
  Leave the lock file in place. Once it is free, inspect Git and the tracker
  before retrying. If Plan sync is pending, use the original native result
  or reconcile verified tracker changes before starting another run.
- **A command stopped halfway** (network, tracker, a killed process): run the
  same command again. `finish`, `pr`, `land merge` and `land cleanup` check
  the existing integration, publication, PR or Done state and continue with
  the remaining steps.
- **Review stopped after two invalid answers or used its budget:** decide whether to
  continue, then run `workflow review-budget TASK --reason TEXT [--limit TOTAL]`.
- **A native reviewer answered after another round opened:** keep the original
  `result_command` with its explicit `--round=ROUND` so a late answer is rejected.
  Without that flag, `workflow review TASK --result FILE` uses the only pending
  native round, including under staged review.
- **A review answer could not be applied** (dirty tree, wrong branch, tracker
  error): restore a clean checkout of the task branch and run
  `workflow review-result TASK --round=ROUND --reconcile` to reuse the saved
  verdict without spending an attempt. Both `inspect` and `review` name the
  recovery command for that scope. If delivery fails, the error names the
  round and the private result file. An oversized managed report can invoke
  a scout if its summary is missing or exceeds the current limit. Follow the
  [delegation approval rule](#delegation-approvals).
- **Plan sync ended BLOCKED or ERROR:** it may have written part of its
  changes. Reread the affected tasks, then record what you verified with
  `workflow sync TASK --reconcile REPORT`, or resolve the decision with
  `ab-interview`. For managed runs, a scout may summarize the saved report
  or `REPORT` to fit the delivery budget.
- **A new clone or another machine has no recorded acceptance:** on the task
  branch follow `workflow inspect` to run validation and any required local
  review together, then retry landing.
- **The base already contains the work** (for example after a manual merge):
  only an independent review or your explicit acceptance of the complete
  implementation can complete the parent; its diff alone is empty.
- **A branch was already pushed from another machine:** `begin` adopts
  `origin/ab/<id>-…` when no local branch exists. If both branches exist
  and have diverged, resume requires the live head to be an earlier tip in
  the local branch's reflog.
