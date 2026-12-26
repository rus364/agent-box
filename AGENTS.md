<!-- BEGIN AGENT-BOX workflow sha256=e1800d21a0aad8d763c7da454d6bd0fe0a566b38e0ccb3bb6ae6b3243d566ee2 -->
Read the tracked task before work; .agent-box.json binds this repository to its tracker project.
Coordinators: before engineering advice, planning, implementation or a review round, read `agent-box workflow behavior --role coordinator` and follow it and its startup guidance notice. Delegates follow the behavior in their assignment and never load the coordinator's.
Use agent-box tracker for task state, progress and dependencies; read related history when context is missing.
Use ab-interview, ab-plan, ab-work, ab-sync, ab-review, ab-pr and ab-land as needed. ab-setup maintains this binding, ab-adopt brings an existing project into the workflow and ab-normalize processes unmarked tasks.
The coordinator owns branches, commits, lifecycle, dependencies and GitHub, and verifies answers and findings before committing. A worker changes project files and answers; scouts and reviewers only read. The sync agent reads the repository and updates tracker descriptions and comments through agent-box tracker, never project files, Git or lifecycle.
Route work by `workflow inspect` and run one implementation worker at a time in each checkout. Without `workflow.worktrees` run tasks one at a time; with it, work on unblocked requested tasks in parallel up to `configuration.parallel_tasks` (advice: exceed it when the user asks). Preserve dirty or diverged target checkouts.
Tracker comments are a human journal. Branch, base branch and pull request come from Git and GitHub; lifecycle from the tracker's own fields.
Use the user's language for every message to them, even after context compaction. This includes progress updates, review status, summaries, questions, option explanations, labels and final answers.

Agent-to-agent handoffs and reports stay English, as do agent briefs and agent-box CLI output, errors and help.
Literal project labels may stay quoted in the project language. Write tracker text in the `language` from `agent-box tracker status`; when null, use the user's language for new tasks and keep existing tasks' language. Write code comments, docstrings, documentation, commits, PRs and review replies in `configuration.engineering_language` from `agent-box workflow inspect`. Report conflicts with repository language requirements before editing and preserve user-owned instructions.
Complete subtasks only after validation and integration into the parent branch; complete parents only after merge into the base branch.
<!-- END AGENT-BOX workflow -->

# agent-box — notes for agents working on this repository

## What this is

A launcher: `agent-box` runs Claude Code and Codex CLI in rootless Podman workspace
boxes. Python standard library only at runtime, packaged as `agent-box-tool`; install
editable for development. uv/pipx or pacman own the `agent-box` command and updates.

```text
pyproject.toml         package metadata and agent-box -> agent_box.cli:main
agent_box/cli.py       argument parsing and command dispatch
agent_box/config_menu.py stdlib curses configuration menu
agent_box/tracker/     portable task contract and product adapters
agent_box/workflow.py  deterministic workflow boundaries; skills orchestrate
agent_box/runtime.py   container lifecycle, mounts, launches, doctor
agent_box/config.py    the whole config schema; flat dataclasses, no framework
agent_box/paths.py     every host-side path; nothing else may hardcode a home layout
agent_box/runtime_bundle.py immutable package copies for running boxes
agent_box/skills/      skills agent-box ships and installs (owned, checked in)
agent_box/Containerfile the workspace image, with optional tool groups
tests/                 unittest, no plugins
```

## Design priorities

Make common tasks easy for users and agents. Prefer useful defaults, clear
recommendations and actionable warnings. Let people choose how to work.
Workspace boxes already provide isolation. Before adding a restriction,
identify the specific harm or technical limit it addresses and consider
whether guidance is enough. If a hard check is necessary, apply it only to
the affected operation, preserve the user's choices and explain how to proceed.

## Rules that are not negotiable

**Experimental 0.x releases.** SemVer initial development from 0.1.0: interfaces,
configuration and stored formats may change without compatibility guarantees. Describe
changes and required fresh setup in release notes. Published artifacts stay immutable.
Package and persisted schema versions are separate; see `docs/compatibility.md`.

**No historical compatibility support during 0.x.** No migrations, legacy aliases,
fallbacks, transition releases or upgrade matrix before a new 1.x line; a future
stable policy needs its own decision and does not revive former releases. Keep the
generic schema and storage machinery, without conversion handlers, and current schema
identities across package renumbering. Reject unsupported or future formats before
overwriting; never silently reset or delete user data. Running workspace runtimes stay
immutable: a new runtime needs explicit stop and relaunch. Test current behaviour and
storage safety.

**Paths come from `paths.py`.** Use `HOST_HOME` (passwd-derived), never `Path.home()`,
`os.path.expanduser` or `$HOME`: a poisoned environment must not move a bind mount,
state directory or the container's home.

**Off by default.** Anything that exposes a credential or widens what an agent can
reach starts disabled. The dataclass that defines an exception documents why.

