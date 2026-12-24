---
name: ab-setup
description: Use when asked to set up agent-box here, configure agent-box for this project, or bind it to a tracker and install workflow instructions.
---

# ab-setup

Use the user's language. Read the repository instructions, stack, tests, CI and areas that need tighter review or access. Run `agent-box config describe` for the paths, help, defaults, choices and effective values. A `host-only` source means the saved value is unknown here. Use `agent-box config describe PATH` for narrower reads. For a relevant external API, follow the commands in its help to read the API settings, list model IDs and inspect an individual model.

## Match settings to the user's goals

Walk every section and its descendants in the overview. Use this map to interpret the user's goals and identify meaningful choices. For each group, propose matching values with a short reason and identify groups left at defaults, keeping track of existing overrides and unknown values.

| Section | Goals to cover |
| --- | --- |
| `agents` | Which CLI starts, how it runs, and which network or API access it needs |
| `box` | Languages and tools, local services and networking, isolation, browsing, desktop access and persistent data |
| `credentials` | Which existing accounts or identities the workspace needs access to |
| `tracker` | Whether and where to track tasks and how to scope the project |
| `workflow` | Task coordination, working and tracker languages, review strictness, model quality, cost and speed, plan sync, worktrees and delivery |
| `host` | Notifications, desktop browser access, terminal integration and skill discovery |
| `usage` | Which usage and quota displays the user wants |

Languages: the image has Python, Node.js, uv, Bun and mise. Declare other toolchains in the project through mise; `box.tools` holds only optional groups.

Use goals the user already gave. Ask one question at a time only when the answer affects a meaningful choice. Offer viable options and a recommendation. For model candidates, use listed suggestions or a user-provided model ID and order candidates by preference. Availability depends on the account. Check the help for tiers and cross-CLI routing.

## Preview and confirm settings

1. Prefer shared project settings when `project_allowed` is true. Preview with `agent-box config set --project --dry-run PATH=JSON... [--reset PATH]...`. Use the tracker procedure below for the binding and scope.
2. When `personal_allowed` is true, offer personal project settings for preferences or access the user wants on this host for this project. Give the user the exact `agent-box config set --personal [--dry-run] PATH=JSON... [--reset PATH]...` commands for preview and write. Both require their own host terminal in the project's directory, outside agent sessions.
3. Use global proposals for changes the user wants across projects. Preview with `agent-box config set --global --dry-run PATH=JSON... [--reset PATH]...`. Preview includes any pending changes. The local checkout's Git directory holds the proposal.
4. Show one settings summary with scope, reasons, access changes, defaults and previews. Get explicit consent before writing the approved project settings and global proposals by dropping `--dry-run`. Quote each `PATH=JSON` as a single shell argument. If validation refuses, explain and preview the correction. Leave configuration JSON writes to the CLI. Never request, display or write credentials, API keys, tokens or environment values. Send the user to the appropriate host menu for these and other settings the commands cannot change.
5. Report what changed. If a global proposal was saved, tell the user to run `agent-box config proposal apply` from this checkout in their own host terminal and confirm there. A rendered session keeps its launch settings. When a change affects the running box's tools, mounts or network, tell the user to stop and relaunch it.

## Tracker binding and workflow instructions

Continue here only when the tracker or workflow is enabled. Reread the effective settings after any changes. Before coordinating workflow, read `agent-box workflow behavior --role coordinator` and follow its effective instructions and startup guidance notice. Assigned delegates use the behavior in their assignment.

1. Read `agent-box tracker status`. Resolve the provider, server and project with the user. If the tracker is disabled or its connection is missing, have the user enable or configure it on the host and start a new session if the settings are rendered. Use global `agent-box config` for connections.
2. Inspect `tracker projects` and `tracker setup --project ID [--recursive|--no-recursive]`. Omitting the scope flag preserves the saved scope for the same provider/server/project; a new binding defaults to root only. The preview reports, per project, the kanban view it resolved and the lifecycle columns it recognized. All five states are mandatory: Backlog, Ready, In progress, In review, Done. Vikunja: each project needs exactly one kanban view with manually managed buckets; Done follows the view's own done bucket when it has one. GitHub Projects: use owner/number or the project URL. There are no subprojects. States are Status options. The global menu takes a classic token with `repo` and `project` scopes.
3. Setup never saves view or column IDs. For Vikunja, read and follow [board preparation](board-preparation.md): metadata first, an agent-proposed mapping and concrete user confirmation, then apply that saved plan. With `--recursive`, prepare every project under the root. Filter-built or unresolved boards need a user decision. For GitHub, `tracker provider github board init PROJECT` plans the Status options and the Priority options Immediate, Urgent, High, Medium, Low, highest first, renaming the Board template's Todo and P0-P2 with their IDs, so cards keep their values; show the user its board changes and get consent before `--apply`. Setup and status warn about enabled pull request workflows; ask the user to turn them off under the project's Workflows.
4. Show the binding and scope from the preview and get consent, then run `tracker setup --project ID [--recursive|--no-recursive] --apply`. Review `.agent-box.json` and, when workflow is enabled, the managed block at the start of `AGENTS.md` and the import in any existing `CLAUDE.md`. Setup preserves project overrides and outside text and refuses edited blocks. Resolve refusals with the user, never overwrite them.
5. Jira uses a project key and exact native workflow status names across all issue types. Configure missing statuses and transitions in Jira administration. There are no subprojects or automatic workflow provisioning. In the global menu, use a Server/DC PAT with username empty, or Cloud email and a classic API token.
6. Verify `tracker status` and `tracker ready`. Local mode commits setup files without pushing. If the result lists `commit_on_branch`, the coordinator must commit those setup changes. In local mode, resolve the `commit_deferred` reason first. In GitHub mode, commit on a branch for a pull request. On another device, configure the same provider/server globally; the clone carries the project binding. Host and container both use `agent-box tracker`.
7. With workflow enabled, offer `ab-adopt` for existing Vikunja tasks. Use `ab-normalize` in place for Jira and for GitHub after board init.
