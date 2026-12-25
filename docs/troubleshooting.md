# Troubleshooting

## Diagnostics

```bash
agent-box doctor      # inside a real box: tools, credentials, integrations
agent-box selftest    # fast checks, no Podman, no network
python3 tests/run_suite.py
```

`tests/run_suite.py` runs the full test suite with isolated paths, so it never
touches your real configuration and also passes inside a workspace box.

## Common problems

**Podman is missing, too old or not rootless.** agent-box names the problem
and the fix: the install command for your distribution, the required version,
or the `usermod` line that adds a free subordinate UID/GID range. See
[Requirements](installation.md#requirements).

**Claude or Codex is not authenticated.** Log in with the CLI on the host.
agent-box mounts the host-backed agent state rather than keeping a second
credential store.

**MiniMax Code cannot find a login.** Sign in with `mcode login` on the host
or inside the box. Every new box mounts private workspace state at each host
profile path (`~/.minimax`, `~/.minimax-NAME`) with only the host's `auth/`
directory bind-mounted read-write inside it. If the box was created before
automatic login forwarding, save active sessions, run `agent-box stop`, and
relaunch. If the host launch warns that an `auth/` directory was not forwarded
(for example a dangling symlink, non-directory, or protected target), fix that
host path instead of relaunching. See [sign-in and profile mounts](usage.md#minimax-code).

**Antigravity cannot find its account in a box.** Run
`agent-box agy login --status` in the original workspace. Host launches forward
the token from `~/.gemini/antigravity-cli/antigravity-oauth-token` or the
Secret Service keyring without prompting to unlock; if the keyring is locked,
unlock it and relaunch, or run `agent-box agy login` inside the box. A box
created before automatic login forwarding lacks `~/.gemini`; save active
sessions, run `agent-box stop`, and relaunch. For Gemini API-key billing in a
box, explicitly forward `GEMINI_API_KEY` by name. A named Gemini endpoint uses
its configured connection key. See
[sign-in and state](usage.md#antigravity-cli) and
[managed billing](integrations/workflow.md#managed-antigravity-roles).

**Antigravity reports a stale rule, hook or browser registration.** Run
`agent-box config check agy` in the affected environment. Restore the profile
or fix the conflict it reports before running `agent-box config apply` from
a host terminal. If a running box still has the old directory mounted, save
the sessions and restart the box. See
[Antigravity settings](configuration.md#the-configuration-menu).

**An Antigravity workflow role stops even though `agy` exited zero.** Check the
attempt diagnostics. A denied tool, incompatible model or incomplete result
can invalidate the role. Use the assignment's scope tools, supply explicit
worker write paths, and select a single supported model. See
[managed Antigravity roles](integrations/workflow.md#managed-antigravity-roles).

**`gh` is unauthenticated inside the box.** That is the default; see
[Git and GitHub](integrations/git.md).

**The workspace root rejects the current directory.** `--workspace` names a
directory that does not contain the current one. Change directory or pass
another path.

**A tool is missing from the box.** Check `agent-box config show`: its image
group may be off. Enable it, then stop/relaunch the workspace; the new launch
automatically builds changed image inputs. Project-specific toolchains belong in the project, declared through `mise`.

**A shared skill is missing or points somewhere unexpected.** Run
`agent-box doctor`, then `agent-box config apply`. agent-box never overwrites
a skill directory or link it did not create; it reports it and keeps yours.

**A tmux session failed without output.** A wrapped session reports only its
exit status. Rerun with `--no-tmux` to see what the command printed.

## Known limitations

- Linux with rootless Podman 5.0 or newer only.
- Workspace boxes are transient. Detached sessions survive a lost terminal,
  but not a host reboot or a forced container kill.
- `~/.agents` is mounted as a whole tree. It is read-only except for the
  `skills/` subtree and its external symlink targets.
- The agent browser is amd64 and arm64 only, the architectures Playwright
  publishes Chromium for.
- Host audio needs a PulseAudio-compatible server on the host (PulseAudio or
  PipeWire's `pipewire-pulse`) at `/run/user/<uid>/pulse/native`, and exposes
  both microphone and speakers.
- Extra workspace mounts require a local `agent-box` launch.
