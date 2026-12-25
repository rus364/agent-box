# Workspace and security model

A workspace box is one trust boundary. Agent CLIs, shells, hooks and daemons
inside the same box share one Unix user and PID namespace. Processes in the box can access each other's mounted state.

## What a box can reach

The workspace root is chosen simply:

1. Inside a Git worktree: its top-level directory.
2. Outside a Git worktree, including beneath a bare repository: the current
   directory.
3. `--workspace PATH` overrides both when you deliberately want a broader
   tree.

The box sees that root at the same absolute path as the host, plus explicit
`--mount` paths, a linked worktree's common Git directory (writable unless one
of those mounts covers it), the host-backed agent state (`~/.claude`,
`~/.codex`, the shared `~/.agents` tree), your host MiniMax and Antigravity
logins and what the integrations you enabled expose. Like the Claude and Codex
logins, the MiniMax and Antigravity ones are available in every new box without
a setting; their conversations and settings stay separate per workspace. Every
other credential and optional capability is a switch that starts off; see the
[integrations](integrations/README.md) for what each one exposes.

A [Freehand launch](usage.md#freehand) or `--freehand-state shell` can give
a new box read/write access to the host’s `~/.freehand` at the same path.
This includes ChatGPT sign-in, saved API keys, conversations and configuration.
Every process in that box can read or change them. In particular, hooks edited
in the box can run later on the host. Share this account only with trusted
projects. Folder trust controls project instructions and skills. Freehand
itself provides no sandbox.

Workspace, extra and browser mounts cannot overlap the Freehand home, even
before it exists. Keep it outside the project and use a real directory.
Host `config apply` can install [skills](integrations/skills.md), a delegation
grant, the Telegram turn hook, a local notification preference and the isolated
browser registration. It uses Freehand’s `config.lock` for settings changes.
Uninstall removes unchanged managed entries and keeps your account, trust
decisions, custom integrations and conversations. Purge refuses configuration
or state roots that overlap the Freehand home.

Workspace and browser mounts exclude Herdr Core, private host recovery paths
and the host coordination locks in `/dev/shm`, including before those paths
exist. A bind of a parent directory includes future files beneath it. If the
workspace resolves to such a parent, such as the whole home directory, launch
from the project folder or use `--workspace PATH` to select it. A native
`--host` launch can run from the whole home directory.

Host coordination locks and transient launch files use a private directory
in `/dev/shm` so a relocated state profile can launch with a read-only home.
Only a workspace's own handoff directory is mounted in its box. Host tmux
files, locks and sibling profiles stay outside the mount. Persistent MiniMax
accounts still need writable private storage under the user's home or an
explicit custom account directory. Purge refuses configuration or state
roots that overlap the shared runtime or private state directories.

## Container hardening

Every workspace box runs with:

```text
--userns=keep-id
--cap-drop=all
--security-opt=no-new-privileges
```

The container user mirrors your passwd identity, so files created in the
workspace belong to you on the host rather than to root. Host paths come from
the passwd entry, never from `$HOME`, so a poisoned environment cannot move a
bind mount, a state directory or the container's home.

The opt-in `podman` image group keeps these flags and adds `SETUID`/`SETGID`,
`/dev/net/tun`, unmasked `/proc` paths and two seccomp syscall allowances for
nested namespace setup. It never enables privileged mode or exposes a host
container-engine socket; see [nested Podman](nested-podman.md).

## What agent-box is not

agent-box provides isolated local execution for Claude Code, Codex CLI and
MiniMax Code, workspace lifecycle, mounts and
identity handling, detachable sessions, controlled credential exposure and
local integrations. It does not implement a cloud scheduler, a multi-user
control plane, a Telegram bot platform or a remote-control protocol of its
own.
