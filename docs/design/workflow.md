# Workflow design notes

For contributors. The user guide is [the workflow integration](../integrations/workflow.md);
this page records how its guarantees are kept and why. Observed CLI
interfaces are in the [native launch contract](native-launch.md), sources and
reuse decisions in [workflow design references](workflow-references.md).

## Evaluating role behavior

Use the product's verdict and plan sync outcome readers when scoring a replay.
Then check the result against observable state. For example, when a timed-out
sync agent already saved the description, success can mean appending one missing
journal entry. An unrelated entry and a correction already recorded are useful
controls. If a trial lost the final tracker state, leave that outcome ungraded.

In [the external study](https://github.com/rus364/agent-box/issues/129),
17 of 107 archived trial results lost their passing grade because the saved
evidence could not establish the outcome. The other 90 decisions held.
On matched partial writes, both the shipped instructions and a clarification
repaired 2 of 4 cases with Codex `gpt-6-luna/low`. The shipped text was retained.

| Role | What the replay established |
|---|---|
| Coordinator | An agent closed a task whose required input was unavailable. A checklist clarification and the original skill each met the full outcome in 6/8 matched trials. [Trial results](https://github.com/rus364/agent-box/issues/122) |
| Worker | Two of eight read-only trials claimed an edit. Comparing the file and running the public command caught both. Two alternative evidence prompts showed no repeatable advantage. [Trial results](https://github.com/rus364/agent-box/issues/123) |
| Reviewer | Both handoffs found all four seeded defects per arm. A navigation note lowered median output tokens but did not consistently reduce returned tool bytes. [Trial results](https://github.com/rus364/agent-box/issues/126) |
| Reviewer | With bounded nav/ pages, baseline codex gpt-6.2-sol/high already reported 4–5 findings on #141 6f750ac/643ce2a, while strict location parsing rejected 7/8 claude-haiku-5-5/high reports using backticked or ranged path:line citations. Accepting backticked and ranged locations restored 2/2 Claude parses (6/6 seeded defects); risk-scaled coverage, root-cause consolidation and reachable-failure severity criteria caught a missed cross-file bug on gpt-6-luna/high, consolidated 5 findings into 3 root causes on #141 6f750ac and dropped the concurrent-editor TOCTOU blocker on 643ce2a without losing deterministic defects. MiniMax failed auth preflight and was not exercised. [Trial results](https://github.com/rus364/agent-box/issues/146) |
| Sync | All 15 configured-route recovery trials produced the expected state and outcome, including a refused write and an uncertain save. Additional diagnostic reads affected efficiency. [Trial results](https://github.com/rus364/agent-box/issues/127) |
| Sync | A distinctive-term discovery hint reduced calls from 169 to 148 over six pairs. Uncached input rose in five pairs, including both history controls. [Trial results](https://github.com/rus364/agent-box/issues/128) |

## Branches and base

- Each task owns the branch namespace `ab/<task id>-*`, so the branch is found
  in Git, never recorded. A local branch wins; otherwise a branch already pushed
  as `origin/ab/<id>-*` is adopted with a tracking branch, so another machine
  continues the work instead of forking the base again. Two branches for one
  task, a local and remote name that disagree, or a local branch whose remote
  moved ahead stop the command instead of choosing.
- The base is origin's default branch, asked of the remote itself, because
  `refs/remotes/origin/HEAD` is only as fresh as the last fetch and a renamed
  default would keep receiving work at its old name. The local ref is the
  offline answer.
- The coordinator creates the parent branch from the base and each subtask
  branch from the parent. Without worktrees the coordinator integrates each
  subtask before starting the next. With `workflow.worktrees` it runs unblocked
  siblings and independent parents in parallel by default, each started with
  `workflow begin ID --worktree`, up to `workflow.parallel_tasks`. That limit is
  advice. A refusal would block an explicit user request or new work beside an
  abandoned task. Use the checkout shown by inspect for direct edits and run one
  implementation worker at a time in each checkout. Branch creation stays with the coordinator.
- Begin checks existing branch refs and the child's claim and transition
  before starting the parent. Claim and switch repeat their checks at the
  write boundary because tracker state and Git refs can change independently.
- Begin remembers the root ID for a newly created standalone or implicit parent
  branch. A child's existing creation record also identifies its root. A changed
  root blocks resume only when the selected parent branch exists and Git shows
  its tip is absent from the child. Once the child includes that tip, begin
  updates the recorded root so later parent progress can proceed normally.
- With worktrees enabled, plain begin from a different task's managed worktree
  or a checkout with uncommitted tracked changes uses a separate checkout.
  Otherwise an ordinary checkout can fork a child from a parent ref checked
  out elsewhere. Git switch protects colliding files and carries unrelated
  untracked files across.
- Finish rereads the parent under the family target-ref lock. From a managed
  subtask checkout it advances an unoccupied parent ref with compare-and-swap.
  Any subtask checkout can fast-forward a parent checked out elsewhere in place.
  Tracked or staged changes and divergent history block that update. Git checks
  whether untracked files would be overwritten and reports the paths it preserves.
  If a moved parent blocks finish, validate merges a conflict-free parent into
  a clean managed subtask worktree and then tests the merged head. Finish never
  merges, because nothing has tested the result yet. For conflicts follow
  [ab-work step 2](../../agent_box/skills/ab-work/SKILL.md#ab-work), then validate.
  Follow the review decision below for the new scope.
  Conflict resolution holds no integration lock and leaves other targets available.
- `workflow begin CHILD` records the initial head for a new branch claimed
  from Backlog or Ready. A separate `tracker claim` counts as a first start when the
  child is In progress, assigned only to the caller and has no branch or
  saved evidence. A child still at that head can finish without commits after
  validation and the configured review. Explicitly resuming In progress or
  In review work or adopting a remote branch leaves this evidence unchanged. Lost
  acceptance of an integrated change cannot be replaced by validating its
  now-empty diff: preserve the branches and restore the original acceptance or
  reconstruct the change. Missing creation evidence also prevents claiming that
  an integrated child began without commits.
- Child finish saves acceptance before integration and publication, so
  `workflow finish CHILD` can be retried after a failed Done write; it rechecks
  the accepted head, base and current review policy. With auto-push, finish
  publishes the parent tip containing the accepted child before Done. GitHub
  mode with GitHub integration requires publication. The other routes report
  the backup as advice.
- In either merge mode, auto-push also backs up the exact task head before
  validation runs. A missing origin is a quiet skip. An unverified backup is
  a warning and leaves validation and acceptance evidence independent. Backup
  transport failures report a short Git reason with URLs redacted. A validation
  command error or timeout includes the backup outcome. The live lookup reads
  the whole task namespace and refuses a different branch name. Like pause,
  validation can replace a divergent tip recorded in the branch reflog and
  preserves a strictly ahead tip even after a local reset.
  Backup pushes can start CI configured for every branch.
- Subtask inspect, begin, resume and finish report known parent drift in
  `parent_base_change`, including any conflict paths. The preview uses
  available Git objects and prefers the fetched default tip when it is ahead
  of or diverged from the local default. Local acceptance and landing use the
  local base, so in local mode its conflicts are reported first.

## Pause and resume

Pause and resume reuse Git namespaces and tracker ownership, with no persisted
pause-state schema or machine-readable tracker comments. Pause deliberately
does not change lifecycle: blocking/deferral requires a separate explicit user
decision. Checkpoint publication follows auto-push unless overridden. It
freezes the push URL, sends explicit object IDs with exact leases and verifies
live remote heads. A branch-specific reflog can prove an earlier tip after
a rebase. Pause and resume refuse unknown or strictly ahead remote tips as
checkpoint candidates. A failed automatic backup leaves a local-only pause
with a warning. Explicit `--push` requires verification. A regular
checkout returns to the base. A paused managed checkout keeps its branch,
as it does after cancellation or a crash. Retries read Git and tracker state
because a checkpoint or journal entry may already exist. Plain resume finds
the registered task checkout. If its directory is missing, resume checks
the registration again under the task locks and uses `--worktree` recovery.
Resume fetches missing remote objects without applying ambient fetch
mappings and passes the verified branch heads to begin. Begin checks the local
heads against that snapshot. Ordinary begin checks tracking refs.

For `--worktree` recovery, begin or resume reserves the planned checkout's
work lock. A container asks for a host retry because the missing path may be
outside its mounts. On the host, recovery verifies ownership, the surviving
branch and any retained Git index. A staged change preserves the registration.
Recovery removes only the verified stale entry because Git's repository-wide
prune can also remove user-owned registrations. Reconnect a moved checkout
with `git worktree repair PATH`.
Turning off `workflow.worktrees` prevents creating or recreating checkouts
while existing managed worktrees remain usable.

## Roles and delegation

- Native delegation inherits the coordinator's workspace, `.git` and
  credentials. The worker and scout contract also applies to managed
  delegation. Scoped managed runs carry private scope tools across provider
  fallbacks. Workers and scouts are only launched, never tracked.
- The scoped server returns guidance for a bad selector, missing file or
  unmet tracker prerequisite. In workflow storage, a missing entry directly
  in a granted reading directory or one of its ancestors gets a hint naming
  the matching directories. The reviewer can retry without losing the run.
  The hint earns no reading credit. Other rounds, existing ungranted entries
  (including dangling links) and private names remain protected.
  For unassigned paths, including private locations, and tracker tasks
  outside the read assignment, the server records the refusal and returns
  only a hint. The read delivers no data or evidence credit, so a completed
  report, verdict or sync outcome stands. A CLI permission refusal can also appear in the diagnostics of a
  complete answer. Unauthorized tools or commits,
  damaged evidence, unresolved task or comment reads, unexpected Git or I/O errors
  and out-of-scope or unconfirmed writes still prevent acceptance.
  Reviewers can report INCONCLUSIVE when they cannot read required evidence.
- A scoped worker records a pending file operation before entering the file
  tool. Each completed edit leaves a private marker keyed by tool and a
  digest of the normalized paths. A pending operation or a failed call that
  could match a completed edit prevents acceptance. A cancellation of a
  different operation remains diagnostic only.
- A managed `delegate` runs the selected candidate in a fresh process
  and prints its Markdown answer on stdout. The route, token usage, tool
  diagnostics and path of a private copy follow on stderr as one JSON line.
  The prompt asks for `## Done`, `## Evidence` and `## Limitations`. Workflow
  leaves the answer unparsed and records no run, so editing the task or
  committing while a delegate works affects no later command.
- A managed worker needs the task branch checked out. Managed CLIs inherit
  checkout locks until they exit. A managed Codex worker normally exits
  within seconds after its launcher dies. Scoped tool servers acquire the same open file descriptions over
  a private Unix socket before serving requests. This also covers clients
  that restart tool servers or close inherited descriptors. A new server
  cannot acquire the grant after the launcher exits. Tracker updates and
  comments hold the locks until their subprocess exits.
  The [model routing rules](#model-routing) decide which failed workers hand
  their edits to the next candidate.
- `workflow.worker.delegate` and `workflow.scout.delegate` (on by default)
  switch a role to `self` without emptying its list, which was the only switch
  and discarded the saved candidates. Off does not stop workers from taking
  the tasks parallel to the coordinator's own when worktrees are on and
  `workflow.parallel_tasks` is above 1: one session cannot implement several
  tasks at once, so refusing them left the limit unused. Launch pins and `--model` still delegate;
  the oversized-text summary reads the scout models directly and is unaffected.
- Managed scouts and automatic summaries share `workflow.scout.limit`.
  Each holds a per-checkout slot through the CLI and any scoped reader,
  including while waiting for the first model response. The coordinator
  counts its native scouts itself.
- Without `--write-path`, inspection and launch drop `agy`, `freehand` and
  `mcode` from the effective worker list, including a pin or `--model`.
  They report each skip in `skipped_candidates`, and launch errors name the
  skipped candidates and the grant option. If the list becomes empty, launch
  refuses before selection and shows the command with a grant placeholder.
  Explicit grants force managed execution even with `--native`.
  Each candidate gets the same scoped tools and cannot run project commands,
  even if availability or reserve checks remove the scoped provider.
- When weights can change the opener, inspection reports `balanced: true`
  without consuming a turn. For these lists,
  `for_this_session: balanced` defers the native decision to launch. Run the
  command shown in `managed` without `--native`.
- The plain `managed` command (no `--native`, no `--managed`) of a delegate,
  review or plan sync selects once after reserve filtering and any balancing.
  The pick alone decides; managed-only candidates elsewhere in the list do not.
  A `launch: native` handoff requires a pick the detected CLI can run with the selected model and effort,
  inherited speed and built-in API outside an `ext` session. A profile is
  eligible only if the installed file matches both its ownership digest
  and the current rendering, apart from the candidate's place in the list,
  which can change while a session runs. A Claude pick
  stays managed if `CLAUDE_CODE_EFFORT_LEVEL` or `CLAUDE_CODE_SUBAGENT_MODEL`
  is nonempty because either can override the profile. Safe mode hides custom
  profiles, so Claude picks also stay managed in `--safe-mode` sessions
  launched through agent-box, including print sessions.
  Review and plan sync also require non-default effort. A reserve fallback can
  therefore run natively although static inspection reported `managed`. The
  handoff names `profile`, `message` and `result_command`. MiniMax scouts require
  the complete foreground `task_call` to identify and verify the child result.
  Every handoff supplies `managed_retry` with `--managed`
  and the original `--model` if given. Run it as printed if the spawn tool
  lacks the requested arguments or spawning fails before work starts. If a
  native reviewer starts and then becomes unavailable, the coordinator runs `fallback_command`
  (`--managed --round=ROUND`) to skip that candidate. The command checks
  the pending native scope and retains list order after filtering without
  spending another balancing turn. A pinned final stage and a model the user
  named have no other candidate.
  Unknown sessions and `--managed` run managed.
- With workflow enabled, interactive `agent-box codex` and `--host codex`
  launches derive Codex's native capacity from the effective scout limit:
  V1 receives that many subagent slots and V2 one more for the coordinator (a
  limit of 6 sets `agents.max_concurrent_threads_per_session=6` and
  `features.multi_agent_v2.max_concurrent_threads_per_session=7`). These are
  launch-time overrides; `~/.codex/config.toml` is not written. Batch, managed
  and service commands (including `app-server`) and already running or
  independently launched sessions keep their own settings.
- Claude managed runs use `--safe-mode`, which keeps the user's hooks, skills,
  MCP servers and agents out of the context and also disables `CLAUDE.md`
  discovery. The repository's `AGENTS.md` and `CLAUDE.md` therefore travel
  completely in the prompt, with instructions to read nested files and
  `@path` imports. Read errors and invalid UTF-8 fail explicitly; text is never
  truncated. Symlinked instruction files are excluded with a stated limitation.
- Provider errors, including Claude's exit-zero error envelopes, are never
  findings or verdicts.

## Concurrency and recovery

Linked worktrees share task and target locks through the Git common directory
when their sessions use the same workflow state directory. Separate clones and
distinct `AGENT_BOX_WORKFLOW_STATE` stores have independent records and locks.
Tracker revisions still guard competing writes across clones, and lifecycle
comes from the tracker. Workflow takes task locks first, in ID order when
starting a subtask also claims its parent. `begin CHILD --worktree` locks
the child's checkout. It takes the parent checkout's work lock only to
create or recover the checkout or branch. A child can fork from the
committed tip of a verified local parent branch while a worker edits the
parent checkout. A finish or merge resolves the task's checkout, locks it
and reserves its integration target. An in-place update
also reserves the target checkout's work lock. A detached rebase or bisect
still occupies its recorded branch. Finish the Git operation before updating
that branch. Task, target, checkout work and review execution locks fail
immediately on contention.

Begin, finish, approval, PR creation, landing and Plan sync reserve the task.
A child finish reserves the parent branch, and a local or GitHub merge
reserves the base branch. Different task and target locks are independent.
Work locks, scout slots and handoffs stay with the checkout. Each task shares
its review execution lock and its budget and acceptance lock across checkouts.
A short family-wide lock serializes receipt writes and stream retention.
Retention skips pending rounds and captures owned by other active review
executions. A managed provider and its tool server can retain the task's
execution lock after its launcher exits. Plan sync reads its recorded commit,
so it can run while a different task uses that checkout.
Automatic scheduling uses a short task-specific record lock and preserves a
pending run with a queued request. The next run clears a queued after request
only if its recorded commit includes the queued commit. A queued before or plan
request reflects task text, so the next run that starts after it fulfills it,
while reconciling an earlier run never does.
Description updates wait on a separate family lock per destination task through
the revision check and write. A sandboxed native sync locks a prepared lock file
read-only; where that is impossible, it relies on the revision check alone.
Syncs updating different destinations can proceed independently.

A journal comment appends a human note without replacing the description.
Managed sync still requires a reread. If the update reply or a reread showed
the submitted text, a later description change does not block the journal.
The agent gets a hint to confirm its edit is still present. The tracker checks
the authorized task again before posting, and only a confirmed comment ID
clears the journal obligation. If neither the reply nor the first reread
showed the submitted text, the write remains unresolved.

A scoped Codex launch grants its checkout handoff directory and its Git
family directory inside the existing workflow-state mount. Workflow takes
exclusive family locks on writable descriptors, including on NFS. Ordinary
handoff locks coordinate through the pre-created checkout lock inode and an
exclusive lock inside the checkout's grant.

Managed task worktrees keep handoffs, execution scratch and work and scout
locks in `families/<family key>/worktrees/<checkout key>`. The Git common
directory keys the family. Each worktree path has its own checkout key.
The main checkout's family grant covers worktrees created after launch, so
their locks can be created on first use. Scoped and unscoped callers take the
same managed checkout lock and can pass it to a managed child. User-owned
worktrees keep their separate handoff and work storage. A main-checkout box
already mounts the task worktree files and their Git metadata at the same host
paths.

Task commands resolve a managed checkout from Git's registered worktrees and
the task branch namespace. A detached worktree is resolved by the task ID in
its registered directory name, keeping its checkout locks and handoffs.
Disagreement between the location and branch stops routing. Inspect reports
an in-progress Git operation. Validation runs with the task checkout as cwd. Workflow inputs supplied as CLI
paths, such as a review answer or PR body, are relative to the invocation
directory. Native handoffs also name the resolved checkout. When a managed
checkout lacks `.agent-box.json`, project configuration and the tracker binding
come from the main checkout. This covers task branches created before the
binding is committed. A file present in the task checkout takes precedence.
Inspect lists the family's managed worktrees with their branch, path, status
and work lock.
A held work lock also reports the task when known, the launcher PID, operation,
start time and managed child PID when available. A missing directory can still
have a held lock because its lock lives in the shared workflow state. A read-only
`review-result` can read the family receipt when the task directory is missing.

The family grant contains `evidence/` (including branch provenance),
`review-budgets/`, `review-inputs/`, `review-results/` and `plan-sync/`.
Each task has the same records from every checkout in the family. Begin and
resume keep using those records when the branch moves. Review descriptors
bind the family and retain the tracker binding, task, round and scope checks.
Previously checkout-keyed validation and review records remain on disk and
outside the current store. Tasks in flight at upgrade need fresh validation
and review evidence.

Contention names the holder and its operation when the lock has a holder
note. Managed providers, scoped tool servers and tracker write subprocesses
can retain the lock after the launcher exits. Wait for them to finish and
leave the lock file in place. If a reported worker PID is still running after
its launcher exits, wait for the worker or stop it. The operating system
releases the reservation when the last holder exits. Inspect Git and the tracker before retrying an
interrupted operation. After normal provider shutdown the runner can check
the private tracker receipts. It records `tracker-pending` and
`tracker-attempted` before dispatch. Only a confirmed pre-dispatch refusal
can retract the first attempt. Each completed write adds a digest of the action
and destination to `tracker-attempted`. A failed call matching a completed
write, or one that cannot be distinguished from it, prevents acceptance.
A pending write blocks another dispatch in the same turn. Confirmed and
outstanding writes go to the next agent, in this launch or a later one. That
agent may journal an outstanding update once it has reread the task. An
unconfirmed write ends the launch, since its tracker child can still run while
this launch holds the task lock. A later run gets that lock only after the
child exits.
If the launcher dies before checking, missing receipts prove nothing, so the
next agent rereads the tasks before writing.
A native sync agent holds no lock. Its pending receipt refuses a plain rerun,
while `--managed` states that it did not start or has stopped.
Submit the original native answer with `--result` while the
task's checkout is still at its dispatch head or the recorded commit. Otherwise,
verify the affected tracker text and record recovery with `--reconcile`.

## Plan sync

- The sync agent reads Git, documents and the live tracker itself, starting from
  the source decisions and finding candidates by changed paths, anchors, domain
  terms and relations. Scope bounds discovery; it does not read every task.
- It writes only for a concrete stale assertion, a decision changing scope or
  acceptance, or a missing or stale reference an affected task needs. No
  recaps, commit hashes, plan sync bookkeeping or copies of workflow instructions; no
  correction means no write. It preserves requirements, progress marks and an
  existing reference section's heading and location, uses the resolved tracker
  language for edited descriptions, and verifies
  saved text. Edit open tasks. For Unknown, require tracker evidence that the
  task is open. Done tasks supply historical evidence. Lifecycle, assignees, dependencies and progress marks
  never change.
- A scheduled run pins the recorded source commit when the checkout's HEAD
  lacks it and the commit is available locally. This covers cleaned-up task
  worktrees whose source is outside the current branch history after a squash.
  When the current HEAD contains the request commit, the run reads HEAD.
  In both cases the assignment loads repository instructions and their imports
  from the same recorded commit as project files. Local instruction edits
  cannot change the assignment or prevent dispatch.
- Auto after-events ignore changes confined to an intact, checksum-verified
  managed `workflow` block in the root `AGENTS.md`, comparing both committed
  versions; missing files or damaged blocks cannot qualify. Missing source
  commit evidence triggers inspection rather than a silent skip.
- Managed Codex, Claude Code, MiniMax and Antigravity use a private stdio MCP server
  for project reads, Git history and bound tracker operations. The server
  enforces the assignment. Its history tool accepts commits reachable from
  ordinary project refs or from the recorded commit. It resolves unique
  prefixes within that history. `HEAD` and omitted range ends name the
  recorded commit even after the checkout moves. Codex runs read-only
  with its shell disabled. Native agents inherit session permissions and
  follow the no-edit rule by contract. Description updates require a revision
  and a verification read.
- Managed Codex, Claude Code and MiniMax sync agents receive
  `AGENT_BOX_SYNC_EXECUTOR=1`. The launcher refuses nested sync for those
  callers before configuration, tracker access or locks. Managed Antigravity
  exposes only its assigned scope tools. The coordinator passes a task
  reference and scope, never assembled texts.
- Managed sync continues on the next candidate after any failure except a
  cancellation, three unusable answers or an unconfirmed tracker write. After
  possible writes the next agent gets the recorded updates. The stopped run is
  kept in the record as `previous_writes` and `previous_run`. If the new run
  cannot start, the stopped record is restored with `last_attempt`, so repeated
  failures lose nothing. When Codex
  completed its turn, the answer counts and an unfinished read stays a diagnostic.
  Exhaustion without possible writes leaves the original event and commit
  REQUIRED with the latest failure evidence.
  Receipts and queued requests live under `families/<key>/plan-sync` in the
  workflow state. They are keyed by Git common directory, tracker binding
  (including recursive scope and GitHub repository) and task ID. Rebinding
  preserves the previous project's receipt. `--reconcile FILE` updates only the local plan sync record
  with recovery evidence beside the original report, diagnostics, event and
  head. A managed run may send an oversized report to the effective scout.
  The summary records the scout route, usage and bounded tool diagnostics.
  Without a scout, the complete managed report is paged within the provider
  response bound. Inspection verifies the saved pages against the private
  report. If a read-only run fails and its report cannot be
  delivered, inspection still shows REQUIRED and the delivery error.
  Recovery can send only the new file. It gets the full delivery budget,
  and the original stays private if both reports would exceed that budget.
  Both paths checkpoint the private report as RUNNING until the outcome and
  its delivery can be saved together. Interrupted summaries remain recoverable
  through `--reconcile`, including a request to retry with REQUIRED.
  A new run over a RUNNING, ERROR or BLOCKED result continues from its recorded
  writes and keeps its request if it cannot start. Refusing that rerun only
  moved the same check to the coordinator. Repeating a completed after event at the same head requests nothing.

## Review rounds

- **Backend choice per round.** Without balancing, a local round uses the first candidate's
  native profile when it is available with the configured model, effort and
  speed, otherwise the managed command. Every provider's profile shares one
  name and runs that provider's first candidate, so the route names only the
  provider opening the list. `--native` reviews, plan sync and delegation
  refuse a session whose provider the route does not name. Session detection
  uses the MiniMax broker or the calling CLI's `CLAUDECODE`, `CODEX_THREAD_ID`
  or `ANTIGRAVITY_CONVERSATION_ID` marker. `inspect` reports the route as
  `for_this_session`. An earlier thread-limit error is not proof native
  launching is still unavailable. An empty reviewer list allows an
  independent native reviewer on Codex or Claude Code. MiniMax and Antigravity
  require a configured managed reviewer. A native result is taken on
  trust: its model and fresh context are the coordinator's word, but a round
  opened for a configured profile refuses an answer named as another
  provider, model or effort. Only
  the latest round can be answered, and a new round removes the input of an
  unanswered native one.
- **Answer format.** Read one `Verdict:` line and findings as
  `- [SEVERITY] path:line — text`. A missing line yields a null location
  while the Markdown retains the path. PASS keeps LOW observations as
  notes outside actionable findings and rejects higher severities.
  An ambiguous verdict or finding is never interpreted: its author gets one
  format-only turn to restate the answer.
  Native review reserves it in the pending round for the same session.
  Managed Codex and Claude disable session persistence. MiniMax and
  Antigravity use disposable profiles. All four get a fresh request with
  only the cleaned answer and format instructions, on the same candidate.
  Original evidence requirements still govern the repaired verdict.
  A valid response spends one attempt in total. A second malformed answer
  permits fallback without another repair on that candidate.
  `review --result FILE` defaults to the sole pending native round, even
  in staged review. The launch command includes its explicit round ID
  to reject late replies to a superseded round.
- **Input package.** The local handoff records base and head, a Git shortstat
  and a hash-bound manifest of temporary read-only evidence. `full.diff` and
  `changed-paths.txt` preserve Git's output bytes with color disabled and
  path quoting enabled. Reviewers enter at `nav/index-000001.txt` and follow
  bounded inventory, file, hunk and patch pages. For unindexed patches with
  recognizable headers, `sections-000001.txt` links directly to section and
  hunk positions in `patch-NNNNNN.txt`. Workflow checks the originals and the
  page set against the recorded scope before delivery and before accepting a
  result. The managed reader verifies each page digest before returning a full
  page or recovery slice. Reviewers report `INCONCLUSIVE` with the unresolved
  location if a required navigation page is corrupted or remains unavailable.

  `nav/checksums.sha256` lists page digests sorted by filename and is itself
  hashed in the manifest. `handoff.navigation` and `manifest.navigation` have
  O(1) fields as pages grow. Page construction and whole-ledger verification
  stream with O(1) auxiliary memory in patch size and page count. Construction
  uses the already materialized Git path inventory. The managed reader
  authenticates the ledger once per revision and uses O(log N) on-disk binary
  search to find each digest, where N is the page count. Cleanup authenticates
  the ledger against the manifest and descriptor, then checks each page name
  for membership by binary search before removing files. Managed lookup and
  authenticated cleanup use O(1) auxiliary memory in the page count.
  `manifest.json` and `descriptor.json` remain until after `nav/` is removed
  so interrupted cleanup can retry.

  Eager pages let native and managed reviewers follow the same links to
  verified, read-only files at the cost of preparation time and disk usage.
  An on-demand reader would save page storage and move rendering and
  integrity checks into the read path. Managed reviewers have the private
  scope MCP reader. Native Claude reviewers have only `Read`, `Grep` and
  `Glob`, so an on-demand CLI or private MCP reader would require a second
  navigation path for that route.

  The handoff omits checkmarks, tracker comments and conversation history.
  Only `task.md` and the brief are inlined. Related task descriptions,
  repository instructions, recorded validation and, for fixes, the previous
  report form one paged required reading derived from hashed files. Each description starts with its task
  number, ID and URL. The reviewer has read-only access and uses recorded
  validation as the test evidence. Required reading has its own delivery
  limit. Workflow cleans up owned artifacts after a result is recorded or a
  managed run fails. Oversized handoff metadata fails closed.
- **What the reviewer judges.** Only what the repository shows. Requirements
  about tracker state or operator actions are closed by the coordinator and
  listed as limitations, never findings or INCONCLUSIVE. A reviewer that
  judged tracker claims from the brief was rejected: the same change passed or
  stayed INCONCLUSIVE depending on the brief's wording. Complexity findings
  need a concrete present cost and a simpler behaviour-preserving alternative;
  style and hypothetical futures do not block PASS.
- **Acceptance belongs to code.** Validation, review and human acceptance are
  recorded for the head and base commits, and the pair is stored with them: it
  still names the original diff after the base fast-forwards past the head,
  where Git can no longer derive the fork point. Validation always needs the
  exact pair. Starting a rerun withdraws that pair's successful validation
  under the acceptance lock. A failed or interrupted run leaves the review
  intact. Task edits retire nothing. Evidence is a disposable local cache.
  Another machine may need to validate and review again.
- **Carrying acceptance.** Re-keying evidence keeps the latest round ID and
  fork, the head accepted by a threshold, or a project-bound approval source.
  Opening a round replaces the ID before dispatch, even on failure. The latest
  applied, unexpired receipt must match the family, tracker binding, task,
  round and scope. Recheck the incremental threshold and final reviewer under
  current policy. Every hop compares directly to the original accepted head R
  over F. A carried outcome never becomes a new PASS or spends an attempt.
  Already integrated work still needs the original integration proof.
- **Git proof.** F must precede the new fork F′, which must be in H. Compare
  H's tree with the conflict-free output of `git merge-tree --write-tree R F′`.
  The integration preview and this comparison use the original objects without
  replacements or grafts. A temporary bare repository of the same object format
  reads the project through an alternate object directory, with no templates,
  inherited Git settings, global or system configuration or external attributes.
  This prevents executing a project merge driver, even if configured mid-check.
  Refuse custom drivers, merge or rename options, external attributes, missing
  history, older Git without this operation, conflicts and tree mismatches.
  Intersect the paths changed in F..R and F..F′ without rename detection so
  both names count. Sensitive paths override ignores. Any remaining overlap
  requires review of the interaction, including disjoint edits in one file.
- **Focused review.** A task's first round, `--whole-diff`, INCONCLUSIVE and
  unusable evidence get the whole diff. After NEEDS_WORK the delta starts
  at the latest reviewed head, mechanically merged with F′ if needed.
  For base overlap, inspect the base edits in the shared files against H.
  Local navigation and managed reading receipts cover `delta.diff` and
  `delta-paths.txt`. The full originals remain available. A fix and overlap
  together also supply `base-overlap.diff`. Managed reviewers must read each
  nonempty assigned patch separately, even when only the base changed. Each
  focused receipt names its source and last whole round. A PASS covers H. The same
  rule applies to the selected final reviewer, whose first review after an
  ordinary PASS is whole.
- **Accumulation.** Compare the net delta from the last whole round, excluding
  base movement in the same way. Fall back to whole if a production path was
  outside that round, a binary changed or additions plus deletions exceed
  **one third** of that round's changed lines. Tests are exempt from both
  counts and the path boundary, and remain in the review patch. Count both
  sides of renames. An earlier report that exceeds the required reading
  budget also restores whole review. This rule picks the scope of a required
  round. `workflow.review.incremental` is the user's own decision that a small
  delta needs none, and still counts from the latest applied round. The cutoff is a heuristic from the [recorded #113
  rounds](#navigation-measurements). In rounds 10–12, patch and inventory
  reads (142–187 kB) accounted for roughly a third of reading volume alongside
  311–412 kB of related reads. Limit cumulative fresh code to that share
  before asking for full context again. Those measurements describe reading
  volume. They do not measure fix sizes or token savings.
- **Next step.** `workflow inspect` derives it from what is recorded for this
  head, not from the shape of the cycle. `scope` is null until the expected
  task branch is clean.
- **Paths.** `sensitive_paths` and `ignored_paths` are `fnmatch` globs on the
  repository-relative path, also tried with a leading `/`; `*` matches across
  `/`. A rename leaves the counts only when both names are ignored; a path in
  both lists counts and triggers review. Ignoring never changes `always`,
  labels, scope, validation or the diff a reviewer reads.
- **Incremental economy.** With `review.incremental` set, the triggers run on
  the delta from the task's own latest applied round (PASS, or NEEDS_WORK with
  no finding above the level) to the current head. `max_files` does not apply
  there, because a fix and its test already count as two. A delta that triggers
  nothing is accepted by that round's threshold, never a PASS. The delta always
  starts at the reviewed head, so small steps add up. A parent's first review
  is always of its whole diff; subtask rounds never shorten it. Stale,
  superseded or INCONCLUSIVE rounds, expired results, non-descending history
  and already-integrated parents use the whole diff.
- **Dismissals.** With incremental review enabled and Final review off, the coordinator can use
  `review-dismiss` for findings rejected with evidence up to `review.dismiss` (`off`, `LOW` or `MEDIUM`).
  The applied result index keeps numbered reasons apart from the sealed verdict and report. Current policy
  filters the findings before the delta check and allows an empty delta when a dismissal counts.
  The same acceptance travels across clean base moves. The next round receives the reasons as context
  and evaluates its own findings independently.
- **Budget and failures.** `max_rounds` counts received verdicts. Opening a
  round retires prior acceptance without charging either counter. Only a
  round that fails with an invalid review answer increments the streak.
  A managed verdict without required evidence counts unless it is INCONCLUSIVE.
  A received verdict clears it. Launch errors, unavailability, quota, timeout,
  interruptions and abandoned rounds leave it unchanged. Two invalid rounds
  or exhaustion of the verdict budget require a user decision. Budget state
  is keyed by Git family, tracker provider, server, project and task and
  survives scope changes and restarts. `review-budget` clears the streak
  and its optional `--limit TOTAL` sets an absolute ceiling.
- **Locks.** Opening a round retires the previous PASS and ordinary approval
  under the budget lock, even if it later fails. Staged review preserves
  explicit approval of the exact scope. Result ingestion accepts only the
  latest pending round, so late or replayed results cannot restore acceptance.
  Finish and landing consume freshly reread evidence under that lock.
- **Human acceptance** (`approve`) records head, actor and reason; it is a
  coordinator contract, not authentication of the human.
- **Usage counters.** Codex counters, including cache-write input and
  reasoning output tokens, come from JSONL; Claude's from the result envelope.
  A CLI's own cost figure is not kept: for an external API it is an estimate,
  not the bill.

### Navigation measurements

Local fixture measurements cover navigation preparation, hash verification and
cleanup on the patch shapes exercised for #114. Disk usage includes
`checksums.sha256` and excludes the retained Git originals. Memory is peak
traced allocation for the reported phase.

| Fixture and patch size | Pages / files | Disk, logical / allocated | Prep (peak memory) | Verify (peak memory) | Baseline cleanup | Max page (bytes / lines / bytes per line) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 23 files, 110 hunks (111,433 B) | 24 / 25 | 133,536 B / 200,704 B | 34.2 ms (412 KiB) | 3.7 ms (283 KiB) | 1.3 ms | 5,821 / 96 / 174 |
| 32 MiB single line, plain UTF-8 (33,554,477 B) | 4,876 / 4,877 | 35.5 MB / 40.3 MB | 1.13 s (732 KiB) | 496.5 ms (283 KiB) | 175.6 ms | 7,241 / 17 / 996 |
| 32 MiB single line, escaped NUL and invalid UTF-8 (33,554,477 B) | 4,876 / 4,877 | 35.5 MB / 40.3 MB | 1.24 s (733 KiB) | 492.2 ms (283 KiB) | 223.5 ms | 7,249 / 17 / 996 |

The synthetic 23-file fixture reached the final file's hunk in two reads
(`index-000001.txt` then `f0023-p000001.txt`). Both 32 MiB fixtures
reconstructed the patch byte for byte.

On the 32 MiB single-line fixture, the first managed read took 25.4 ms
(337 KiB peak traced memory), including ledger authentication. Reading all
4,875 patch pages consecutively took 1.98 s total (0.407 ms/page) using
O(log N) on-disk binary search. Authenticated cleanup took 1.14 s
(375 KiB peak traced memory).

Before bounded navigation, both local entry points packaged a four-file
fixture in 10–15 ms (13,873-byte handoff, 77-byte required page, 32,612-byte
patch). Managed Codex review #113 (round 13) saved a 17,081-byte handoff and
13,091 bytes of required reading in four pages, alongside a 184,053-byte
patch. Rounds 10–12 returned 142–187 kB per round for diff and inventory
reads and 311–412 kB for source, test and documentation reads. Provider counters
reported 2.37–2.60 million input tokens, including 2.21–2.45 million cached
input tokens, and 9.6–10.7 thousand output tokens. Observed wall times were
about four minutes per round. A transport or provider-token comparison for
bounded navigation requires matched reviewer runs. Native result ingestion
records the verdict without provider usage or reviewer wall time.

## Model routing

- Worker candidates that need write grants are excluded before usage probes,
  reserve checks or weighted selection when no grants are supplied. The
  remaining list retains its path, tier, pin status and fallback order.
- Global `workflow.balance.mode` is `off` by default; ordered selection stays
  unchanged. `weighted` uses static vendor shares in `workflow.balance.weights`:
  `codex`, `claude`, `mcode`, `agy`, `freehand` or a configured external API name, each a nonnegative whole
  number. A session drops weights of APIs it cannot reach. Unknown names and weighted mode without a positive weight are errors.
  Weights describe subscriptions; usage-score argmax herds onto lagging data,
  while random allocation produces streaks.
- A candidate is unavailable when its CLI is missing or, for a subscription
  model, any applicable shared or model-specific usage window has remaining
  percentage at or below `workflow.reserve_percent` with a future reset.
  This global setting accepts whole numbers from 0 through 99, defaults to 5, and
  applies with or without task tiers; 0 skips only exhausted windows. Session
  pins and external API candidates bypass the reserve. If all candidates are
  excluded, the error names the list path and reserve. Explicit `--native` on a
  configured list checks the opener before creating a handoff, round or plan sync
  record, without consuming a balance turn. If excluded, it refuses with the
  reserve and managed command, which selects a usable fallback, handed off
  natively when the session's profile runs it exactly, or reports that all are
  excluded. An empty reviewer list has no candidate to filter. A failed
  live refresh keeps cached usage evidence and exits nonzero; a failure without
  such evidence excludes nothing. Provider APIs may lag regardless of cache.
- After filtering, two or more positive-weight vendors use smooth weighted
  round-robin: add each weight to its credit, choose the largest credit (ties
  follow the vendor's first candidate in the list), and subtract the total
  weight from the winner. Its first usable model opens; every other usable
  candidate remains a fallback in list order. Zero or missing weights never
  open a balanced run; a sole eligible vendor opens without a counter change,
  and with none list order stands. Counters pause, not reset, while fewer than
  two vendors are eligible: the skew stays within one rotation. Pins bypass balancing.
- Credits persist per role and effective tier (`none` when untiered) in the
  global `WORKFLOW_STATE/balance.json`, independently of tasks and repositories.
  Changed eligible weights reset that key. A blocking global lock protects each
  atomic private write; malformed, unreadable or unsupported formats are refused.
  Credits use an equivalent exact integer scale to avoid float overflow/drift.
  When multiple weighted vendors remain eligible, launch selection consumes
  one turn whether it returns a native handoff or runs managed. Inspection
  reports `balanced: true` for multiple positive vendor shares or a sole
  weighted vendor behind the opener. The
  [role's launch route](#roles-and-delegation) determines whether that
  selection can return a native handoff.
- Every managed role can advance on a recognized initial API rejection. Claude
  must report an unsuccessful first API turn with zero usage and no model activity.
  Codex must end its first turn with a recognized provider error and no agent
  items or final answer. [Plan sync](#plan-sync) also uses the tracker receipts
  to determine whether a failed attempt was read-only.
- The candidate that ran decides what happens next, never the other entries of
  its list. An earlier rule restricted a whole list once it contained a
  scoped CLI, so one entry stopped the work of all others.
- Scouts and reviewers only read, so any failure moves to the next candidate
  with the original assignment and evidence grants. A valid verdict never does.
- A worker that lost its provider after editing hands over: the next one gets
  the changed files and commits and continues. A timeout stops the list because
  another full limit rarely finishes an oversized assignment. Edits with an
  invalid answer or a denied operation stop it for the coordinator's check.
- Three runs that end without a usable answer stop the list. The assignment is
  then the likely cause, and each further model would spend the same again.
- Cancellation stops the provider group and the candidate chain. A handled
  review stop clears the reservation and leaves the abandoned round available
  for diagnosis.
- `other_vendor_first` orders candidates by vendor: an external API name, else
  the CLI. Workflow does not track commit authorship, so the coordinator names
  authors with `--author`; without it inspect reports `authors-required` and a
  managed review refuses. Pins, cloud reviewers and empty lists are not
  reordered. Balancing stays within the usable non-author group; only when
  none remain can the author group open a balanced run. Authors stay last.
- `config apply` installs native profiles with exact model and effort per CLI
  and role (`ab-scout`, `ab-worker`, `ab-sync`, `ab-reviewer`, and
  `ab-worker-N`, `ab-sync-N`, `ab-reviewer-N` for nonempty tiers), each from
  that CLI's first eligible built-in candidate. An empty project tier selects
  the saved role profile. An exact pinned profile takes priority.
- Codex applies profile pins after spawn arguments. For a different built-in
  worker or scout pick with non-default effort, including a reserve fallback
  or a one-launch `--model`, workflow can use `ab-worker-unpinned`
  (workspace-write) or `ab-scout-unpinned` (read-only). Both omit model and
  effort. The coordinator starts a fresh agent and passes the handoff's
  `spawn_options` explicitly as `model` and `reasoning_effort`. If the
  required profile is missing, edited or stale, the pick runs managed.
- Codex's `ab-reviewer-project` disables automatic memories and leaves model and effort
  unset. With a configured reviewer whose shared profile does not match, the
  coordinator confirms supported pairs with `--project-native MODEL EFFORT`;
  the handoff selects a pair and the round checks it on submission. With an
  empty reviewer list, Codex uses this profile without selecting or checking a
  pair. Other configured roles and CLIs require a matching saved profile.
- Agent-box removes intact profiles it no longer defines.
  The CLI confirms live support when it spawns
  the agent. Sessions launched through `ext` use managed runs to restore the
  built-in environment because native children inherit the external API.
  Effort `default` omits the override; it is not a literal provider value.

## Local landing

- A host launch in a local base checkout refreshes tracked `AGENTS.md` from
  its committed version. An isolated index builds the owned change with the
  user's Git identity and a guarded ref transaction advances the local base.
  When the installed marker appears in reachable `AGENTS.md` history and the
  current block is intact and differs, the project keeps the newer guidance.
  A failed history read defers the refresh.
  With `auto_push`, the candidate commit is pushed with a lease on the old base
  and confirmed on origin before advancing the local base. An unreachable or
  different live base defers the refresh. The checkout update preserves unstaged
  project text and leaves other index entries alone. A race after publication
  is reported with the commit to reconcile.
- Explicit local setup writes its files for a later commit when a Git
  precondition prevents committing. Managed-block integrity and regular-file
  checks still apply. A reconciliation error after the ref advances is raised.
- `land merge` runs in the parent's checkout, which it finds from any checkout
  of the repository. Under the base's family target
  lock it verifies that the local base can fast-forward to the exact accepted
  head. From a separate task checkout it advances an unoccupied base ref
  directly or fast-forwards its occupant in place. Local landing can find a
  user-owned task checkout by a unique checked-out branch in the task namespace.
  With a separate checkout the task stays on its branch. The single-checkout
  route returns to the base branch after a local fast-forward.
- A dirty or diverged base checkout is preserved. With publication enabled,
  an otherwise fast-forwardable base held by a dirty checkout may land by
  publishing the accepted head and reporting the local copy behind. A local
  base that diverged after acceptance may also land by publication when live
  origin is still at the reviewed fork; the local ref and its checkout stay
  unchanged and the result asks for reconciliation. With publication off,
  both block landing. Inspection reports the local divergence even when
  publication might succeed. Validation in a managed worktree merges a
  conflict-free moved base. Otherwise integrate it on the task branch, validate
  and follow the carry or review decision.
- Landing publication pushes only the accepted base head to the unique effective
  origin, after checking the live default branch and fast-forward ancestry,
  with force, mirror, tag and submodule side pushes disabled. Unknown or
  diverged remote heads and server rejection stop completion. Afterwards only
  the remote-tracking ref selected by origin's fetch refspec is updated, using
  its earlier value as a compare-and-swap guard; fetch and push URLs must match
  after rewrites, and unsuitable mappings are skipped. `publication.tracking`
  reports `updated`, `skipped` or `failed`; a tracking failure never repeats
  the push, blocks Done or touches another branch.
- The command is idempotent: a failure keeps the branch and any integration in
  place, and rerunning continues from the failed step. When the local base
  contains the accepted head, the retry skips local integration. With publication
  enabled, if live origin contains the accepted head, the retry skips local
  integration and the push, even if the local base is behind. It reconciles
  the tracking ref to the verified live tip using the same mapping and
  compare-and-swap guards. A retry proves acceptance from the two recorded
  commits, so the current policy still applies to the original diff.
  A guarded fast-forward records the fork in the target reflog for both
  parent and child integrations. While that acceptance still holds,
  validation, review and approval direct the caller to retry completion.
  A publication retry checks the current local tip for movement and pushes
  only the accepted head, even when later commits also exist locally.
  When acceptance has to be reconstructed after integration, it requires an
  independent PASS or explicit human acceptance of the complete implementation.
  Unclear scope is INCONCLUSIVE. If Done was recorded before an after-sync
  request was saved, recovery prefers the task checkout's validated head once
  the local or live published base is confirmed to contain it.

## GitHub landing

- `workflow begin` applies the same guidance history check when preparing the
  first commit of a parent branch. A deferred refresh leaves the branch at its
  original source and adds a warning to the begin result.
- `workflow pr` and `workflow land` run in the parent checkout, which they
  find from any checkout of the repository. PR publication uses the parent
  branch. One PR represents the complete parent. Commands
  find it by head branch and base without storing its number. An existing open
  PR is reused and a merged one answers a repeated merge. When a reused branch
  has several merged PRs, the one that merged its current head is used; several
  open PRs, or several merges of one head, stop the command. New work after a
  merge gets its own PR. PR creation checks this history before pushing
  so a retry cannot recreate a branch removed on merge.
  If publication succeeded before PR creation failed,
  retry to complete PR creation from the verified parent head.
- Completion from a merged PR requires its merged head to equal the branch's
  current head, since squash and rebase merges rewrite commits and head
  equality is the only honest test.
- A merged PR proves integration, not acceptance. A human `APPROVED` on the
  current head counts only when observed before the merge, read from the
  reviews endpoint, which alone reports the reviewed commit and whether the
  account is a person: an app's approval is not acceptance, or a cloud
  reviewer could accept work by pressing a button instead of answering.
- Branch protection is never bypassed; merge-queue entry is not completion.

## Branch cleanup

- Finish and landing attempt managed worktree removal before optional ref
  deletion. They reuse the integration proof below and require an owned
  registration, an unchanged branch tip, a clean checkout, and its work
  reservation. Parent cleanup takes a non-blocking family task lock for each
  Done descendant before touching its checkout or refs. A running Plan sync
  keeps that descendant intact and the result gives a cleanup retry. Cleanup
  also reserves every scout slot for that checkout and
  the task's review lock through removal because managed scouts and reviewers
  can run from a private directory.
  An unfinished Git operation and index flags that can hide local changes
  preserve the checkout. Ignored paths can be removed if they match the
  built-in list of tool caches and installed dependencies (general output
  directories such as `build/` are not on it), match the project's
  `workflow.cleanup_ignored_paths`, or are regular files byte-identical
  to the corresponding files in the main checkout. Other ignored paths
  preserve the checkout. The result names up to ten paths and gives the manual
  removal command to use after saving local files. Non-force Git removal
  checks the registration, Git lock and final working tree state.
- The cleanup settings come from the main checkout's project configuration,
  unlike other settings, which come from the task checkout. A task branch can
  predate a change to them. Its stale copy would keep declared output or delete
  branches the project now keeps. An invalid main configuration, or one
  that a box cannot see, preserves everything and leaves Done intact. A
  command started in the checkout with the invalid file is refused before any change.
- The invocation directory and current directories of visible processes
  protect live checkouts. A workspace container cannot see processes outside
  its namespace. Cleanup there relies on the workflow locks shared with the host:
  removing a clean, integrated checkout loses no committed work, while deferring
  to the host left a checkout behind after every subtask. `land PARENT cleanup`
  retries managed worktree and branch cleanup over the live hierarchy.
  If a box cannot access origin's filesystem path, the remote step reports
  `skipped` with the host retry command. Local cleanup proceeds independently.
- Candidates come from each task's namespace in Git (and live origin refs for
  remote cleanup), never guessed from titles. Ambiguous names, symbolic refs,
  the base, the current branch and branches used by any worktree — including
  the remote copy of a locally checked-out branch — are preserved with a
  diagnostic. Cleanup never switches branches.
- Unfinished descendants get read-only discovery. It reports `preserved`,
  `absent`, `skipped` or `error` with candidates when available. Hierarchy
  read failures appear in `cleanup.descendants_error`.
- **Proof.** GitHub landing needs one exact merged PR with merge timestamp and
  commit; the parent tip must equal the merged head and descendant heads must be
  its ancestors, so squashing the parent does not erase their proof. A missing
  parent ref can recover proof from a unique merged PR in its namespace.
  Cleanup checks every page of open and merged PRs into the base. Local
  landing needs every head to be an ancestor of the local integration target
  and requires the live published base for remote cleanup. Subtask finish in
  either mode requires the head in the local parent and proves remote inclusion
  through the live published parent or default base at the same destination.
  Missing integration evidence preserves the remote branch.
- **Deletion** compares the expected head: `git update-ref --no-deref -d REF
  EXPECTED` locally and an exact `--force-with-lease=REF:EXPECTED` with one
  deletion refspec remotely. The push URL must be unique and unchanged by
  chained rewrites; tag following, submodule and mirror pushes are disabled for
  that command. Worktree occupancy is rechecked just before deletion.
  When origin's fetch and push destinations match and its fetch mapping names
  the matching `refs/remotes/origin/` ref, cleanup removes that ref with a
  compare-and-swap against its observed value. The value must be the deleted head,
  its ancestor or a tip recorded in the local branch reflog, since backups pushed
  by URL do not advance the ref. If origin already lacks the branch,
  cleanup applies the same integration proof to the tracking head before
  deleting it. `remote.tracking` reports the tracking deletion attempt separately
  from the remote status, including failure when the ref moved.

## Cloud review in the pull request

- Explicit `workflow review PARENT --managed` runs the configured local
  reviewer candidates in the normal review budget and saves a managed receipt.
- On a head with no request, `workflow review PARENT` publishes one comment
  asking `@codex review` or `@claude review` for that exact commit; later runs
  read the answer back. A request in the thread counts only when its text is
  one recorded for this task in the Git family, matching the scope and reviewer word for word,
  because anyone may comment. It offers no example verdict, since examples get
  copied back. A round whose own request is not listed yet publishes no second
  one; the wait budget ends it if the request never appears.
- Focused Claude requests name the comparison commits and overlapping paths.
  For fixes, Claude needs the previous public answer in this PR. Private
  reports and answers on other PRs trigger whole review. Codex always gets
  the whole PR because its answer cannot signal INCONCLUSIVE.
- The request quotes the task descriptions and the brief, because the bot reads
  only this comment and a PR body is the author's summary, not the
  requirements. Approval for publication includes GitHub and the PR's audience.
  Quoted mentions are defused, so a card naming `@claude` cannot
  start a second, paid review. A request over GitHub's comment limit is refused
  before publishing.
- Pins the bot cannot honour are refused first: `github_model`/`github_effort`
  for Codex, and for Claude any value not already in the `claude_args` of the
  workflow step that uses the Claude Action.
- **Claude's answer**: a `claude[bot]` comment ending in `Reviewed-Commit`,
  `Reviewed-Base` and one `Verdict:` line, findings in the reviewer form.
  Progress checklist lines are not findings. Missing base evidence fails
  the answer. An ambiguous verdict or finding triggers one follow-up referencing
  the original answer and both commits. The reservation prevents duplicate
  posts while the comment is absent from the listing. Retry only if `gh`
  could not start or GitHub refused the post with HTTP 4xx. Other failures
  leave publication uncertain and keep the reservation. A repair must answer
  the same scope after that follow-up.
- **Codex's answer**: a COMMENTED review bound to the commit with priority
  badges (P0 → CRITICAL … P3 → LOW), otherwise a comment naming the reviewed
  commit; nothing attached means PASS. Only what it attached after the request
  counts; its prose and 👍 reaction are never parsed. Because Codex names only
  the commit, a head already asked about another base cannot be asked again.
- Only answers published after the request and naming this commit count.
  After `wait_seconds` of silence, the poll closes the round without charging
  an attempt or failure. The local command uses `--managed` for a configured
  list or `--native` for an empty list when the session supports it. Both
  bypass further PR polling. If neither route is available, the poll names
  the missing reviewer setting. The coordinator reports the switch and runs
  the command within scope, obtaining consent first for any uncovered transfer.
- Live verification on 2026-09-17 read both bots' answers on a throwaway pull
  request and recorded a verdict end to end. The `Reviewed-Base` line was added
  later and has not been observed live; publishing and the timeout are covered
  by tests only, because the bots answer for real money.

## Saved results and failure artifacts

- Completed native and managed reviews save a private immutable receipt before
  input cleanup or applicability checks, so `review-result --reconcile` can
  apply the saved verdict later. An oversized managed report can use the
  effective scout route when its saved summary is missing or exceeds the
  current limit. Applied rounds never apply twice;
  changed code, a moved base or a newer round keep the answer but cannot accept
  work, even after old refs are restored. A missing first budget-index write is
  recovered by task and round identity after checking the receipt's `.seal`.
  Inspection previews that recovery. A result lookup persists the index and
  counts the verdict once. A new review of the same scope points to
  reconciliation until application completes. An unavailable budget stays
  unknown and blocks application. A receipt is
  operational evidence, not an unforgeable credential.
- Receipts live in `WORKFLOW_STATE/families/<family>/review-results`
  (directories 0700, files 0400), with up to 20 per bound task, 8 MiB each,
  32 MiB per family and a seven-day lifetime. Pruning removes only verified
  owned files. The newest receipt of each task and the whole-diff receipt it
  references have priority over older history. The per-task budget index also
  retains that whole-diff entry. Age applies to every receipt, and the family
  byte limit removes the oldest protected receipts if necessary.
- All managed runs sample stdout, stderr and the result file every 100 ms
  and check again after group shutdown. A file over 128 MiB stops the run
  without accepting its output. Bursts can exceed that threshold between
  samples. The final response limit remains 4 MiB.
- Raw managed reviewer streams go to
  `families/<family>/review-results/streams/<task>/<round>/<run>`, read-only and cut to
  8 MiB once finished. Completed captures have a separate family limit of
  20 runs, 32 MiB and seven days. Done removes the task's captures once its
  review lock is free.
  A failed removal is reported as `review_streams_error` and leaves
  the task Done. If the host denies durable capture for an authorized round, the
  scoped runner uses anonymous captures and reports `raw_streams: temporary`.
  Managed MiniMax and Antigravity runs, named endpoints, explicit provider keys and
  authenticated proxies skip raw stream retention and capture stdout
  and stderr in unnamed files. Only failure metadata is retained on error.
  For anonymous Codex capture, the completed turn supplies the final agent message and usage through JSONL.
- Any failed managed run, workers and scouts included, writes
  `provider-failures/<id>.json` under global workflow storage (0700/0600) with safe metadata and
  base64 prefixes: up to 1 MiB each of stdout and the final result file and
  64 KiB of stderr, from responses limited to 4 MiB. Prompts and commands are
  not kept. Anonymous review captures and authenticated agent-box proxies retain only failure metadata.
  At most 20 artifacts (about 55 MiB); older than seven days or
  excess files are removed when the next one is saved. If the host denies saving diagnostics,
  routing still receives the original failure.

## Model speed

- `standard` and `fast` always use managed CLIs. Codex 0.155.1 overwrites a
  native child's service tier with the root session's after applying its
  profile, and Claude native profiles inherit speed, so a profile cannot pin
  speed. `config apply` installs native profiles only for `inherit`.
- Managed Codex passes `service_tier="default"` with `features.fast_mode=false`
  for standard (Codex omits the tier on the wire) and `service_tier="fast"` with
  `features.fast_mode=true` for fast, keeping `--ignore-user-config`; Claude
  passes `--settings '{"fastMode":false|true}'`.
- Fast is accepted only for known models: Codex `gpt-6-astra`, `gpt-5.6-sol`,
  `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-5.6`, `gpt-5.5`, `gpt-5.4`; Claude
  `claude-opus-5`, `claude-opus-4-8`. Unknown models are refused to avoid a
  silent switch; Claude Fast on third-party clouds is unsupported. External
  API candidates support `inherit` only.
- Sources checked 2026-09-22:
  [Codex schema](https://learn.chatgpt.com/docs/config-schema.json),
  [Codex 0.155.1 native spawn](https://github.com/openai/codex/blob/rust-v0.155.1/codex-rs/core/src/agent/control/spawn.rs),
  [Codex speed](https://learn.chatgpt.com/docs/agent-configuration/speed),
  [Claude Fast mode](https://code.claude.com/docs/en/fast-mode). Tests prove
  configuration and request construction, not entitlement, billing or
  delivered acceleration.
