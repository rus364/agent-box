# Vikunja board preparation

Used by ab-setup and, for staging only, ab-adopt. Never copy a project just to prepare a board.

1. Read metadata only: `agent-box tracker provider vikunja board init PROJECT [--recursive]` (adoption: `agent-box tracker adopt boards --receipt PATH`). Do not read card text, comments or a full audit to guess what a column means.
2. Propose a mapping of Backlog, Ready, In progress, In review, Done from names and order. Reuse suitable columns and mark uncertain meanings as assumptions for the user to correct; do not dig further. Other columns stay; moving cards or merging and deleting columns needs a separate approved proposal.
3. Write a mapping JSON outside the repository: exactly those five names, each an existing bucket ID or `null` to create. Plan one project: `agent-box tracker provider vikunja board init PROJECT --mapping MAPPING > PLAN` (adoption: `agent-box tracker adopt boards --receipt PATH --project STAGING_ID --mapping MAPPING > PLAN`). Never bind staging or bypass the adoption boundary.
4. Show the plan in the user's language (project and view, old name and ID to state, create, rename or reuse, order, retained columns, default and done changes) and get confirmation before any write. Setup or adoption requests do not confirm an unseen plan.
5. Only if the user asks to investigate column meanings, send the configured scout a small sample (ab-plan): `board sample PROJECT --bucket ID --limit 3` (adoption: `adopt boards --receipt PATH --project STAGING_ID --sample ID --limit 3`), one page without comments. Without a scout route, ask the user. Return to step 4.
6. Preview with `--plan PLAN`, then add `--apply` to the same command and file after confirmation. A conflict or unknown outcome needs fresh metadata and a new reviewed plan. Plans are temporary: never put their IDs in `.agent-box.json`.

Then reread the metadata and continue. Changing the done bucket does not update existing done flags.
