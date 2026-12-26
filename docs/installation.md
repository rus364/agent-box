# Installation, updating and removal

## Requirements

- Linux.
- Python 3.11 or newer. The package has no runtime dependencies.
- [uv](https://docs.astral.sh/uv/guides/tools/) or [pipx](https://pipx.pypa.io/stable/)
  for the PyPI and Git routes.
- Local rootless Podman 5.0 or newer, with a subordinate UID/GID range for your
  user in `/etc/subuid` and `/etc/subgid` (most distributions add one with the user).
- Git, which decides what to mount and feeds the status line and push checks.
- Optional `gh` for `gh auth token`. You can also
  [forward a shell token](integrations/git.md#github-token).

Docker is not supported: rootless Docker has no `--userns=keep-id`, which keeps
files an agent writes owned by you. Podman installs beside Docker; install the
`podman` package, not `podman-docker`, which replaces the `docker` command.

Run as your own user. The launcher checks Podman, `newuidmap`, `newgidmap` and
both ID ranges. After changing ranges, run `podman system migrate`.
For a newer Podman build see the
[Podman installation guide](https://podman.io/docs/installation).

## Install

The distribution is `agent-box-tool`, the command is `agent-box`.

```bash
uv tool install agent-box-tool
uv tool update-shell   # if the installer reports its bin directory is not on PATH
```

With pipx:

```bash
pipx install agent-box-tool
pipx ensurepath
```

Reopen the shell after changing PATH. To pin a release, install
`agent-box-tool==X.Y.Z`. You can also install from public Git without a GitHub
account; omit the tag only if you want the development branch:

```bash
uv tool install 'git+https://github.com/rus364/agent-box.git@vX.Y.Z'
# or: pipx install 'git+https://github.com/rus364/agent-box.git@vX.Y.Z'
```

Then:

1. Run `agent-box config`. Saving applies the integrations you select; see
   [Configuration](configuration.md). Installing the package does not edit Claude
   or Codex settings.
2. Log in with `claude` or `codex` on the host; the box uses `~/.claude` and
   `~/.codex`. For the others see [MiniMax Code](usage.md#minimax-code) and
   [Antigravity CLI](usage.md#antigravity-cli).
3. Start a session. The first use builds the workspace image, which takes a few
   minutes once.

```bash
cd ~/code/my-project
agent-box claude          # or codex, mcode, agy
```

Ask the agent "set up agent-box here" to
[configure the project](configuration.md#set-up-a-project-with-an-agent).

## Arch Linux / AUR

The AUR package is `agent-box`:

```bash
yay -S agent-box
```

Or review and build the recipe:

```bash
git clone https://aur.archlinux.org/agent-box.git
cd agent-box
makepkg -si
```

It uses system Python and depends on Podman and Git; pacman owns
`/usr/bin/agent-box`. Set up rootless Podman as under
[Requirements](#requirements), then run `agent-box config` as your normal user.
Package scripts never edit users' homes.

To switch from uv or pipx, install the Arch package, remove the old tool and
refresh the shell's command cache. Do not run `agent-box uninstall`: you keep
the integrations, settings and workspace data.

```bash
uv tool uninstall agent-box-tool  # or: pipx uninstall agent-box-tool
hash -r
command -v agent-box              # should print /usr/bin/agent-box
```

If another command wins, remove the alias or fix PATH.

Update with your AUR helper (`yay -Syu`) or rebuild with `makepkg -si`. When Arch
changes Python's minor version,
[rebuild the package](https://wiki.archlinux.org/title/Python#Module_not_found_after_Python_version_update).
To remove it, run `agent-box uninstall` first, then `sudo pacman -R agent-box`.

## Shell completion

Add one line to `~/.bashrc`, or to `~/.zshrc` after `compinit`:

```bash
source <(agent-box completion bash)   # zsh: source <(agent-box completion zsh)
```

Candidates are computed on each Tab, so you never regenerate the script.

## Updating

```bash
uv tool upgrade agent-box-tool    # or: pipx upgrade agent-box-tool
```

0.x gives no compatibility guarantee and no migration, so you may need to
configure again; see the [experimental release policy](compatibility.md). A
reinstall alone does not remove old settings. A pinned Git tag or commit stays
pinned until you select another, for example
`uv tool install --force 'git+https://github.com/rus364/agent-box.git@vX.Y.Z'`
(`pipx install --force` likewise). Do not use TestPyPI for normal installations.

After an update:

- The next host agent launch refreshes configured integrations when the saved
  format is supported. `agent-box config apply` does it by hand or retries.
- Running boxes keep their launcher version. If a launch reports a different
  runtime, run `agent-box stop` and launch again. Unreferenced launcher copies
  can be retired after seven days. The latest two marked copies of each kind
  and all unmarked copies are kept.
- The next new box rebuilds the image automatically if its inputs changed. See
  [building and refreshing](image.md#building-and-refreshing).

## Uninstalling

In a host terminal outside any agent session, remove integrations first.

```bash
agent-box uninstall       # --purge also deletes configuration and state
uv tool uninstall agent-box-tool   # or: pipx uninstall agent-box-tool
```

`agent-box uninstall` removes its status line, hooks, delegation grants, skills
and skill links, rendered credentials and boxes. Your own integrations and
hand-written grants stay. So do the container image (the report prints the
command that removes it), the installer's command and your shell PATH.

- Keep local Podman available until uninstall confirms that all boxes have
  stopped. It refuses remote connections: unset `CONTAINER_HOST` and
  `CONTAINER_CONNECTION` and check that `podman info` shows a local rootless engine.
- If k3s cleanup fails, retry from the same state profile. Purge keeps the
  profile until the cluster is gone.
- `--purge` also deletes configuration and state, including stored tokens. It
  lists the k3s and nested Podman volumes before asking; `--yes` skips the
  question. These volumes are shared across `AGENT_BOX_STATE_DIR` profiles, and
  volumes of another or unknown state directory are listed separately but
  deleted too.

## Contributor installation

From a clone, install editable:

```bash
uv tool install --editable .
agent-box selftest
python3 tests/run_suite.py   # full suite, isolated from your real configuration
```

The next host launch picks up changed package contents. To work inside a box, see
[Developing agent-box inside agent-box](design/integrations.md#developing-agent-box-inside-agent-box).
