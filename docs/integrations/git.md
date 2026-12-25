# Git and GitHub

Signing in to `gh` on the host does **not** give a box a GitHub credential. Choose
what reaches a session under **Credentials → Git**, **GitHub** and **GitLab**.

| Setting | Default | What it exposes |
| --- | --- | --- |
| `credentials.git.identity` | on | `user.name` and `user.email` only |
| `credentials.git.full_config` | off | Your whole `~/.gitconfig`, which often holds credential helpers, header tokens and URL rewrites |
| `credentials.github.token` | off | A live token for everything your account can reach |
| `credentials.github.config` | off | A copy of `~/.config/gh`, which stores that token on disk |
| `credentials.gitlab.config` | off | A copy of the glab configuration with access tokens |

```bash
agent-box --gh-token claude        # also --no-gh-token
agent-box --gh-config codex
agent-box --glab-config codex      # also --no-glab-config for a new box
agent-box --git-config codex
```

## GitHub token

agent-box forwards `GH_TOKEN` or `GITHUB_TOKEN` if your shell sets one, otherwise
the token from `gh auth token`, by name, so it never appears in a process list.
In the box Git asks `gh` for credentials for `github.com` only, and SSH remotes on
`github.com` are rewritten to HTTPS in the box's own Git configuration. Your
repository and host configuration are unchanged. The token is read at every
launch, so a renewed `gh` login reaches the next pane; existing sessions keep
their environment.

Only HTTPS authentication is forwarded. SSH keys and agent are never mounted, so
`Host key verification failed` means a remote still uses SSH: use HTTPS instead of
mounting keys or disabling host key checks.

Git, `gh` and `glab` configuration is copied when the box is created, under
`~/.config/git/config`, `~/.config/gh` and `~/.config/glab-cli`. Changes in the box
are lost, and new settings need `agent-box stop` and a relaunch.

## GitLab CLI

`glab` is in every image. The source is `GLAB_CONFIG_DIR`, then
`~/.config/glab-cli` if it has `config.yml`, then `$XDG_CONFIG_HOME/glab-cli`,
using the account home. System-wide configuration is not copied. The host files
are unchanged and the box never gets the keyring.

For hosts with `use_keyring: true`, agent-box reads their tokens with the host
`glab`: install it and unlock the keyring before creating the box, or the box starts
without glab configuration and says why. Shell token variables are not forwarded. OAuth tokens are
copied without refresh tokens, so they work only until they expire: run
`glab auth login` in the box, or renew on the host and recreate the box.
Ambiguous YAML (merges, aliases, unusual authentication syntax) is not forwarded
rather than guessed. Git credential helpers and SSH rewrites for GitLab are not set up.

To skip certificate validation for an untrusted GitLab, which disables it for all
glab requests in the session, use `--env GLAB_SKIP_TLS_VERIFY=true` or
`box.env.set`. Per-host TLS settings are copied; CA files outside the glab
directory need a mount.

## Checking it

`agent-box doctor` reports the `glab` version, the Git identity and the GitHub
account `gh` uses in the box. Unauthenticated `gh` there is normal. The
[tracker's GitHub Projects connection](tracker.md#github-projects) has its own token.
