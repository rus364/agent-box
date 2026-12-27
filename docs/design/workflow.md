# Workflow design notes

For contributors: the decisions behind the guarantees in
[the workflow guide](../integrations/workflow.md) and why. See also the
[native launch contract](native-launch.md) and
[design references](workflow-references.md).

## Evaluating role behavior

Score a replay with the product's verdict and sync outcome readers, then check
observable state: a timed-out sync that already saved the description may only
need one missing journal entry. If a trial lost the final state, leave it
ungraded.

| Role | What replays established |
|---|---|
| All | [External study](https://github.com/rus364/agent-box/issues/129): 17 of 107 archived results could not be established from the saved evidence |
| Coordinator | A task with an unavailable input was closed anyway; neither a checklist clarification nor the original skill did better than 6/8 ([#122](https://github.com/rus364/agent-box/issues/122)) |
| Worker | 2 of 8 read-only trials claimed an edit; comparing the file and running the command caught both ([#123](https://github.com/rus364/agent-box/issues/123)) |
| Reviewer | A navigation note lowered output tokens, not reliably tool bytes ([#126](https://github.com/rus364/agent-box/issues/126)). Risk-scaled coverage, root-cause consolidation and reachable-failure severity caught a missed cross-file bug and dropped a race blocker without losing seeded defects; strict location parsing had rejected valid backticked and ranged citations ([#146](https://github.com/rus364/agent-box/issues/146)) |
| Sync | All 15 recovery trials reached the expected state ([#127](https://github.com/rus364/agent-box/issues/127)). A search hint cut calls but raised uncached input ([#128](https://github.com/rus364/agent-box/issues/128)) |

## Branches and base

- A task owns `ab/<id>-*`, so its branch is found in Git, never recorded. A
  local branch takes precedence. Adopting a unique origin branch lets another
  machine continue the work. Disagreeing names or unrecognized divergence
  need reconciliation.
- GitHub mode asks origin for its default when online, since a stale
  `origin/HEAD` can direct work to a renamed branch. Local mode prefers the
  recorded default so landing can work offline.
- Tracker and workflow reuse a successful Git lookup of the invoking checkout
  within a command. Explicit paths need live checks. The next command may
  see another repository at the same path.
  Parsing help before loading project settings keeps recovery instructions
  available when those settings are broken.
- `workflow.parallel_tasks` is advice. A refusal would block an explicit request
  or new work beside an abandoned task.
- Begin checks branch refs and the child's eligibility before starting the
  parent. The writes recheck both because tracker and refs change independently.
- Begin records the root a new branch was forked for. A changed root blocks
  resume only while the child lacks the selected parent's tip.
- Finish never merges a moved parent, because nothing has tested the result;
  `validate` can merge it in a clean managed checkout after a clean preview.
  Conflict resolution holds no integration lock,
  so other targets continue.
- A new child's recorded start proves it did no work if its head never moved.
  This allows finish after validation and any required review, even without
  commits. Without that evidence an already integrated change cannot be
  re-accepted from its empty diff: restore the original acceptance or
  reconstruct the change.
- Child finish saves acceptance before integration so a failed Done write can
  retry against the same head and base under current policy. With auto-push,
  GitHub mode with GitHub integration requires parent publication first.
  Other backups are advisory. Backups never weaken or create acceptance evidence.
- Parent drift is previewed from available objects (preferring a fetched default
  ahead or diverged from the local one), and local mode reports conflicts with
  the local base first because that is what lands.

## Pause and resume

Git namespaces and tracker ownership are enough, so there is no pause record and
nothing machine-readable in comments. Lifecycle is untouched: deferring or
blocking is the user's decision. Publication freezes the push URL and sends
explicit object IDs with exact leases; a branch reflog can prove an earlier tip
after a rebase, while unknown or strictly ahead remote tips are never
checkpoints. Retries reread Git and the tracker, since a push or comment may
already exist. Recovery of a missing checkout removes only the verified stale
registration, because `git worktree prune` would also remove user-owned ones; a
box asks for a host retry because the path may be outside its mounts, and staged
changes preserve the registration.

## Roles and delegation

- Native agents inherit the coordinator's workspace, `.git` and credentials.
  Managed tools can restrict access but the role contract is the same.
  `delegate` archives worker and scout replies without treating them as acceptance.
- Scoped readers answer a wrong selector, path or missing prerequisite with a
  hint and no reading credit, so a typo does not cost the run. Unauthorized
  tools or commits, damaged evidence, unresolved task reads, unexpected errors
  and unconfirmed or out-of-scope writes still reject the answer.
- A scoped worker records a pending operation before each file tool and a marker
  per completed edit; anything pending, or a failed call that could be a
  completed edit, rejects the answer.
- Managed CLIs hold the checkout locks until they exit, and scoped tool servers
  receive the same open file descriptions over a private Unix socket, covering
  clients that restart servers or close inherited descriptors. New servers
  cannot acquire the grant after the launcher exits.
- `worker.delegate` and `scout.delegate` exist because emptying the list
  discarded the saved candidates. Workers still take parallel tasks when off:
  one session cannot implement several tasks at once.
- Without `--write-path`, workers keep ordinary tools in the task checkout.
  Freehand has only a gated shell, so it gets scoped tools for the whole checkout
  while the other candidates keep theirs: the candidate that runs decides, never
  the rest of its list. Only explicit grants force managed scoped execution for
  every candidate.
- A native handoff needs a pick that the detected CLI runs with that model and
  effort, speed and built-in API, on a profile matching its ownership
  digest and current rendering. The list position is ignored, since a running
  session keeps the list it started with. Configured handoffs provide
  `managed_retry`. Its `--retry-model` moves the exact configured candidate
  first before CLI and reserve checks. A started reviewer's `fallback_command`
  checks the pending scope and skips that candidate. Neither spends another
  balancing turn. Empty-list reviews have no candidate to retry as a managed CLI.
- With workflow enabled, interactive `agent-box codex` launches (also `--host`)
  derive capacity from `scout.limit`: V1 gets that many subagent threads and V2
  one more for the coordinator, as launch overrides only (`~/.codex/config.toml`
  is not written).
- Managed Claude uses `--safe-mode` for ordinary runs. Scoped runs need the
  supplied MCP server, so they disable built-ins and settings sources instead.
  The handoff includes repository instructions because safe mode disables
  `CLAUDE.md` discovery. Unreadable or non-UTF-8 text and symlinked imports
  fail. Symlinked root instructions are skipped with a warning.
- Provider errors, including Claude's exit-zero envelopes, are never findings.

## Concurrency and recovery

- Linked worktrees share task and target locks through the Git common directory
  and the same workflow state; separate clones or state stores do not, and
  tracker revisions guard their writes. Task locks are taken first, parent and
  child in ID order. Task, target, work and review execution locks fail fast.
  Child creation can fork a verified parent's committed tip during edits.
  Only creating or recovering the parent needs its checkout lock at start.
  Integration reserves the target and locks its checkout for in-place updates.
- Work locks, scout slots and handoffs belong to the checkout; review budget,
  acceptance, receipts and plan sync records to the task across checkouts.
  Separate review execution and evidence locks let review and validation
  finish in either order. A short family lock serializes receipt writes and
  retention, sparing active captures. Managed
  providers, tool servers and tracker writes may keep a lock after the launcher
  dies, so waiting for them is the recovery and the lock file stays.
- Managed worktree records live in
  `families/<family>/worktrees/<checkout>`, covered by the main checkout's grant
  so later worktrees work without relaunch. A scoped Codex launch is granted
  only its handoff and family directories; exclusive family locks use writable
  descriptors so they work on NFS.
- A detached managed checkout is resolved by task ID in its registered directory;
  disagreement with the branch stops routing. A managed checkout without
  `.agent-box.json` uses the main checkout's, covering branches made before the
  binding was committed.
- A missing tracker receipt after a lost launcher proves nothing, so the next
  agent rereads before writing. A confirmed pre-dispatch refusal is the only way
  to retract an attempt. A pending write blocks another in the same turn;
  confirmed and outstanding writes are handed to the next agent; an unconfirmed
  write ends the launch because its child can still run.
- A native sync holds no lock: its pending receipt refuses a plain rerun, and
  `--managed` states that it stopped.

## Plan sync

- The agent reads Git, documents and the tracker itself, finding candidates from
  the decisions, changed paths, anchors, terms and relations. It writes only for
  a concrete stale assertion, a changed scope or acceptance, or a missing or
  stale reference; no recaps or bookkeeping. Progress marks, lifecycle,
  assignees and dependencies never change.
- The run pins a recorded commit, including its repository instructions, so
  local edits cannot change the assignment or block dispatch, and a squashed
  task's source is still readable after cleanup if the commit remains local.
- Auto after-events ignore changes confined to an intact managed `workflow`
  block in root `AGENTS.md`. A missing comparison range warrants inspection.
- Managed CLIs get only a private stdio MCP server (project reads, history from
  ordinary refs or the recorded commit, bound tracker); native agents follow the
  no-edit rule by contract. Managed Codex, Claude Code and MiniMax sync agents
  get `AGENT_BOX_SYNC_EXECUTOR=1` to refuse nested sync before configuration
  or locks. Summary scouts get a pages-only reader. Freezing the package when
  its source is writable keeps later tool calls and probes on the original code.
- Managed fallback carries the stopped run’s writes
  (`previous_writes`, `previous_run`); a rerun that cannot start restores it
  (`last_attempt`). Refusing that rerun only moved the same check to the
  coordinator. Cancellation, three unusable answers, undeliverable context
  or an unconfirmed write stop fallback.
- Records live under `families/<family>/plan-sync`, keyed by repository, tracker
  binding (including recursion and GitHub repository) and task, so rebinding
  keeps the old project's record. Queued after
  requests clear only when a run's commit includes them; before and plan
  requests reflect task text, so the next run fulfills them and reconciliation
  never does.
- A description update takes a per-destination family lock through the revision
  check and write; a sandboxed native sync locks a prepared file read-only, else
  relies on the revision check. Appending a journal does not replace a
  description, so a later description edit alone cannot block a confirmed
  correction's journal. Only a confirmed comment ID clears the obligation.
- Checkpointing writes before parsing and reports before delivery preserves
  evidence even when the agent fails or a summary is interrupted. A completed
  after-event at the same head needs no repeat for task text alone.

## Review rounds

- **Backend per round.** Identically named profiles can pin different candidates
  across CLIs. Follow the launch's provider and profile. A thread-limit error
  does not prove native launch is still unavailable. A native result is taken on
  trust, but a round opened for a configured profile refuses another provider,
  model or effort. Only the latest round can be answered.
- **Answer format.** An ambiguous verdict or finding is never interpreted: its
  author gets one format-only turn (the same native session, or a fresh request
  with only the answer and rules), then possible managed fallback. A repaired
  answer spends one attempt and keeps the original evidence requirements.
- **Input.** The assignment inlines only the task and the brief; related
  descriptions, instructions, validation and the previous report are one paged
  reading from hashed files, so the initial assignment stays bounded.
  Checkmarks, comments and conversation are omitted. Reviewers judge only what
  the repository shows: a reviewer that judged tracker claims from the brief
  passed or stayed INCONCLUSIVE depending on its wording.
- **Bounded navigation.** Reviewers follow verified, eagerly built pages
  (8,192 bytes, 150 lines, 1,000 bytes per line) from `nav/index-000001.txt`.
  Page digests are listed in a hashed `nav/checksums.sha256` and found by binary
  search, with constant auxiliary memory. An on-demand reader would save disk
  but move rendering and integrity into the read path, and native Claude
  reviewers have only `Read`, `Grep` and `Glob`. Cleanup verifies the ledger
  before removing pages; the manifest and descriptor go last so it can retry.
- **Acceptance belongs to code.** Validation, review and approval record head
  and base, which still name the original diff after the base passes the head.
  Task edits retire nothing. Evidence is a disposable local cache.
- **Carrying acceptance** keeps the round ID, fork and source, rechecks policy
  and final reviewer, and compares every hop to the original accepted head R
  over F. A carried outcome never becomes a new PASS. Git proof: F precedes the
  new fork F', which is in H, and H's tree equals
  `git merge-tree --write-tree R F'`. The comparison runs in a temporary bare
  repository with an alternate object directory and no hooks, global settings,
  external attributes, replacements or grafts, so no project merge driver executes.
  Custom drivers, merge or rename options, external attributes, missing history,
  old Git, conflicts and mismatches refuse the carry. Paths changed in F..R and
  F..F' without rename detection must not overlap (sensitive paths override
  ignores), even for disjoint edits in one file.
- **Focused review** covers the delta from the latest reviewed head, merged with
  F' if needed. Each nonempty assigned patch requires its own reads, including
  `base-overlap.diff` when fixes coincide with overlap. The final reviewer's
  first round after an ordinary PASS is whole. Focus falls back to a
  whole review when a production path is new, a binary changed or the net delta
  since the last whole round exceeds one third of that round's changed lines
  (tests excluded, both rename sides counted). The fraction is a heuristic from
  the [measurements below](#navigation-measurements): it limits fresh code to
  the share patch reading already had.
- **Incremental review** is the user's decision that a small delta needs no
  round. It starts at the reviewed head so small steps add up, ignores
  `max_files` (a fix and its test are already two) and never shortens a parent's
  first review. **Dismissals** are kept apart from the sealed verdict, filtered
  by current policy and given to the next reviewer as context.
- **Budget.** Opening a round retires the previous PASS and approval under the
  budget lock, even if it fails, so a late or replayed result cannot restore
  them; staged review keeps explicit approval of the exact scope. Only received
  verdicts count against `max_rounds`, and only invalid answers feed the
  two-round streak; infrastructure failures charge nothing. The budget is keyed
  by repository family, tracker account location, project and task across
  restarts and scope changes.
- **Paths.** `sensitive_paths` and `ignored_paths` are `fnmatch` globs on
  relative paths, also tried with a leading `/`. `*` crosses `/`. A rename is
  ignored only when both names are.
- `approve` records head, actor and reason. It is a coordinator contract, not
  authentication of the human. A CLI's own cost figure is not stored: for an
  external API it is an estimate.

### Navigation measurements

Before bounded pages (#113), rounds 10-12 of a managed Codex review read
142-187 kB of patch and inventory and 311-412 kB of related source per round,
with 2.4-2.6 million input tokens (mostly cached) and about four minutes each.
With bounded pages (#114), preparing a 32 MiB single-line patch took about 1.1 s
and 4,876 pages (35.5 MB), and a 23-file, 110-hunk patch 34 ms and 24 pages.
These are local fixtures; token savings need matched reviewer runs.

## Model routing

- Selection excludes missing CLIs and applies the subscription reserve to
  relevant windows with a future reset, except for pins and explicit choices. A
  failed live refresh keeps cached evidence; without any it excludes nothing.
  Explicit `--native` checks the configured opener before reservation.
- Balancing uses static weights because usage-score argmax herds onto lagging
  data and random choice produces streaks: smooth weighted round-robin with
  integer credits per role and tier in `balance.json` under a global lock.
  Ties follow list order. Credits pause below two eligible vendors and reset
  when the participating weights change. Only a rotation spends a turn, even
  for native execution. Inspection spends none.
- Managed fallback follows the candidate that ran. A read-only failure can
  safely advance, while a verdict ends the round and cancellation ends the
  launch. Plan sync also uses tracker receipts. Provider loss allows a worker
  to hand edits to a successor. A completed run with edits but no usable answer
  needs inspection. Stop at the worker time limit or after three rejected
  answers because the assignment itself may need revision.
- `other_vendor_first` uses the external API name, else the CLI, as the vendor.
  Authorship is not tracked, so the coordinator names it with `--author`.
- Native profiles follow CLI and role. Only Codex gets `ab-sync` and scouts
  have no tier variants. Codex applies profile pins after spawn
  arguments, hence the unpinned worker and scout profiles for other picks, and
  `ab-reviewer-project`, which leaves model and effort unset and disables
  automatic memories. Sessions launched through `ext` stay managed, because
  native children would inherit the external API.

## Local landing

- A host launch in a local base checkout commits the refreshed managed block of
  `AGENTS.md` through an isolated index and a guarded ref update, keeping a newer
  block found in history, unstaged text and other index entries. With `auto_push`
  it pushes with a lease and confirms on origin before moving the local base.
- `land merge` fast-forwards under the base's lock. A dirty or diverged base may
  still land by publishing the accepted head, because the local copy is the
  user's to reconcile; with publication off both block.
- Publication pushes only the accepted head after checking the live default and
  ancestry, with force, mirror, tag and submodule pushes disabled. Only a unique
  fetch mapping to the same destination permits a compare-and-swap update of the
  tracking ref. A tracking failure never repeats the push or blocks Done.
- The command is idempotent. A guarded fast-forward records the fork in the
  reflog, so a retry proves acceptance from the two recorded commits. Rebuilding
  acceptance after integration needs a PASS or explicit approval of the complete
  implementation.

## GitHub landing

- One PR represents the parent, found by head and base without storing its
  number. PR creation checks merged history before pushing, so a retry cannot
  recreate a branch removed on merge; ambiguous PRs stop the command.
- A merged PR completes only when its merged head equals the branch head, the
  only honest test after squash or rebase.
- To count after merge, a current human `APPROVED` on that head needs the
  scope recorded by `land … merge` beforehand. Excluding apps keeps cloud
  reviewers from accepting their own work.
- Branch protection is never bypassed; merge-queue entry is not completion.

## Branch cleanup

- Worktree removal precedes ref deletion and needs integration proof, ownership,
  an unchanged clean head, the work lock, scout slots and the review lock, since
  managed scouts and reviewers may run from private directories.
- Ignored files are removed only when built-in tool caches and dependencies
  (not `build/`), the project's globs, or copies identical to the main
  checkout's. Prefer the main checkout's settings because a task branch can
  predate them. Fall back to task settings only when there is no main file.
  Invalid or hidden settings cannot authorize deletion.
- A box cannot see host processes; removing a clean integrated checkout loses no
  committed work, while deferring to the host left one behind per subtask.
- Candidates come from the task namespace, never titles. GitHub proof is one
  exact merged PR (descendant heads must be ancestors of the parent's merged
  head). Local mode checks ancestry in the local target, plus live proof of
  publication for remote deletion. Check the expected head with
  `update-ref -d` locally or `--force-with-lease` at one unchanged push URL.
  A tracking ref goes only for the deleted head, its ancestor or a reflog tip,
  since backups pushed by URL do not advance it.

## Cloud review in the pull request

- A request counts only if its text is one recorded for this task, because
  anyone may comment. It offers no example verdict, which would be copied back,
  and quotes task and brief, because the bot reads only that comment. Quoted
  mentions are defused so a card naming `@claude` cannot start a paid review.
  Oversized requests are refused before publishing. A recorded but still
  invisible request waits for listing or timeout to avoid duplicate billing.
- Claude answers with `Reviewed-Commit`, `Reviewed-Base` and one `Verdict:` line;
  missing base evidence fails the answer. A reserved follow-up can request a
  readable verdict once. Only a later answer on the same scope can repair it.
  Fix-only requests need the previous public answer in the same PR.
- Codex must return a COMMENTED review bound to the commit or a comment naming
  it. New inline P0–P3 badges map to CRITICAL through LOW. An answer without
  those findings means PASS. Prose and reactions cannot decide it. It names only
  the commit, so a head asked about another base cannot be asked again, and it
  always reviews the whole PR because it cannot signal INCONCLUSIVE.
- Only answers after the request count. A timed-out wait charges nothing.
- Live verification (2026-09-17) read both bots end to end. `Reviewed-Base` has
  not been observed live; publishing and timeout are covered by tests only.

## Saved results and failure artifacts

- With `workflow review --keep-running`, the single-threaded CLI forks only
  after managed selection and input checks. Its child starts a separate
  session with disconnected stdio and retains the review lock through
  execution, evidence checks and receipt storage. The waiter forwards Ctrl-C
  and reconciles on success. Only errors travel through an anonymous file.
  After waiter loss the supervisor can complete the active request and
  account for a failure, but checks for its parent before each new dispatch.
  The coordinator can then reconcile the saved round without a service or
  stream replay.
- A completed review is saved as a private receipt before cleanup or
  applicability checks, so `review-result --reconcile` can apply it later.
  Applied rounds never apply twice, and changed code or a newer round keep the
  answer without accepting it. Receipts are operational evidence, not
  unforgeable credentials. A verified seal lets lookup recover a missing
  budget entry and count it once. An unknown budget blocks application.
- `families/<family>/review-results`: up to 20 per task, 8 MiB each, 32 MiB per
  family, seven days; newest and whole-diff receipts are kept preferentially.
- Managed runs sample output every 100 ms; a file over 128 MiB stops the run.
  Bursts can exceed this between samples. The final response limit is 4 MiB.
- Raw managed reviewer streams (`review-results/streams/`) are cut to 8 MiB,
  limited to 20 runs, 32 MiB and seven days. Done retires captures when the
  review lock is free. `review_streams_error` leaves Done intact. A denied
  archive can mean `raw_streams: temporary`. MiniMax, Antigravity, Freehand,
  named endpoints, explicit keys and authenticated proxies use temporary
  captures to avoid retaining secrets.
- Private `provider-failures/<id>.json` diagnostics may include base64
  prefixes (1 MiB each of stdout and result, 64 KiB stderr). Sync and
  anonymous captures keep only failure metadata. Storage is optional so a
  denied write preserves the original error. Each save prunes to 20 artifacts
  and seven days.
- [`tools/text_transport_fixture.py`](../../tools/text_transport_fixture.py)
  records what a CLI sends to a local dummy API. On Codex 0.163.0 and Claude
  2.1.304 stdin and native input kept about 64 KiB, large shell output was
  shortened and bounded 4 KiB reads worked, which is why text travels in pages.
  Rerun it after CLI updates.

## Model speed

- The menu, session pins and one-launch `--model` accept the same choices.
  Parse speed before effort so a final `:default` protects a literal suffix.
  `inherit` adds no override. Keep CLI and endpoint checks at launch.
- Leave the reserved `collaboration.spawn_agent` schema to Codex on the host
  and in boxes. Forcing an extra field can cause HTTP 400 before any spawn.
  For explicit speed, pass `service_tier` from `spawn_options` (`priority` for
  Fast, `default` for standard) when the tool offers it. Codex checks the
  selected model and tier. If the field is missing, use `managed_retry` before
  spawning because the profile cannot override the root speed.
- Managed Codex sets `service_tier` and `features.fast_mode`. For named APIs,
  include priority only for the selected Fast model in the temporary catalog.
  Otherwise Codex filters the field out of the outgoing request. Keep all
  `-c` options together before `exec`, including worker timeout hooks, because
  exec-level overrides can discard global settings.
- Claude Code's Agent tool has no speed argument. Managed launches merge
  `fastMode` into the single `--settings` object. For named APIs, preflight
  checks Fast after clearing ambient cloud selectors and applying connection
  and model overrides. Check the launch environment again before execution.
  A transport without Fast support (Bedrock, Foundry or Claude Platform
  on AWS) takes the default-speed path with a warning. An explicit
  `CLAUDE_CODE_DISABLE_FAST_MODE` setting still prevents a Fast launch.
- Freehand reads `service_tier` for OpenAI Responses. Chat needs
  `provider: openai-chat` and `request_extra.service_tier` in the private profile.
  Freehand's Anthropic adapter, MiniMax Code 0.9.2 and Antigravity 1.6.4
  lack a corresponding control. Keep the requested speed for later launches,
  warn and run the same candidate with its default. A missing speed control
  alone must never consume a fallback or switch the Freehand transport.
- For a loopback check of native Codex speed, first verify that the advertised
  `spawn_agent` schema includes `service_tier`. Return a synthetic spawn in
  the first response. Compare child and parent requests in
  both directions and with the field omitted. On Codex 0.180.0 the Fast
  request carried `priority` and standard omitted the tier. On Claude Code
  2.1.358 a same-model child followed its parent's `speed` in both directions.
  A loopback endpoint cannot verify that a hosted model accepts the tool
  schema. Availability and billing depend on the provider.

See [Codex spawn options](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/features/src/feature_configs.rs),
[child tier validation](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/core/src/agent/child_config.rs),
[Claude Fast mode](https://code.claude.com/docs/en/fast-mode),
[Antigravity subagents](https://antigravity.google/docs/subagents/?tab=cli)
and [Freehand providers](https://github.com/microsoft/FreeHand/blob/main/docs/usage.md).
