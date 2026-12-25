# Workflow design references

The code stays Python standard library only and reuses agent-box's Git guards,
HTTP transport, imports, atomic writes, path policy, usage caches and ownership
handling.

## Libraries and provider interfaces

Checked 2026-09-05.

- [pyvikunja 0.24.0](https://pypi.org/project/pyvikunja/) and
  [vikunja-python 0.1.2](https://pypi.org/project/vikunja-python/) target the
  older API v1 and add dependencies, so the native v2 transport stays.
- [curses](https://docs.python.org/3/library/curses.html) provides the
  configuration menu without dependencies; without it, edit the JSON file and
  run `config apply`.
- The [Vikunja API](https://vikunja.io/docs/api-documentation/) and the
  instance's `/api/v2/openapi.json` define the endpoints. The live server
  ignores `If-Match` on task PATCH, so updates are optimistic.
- [Codex](https://developers.openai.com/codex/subagents) and
  [Claude](https://code.claude.com/docs/en/sub-agents) subagent docs inform the
  native profiles; installed `codex exec`, `claude` and `gh pr` help define CLI
  arguments. Unsupported selections fail rather than switch models.
- The [Claude GitHub Action](https://github.com/anthropics/claude-code-action/blob/main/docs/usage.md)
  takes model and effort through `claude_args`; cloud mentions cannot select
  them.

## Workflow sources

Branch cleanup was checked against Git 2.43.0:
[`git update-ref`](https://git-scm.com/docs/git-update-ref) deletes against an
expected object ID and [`git push`](https://git-scm.com/docs/git-push) takes an
explicit lease. Neither checks occupancy, so `git worktree list` guards it.

The shipped skills are maintained here, not synced from upstream. Ideas came
from these revisions; their licenses are in
[third-party notices](third-party-notices.md).

| Reference | Inspected revision | Reused ideas |
| --- | --- | --- |
| Flow-Next | `65646d7514726140f89ad9ecf6a13cbc741de99d` | Targeted scouts, evidence briefs, independent review, grouped PR feedback, bounded land convergence |
| obra/superpowers | `b36e0829c6d0140e93cfef2ca599b1b07d4a7797` | Clarify uncertainty, find root causes, failing regression tests, verify before claiming done |
| Matt Pocock skills / Grill Me | `3cca18b368ae95cdbdebbff572ccafa662551015` | One decision at a time, concrete options, test assumptions against facts |
| OpenAI Symphony | `8001b52e3062495a16e520e4ceaf8f9de868c4d0` | Explicit tracker boundary and external task state |

## Delegation context evidence (2026-09-09)

Task 335 ran six fresh managed Codex probes (`gpt-5.6-sol`, medium), two each
for worker, scout and reviewer: distinct thread IDs, and no second run saw its
predecessor's marker. This supports separate executions, not knowledge of the
hidden context.

| Interface | Observed | Limits |
| --- | --- | --- |
| Codex native `spawn_agent` | `fork_turns` defaults to `all`; pass `none` for a fresh agent | A negative incident (task 328) came from the inherited default |
| Claude native | Not exposed in that session | Freshness and routing unconfirmed |
| Codex managed | `codex exec`, never resume or fork | `--ephemeral` alone does not prove an empty context |
| Claude managed | `-p --no-session-persistence --safe-mode`, no continue or resume | Context behaviour unverified (quota) |

Both backends get the same English assignment and repository evidence: tracker
requirements as labeled source evidence, no parent transcript, comments or
previous-agent history, complete instructions with imports, and explicit read
failures.

## Workflow input audit (2026-09-09)

Task 348 measured delivered input bytes and words for matched paths: compact
skills and derived task identity shrank managed and direct worker paths
(9,612 to 7,373 bytes); native worker and two-round review paths grew (47,492 to
53,718 bytes) because complete handoffs, requirements and instructions replaced
silent truncation, which must not be restored. These are input counts, not
tokens. An exact-ID task takes `get`, `inspect`, `begin`.