**Apply once after a package update.** `runtime.apply_config` is the only integration
writer. Configuration commands apply explicit changes; the first host launch after an
update validates the saved format, refreshes configured integrations under a lock and
records the package identity only on success. Unchanged launches and read-only commands
do not reapply. Rendered sessions never infer or rewrite unavailable host settings.
Preserve user content and opt-ins. Use `config apply` after manual edits or to retry,
`uninstall` to remove owned integrations.

On-demand Claude usage may renew and atomically save its OAuth credentials (authentication
maintenance, under Claude's locks). Status-line reads never renew tokens.

**Installation belongs to the installer.** uv/pipx or pacman own commands, updates and
(uv/pipx) PATH setup; agent-box never edits shell startup files or installer entry points.
Run `agent-box uninstall` before removing the package.

**agent-box owns its integrations**, never ones the user must assemble first. Settings
live in `config.json`, skills in `agent_box/skills/`; a container gets a rendered minimal
artifact, never the host's saved `config.json`.

**Derived, not stored.** Read branches from the `ab/<id>-` namespace, base from
origin's default or the parent branch, PR by head/base lookup and lifecycle from
tracker fields. `.agent-box.json` holds the tracker project and allowed project overrides.
Nothing machine-readable goes into tracker comments, which are a human journal.

**Roles are a contract, not credential isolation.** A worker changes project files from its
brief and answers in Markdown; reviewers and scouts change nothing; the sync agent only
writes tracker descriptions and comments; the coordinator owns Git, lifecycle,
dependencies and GitHub and decides what to commit. A native subagent inherits the
coordinator's workspace, `.git` and credentials, so native and managed runs share one
contract even when managed tools restrict access. Archive worker and scout answers
without treating them as acceptance. Remove guards needed only by the former wider
contract. A review round stays bound to its repository, project, task and scope by a
plain JSON descriptor, deliberately not unforgeable; a native reviewer's model and
context are taken on trust.

**Secrets travel by name.** Use `--env=NAME` for secrets: `--env=NAME=VALUE` exposes the
value in argv through `/proc`. `notify.sync_credentials` and `runtime.sync_tracker_runtime`
render credential files this way.

**Never overwrite what a user owns.** Skill directories without the marker are the
user's; Claude's `statusLine` slot is filled only when empty; hook removal touches only
agent-box commands.

## Working in the code

- **Text an agent reads is compact but complete**: skills, instructions, messages,
  help and output give the context, exact commands and constraints needed to act, without
  filler or repetition.
- **Comments explain why, not what**: state the decision and the rejected alternative.
- **Tests are the specification.** Name and docstring say what behaviour is protected
  and why it would be wrong otherwise; a test restating the implementation is noise.
- **Structural vs per-exec.** `container_lifetime_args` is the box's identity: changing it
  recreates the box. Per-invocation values go through `invocation_env`.
- **Diagnostics are returned, not printed**, so launch and `agent-box config` can render
  them (see `tracker_warnings`).

## Commands

```bash
python3 tests/run_suite.py                        # full suite in parallel, no outer PTY
python3 -m agent_box selftest                     # fast, no Podman
uvx ruff check --select E4,E9,F agent_box/ tests/   # what CI lints
python3 -m agent_box config show                  # inspect the live config, tokens redacted
```

The runner starts the largest modules first in parts of about 25 tests, one
worker per CPU (`AGENT_BOX_TEST_JOBS` overrides, `1` runs serially). Each part
gets a child process, temporary state and integration paths, and piped stdio.
Class and module fixtures run once per part. No test may depend on another.
Explicit arguments run in one child, for example
`python3 tests/run_suite.py discover -s tests -p test_browser.py`. Keep unittest
discovery so test modules can import each other by bare name.

## Gotchas

- `tests/` must never touch the real `~/.claude` or `~/.agents`: anything calling
  `config_interactive` or `apply_config` patches `runtime.CLAUDE_HOME`, `CODEX_HOME`,
  `AGENT_SKILLS_DIR`, `MANAGED_SKILLS_SOURCE` and the credential paths.
- Constants derived from `paths.py` (`AGENTS_DIR`, `TRACKER_RUNTIME_DIR`,
  `CONTAINER_TRACKER_RUNTIME_DIR`) resolve at import: patch them on `runtime`.
- `tests/run_suite.py` and `selftest` drop inherited `AGENT_BOX_*` variables, so they pass
  inside a box; a bare `python3 -m unittest` reads the session's runtime config instead.
- A missing `io.agent-box.tools` image label means *unknown*, not *empty*: never report drift.
- In a box the saved configuration is absent: `config apply` applies only skills and
  profiles from the rendered snapshot, leaving host-only sections alone, and the global
  `agent-box config` menu refuses.
- Keep the command and role contracts of `agent_box/skills/ab-*` consistent with the Python helpers.
- `.gitignore` ignores only the root `/skills/`; `agent_box/skills/` is checked in.
