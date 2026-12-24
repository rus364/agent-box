# Shared skills

agent-box ships its own short `ab-*` skills in `agent_box/skills/` and installs
them into the shared tree `~/.agents/skills` (override with
`AGENT_BOX_AGENTS_DIR`). With **Host → Claude skill links** on (the default),
that tree is also linked into `~/.claude/skills`, so host and container agents
read one copy.

[MiniMax Code 0.8.8 or newer](minimax.md#managed-workflow-roles)
reads `~/.agents/skills` and workspace `AGENTS.md` directly.
Keep external skill discovery enabled in its settings. With a
custom `AGENT_BOX_AGENTS_DIR`, agent-box links each shared skill into the
selected MiniMax profile during host and box sessions. Each process
resolves those temporary links through its own open skills directory
under `/proc/self/fd`. Concurrent sessions sharing a profile must use
the same skills directory. Multiple paths to it work. For different
skill trees, select separate MiniMax profiles with distinct data directories.
When creating a box, include each additional external tree with
`--mount /path/to/other-agents:ro`. MiniMax checks the opened skills
directory against the host selection before it starts. If a running box
has a missing or stale mount, finish its sessions and run `agent-box stop`
before relaunching with the required mounts.
The MiniMax process receives the current launch's `AGENT_BOX_AGENTS_DIR`.
MiniMax Code 0.8 filters the environment of command hooks. A `Stop` hook
cannot rely on inheriting this variable or `MINIMAX_DATA_DIR`.
The links can look broken in another process and are removed after the
last session exits.
An existing skill of the same directory name or a symlinked profile skills
directory is preserved with a warning.

`AGENT_BOX_AGENTS_DIR` selects what agent-box installs, mounts and links.
MiniMax also searches its enabled native sources. On the host these include
`~/.agents/skills`, `~/.claude/skills` and `~/.codex/skills`. With default
priorities, a linked profile skill wins over a same-name home skill.
Unique home skills remain visible. To exclude the native `~/.agents/skills`
source for one profile, set `skills.external.sources.user-agents.enabled`
to `false` in that profile's `config.yaml`. This keeps the custom profile
links and the other native sources. Agent-box leaves that setting alone.

Antigravity CLI reads `~/.agents/skills` and repository `AGENTS.md`
natively. With a custom `AGENT_BOX_AGENTS_DIR`, applying saved host settings
adds the selected skill directory to Antigravity’s `~/.gemini/config/skills.json`.
Existing entries are preserved. Agent-box removes its own unchanged entry when
you return to the default tree or uninstall. Native discovery still applies.
Workspace boxes retain the skill tree selected when the box was created. Regular box launches and host
`config apply` verify the box’s mounts before registering a custom source in the
private Antigravity profile. A linked skills directory works when the box already
shares the link and its target at their host paths.

Freehand 0.1.6 always reads `~/.freehand/skills/*/SKILL.md` and
`~/.freehand/AGENTS.md`. Host apply installs the enabled agent-box skills
there as marked copies when the profile exists or `box.tools.freehand` is on.
The same copies reach Freehand boxes. Check with `agent-box freehand skills`.
Only trusted folders contribute repository instructions from the Git root
down to the current directory and local `.agents/skills` or `.freehand/skills`.
Freehand looks for `AGENTS.md` first and falls back to `CLAUDE.md` by default.
Agent-box leaves `instruction_fallbacks` and `projects` unchanged.

| Skill | Installed when |
| --- | --- |
| `ab-setup` | Whenever saved settings are applied |
| `ab-tracker` | Tracker or workflow enabled |
| `ab-adopt`, `ab-normalize`, `ab-interview`, `ab-plan`, `ab-work`, `ab-sync`, `ab-review`, `ab-pr`, `ab-land` | Workflow enabled |
| `ab-kubernetes` | `box.tools.kubernetes` or `box.k3s.enabled` on |
| `ab-containers` | `box.tools.podman` or `box.tools.skopeo` on |
| `ab-aws` | `box.tools.aws` on |
| `ab-yandex-cloud` | `box.tools.yc` on |

Ask the agent “set up agent-box here” to use `ab-setup`. See
[project setup](../configuration.md#set-up-a-project-with-an-agent).

Saving in `agent-box config` or running `agent-box config apply` installs or refreshes
the skills and the native agent profiles. The first host launch after a package
update also refreshes them automatically; unchanged launches do not reinstall them.

**Your own skills are safe.** Installed skill directories carry a content
fingerprint. agent-box updates or removes only intact copies it installed;
user-owned directories, symlinks and locally edited copies are kept with a
diagnostic. Claude links are removed only when they point into the shared
tree. Native agent profiles follow the same rules.

## Tool skills

These four skills cover what an agent gets wrong with a tool inside agent-box:
which cluster or account a command reaches, how a local image gets into the
project's k3s cluster, what nested Podman cannot do, and mistakes that the
tools do not report. They are not tutorials.

Each follows the tool that brings it. It is installed when the tool is on in
the global settings or in your [personal settings](../configuration.md#personal-project-settings)
for any project, and removed when no settings enable the tool. A tool enabled
only in a repository's `.agent-box.json` installs nothing, because a checkout
must not change your home. A fresh installation installs no skills until you
first save your settings in `agent-box config` or run `agent-box config apply`.
The skills also reach host sessions, which share the same tree. Turn off
**Host → Tool skills** (`host.tool_skills`) to remove them all.

The texts are our own. On 2026-12-24 we compared public skills for the same
tools and kept only points that we could check against the tools:

| Source | License | Use |
| --- | --- | --- |
| [Jeffallan/claude-skills](https://github.com/Jeffallan/claude-skills) | MIT | Topics for Kubernetes and Helm |
| [wshobson/agents](https://github.com/wshobson/agents) | MIT | Topics for Kubernetes and containers |
| [aws/agent-toolkit-for-aws](https://github.com/aws/agent-toolkit-for-aws) | Apache-2.0 | Ideas for the IAM mistakes |
| [itsmostafa/aws-agent-skills](https://github.com/itsmostafa/aws-agent-skills) | MIT | Topics for the AWS CLI |
| [rodion-m/yandex-cloud-skill](https://github.com/rodion-m/yandex-cloud-skill) | MIT | Topics for `yc` |

We also read these and used nothing from them:
[addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) (MIT),
[github/awesome-copilot](https://github.com/github/awesome-copilot) (MIT),
[google/skills](https://github.com/google/skills) (Apache-2.0), and, without a
license file at the repository root,
[anthropics/skills](https://github.com/anthropics/skills),
[vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills),
[kcns008/cluster-skills](https://github.com/kcns008/cluster-skills),
[eximoelle/yandex-cloud-skill](https://github.com/eximoelle/yandex-cloud-skill) and
[rickliujh/podman-skill](https://github.com/rickliujh/podman-skill). `analysis`, `virtualization` and
`freehand` have no skill: nothing we found adds enough to what agents know.

Planning, debugging, proportionate testing and fresh review are built into the
workflow skills; the sources they draw on are recorded in the
[design references](../design/workflow-references.md).
