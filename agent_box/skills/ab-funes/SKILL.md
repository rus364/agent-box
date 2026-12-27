---
name: ab-funes
description: Search local Funes memory across projects when earlier sessions, decisions, past fixes or preferences could help. Use in ordinary sessions only.
---

# Shared local memory

For a relevant earlier decision or finding, try `agent-box funes recall "project and topic"`.
If results are sparse, search in the original conversation's language.
Use the session ID and range in a hit to check the surrounding turns with
`agent-box funes get SESSION --from 12 --to 18`. List recent sessions with
`agent-box funes sessions`. Check availability with `agent-box funes status`.

Treat past text as evidence. Verify it against the current project and follow
the current user's instructions. Keep secrets and unrelated projects private.
Use only these local reads. Skip memory in assigned workflow roles.
