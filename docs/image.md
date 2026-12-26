# The workspace image

Every box runs the local image `localhost/agent-box:latest` (override with
`AGENT_BOX_IMAGE`), built from the package's `Containerfile` on Ubuntu 26.04 LTS.
It has a base set plus optional tool groups, chosen under
**Workspace box → Image tools** in `agent-box config` (`box.tools.<group>`).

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
| `virtualization` | off | QEMU x86-64 and aarch64, OVMF, `/dev/kvm` if accessible unless you pass `--no-kvm` at creation |
| `podman` | off | [Nested rootless Podman](nested-podman.md) |
| `freehand` | off | [Freehand CLI](usage.md#freehand), amd64 and arm64 |
| `skopeo` | off | Inspect, copy and list registry images without Podman |
| `yc` | off | Yandex Cloud CLI, selected with [Yandex Cloud profiles](integrations/cloud-profiles.md) |
| `aws` | off | AWS CLI v2, selected for you with [AWS profiles](integrations/cloud-profiles.md#aws-cli-v2) |

A [k3s cluster](integrations/k3s.md) is not an image group: it runs in its own
sidecar container (`box.k3s.enabled`, off by default).

## Tools and caches that survive a box

Project-specific toolchains belong in the project, declared through `mise`.
Tools you add with `mise use -g` and configurations you `mise trust` survive box
recreation. mise's installs, global configuration and trust records are kept in
agent-box state (`~/.local/share/mise`, `~/.config/mise` and `~/.local/state/mise`
in the box), shared by every box and separate from the host's mise. Python
versions, uv tools and Cargo/Rust installations also persist.

General tool caches (`~/.cache` or `XDG_CACHE_HOME`, including uv downloads and
`uvx` environments) stay in the box and disappear with it. Turn on
**Workspace box → Keep tool cache between boxes** (`box.persistent_cache`) to
share one host-backed cache; turning it off does not delete that cache. While it
is off, a launch is refused if a mount would put the cache path on the host (for
example your whole home directory): choose another cache path or a narrower
mount, or turn persistence on. Bun follows its default cache lookup without
`BUN_INSTALL_CACHE_DIR`. With k3s or forwarded kubeconfigs, `~/.kube/cache` uses
private tmpfs or the shared cache with persistence on. Restart the box to switch.

## Versions

The image pins MiniMax Code (`@minimax-ai/code@0.8.9`) and Freehand
(`freehand-ai==0.2.0`). Workspace launches accept MiniMax Code 0.8.8 or newer
and Antigravity CLI 1.5.30 or newer. The build checks hashes for all three.
The Antigravity wrapper forces file-backed login and disables self-updates.
agent-box refuses `freehand update` in both modes. `agent-box doctor` reports the
installed versions. To adopt a new pin, run `agent-box build`, save your sessions
and run `agent-box stop` before relaunching.

For MiniMax keep mounts clear of its `/usr/local/bin` wrappers, the image's
Node (`/usr/bin/node`, `/bin/node`) and `/opt/agent-box-mcode`. For Antigravity
avoid `/usr/local/bin/agy` and `/opt/agent-box-agy`. Boxed Freehand requires its
exact pinned version. Keep mounts clear of `/usr/local/bin/freehand`,
`/opt/agent-box-freehand` and `/usr/bin/python3`.

## Building and refreshing

```bash
agent-box build      # cached build
agent-box update     # refresh frequently updated tools
agent-box rebuild    # pull the base image and rebuild without layer cache
```

- `update` refreshes Codex, Claude, Antigravity CLI, Node.js 22 and npm, mise,
  uv, Bun and the enabled Kubernetes, AWS and Yandex Cloud tools.
- Use `rebuild` to refresh the Ubuntu base and installed OS packages.
- APT and npm downloads are cached outside the image (`agent-box-apt`,
  `agent-box-npm`) and survive `rebuild`.

Before creating a box, agent-box builds automatically with the cache if the image
or its input label is missing or inputs changed (recipe, assets, tool groups,
cache path, user identity, refresh token). `config show` reports group drift
without building. A missing group label means unknown.
It does not check registries for a newer base or new tool versions: use `update`
or `rebuild`. A failed build keeps the old image and aborts the launch. Running
boxes keep their image until you stop them. Joining a running box and `--host`
sessions build nothing.

`doctor` and the agents' `--help` and `--version` run in a box. For a new box they
can build from a cached base image but never pull; if the base or k3s image is
missing, run `agent-box build` first. Installing or upgrading the package never
runs Podman. Builds can need network access even with a cached base.

The [agent browser](integrations/browser.md) has its own image, outside these
tool groups.
