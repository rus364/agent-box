# Integrations

Each optional integration is independent of the others, and everything that exposes a
credential or widens what an agent can reach starts off; only agent logins from the
host, Git identity, Claude skill links and tool skills are on by default. agent-box works as a plain workspace
runtime with none of them enabled. Each page describes what you can turn on,
what it exposes and what it costs. Clipboard image paste is built in and reads
only after an explicit Ctrl+V.

The [capability matrix](antigravity.md#capability-matrix) compares Claude Code, Codex
CLI, MiniMax Code, Antigravity CLI and Freehand on the host and in rootless boxes. See
the [MiniMax Code guide](minimax.md) for its profile controls and native scout.

| Integration | Default | What it is |
| --- | --- | --- |
| [Shared skills](skills.md) | links on, workflow off | Shared skill tree plus managed copies for Freehand |
| [Tracker](tracker.md) | off | Task commands for Vikunja, Jira and GitHub Projects |
| [Workflow](workflow.md) | off | Sequential or parallel tasks, model routing, fresh review and parent PRs |
| [External API providers](external-providers.md) | off | Named API keys, separate CLI endpoints, explicit launches and workflow candidates |
| [Agent browser](browser.md) | off | An isolated browser container per agent session, including host mode |
| [Web links and CLI callbacks](links.md) | host access off | Display CLI links and optionally route localhost callbacks, including Antigravity sign-in |
| [k3s cluster](k3s.md) | off | A per-project Kubernetes cluster in a rootless sidecar next to the box |
| [Host audio](audio.md) | off | The host microphone and speakers in the box. See also [Antigravity’s remote microphone](audio.md#antigravity-remote-microphone) |
| [Clipboard images](clipboard.md) | built in | Explicit Ctrl+V PNG paste into interactive container agent terminals |
| [Telegram](telegram.md) | off | Notices for supported CLI turns and prompts, with optional guarded session control |
| [Herdr Desktop](herdr.md) | automatic in Desktop | Launch an agent on the host or in Podman, see when it needs input and return to a live pane |
| [Remote Control](remote-control.md) | off | Native Claude, Codex and Antigravity remote access for new interactive sessions |
| [Git and GitHub](git.md) | identity on, credentials off | What of your Git and GitHub setup reaches a session |
| [Container registries](registries.md) | off | Chosen podman, skopeo and Helm logins from the host |
| [Kubernetes configs](kubeconfigs.md) | off | Chosen kubeconfig files from the host's `~/.kube` |
| [Cloud CLI profiles](cloud-profiles.md) | off | Chosen Yandex Cloud CLI profiles, with their sign-in |
| [Nested Podman](../nested-podman.md) | off | Rootless Podman inside the box, for builds and containers |

Configurable integrations are set in `agent-box config` and applied by it, or later by
`agent-box config apply`. Package updates refresh configured integrations on the
next host launch; unchanged launches do not reapply them. The settings listed
under [project configuration](../configuration.md#project-configuration)
can also be set per repository.
