# Native launch contract

Investigated for task 327 on 2026-09-08 with Codex CLI 0.153.4,
Claude Code 2.1.261 and the coordinator's exposed native tool schema.
No user configuration or installed profiles were changed.

| Interface | Evidence and decision |
| --- | --- |
| Codex explicit spawn | The current tool accepts `model` and `reasoning_effort` with `fork_turns="none"`. Its full-history fork inherits settings and disallows overrides. Check each session's actual schema; this is not a capability claim for every CLI or hosted environment. |
| Codex profiles/defaults | Custom agent model/effort settings override explicit values. Otherwise explicit settings precede agent defaults and parent settings. A model selection without effort can use the model default, but configured agent effort can still apply. Even built-in agent names can be shadowed. Pass both settings and use a role without conflicting configuration. |
| Claude native | Documentation describes per-call model selection, profile effort and session effort inheritance. This Codex session exposes no Claude native tool, so explicit per-call effort and fresh-context controls were not verified here. CLI `--agents` creates launch-time definitions; it is not proof that an existing session can pass both native parameters. |
| Claude overrides | Documentation describes model forcing, allowlist substitution, and version-dependent precedence. Safe mode, force mode and conflicting model/effort environment settings can override a profile, so the coordinator checks live settings and substitutions; exact file contents alone are insufficient. |
| Default effort | Preserve task 298: omit the managed override and clear inherited Claude effort. Native omission is not proof of no inherited override, so `default` stays managed. |
| Fresh context | Every verdict round launches a new independent read-only reviewer in fresh context without the parent's history; followup/resume of an earlier reviewer is forbidden. The parameter that achieves it differs between tool versions (`fork_turns="none"` here, `fork_context=false` in Codex 0.154.0), so instructions state the requirement, not a parameter. A native result is recorded on trust (task 413). Codex reviewer profiles disable automatic memories. The CLI checks on-disk role definitions; the coordinator is trusted to use the returned role in a session that has loaded it. Managed Codex is ephemeral and managed Claude disables session persistence. |
| Model availability | The live tool must support the selected provider/model/effort. A configured name or a successful launch is not account availability. Unsupported/unknown native capabilities use the managed route; errors never authorize an unconfigured model or tier. |

Sources: [Codex subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents),
[Claude subagents](https://code.claude.com/docs/en/sub-agents), locally inspected
`codex exec --help`, `claude --help`, and the active `collaboration.spawn_agent`
schema. A native reviewer is coordinated through `review --native`, a coordinator
spawn and `review --result`, and the coordinator spawns native workers and scouts itself. Managed delegate/review do not
choose a native backend, and provider selection remains separate.

## External API sessions

Investigated for task 381 on 2026-09-14 with Claude Code 2.1.270 and Codex CLI
0.154.0 through `agent-box --host ext`, isolated CLI homes and a loopback
Messages/Responses stub with a fake key, then one short live DeepSeek run per CLI.

| Interface | Evidence and decision |
| --- | --- |
| API identity | Native children of both CLIs sent requests to the session's endpoint with the session's key. A candidate on another API identity runs managed. |
| Claude model/effort | A profile's `model` pinned an external ID. Agent `model` accepts only aliases, which `ext` maps to the session model. The session's `CLAUDE_CODE_EFFORT_LEVEL` overrode profile effort; without it the profile effort applied. |
| Codex model/effort | `multi_agent_v1` `spawn_agent` pinned catalog `model` and `reasoning_effort`; `fork_context=false` started the child with only repository instructions and its message. This version has no agent-type selection. |
| Evidence | The stub logged each request's model and effort. Live Claude stream-json child events carried the provider-returned model; the live Codex child rollout recorded provider, parent thread, model, effort and read-only sandbox. Keys were not logged. |

## Validation boundaries

Regression tests exercise route diagnostics for missing, exact and modified
profiles, rejection of mismatched actual settings, reviewer matrices, fallback
reasons, handoff/scope, fresh review and default effort. Instruction checks require explicit verification
of unknown/unsupported capabilities and custom-agent precedence. They do not
execute or simulate provider internals and do not prove external precedence.

A bounded native smoke used the active tool with `agent_type="default"`,
`model="gpt-5.6-luna"`, `reasoning_effort="low"`, `fork_turns="none"`. It completed
a read-only inspection of test isolation and returned structured JSON. No named
`ab-*` profile was selected; existing profiles were left installed. This proves
that this session can execute explicit native parameters without selecting a
profile, not that every model, provider or default-effort path works. Model/effort
are enforced by the exposed tool contract, not attested by a model's self-report.

The workflow of that time rejected ingesting the scout report as stale because the
coordinator edited the working scope during the inspection; scout reports have
since stopped being ingested at all (task 410). The smoke is execution evidence,
not accepted workflow evidence. At that time Claude native execution,
profile-precedence collisions and effort-default smoke were not run.

Validation: 995 isolated unittests, 45 selftests and Ruff E4/E9/F passed.
The two targeted regressions failed before the fix and passed afterwards.

## Tracker access for Plan sync

Task 622, 2026-10-02: Codex 0.160.0 and Claude Code 2.1.287.
Native Codex children read the bound live task and updated/read back a dummy
task on a loopback tracker fixture. Claude `-p` launched a built-in Agent child;
stream events with `parent_tool_use_id` showed that child performing tracker
get, stdin description update and confirmation get. All three commands succeeded.
Safe mode did not expose the custom probe profile, so the child test used
`general-purpose`; this proves native tracker capability, not profile precedence.

Managed runs of both providers updated and reread that same fixture through
the sync role's commands. Codex used a named permission profile extending
`:read-only` with network enabled: tracker writes succeeded, while a file-write
attempt failed with `Read-only file system`. Managed Claude's tracker Bash rule
allowed the stdin heredoc update without exposing Edit/Write. No business tasks
were mutated by these probes. Native Claude's filesystem restriction remains
the role contract; its inherited shell is not an isolation boundary.

A subsequent managed-Claude semantic probe read an accepted SHA256 decision from
Git/docs, found an open task still specifying MD5, and updated its goal,
acceptance wording and stale document anchor. Readback confirmed the new text;
unrelated acceptance, the Done source task and the repository remained unchanged.
The fixture logged PATCH plus subsequent GET. Claude attempted a temporary
description file first; the Bash allowlist denied it and the stdin update worked.
The role now names the direct heredoc form. Its Markdown-bold outcome is accepted
without rerunning possible writes.
