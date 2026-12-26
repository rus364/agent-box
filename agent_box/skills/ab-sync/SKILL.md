---
name: ab-sync
description: Coordinator-only skill for launching and recovering plan sync. The sync agent follows its assignment directly.
---

# ab-sync

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

Managed sync uses scoped tracker tools. Native Codex sync uses the tracker CLI. Never assemble task texts or diffs or apply its edits yourself. Plan sync has its own policy; it edits open tasks only and grants no acceptance.

1. Read `workflow inspect ID` `plan_sync`. SKIPPED, UPDATED and UNCHANGED need no automatic run. For REQUIRED follow the recorded event. Explicit manual requests bypass event policy. Keep `--result` and `--reconcile` files in its `handoff_directory`, else outside the tree. During adoption wait for cutover: sync uses the current binding.
2. Check `plan_sync.execution` before each launch. Run `workflow sync ID --output reference`, adding `--event before|after|plan` for automatic requests. For a user-named model add `--model SPEC` with any requested speed (e.g. `codex:gpt-6.2-sol:medium:fast`) without `--native` and follow the returned route. Otherwise configure a model if needed. For configured models add `--native` for `for_this_session: native` (`--native --provider codex` when undetected and offered). Stop on SKIPPED. Reserve and balancing can also yield a native handoff.
3. On `launch: native` spawn `profile` fresh (`fork_turns="none"`) with only `message` and every supplied `spawn_options` field (including `service_tier`) as a tool argument. If an argument is unavailable, use `managed_retry` before spawning. Otherwise wait as in ab-work and submit the unchanged answer with `result_command` (`workflow sync ID --result FILE`) while the checkout is at the dispatch head or recorded commit. If it moved, reconcile. If the agent cannot spawn or stops without an answer, tell the user why and run `managed_retry` as printed; never while it may still write.
4. After a failed or stopped managed run (REQUIRED, RUNNING, ERROR) repeat the same event and model choice: the next agent continues from the recorded writes. Wait for the task lock and any surviving child. For BLOCKED settle the decision by ab-interview first. After a second failure read both reports.
5. To close a pending run yourself, read the report and `provider_tool_issues` for unauthorized, failed or unfinished calls (partial after launcher loss). Recheck descriptions and journals for `confirmed_updates`, `outstanding_updates` and `unconfirmed_write`. Then run `workflow sync ID --reconcile FILE`, with checked writes, resolved and remaining issues, and exactly one standalone line `Sync: UPDATED|UNCHANGED|BLOCKED|ERROR|REQUIRED`: UPDATED or UNCHANGED means the whole original scope is done, earlier writes included; BLOCKED needs a decision; ERROR means reading, writing or verifying failed; REQUIRED permits another run after checking partial writes. Never mark an incomplete audit successful.

Recovery is local. A scout can summarize oversized managed reports and recovery files. `original_report_omitted` leaves the earlier report private. Read all `report_text` pages. Never split delivery or raise limits. Trust stored status over report claims. Reconcile malformed reports instead of rerunning solely for format. A completed after-event needs no repeat for task text alone.
