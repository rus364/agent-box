# The workspace image

Every box runs the same local image, `localhost/agent-box:latest` (override
with `AGENT_BOX_IMAGE`), built from the installed package's `Containerfile` on
Ubuntu 26.04 LTS. It has a base set everyone gets plus optional tool groups
chosen under **Workspace box → Image tools** in `agent-box config`
(`box.tools.<group>`).

| Always | Included |
| --- | --- |
| Agents | Claude Code, Codex CLI, MiniMax Code, Antigravity CLI |
| Languages | Python, uv, Node.js 22, Bun, mise |
| Source control | git, git-lfs, gh, glab |
| Shell tooling | tmux, jq, ripgrep, fd, fzf, just, build essentials, network utilities |

| Optional group | Default | Included |
| --- | --- | --- |
| `analysis` | on | shellcheck, sqlite3, jscpd |
| `kubernetes` | on | kubectl, Helm, yq |
| `virtualization` | off | QEMU x86-64 and aarch64, OVMF; also gates `/dev/kvm` passthrough |
| `podman` | off | Nested rootless Podman, userspace networking and image builds; see [nested Podman](nested-podman.md) |
| `freehand` | off | [Freehand CLI](usage.md#freehand) for amd64 and arm64 |
| `skopeo` | off | Inspecting, copying and listing registry images without Podman's namespace permissions |
| `yc` | off | Yandex Cloud CLI; selected for you when [cloud CLI profiles](integrations/cloud-profiles.md) are forwarded |
| `aws` | off | AWS CLI v2 with its built-in help for x86_64/aarch64; selected when AWS [cloud CLI profiles](integrations/cloud-profiles.md#aws-cli-v2) are forwarded |

**Workspace box → k3s cluster** is not an image group: it runs a per-project
[k3s cluster](integrations/k3s.md) in a sidecar container beside the box
(`box.k3s.enabled`, off by default).

Project-specific toolchains belong in the project, declared through `mise`,
not in an image everyone shares. Tools you add with `mise use -g` and project
configurations you `mise trust` survive box recreation: mise's installs,
global configuration and trust records live in agent-box state shared by
every box, separate from the host's own mise. Inside the box they use
`~/.local/share/mise`, `~/.config/mise` and `~/.local/state/mise`.

General tool caches (`~/.cache`, or the configured `XDG_CACHE_HOME`, including uv
downloads and temporary `uvx` environments) stay in the workspace container's
writable filesystem by default. The usual paths stay unchanged; no additional
cache mount, volume or host directory is created. Removing the container removes
its cache. Concurrent sessions in the same box share that cache until the box is removed.
The image prepares the configured cache directory with the workspace user's
ownership, including paths outside the home; changing that path rebuilds the image.
If a workspace or another host mount includes the cache path itself (for example,
the entire home directory or a persistent tool directory), a disposable cache
would actually write to the host. That conflicting selection is refused:
choose a different cache path, a more specific project/mount or
explicitly enable persistence. Agent-box does not relocate the cache or add a
separate storage object to hide that conflict.
Enable **Workspace box → Keep tool cache
between boxes** (`box.persistent_cache`) to reuse a shared host-backed cache.
Bun uses its own default cache lookup under `XDG_CACHE_HOME`, without
`BUN_INSTALL_CACHE_DIR`; the persistence switch covers that cache too. Forwarded kubeconfigs keep `~/.kube` read-only while its
standard `cache` child is overlaid writable (private tmpfs by default, shared
host-backed directory with persistence enabled). With persistence off, later
boxes may need network access to download caches again.
Installed Python versions/uv tools, mise tools/configuration/trust and Cargo/Rust
installations remain persistent independently of that switch. Host sessions use
their normal host cache paths.

No historical cache setting is migrated. Configure the desired current setting
explicitly and stop/relaunch an existing workspace to change its mount policy. Switching it off
does not delete an old shared cache or third-party data. There is no cache-clean
command in agent-box.

Workspace and browser launchers share immutable runtime copies. New copies carry
a retention-protocol marker; unmarked legacy copies are preserved because old
launchers can prepare them without locking or refreshing their timestamps.
On preparation, agent-box keeps the two latest marked copies in each runtime family and copies reused
within seven days; it retires older copies only after checking all of its user's
container mounts, process arguments and live Claude MCP configurations. Unknown references or old browser brokers
whose runtime cannot be identified retain the copies. Atomic-write staging files
use writer locks; a later write removes abandoned files older than one day in the
same directory, preserving active writers. These are internal retention rules,
not cleanup of installed tools, workflow evidence or user project data.

The build pins `@minimax-ai/code@0.8.9`, verifies the tarball SHA-512,
installs the CLI and native SQLite dependency in a root-owned prefix and
checks the exact installed version. Workspace admission and `agent-box doctor`
accept [MiniMax Code 0.8.x starting at 0.8.8](integrations/minimax.md#managed-workflow-roles).
A compatible patch requires no rebuild. Running boxes keep their original
launcher. To pick up a new compatibility rule, save active sessions, run
`agent-box stop` and relaunch.

The launcher uses the image's Node.js even in projects with their own Node
version. Launches that admit MiniMax cannot mount over the MiniMax wrappers
in `/usr/local/bin`, `/usr/bin/node` or `/opt/agent-box-mcode`.
Choose a narrower project or mount if a parent directory overlaps them.
To adopt a new pin, run `agent-box build` and
restart the workspace after saving active sessions. Check `agent-box doctor`
for the installed version. See [MiniMax Code](usage.md#minimax-code) for sign-in.

The Antigravity CLI layer fetches the official Linux release manifest over HTTPS
for amd64 or arm64 and verifies the artifact against the manifest's SHA-512.
The image owns the payload in `/opt/agent-box-agy` and the `/usr/local/bin/agy`
wrapper. The wrapper disables self-updates and enables file-backed OAuth in
the workspace. Run `agent-box doctor` to check the installed version and state
mount. Workspace launches require `agy` 1.5.30 or later. See
[Antigravity CLI sign-in](usage.md#antigravity-cli).

## Building and refreshing

```bash
agent-box build      # cached build
agent-box update     # refresh frequently updated tools
agent-box rebuild    # pull the base image and rebuild without layer cache
```

- `build` and `update` reuse the local base image. `update` refreshes Codex,
  Claude, Antigravity CLI, Node.js 22 and npm, mise, uv, Bun and the enabled Kubernetes tools.
- Pinned jscpd and Freehand layers are reused while their inputs are unchanged.
- Ubuntu packages, including security fixes, are refreshed only by `rebuild`.
- APT archives and npm downloads use persistent builder cache mounts
  (`agent-box-apt`, `agent-box-npm`) outside the image; `rebuild` keeps them.

With `box.tools.freehand` enabled, the image installs `freehand-ai==0.1.6`
into `/opt/agent-box-freehand` with pip hash checking and binary wheels only.
The build checks the installed distribution and `/usr/local/bin/freehand --version`.
`agent-box doctor` reports version drift. A missing tool-group label means the
installed groups are unknown. The launcher refuses `freehand update`. To adopt
a changed pin after upgrading agent-box, run `agent-box build`, save active
sessions and run `agent-box stop` before relaunching.

Before creating a new workspace, agent-box compares the image's build-input
fingerprint with the current recipe, copied assets, host identity and effective
build arguments (including tool groups and the explicit tool-refresh token).
Missing images, changed inputs and old images without this label trigger a cached
build automatically. Unrelated launcher/skill changes do not rebuild the image.
The build uses a private snapshot of those inputs, and its successful result is
selected by immutable image ID. Concurrent automatic and explicit builds share a
lock; a failed build retains the previous image and aborts the new launch with
instructions to fix and retry. There is no silent stale-image fallback.

The Python package includes the build inputs; no checkout is needed. Installer
upgrades do not run Podman. The next new workspace launch handles changed inputs.
Running workspaces keep their original image; stop and launch explicitly to adopt
an updated runtime or image. Native `--host` sessions do not build workspace images.
`config show` can report tool-group drift without building. `doctor` and
the agents' `--help` and `--version` commands run in a workspace. Joining a
running box skips the build. For a new box these commands can build with
a cached base image but never pull images. If the base image or an enabled
k3s image is missing, run `agent-box build` first.

Automatic reconciliation does not poll registries for a newer base or refresh
unpinned tool versions when the recipe is unchanged. Use `update` for fresh tools
and `rebuild` for base/OS updates as above; `build` can prepare the image ahead of a
launch. Builds may require network access even with cached layers.

The [agent browser](integrations/browser.md) uses a separate managed image. Its
setting does not participate in workspace build arguments or tool-group labels.
