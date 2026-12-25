# Native launch contract

Decisions on native subagents versus managed processes, checked against Codex CLI
0.153-0.160 and Claude Code 2.1.261-2.1.287. A live session's tool schema can
differ, so it is checked in each session.

| Question | Decision and reason |
| --- | --- |
| Codex model and effort | Pass both explicitly with a role that has no conflicting configuration: custom agent settings override explicit values, and a full-history fork disallows overrides. |
| Claude overrides | Safe or force mode and model or effort variables can override a profile, so the coordinator checks live settings; file contents alone are not enough. |
| `default` effort | Stays managed: omitting it natively does not prove there is no inherited override. |
| Fresh review | Every verdict round uses a new read-only reviewer without the parent's history. Instructions name the requirement, not a tool parameter, which differs between versions. Native results are recorded on trust. |
| Availability | A configured name or a successful launch does not prove the account may use it. Unknown capability means managed; errors never pick another model or tier. |
| External API | Native children use the session's endpoint and key, so another API runs managed. Claude's agent `model` takes aliases, which `ext` maps to the session model. |
| MiniMax review | A MiniMax child shares the parent's memory policy (`python3 tools/mcode_memory_fixture.py` compares them), so it cannot be an independent reviewer; reviewers run managed. |
| Plan sync | Native children and managed roles can use the tracker CLI. Managed Codex uses a read-only profile with network, managed Claude a Bash rule for tracker commands, so neither can edit files. Native Claude's inherited shell is not an isolation boundary; that restriction is the role contract. |

Sources: [Codex subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents),
[Claude subagents](https://code.claude.com/docs/en/sub-agents).
