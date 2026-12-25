<div align="center">

# agent-box

**Run Claude Code, Codex CLI, MiniMax Code, Antigravity CLI and Microsoft Freehand in isolated Podman workspaces.**

One project, one box. Your agents, shell, tools, state and detachable sessions stay together without giving the container your whole host.

[![CI](https://github.com/rus364/agent-box/actions/workflows/ci.yml/badge.svg)](https://github.com/rus364/agent-box/actions/workflows/ci.yml)
![Linux](https://img.shields.io/badge/platform-Linux-informational)
![Podman](https://img.shields.io/badge/runtime-Podman-892CA0)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

> **Experimental 0.x:** interfaces, configuration and stored formats may change
> without compatibility guarantees, and you may have to reinstall and configure
> again. See the [experimental release policy](docs/compatibility.md).

---

## Why agent-box?

An agent running on your workstation has your files, credentials, tools and
processes. agent-box runs it in a rootless Podman container that still feels
like local development.

- **Workspace isolation.** A box sees the project root, agent state and logins, and what you enable.
- **One box per project.** Agents and `agent-box shell` share it.
- **Same paths as the host.** `/home/you/code/project` is the same path inside.
- **Detachable sessions.** They run under tmux and survive a closed terminal or a dropped SSH connection.
- **Herdr Desktop.** See when an agent needs input and reconnect to it. See the [Desktop guide](docs/integrations/herdr.md).

> [!IMPORTANT]
> A workspace box is one trust boundary. Agents, shells, hooks and daemons
> inside it share the same Unix user and PID namespace.

## Requirements

- Linux
- Python 3.11 or newer
- Rootless Podman 5.0 or newer
- Git
- Optional: `gh`, to pass a GitHub token into the box

agent-box checks this before starting a box and prints the command that fixes
what is missing. See [requirements](docs/installation.md#requirements).

## Installation

1. Install from PyPI. The distribution is `agent-box-tool`; the command is `agent-box`.

```bash
uv tool install agent-box-tool
uv tool update-shell   # if the installer reports PATH setup is needed
```

2. Reopen the shell if PATH changed, then run `agent-box config`.
3. Log in to Claude, Codex, MiniMax or Antigravity on the host. New boxes use
   these logins. You can also [sign in from a box](docs/usage.md#starting-agents).
   Freehand needs its image tool group first; see [Freehand](docs/usage.md#freehand).
4. Start a session in your project. The first launch builds the workspace image,
   which takes a few minutes once.

```bash
cd ~/code/my-project
agent-box claude          # or codex, mcode, agy, freehand
```

pipx, Git, AUR and editable installs, shell completion, updating and removal are
in [Installation](docs/installation.md). Ask the agent "set up agent-box here"
to [configure the project](docs/configuration.md#set-up-a-project-with-an-agent).

## Quick start

```bash
agent-box                 # your default agent, initially Claude Code
agent-box shell           # a shell in this project's box
agent-box attach          # reattach a detached session (detach with Ctrl-\ d)
agent-box stop            # end the box and every session in it
agent-box --host codex    # run the host's CLI directly, without a container
agent-box doctor          # check the box and its integrations
```

Options before the agent apply to one launch, for example
`agent-box --mount ~/specs:ro --env DATABASE_URL claude`. See
[Usage](docs/usage.md).

The first command in a project creates its box and later commands join it. The
box exits when nothing runs in it. `--host` runs your installed CLI with your own
environment and credentials; tracker, workflow and model routing work in both modes.

## Documentation

| Page | What it covers |
| --- | --- |
| [Installation](docs/installation.md) | Requirements, setup, shell completion, updating, uninstalling |
| [Usage](docs/usage.md) | Sessions, options, mounts, environment, host mode, usage limits |
| [Configuration](docs/configuration.md) | The menu, defaults, project and personal settings |
| [Workspace image](docs/image.md) | Included tools, optional groups, building |
| [Security model](docs/security.md) | What a box can reach and how it is hardened |
| [Integrations](docs/integrations/README.md) | Tracker and workflow, browser, k3s, Telegram, credentials and more, all optional |
| [Capability matrix](docs/integrations/antigravity.md#capability-matrix) | How the five CLIs differ |
| [Troubleshooting](docs/troubleshooting.md) | Diagnostics, common problems, known limitations |

The full index, including design records for contributors, is in
[docs/](docs/README.md).

## License

MIT, see [LICENSE](LICENSE).
