# Git and GitHub

Signing in to `gh` on the host does **not** give a box a GitHub credential. Choose
what reaches a session under **Credentials → Git**, **GitHub** and **GitLab**.

| Setting | Default | What it exposes |
| --- | --- | --- |
| `credentials.git.identity` | on | `user.name` and `user.email` only |
| `credentials.git.full_config` | off | All of `~/.config/git`, overridden by `~/.gitconfig`, including helpers, header tokens and URL rewrites |
| `credentials.github.token` | off | All permissions of the forwarded token |
| `credentials.github.config` | off | A copy of `~/.config/gh`, which may contain tokens |
| `credentials.gitlab.config` | off | A copy of the glab configuration with access tokens |

```bash
agent-box --gh-token claude        # also --no-gh-token
agent-box --gh-config codex
agent-box --glab-config codex      # also --no-glab-config for a new box
agent-box --git-config codex
```

## GitHub token

Each launch with forwarding passes whichever of `GH_TOKEN` and `GITHUB_TOKEN`
are set, including both. With neither, it uses `gh auth token`. Podman gets
variable names only. Existing sessions keep their environment.

Enable forwarding **when creating the box** to make Git ask `gh` for credentials
and rewrite standard SSH remotes to HTTPS on `github.com` only. Changing token
forwarding later leaves the Git rules unchanged. SSH keys and the agent
socket stay on the host by default. For `Host key verification failed`, use HTTPS.

A new box copies selected settings into `~/.config/git`, `~/.config/gh` and
`~/.config/glab-cli`, following symlinks. The GitHub copy ignores `GH_CONFIG_DIR`.
`GIT_CONFIG_GLOBAL` points to the Git copy, which disables automatic worktree
pruning to protect other checkouts. Run `agent-box stop` and relaunch to
replace these copies. If a requested copy was unavailable at creation,
repeating its flag on a later launch warns and joins the box without that
host configuration. Automatic [Herdr recovery](herdr.md) also leaves out
the missing copy, even if the keyring is now unlocked. To forward it, fix
the host source, stop the box and start a new one manually.

## GitLab CLI

`glab` is in every image. The source is `GLAB_CONFIG_DIR`, then
`~/.config/glab-cli` if it has `config.yml`, then `$XDG_CONFIG_HOME/glab-cli`,
using the account home. System-wide configuration is not copied. The host files
are unchanged and the box never gets the keyring.

For hosts with `use_keyring: true`, agent-box reads their tokens with the host
`glab`. Install it and unlock the keyring first. Shell tokens are ignored during
lookup. If a lookup fails or exceeds 15 seconds, or agent-box cannot read or
parse `config.yml`, the box starts without glab configuration and says why.
Use YAML block mappings and single-line authentication values. Avoid ambiguous
keys, merges and aliases.

OAuth tokens are copied without refresh tokens, so they work only until they
expire. Run `glab auth login` in the box, or renew on the host and recreate the
box. Set up GitLab Git authentication separately.

To skip certificate validation for an untrusted GitLab, which disables it for all
glab requests in the session, use `--env GLAB_SKIP_TLS_VERIFY=true` or
`box.env.set`. Per-host TLS settings are copied; CA files outside the glab
directory need a mount.

## Checking it

`agent-box doctor` reports the `glab` version, the Git identity and the GitHub
account `gh` uses in the box. Unauthenticated `gh` there is normal. The
[tracker's GitHub Projects connection](tracker.md#github-projects) has its own token.
