# Integrations

Boxes share [agent state and logins](../security.md#what-a-box-can-reach) and
forward Git identity and provider transport variables by default. Claude's
status line, skill links, tool skills and Herdr Desktop setup also start on.
Use `agent-box config`. Some options can also be set
[per repository](../configuration.md#project-configuration) or in
[personal settings](../configuration.md#personal-project-settings).

| Integration | Default | What it is |
| --- | --- | --- |
| [Shared skills](skills.md) | links on | `ab-*` skills shared by the CLIs |
| [Shared memory (Funes)](funes.md) | off | Local transcript search across projects for all five CLIs |
| [Tracker](tracker.md) | off | Tasks in Vikunja, Jira and GitHub Projects |
| [Workflow](workflow.md) | off | Tasks, model routing, fresh review and pull requests |
| [External API providers](external-providers.md) | off | Your own API keys and endpoints |
| [Agent browser](browser.md) | off | An isolated browser per session |
| [Web links and callbacks](links.md) | off | Open CLI links and route localhost sign-in callbacks |
| [k3s cluster](k3s.md) | off | A Kubernetes cluster per project |
| [Host audio](audio.md) | off | Host microphone and speakers in the box |
| [Clipboard images](clipboard.md) | built in | Ctrl+V PNG paste into box agents |
| [Telegram](telegram.md) | off | Notices and optional session control |
| [Herdr Desktop](herdr.md) | automatic in Desktop | Agent status and recovery |
| [Remote Control](remote-control.md) | off | Native Claude, Codex and Antigravity remote access |
| [Git and GitHub](git.md) | identity on, credentials off | What of your Git setup reaches a session |
| [Container registries](registries.md) | off | Chosen podman and Helm logins |
| [Kubernetes configs](kubeconfigs.md) | off | Chosen kubeconfig files |
| [Cloud CLI profiles](cloud-profiles.md) | off | Chosen Yandex Cloud and AWS profiles |
| [Nested Podman](../nested-podman.md) | off | Podman inside the box |

The [capability matrix](antigravity.md#capability-matrix) shows how the five CLIs
differ. See also the [MiniMax Code](minimax.md) and [Antigravity](antigravity.md) pages.
