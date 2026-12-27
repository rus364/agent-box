# Workspace and security model

A workspace box is one trust boundary. Agent CLIs, shells, hooks and daemons
inside it share one Unix user and PID namespace and can reach each other's
mounted state.

## What a box can reach

The workspace root is the Git top level of the current directory. Outside a Git
worktree, including beneath a bare repository, it is the current directory.
`--workspace PATH` overrides both when you want a broader tree.

The box sees:

- that root at the same absolute path as on the host;
- `--mount` paths;
- a linked worktree's common Git directory, writable unless one of those mounts covers it;
- writable `~/.claude`, its existing default `~/.claude.json` and `~/.codex`
  (a real `~/.codex/packages` directory is read-only unless your
  workspace or a mount makes it, or a part of it, writable), plus the shared
  [`~/.agents` tree](integrations/skills.md) and its symlink targets;
- your host MiniMax and Antigravity logins, with their conversations and settings
  kept separately per workspace;
- when you opt into [Funes](integrations/funes.md), the read-only local index,
  including Antigravity transcripts from other projects, plus a reader and model cache;
- what the integrations you enabled expose.

Git identity and provider transport settings are forwarded by default. Check the
[integration defaults](integrations/README.md) before sharing a box.

### Freehand home

A [Freehand launch](usage.md#freehand) beyond help or version, or
`--freehand-state shell`, gives a new box read/write access to the host's
`~/.freehand`. This includes ChatGPT sign-in, saved API keys, conversations
and configuration. Every process in the box can read and change them. Hooks
edited in the box run later on the host. Share this account only with trusted
projects. Freehand itself provides no sandbox.

### Paths that are refused

- Keep mounts clear of `/var/lib/agent-box/launch-env`, reserved for this box's
  session settings. Leave private state directories in place. Symlinks to other
  profiles can block launches.
- Workspace, extra and browser mounts cannot overlap the Freehand home, even
  before it exists. Keep it outside the project and use a real directory.
- When sharing Funes, keep writable mounts clear of the reader and index.
  A writable alias would let the box modify the same files. Disabling Funes
  leaves independently mounted directories accessible.
- Workspace and browser mounts cannot include Herdr Core, private host recovery
  paths or the host coordination locks in `/dev/shm`, including before they
  exist. A bind of a parent directory includes future files beneath it. If the
  workspace resolves to such a parent, such as your whole home directory, launch
  from the project folder or pass `--workspace PATH`. A `--host` launch may run
  from the home directory.
- Purge refuses configuration or state roots that overlap the Freehand home or
  agent-box's shared runtime and private state directories. Move any standalone
  Funes home out of directories scheduled for purge before retrying.

Persistent MiniMax accounts need writable private storage under your home or an
explicit custom account directory.

## Container hardening

Every workspace box runs with:

```text
--userns=keep-id
--cap-drop=all
--security-opt=no-new-privileges
```

The container user mirrors your passwd identity, so files created in the
workspace belong to you on the host. Host paths come from the passwd entry,
never from `$HOME`, so a changed environment cannot move a bind mount, a state
directory or the container's home.

The opt-in `podman` image group keeps these flags and adds a few permissions
for nested namespaces. It never enables privileged mode or exposes a host
container-engine socket. See [nested Podman](nested-podman.md#outer-permissions).
