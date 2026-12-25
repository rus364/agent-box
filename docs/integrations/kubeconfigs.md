# Kubernetes configs

Off by default. Chosen kubeconfig files from `~/.kube` are copied into the box for
`kubectl` and `helm`. They often reach production clusters, so nothing is ticked
for you.

```bash
agent-box config    # Credentials → Kubernetes configs
```

The list shows kubeconfigs at the top of `~/.kube` (symlinks to files included;
hidden files and directories skipped) with how each authenticates, never a
credential value. A chosen file the host no longer has stays listed so you can
untick it.

```bash
agent-box --kubeconfigs claude       # forward the chosen files for this session
agent-box --no-kubeconfigs claude    # withhold them
```

## In the box

Each file is copied byte for byte under its own name into the box's `~/.kube`, so
paths and commands match the host. Files are never merged, because reused context
and user names would make `kubectl` pick the wrong cluster. A symlink becomes a
plain file with its target's content. The name `cache` is reserved.

```bash
kubectl --kubeconfig ~/.kube/prod.kubeconfig get ns
```

| A bare `kubectl`, `k9s` or `helm` | [k3s](k3s.md) on | k3s off |
| --- | --- | --- |
| reaches | the k3s cluster (`KUBECONFIG` is set to `~/.kube/k3s.yaml`) | your `~/.kube/config`, if chosen |

Choosing `config` without k3s makes your cluster the agent's default, as on the
host. A host `k3s.yaml` conflicts with k3s: rename it or disable k3s.

While forwarding is on, `~/.kube` is read-only, so use `--context` instead of
`kubectl config use-context`. Only `~/.kube/cache` is writable. Mounts at or below
`~/.kube` are refused while forwarding or k3s is on; a parent such as `~` is fine.

Copies are rewritten at every launch, so a changed host file reaches a running box
on the next launch for the project. A box keeps the switch and file selection it
was created with: change them, then `agent-box stop`. Forwarding needs the
`kubernetes` image group (on by default).

## What does not work in the box

The launch warns and still starts:

- **`exec: yc` without its profile.** Forward that profile in
  [cloud CLI profiles](cloud-profiles.md), which gives the whole account. Only
  `yc` on PATH or `~/yandex-cloud/bin/yc` works.
- **`exec: aws eks get-token` without AWS access.** Enable the `aws` group and
  forward the profile (`--profile`, else `AWS_PROFILE`, else `AWS_DEFAULT_PROFILE`,
  else `default`). Other executable paths are unsupported, and other `AWS_*`
  overrides are warned about. A profile check does not prove EKS access.
- **Other exec plugins and auth providers.** The box has neither the program nor
  the host login.
- **Files the kubeconfig names** (`certificate-authority`, `client-certificate`,
  `client-key`, `tokenFile`) exist only where mounted, for example with `--mount`;
  relative paths break.
- **A chosen file that is gone** or a broken symlink: its copy is removed.

Embedded tokens and certificates work as they are.
