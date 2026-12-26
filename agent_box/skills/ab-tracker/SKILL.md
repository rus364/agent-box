---
name: ab-tracker
description: Read and maintain external tracker tasks, progress, dependencies, and history through agent-box.
---

# ab-tracker

Use `agent-box tracker`, never the provider API, for common operations; `--help` gives exact arguments. Output is JSON. Before coordinating, read `agent-box workflow behavior --role coordinator`. Delegates use their assigned behavior.

## Read

- `tracker status`: account, binding, lifecycle and `language` (the resolved tracker language).
- `tracker get REF` takes a visible number (quote `#21`), exact title, URL or canonical ID; `--no-comments` skips the journal (`comments ID`). `--context` adds directly linked tasks, Done included; follow `--context-page` with `context.next_page`; check row errors and `comments_error`. After `discovery_errors` restart at page 1 if missing links matter. Pass the returned `id` to writes and workflow, after checking number, project and title against the user's intent. For an ID collision use `"#N"`, a URL or `get ID --canonical-id`. Narrow with `resolve REF --title` or `--project P`. Ask on ambiguity or no match; never substitute search results.
- `search QUERY` (one case-insensitive title or description substring per search, includes Unknown; `--include-done` adds finished tasks), `ready` and `next` return summaries. `--exclude-label ab:normalized` omits processed tasks.
- `workflow inspect REF` accepts the same references. Vikunja `audit --project ID --recursive` reads a tree without binding it.

## Write

- `create --title TITLE --description-file FILE`, `update ID --revision REV --description-file FILE`, `tier ID N`, `relation ID KIND OTHER [--remove]`, `comment ID --file FILE`. Files can be stdin (`-`). Matching title/description alone returns `unchanged: true` without journaling. Explicit priorities always write. `checklist ID` prints items and a revision; `check ID INDEX... --revision REV` ticks them (`--undo` retracts). The revision holds until items are added, removed, reordered or reworded, wrapped and nested lines included.
- `claim ID` takes a Backlog or Ready task (checks dependencies and ownership) and enters In progress; `--resume` confirms your own In progress or reopens your own In review task. Assignment is a cooperative lock; recheck ownership before writing.
- `state ID... STATE`: outside staging `state ID "In progress"` claims. `workflow finish` marks a subtask Done or moves a parent to In review; landing marks the parent Done. `state ID... Done --reason TEXT` closes never-implemented tasks and refuses while a task's `ab/<id>-` branch has unintegrated commits.
- Vikunja `move ID... --project P` moves whole subtrees between bound projects. Include the parent. IDs stay, numbers change. If interrupted, repeat before any other move. `delete-project P` removes an emptied subproject. `adopt clone|boards|cutover` and `--adoption PATH` are ab-adopt's.
- `normalized ID...`, `normalized --done`, `--undo`: see ab-normalize.
- Reread on `conflict` or `unknown-outcome`. Check state and journal before repeating `state … Done --reason`. Never repeat a create or comment blindly (inspect returned IDs or search titles with `--include-done`). `retryable` covers only that request. Inspect `batch.failed` before resuming.

## Rules

- Write titles, descriptions, checklists and comments in the tracker `language`, translating a description you rewrite and leaving old comments. If null, a new task takes the user's language and existing tasks keep theirs. Preserve unrelated text; status, priority, assignee, relations and tier are fields, not Markdown.
- Descriptions use ab-plan's sections. Checkboxes record evidenced progress, not reviewer acceptance.
- Comments are a human journal: decisions and failures in short prose, nothing machine-readable.
- Priority from explicit urgency, deadlines and cost of delay: `create` or `update` with `--priority N`, 0 unset, 1 low, 2 medium, 3 high, 4 urgent, 5 immediate. Keep a value without evidence to change it; ask if material. Journal substantial changes.
- A blocker is what completion needs, not a shared topic; use `related` otherwise. Add or fix only evidenced links and keep the rest. Ask about material uncertainty and journal substantial changes.
- The coordinator owns tracker state. The sync agent may update descriptions and comments (`update ID --revision REV --description-file -`, then reread). Sync must preserve checklist progress. Workers, scouts and reviewers use their assignment and never read tracker journals.
- States are Backlog, Ready, In progress, In review, Done. A sibling unblocks after parent-branch integration; a blocker outside the tree also needs its root Done.
- Stopping or failing work authorizes no state, assignment, priority or blocker change: propose it and ask, unless already agreed. `workflow pause ID --reason TEXT --resume-when TEXT` changes none of them. Journal the reason, remaining work and resume condition. Use `workflow resume ID`. Resume a task the user deferred to Backlog only on their decision.

## Providers

- GitHub Projects: a task is this repository's issue on the board and its ID is the issue number; other repositories’ issues (`owner/name#N`) are read-only. Done is a closed issue; `relation ... duplicate` closes it. No subprojects, `move`, `delete-project` or staging adoption. See `tracker provider github --help` for boards and drafts.
- Jira uses keys, one assignee, native subtasks at creation only and links without automatic closure. Ordinary `get --no-comments` still reads comments for the task revision.
- For Vikunja imports, boards and bulk edits see `tracker provider vikunja --help`. Preview first. Imports create tasks and reuse checkpointed rows. Link rows by plan ID and existing tasks by tracker ID. After adoption use `--project NEW_ROOT_ID`.
