# Shared skills

agent-box installs its `ab-*` skills into `~/.agents/skills`
(`AGENT_BOX_AGENTS_DIR` replaces the `~/.agents` root).

| Skill | Installed when |
| --- | --- |
| `ab-setup` | Whenever saved settings are applied |
| [`ab-memory`](funes.md) | Shared memory enabled, independent of tool skills |
| `ab-tracker` | Tracker or workflow enabled |
| `ab-adopt`, `ab-normalize`, `ab-interview`, `ab-plan`, `ab-work`, `ab-sync`, `ab-review`, `ab-pr`, `ab-land` | Workflow enabled |
| `ab-kubernetes` | `box.tools.kubernetes` or `box.k3s.enabled` |
| `ab-containers` | `box.tools.podman` or `box.tools.skopeo` |
| `ab-aws` | `box.tools.aws` |
| `ab-yandex-cloud` | `box.tools.yc` |

Ask the agent "set up agent-box here" to use `ab-setup`, see
[project setup](../configuration.md#set-up-a-project-with-an-agent).

Saving in `agent-box config`, `agent-box config apply` and the first host launch
after a package update install and refresh the skills and native agent profiles.
**Your own skills are safe:** only unedited copies that agent-box installed are
updated or removed; your directories, symlinks and edited copies are kept with a
message. Native agent profiles follow the same rule.

## Per CLI

- **Claude** reads `CLAUDE.md`. Workflow setup adds `@AGENTS.md` to an existing
  file. If absent, create `CLAUDE.md` with that import. Keep **Host → Claude
  skill links** on to link shared skills into `~/.claude/skills`. Turning it off
  removes links into the shared tree.
- **Codex, MiniMax and Antigravity** read `~/.agents/skills` and the repository's
  `AGENTS.md`. Keep MiniMax external skill discovery enabled.
- **MiniMax with a custom `AGENT_BOX_AGENTS_DIR`** gets temporary links in the
  profile during a session. Sessions sharing a profile must use the same skills
  directory, so use separate profiles for separate trees. Add each external tree
  with `--mount /path:ro` when creating the box, and recreate the box if a mount is
  missing. MiniMax also reads its own native sources, including
  `~/.claude/skills` and `~/.codex/skills`; a linked profile skill wins over a
  home skill of the same name. To exclude the home `~/.agents/skills`, set
  `skills.external.sources.user-agents.enabled` to `false` in the profile's
  `config.yaml`. Existing skills and symlinked profile skills directories are
  kept. MiniMax 0.8 hooks can lose `AGENT_BOX_AGENTS_DIR` and `MINIMAX_DATA_DIR`.
- **Antigravity with a custom directory** gets an entry in
  `~/.gemini/config/skills.json`. Reverting to the default or uninstalling
  removes the unchanged entry. A box keeps its initial tree. Mount both a
  symlink and its target at their host paths.
- **Freehand** reads `~/.freehand/skills` and `~/.freehand/AGENTS.md`. Host apply
  puts marked copies there when the profile exists or `box.tools.freehand` is on.
  Only trusted folders supply project skills (`.agents/skills`, `.freehand/skills`)
  and instructions from Git root to cwd (`AGENTS.md`, falling back to `CLAUDE.md`
  by default). Check with `agent-box freehand skills`.

## Tool skills

`ab-kubernetes`, `ab-containers`, `ab-aws` and `ab-yandex-cloud` cover what agents
get wrong with these tools inside agent-box, not tutorials. Each is installed when
the tool is on in global or [personal settings](../configuration.md#personal-project-settings),
and removed when no settings enable it. A tool enabled only in a repository's
`.agent-box.json` installs nothing, because a checkout must not change your home.
They reach host sessions too. Turn off **Host → Tool skills** (`host.tool_skills`)
to remove them.
