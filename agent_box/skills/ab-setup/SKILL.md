---
name: ab-setup
description: Use when asked to set up agent-box here, configure agent-box for this project, or bind it to a tracker and install workflow instructions.
---

# ab-setup

Use the user's language. Read repository instructions, stack, tests, CI and areas needing tighter review or access. Run `agent-box config describe [PATH]` for help, defaults, choices and effective values (`host-only`: saved value unknown here). For an external API, follow its help to list and inspect models.

## Match settings to goals

Walk every section and its descendants and propose values with a short reason; list groups left at defaults and preserve existing overrides and unknown settings.

| Section | Goals to cover |
| --- | --- |
| `agents` | CLI to start, how it runs, network and API access |
| `box` | Languages, tools, local services, networking, isolation, browsing, desktop, persistent data |
| `credentials` | Accounts and identities the workspace needs |
| `tracker` | Whether and where to track tasks, project scope |
| `workflow` | Coordination, languages, review strictness, model quality, cost and speed, plan sync, worktrees, delivery |
| `host` | Notifications, desktop browser, terminal and skill discovery |
| `usage` | Usage and quota displays |

The image has Python, Node.js, uv, Bun and mise; other toolchains go in the project's mise configuration, and `box.tools` holds only optional groups. Use goals already given; ask one question at a time only when the answer changes a choice, with viable options and a recommendation. Model candidates come from listed suggestions or user IDs, in order of preference; availability depends on the account. Check tier and cross-CLI routing help.

## Preview and confirm

1. Prefer shared project settings when `project_allowed`: `agent-box config set --project --dry-run PATH=JSON... [--reset PATH]...`.
2. When `personal_allowed`, offer personal settings for this host and project: give the user `agent-box config set --personal [--dry-run] PATH=JSON... [--reset PATH]...` to run in their own host terminal in the project directory, outside agent sessions (preview and write).
3. For all projects use `agent-box config set --global --dry-run PATH=JSON... [--reset PATH]...`. Preview includes pending changes. Writing saves a proposal in this checkout’s Git directory.
4. Show one summary (scope, reasons, access changes, defaults, previews) and get consent, then drop `--dry-run`. Quote each `PATH=JSON` as one shell argument. Explain and preview a correction on refusal. Never edit configuration JSON or request, show or write secrets or environment values. Use the host menu for credentials and blocked settings.
5. Report changes. For a global proposal ask the user to run `agent-box config proposal apply` from this checkout in their host terminal and confirm there. Rendered sessions keep their launch settings. Tool, mount and network changes need stop and relaunch.

## Tracker and workflow

Continue only with tracker or workflow enabled, after rereading settings. Before coordinating, read `agent-box workflow behavior --role coordinator`. Assigned delegates use the behavior in their assignment.

1. Settle provider, server and project with the user. Run `agent-box tracker status`. In an unbound repository use `agent-box tracker --provider PROVIDER` before each subcommand. To move a bound one to another provider, run `--provider PROVIDER projects` outside any repository (a binding refuses it) or ask for the project ID, then `--provider PROVIDER setup` here. If the tracker is off or unconnected, they configure it in global `agent-box config` and restart a rendered session.
2. `tracker projects`, then `tracker setup --project ID [--recursive|--no-recursive]` previews each project's board and lifecycle columns: Backlog, Ready, In progress, In review, Done, all mandatory. Scope defaults to root only unless the provider, server and project match the saved binding. Vikunja: one kanban view with manual buckets per project. A designated done bucket supplies Done. GitHub: `owner/number` or URL, classic token with `repo` and `project`, no subprojects. Jira: project key and exact status names in every issue type, and available transitions configured in Jira. No subprojects. Use Server/DC PAT with empty username or Cloud email and a classic API token.
3. Prepare boards. Vikunja: [board preparation](board-preparation.md), for every project under a recursive root. GitHub: `tracker provider github board init PROJECT` plans Status and Priority options and renames the template's Todo and P0-P2 keeping card values; get consent before `--apply`, and ask the user to disable *Pull request linked to issue* and *Pull request merged* under Workflows.
4. Show binding and scope, get consent, run `tracker setup --project ID [--recursive|--no-recursive] --apply`. Review `.agent-box.json` and, with Workflow enabled, the managed block in `AGENTS.md` and any `CLAUDE.md` import. Setup keeps overrides and outside text and refuses edited blocks; settle refusals with the user.
5. Verify `tracker status` and `tracker ready`. Local mode tries to commit setup files without pushing; commit `commit_on_branch` files yourself (GitHub mode: on a branch for a PR; local mode: resolve `commit_deferred` first). Other devices need only the same global connection.
6. With workflow on, offer `ab-adopt` for existing Vikunja tasks, `ab-normalize` for Jira and for GitHub after board init.
