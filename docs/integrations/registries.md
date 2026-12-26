# Container registries and Helm repositories

Off by default. Logins made on the host with `podman login`, `helm registry login`,
`helm repo add` or a script such as `yc-cr-auth` are copied into the box.

```bash
agent-box config    # Credentials → Container registries
```

Turn **Enabled** on and tick **Registry hosts** and **Helm repositories**; nothing
is ticked for you and no credential value is shown. A chosen entry the host no
longer has stays listed so you can untick it.

| Host file | Used by |
| --- | --- |
| `$XDG_RUNTIME_DIR/containers/auth.json`, then `~/.config/containers/auth.json` | podman, skopeo, buildah |
| `~/.config/helm/registry/config.json` | helm (OCI) |
| `~/.config/helm/repositories.yaml` | helm repositories |

`REGISTRY_AUTH_FILE`, `HELM_REGISTRY_CONFIG` and `HELM_REPOSITORY_CONFIG` are
honored on the host. The box gets filtered copies at the standard paths
(`~/.config/containers/auth.json`, `~/.config/helm/...`), mounted read-only.
A host selection includes repository-specific logins. Helm and Podman keep
separate credentials. Earlier container files win for scopes they cover, and
the first Helm repository of each name wins. With nested Podman the copy also
keeps the image's `storage.conf`.

agent-box never runs a login command. Credential helpers (`credHelpers`,
`credsStore`), unusual repository YAML, missing entries and unreadable files are
reported at launch, which continues without them.

Copies are rewritten at every launch, so a login renewed on the host (such as a
12-hour Yandex IAM token) reaches a running box on the next launch. Renew on the
host, not in the box; `helm repo update` refreshes the box's own index cache. A box
keeps the switch and selection it was created with: change them, then
`agent-box stop`. Avoid mounts at or below `~/.config/helm` and, with registry
hosts selected, `~/.config/containers`. They block launch.

```bash
agent-box --registries claude       # forward the chosen logins to the box
agent-box --no-registries claude    # withhold them
```
