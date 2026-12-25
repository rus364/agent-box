---
name: ab-adopt
description: Normalize a native staging copy of an existing tracker project tree, audit it, and switch the repository binding without rewriting the source.
---

# ab-adopt

Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

GitHub Projects has no staging copy: bind it with ab-setup, run its board init, then ab-normalize in place. The steps below are Vikunja's. Adoption preserves meaning: never implement, design, merge tasks or split them because they look large.

1. Resolve the source by project ID or full path and agree on a quiet window: nobody edits source or staging meanwhile. Propose columns from `tracker provider vikunja board init ID --recursive` by [board preparation](../ab-setup/board-preparation.md), without reading cards.
2. Preview `tracker adopt clone --project ID`, then `--apply`. It copies the whole tree; the source stays usable. Tell the user the reported `receipt` path and both root IDs (in a box an explicit `--receipt` must be under workflow state). Report provider limitations, external relations, filters and links. Labels stay shared; link shares get new URLs.
3. Work only on staging with `tracker --adoption PATH ...`; it refuses writes to the source. Prepare each staging board by the same procedure with `tracker adopt boards --receipt PATH`, confirm the plan, apply, then `--adoption PATH audit`. Never bind staging early, run implementation workflow or ab-sync against it.
4. Normalize one project at a time exactly as ab-normalize says, adding `--adoption PATH` to every command. First remove inherited markers (`normalized ID --undo`), show title and description rewrites unless already approved, and do not read implementation to invent acceptance.
5. Repair evidenced relations across the whole tree; `relation ... --remove` records an intentional removal in the receipt, and adding it back clears that. Keep valid tiers, fix conflicting ones from evidence (ab-plan's rule); missing `ab:tier:*` labels may be created, global labels never renamed or deleted. Map In progress without claiming; never mark unfinished work Done. Only if the user asks, `move` staging tasks and `delete-project` an emptied staging subproject.
6. Re-audit. Structural errors and unexplained missing internal relations block cutover; never edit the receipt to waive them. External relations are warnings: clone and cutover add `related`, duplicate, ordering and incoming blockers; parent/subtask, outgoing blockers, copy provenance and unknown kinds are `manual` and need a human decision. Never remove source relations to pass. Explain warnings, including `comment_warning` (reported only by that apply).
7. Preview `tracker adopt cutover`, then `--apply` once the result is authorized. It writes repository instructions, renames source to a backup and staging to the original name, and binds last. Report both IDs, the binding and open Backlog work. Old links and integrations still point at the backup.
8. After an interruption, audit staging or rerun cutover with the same receipt. Resume `clone` only before normalization. For `clone.pending` (uncertain duplicate) check the provider, record the verified new ID in `clone.projects`, then clear it; never repeat the POST, guess copies by title or delete staging automatically. Test destructively only on projects made for tests.
