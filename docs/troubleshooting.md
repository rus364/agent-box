# Troubleshooting

## Diagnostics

```bash
agent-box doctor        # in the box: tools, credentials, integrations
agent-box config show   # effective settings, tokens redacted
agent-box selftest      # fast checks, no Podman, no network
```

## Common problems

**Podman is missing, too old or not rootless.** agent-box names the fix: the
install command for your distribution, the required version, or the `usermod`
line that adds a subordinate UID/GID range. See
[requirements](installation.md#requirements).

**Claude or Codex is not signed in.** Check `claude auth status` or
`codex login status` on the host and sign in there. The box shares that state.

**MiniMax Code has no login.** Run `mcode login` on the host or in the box. If a
launch warns that an `auth/` directory was not forwarded, such as a dangling
symlink or a file in its place, fix that host path. See
[MiniMax Code](usage.md#minimax-code).

**Antigravity has no account in a box.** Run `agent-box agy login --status` in
the same workspace. A locked system keyring is not unlocked for you: unlock it
and relaunch, or run `agent-box agy login` in the box. Gemini API-key billing
needs an [environment grant](usage.md#extra-environment-variables) for
`GEMINI_API_KEY`. Named endpoints use their connection key.

**A box has no MiniMax or Antigravity login although the host has one.** A box
created before login forwarding lacks the mounts. Save your sessions, run
`agent-box stop` and relaunch.

**Antigravity reports a stale rule, hook or browser registration.** Run
`agent-box config check agy` in the affected environment, fix what it reports,
then run `agent-box config apply` on the host. If a running box still has the old
directory mounted, restart it.

**An Antigravity role stops although `agy` exited zero.** A clean tool refusal
can leave a reviewer or scout answer usable. A completed or still-open
unauthorized call, unconfirmed write or incomplete answer invalidates it.
Check the attempt diagnostics and model. Omit `--write-path` for workers
that need project commands.
See [managed Antigravity roles](integrations/workflow.md#managed-antigravity-roles).

**`gh` is unauthenticated in the box.** That is the default. See
[Git and GitHub](integrations/git.md).

**The workspace root rejects the current directory.** `--workspace` must contain
the current directory. Change directory or pass another path.

**A tool is missing from the box.** Its image group may be off; see
`agent-box config show`. Enable it, then `agent-box stop` and relaunch. Declare
project-specific toolchains in the project through `mise`.

**A shared skill is missing or points somewhere unexpected.** Run
`agent-box doctor`, then `agent-box config apply`. agent-box never overwrites a
skill directory or link it did not create.

**A tmux session failed without output.** The pane closes with the command. Rerun
with `--no-tmux`.

## Known limitations

- Linux with rootless Podman 5.0 or newer only.
- Detached sessions survive a lost terminal, but not a host reboot or a forced
  container kill.
- `~/.agents` is mounted as a whole tree, read-only except `skills/` and its
  external symlink targets.
- The agent browser runs on amd64 and arm64 only.
- Host audio needs PulseAudio or `pipewire-pulse` on the host and exposes both
  microphone and speakers.
- Extra workspace mounts require a local `agent-box` launch.
