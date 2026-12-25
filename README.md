<div align="center">

# agent-box

**Run Claude Code, Codex CLI, MiniMax Code, Antigravity CLI and Microsoft Freehand in isolated Podman workspaces.**

One project. One shared container. Your agents, shell, tools, state, and detachable sessions stay together without giving the container your whole host.

[![CI](https://github.com/rus364/agent-box/actions/workflows/ci.yml/badge.svg)](https://github.com/rus364/agent-box/actions/workflows/ci.yml)
![Linux](https://img.shields.io/badge/platform-Linux-informational)
![Podman](https://img.shields.io/badge/runtime-Podman-892CA0)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

> **Experimental 0.x:** interfaces, configuration and stored formats may change
> without compatibility guarantees. Throughout 0.x, historical migrations and
> compatibility fallbacks are not supported; reinstalling and configuring again
> may be necessary.
> See the [experimental release policy](docs/compatibility.md).

---

## Why agent-box?

AI coding agents are useful, but running them directly on your workstation
gives them the same files, credentials, tools and processes that you have.
agent-box runs agents inside a reusable rootless Podman container while keeping the workflow close to local development.

- **Workspace isolation** — only the project root and the mounts you ask for are exposed.
- **One box per project** — agents and `agent-box shell` can share a compatible container.
- **Same paths as the host** — `/home/you/code/project` is `/home/you/code/project` inside the box too.
- **Persistent agent state** — Claude, Codex and Freehand reuse host profiles. MiniMax and Antigravity use your host login and keep separate conversations and settings per workspace.
- **Detachable sessions** — sessions run under tmux and survive a closed terminal or a dropped SSH connection.
- **Herdr Desktop** — Claude Code, Codex CLI, MiniMax Code and Antigravity CLI show when an agent needs input and let you reconnect from [Herdr Desktop](https://github.com/herdrdev/herdr-app) on the host or in Podman. See the [Desktop guide](docs/integrations/herdr.md).
- **Nothing exposed by accident** — agent logins from the host work in every box; every other credential, host directory and optional capability is a switch you turn on.

> [!IMPORTANT]
> A workspace box is one trust boundary. Agents, shells, hooks and
> daemons inside the same box share the same Unix user and PID namespace.

## Requirements

- Linux
- Python 3.11 or newer (standard library only)
- Rootless Podman 5.0 or newer — agent-box does not fall back to Docker
- Git
- Optional: `gh`, to pass a GitHub token into the box

agent-box checks all of this before starting a box and prints the command that
fixes anything missing. Details: [Installation](docs/installation.md#requirements).

## Installation

```bash
# 1. Install from PyPI.
uv tool install agent-box-tool
uv tool update-shell   # if the installer reports PATH setup is needed

# 2. Reopen the shell if PATH changed, then configure integrations.
agent-box config
```

The distribution is `agent-box-tool`; the command stays `agent-box`.
[pipx, public Git and editable installs](docs/installation.md) are also supported.

3. Log in to Claude, Codex, MiniMax or Antigravity on the host. New boxes use these logins; you can also [sign in from a box](docs/usage.md#starting-agents). For Freehand, enable **Workspace box → Image tools → Freehand CLI**, then run `agent-box freehand login` for ChatGPT sign-in. See [Freehand setup](docs/usage.md#freehand).
4. Start a session in your project. The workspace image is built automatically
   the first time, which takes a few minutes once.

```bash
cd ~/code/my-project
agent-box claude          # or use codex, mcode, agy or freehand
```

Ask the agent “set up agent-box here” to configure the project after you save
your initial settings. See [project setup](docs/configuration.md#set-up-a-project-with-an-agent).

Shell completion, updating and uninstalling are covered in
[Installation](docs/installation.md).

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
[Usage](docs/usage.md) for all of them.

## How it works

```mermaid
flowchart LR
    Host["Host workspace"] --> Launcher["agent-box"]
    Launcher --> Box["Rootless Podman workspace box"]

    Box --> Claude["Claude Code"]
    Box --> Codex["Codex CLI"]
    Box --> MiniMax["MiniMax Code"]
    Box --> Antigravity["Antigravity CLI"]
    Box --> Freehand["Microsoft Freehand"]
    Box --> Shell["Shell"]

    Claude --> Tmux["tmux sessions"]
    Codex --> Tmux
    MiniMax --> Tmux
    Antigravity --> Tmux
    Freehand --> Tmux
    Shell --> Tmux

    State["~/.claude / ~/.codex"] -. host-backed state .-> Box
    FreehandState["~/.freehand"] -. Freehand launch or explicit grant .-> Box
    Profiles["MiniMax and Antigravity host logins\nand workspace state"] -. mounted by default .-> Box
    Project["Project root\nsame absolute path"] -. explicit bind mount .-> Box
```

**Workspace box.** The first command in a project creates its box; later
commands join it. A different project gets a different box, and a box with no
workload left exits and is removed. The box mounts the Git top level of the
current directory and your agent state; any other host path, credential or
device only when you enable it.

**Host mode.** `--host` runs your installed `claude`, `codex`, `mcode`, `agy` or
`freehand` directly with your own environment and credentials. All five support
[workflow model routing](docs/integrations/workflow.md#models-and-routing)
on the host and in a box. They also support the optional
[isolated browser](docs/integrations/browser.md). See managed role setup for
[MiniMax](docs/integrations/minimax.md#managed-workflow-roles),
[Antigravity](docs/integrations/workflow.md#managed-antigravity-roles) and
[Freehand](docs/integrations/workflow.md#managed-freehand-roles).
Extra workspace mounts remain container-only.

**Configuration.** Built-in defaults, then your global
`~/.config/agent-box/config.json`, then the repository's `.agent-box.json`.
`agent-box config` edits settings and applies integrations. The first host launch
after a package update refreshes configured integrations when the saved format is
supported; unchanged launches leave them alone. See the
[experimental release policy](docs/compatibility.md).

## Documentation

| Page | What it covers |
| --- | --- |
| [Installation](docs/installation.md) | Requirements, setup, shell completion, updating, uninstalling |
| [Usage](docs/usage.md) | Sessions, options, mounts, environment, host mode, usage limits and status line |
| [Configuration](docs/configuration.md) | The menu, defaults, and project setup with an agent |
| [Workspace image](docs/image.md) | Included tools, optional groups, building and refreshing |
| [Security model](docs/security.md) | What a box can reach and how it is hardened |
| [Integrations](docs/integrations/README.md) | Tracker and workflow, browser, k3s, Telegram, credentials and more — all optional |
| [Capability matrix](docs/integrations/antigravity.md#capability-matrix) | Host and rootless box support across the five CLIs |
| [Troubleshooting](docs/troubleshooting.md) | Diagnostics, common problems, known limitations |

The full index, including design records for contributors, is in
[docs/](docs/README.md).

## License

MIT — see [LICENSE](LICENSE).
