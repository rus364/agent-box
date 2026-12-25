---
name: ab-tracker
description: Read and maintain external tracker tasks, progress, dependencies, and history through agent-box.
---

# ab-tracker

Use `agent-box tracker`, never the provider API, for common operations; `--help` gives exact arguments. Output is JSON.

## Read

- `tracker status`: account, binding, lifecycle and `language` (the resolved tracker language).
- `tracker get REF` takes a visible number (quote `#21`), exact title, URL or canonical ID; `--no-comments` skips the journal (`comments ID`). `--context` adds directly linked tasks, Done included; follow `--context-page` with `context.next_page`; a row error or `discovery_errors` means missing evidence. Pass the returned `id` to writes and workflow, after checking number, project and title against the user's intent. If `REF` is ambiguous, ask the user; never substitute search results.
- `search QUERY` (one title or description substring, not comments; `--include-done` adds finished tasks), `ready` and `next` return summaries. `--exclude-label ab:normalized` omits processed tasks.
- `workflow inspect REF` accepts the same references. `audit --project ID --recursive` reads a tree without binding it.

## Write

- `create`, `update`, `tier`, `relation`, `comment`, `check`. `checklist ID` prints items and a revision; `check ID INDEX... --revision REV` ticks them (`--undo` retracts). The revision holds until items are added, removed, reordered or reworded, wrapped and nested lines included.
- `claim ID` takes a Backlog or Ready task (checks dependencies and ownership) and enters In progress; `--resume` recovers your own. Assignment is a cooperative lock; recheck ownership before writing.
- `state ID... STATE`: `state ID "In progress"` claims. `workflow finish` marks a subtask Done or moves a parent to In review; landing marks the parent Done. `state ID... Done --reason TEXT` closes never-implemented tasks and refuses while a task's `ab/<id>-` branch has unintegrated commits.
- `move ID... --project P` moves tasks with their subtasks between bound projects (rerun if interrupted); `delete-project P` removes an emptied subproject. `adopt clone|boards|cutover` and `--adoption PATH` are ab-adopt's.
- `normalized ID...`, `normalized --done`, `--undo`: see ab-normalize.
- On `unknown-outcome` a write may have landed: reread before writing again; never repeat a create or comment blindly (search by title, Done included). `retryable` describes the failed request only.

## Rules

- Write titles, descriptions, checklists and comments in the tracker `language`, translating a description you rewrite and leaving old comments. If null, a new task takes the user's language and existing tasks keep theirs. Preserve unrelated text; status, priority, assignee, relations and tier are fields, not Markdown.
- Descriptions use ab-plan's sections. Checkboxes record evidenced progress, not reviewer acceptance.
- Comments are a human journal: decisions and failures in short prose, nothing machine-readable.
- Priority from explicit urgency, deadlines and cost of delay: `--priority N`, 0 unset, 1 low, 2 medium, 3 high, 4 urgent, 5 immediate. Keep a value without evidence to change it; ask if material. Journal substantial changes.
- A blocker is what completion needs, not a shared topic; use `related` otherwise. Add or fix only evidenced links and keep the rest.
- The coordinator owns tracker state. The sync agent may update descriptions and comments (`update --revision REV --description-file -`, then reread). Workers, scouts and reviewers use their assignment and never read comments.
- States are Backlog, Ready, In progress, In review, Done. A sibling unblocks after parent-branch integration; an external parent's work must first reach base.
- Stopping or failing work authorizes no state, assignment, priority or blocker change: propose it and ask, unless already agreed. `workflow pause` changes none of them. Resume a task the user deferred to Backlog only on their decision.

## Providers

- GitHub Projects: a task is this repository's issue on the board and its ID is the issue number; `owner/name#N` issues are read-only. Done is a closed issue; `relation ... duplicate` closes it. No subprojects, `move`, `delete-project` or adoption. See `tracker provider github --help` for boards and drafts.
- Vikunja imports, boards and bulk edits: `tracker provider vikunja --help`; inspect dry runs first. Imports only create tasks: plan IDs link rows within one file, existing tasks by tracker ID; after adoption use `--project NEW_ROOT_ID`.
