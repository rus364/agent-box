# k3s cluster

Off by default. Each enabled project gets its own single-node
[k3s](https://k3s.io) cluster in a rootless Podman sidecar next to the box. The
agent uses `kubectl` and `helm` to deploy, test and tear down without reaching any
cluster of yours. The box gets no extra privilege; nothing needs root on the host.

## Enabling it

Turn on **Workspace box → k3s cluster → enabled** (`box.k3s.enabled`), globally or
for one project:

```bash
agent-box config set --project box.k3s.enabled=true
agent-box --k3s codex        # or --no-k3s: one launch, saves nothing
agent-box build              # optional: fetch the k3s image (about 250 MB) first
```

The first launch starts the cluster and waits for a Ready node. In the box the
kubeconfig is read-only at `~/.kube/k3s.yaml`, selected by `KUBECONFIG`, with
context `agent-box`; a host `k3s.yaml` you forward conflicts with it, rename it or
disable k3s. `kubectl` and `helm` come from the `kubernetes` image group (on by
default).

The same setting applies to `--host`, which then needs local rootless Podman and
`kubectl` (and `helm` if used). Host and box share the cluster; agent-box sets
`KUBECONFIG` for the agent only and leaves your shell and `~/.kube/config` alone.
A failed cluster stops the launch rather than falling back to another context.
Host sessions are not a credential sandbox. Over SSH the API listens on the host
running agent-box.

The first active session sets the project's choice and later sessions follow it.
An opposite explicit flag needs `agent-box stop` (and end host sessions). After a
package update, stop older host sessions that share k3s before starting a new one.
Boxes started inside a box get no cluster.

```json
{"box": {"k3s": {"enabled": true, "traefik": true, "ports": ["8080:80"], "manifests": "deploy/k3s"}}}
```

## Settings

**Workspace box → k3s cluster** (`box.k3s`); ports are edited under
**Workspace box → Network**. All may be set per project.

| Setting | Default | Effect |
| --- | --- | --- |
| `enabled` | off | Run the cluster and select its kubeconfig |
| `lifetime` | `persistent` | `persistent`: runs until `agent-box stop`. `box`: stops after the box and last host session end |
| `persistent_data` | on | Off makes disposable data, deleted on stop |
| `traefik` | off | Ingress controller |
| `servicelb` | on | Addresses for LoadBalancer services |
| `metrics_server` | off | `kubectl top` and autoscaling |
| `local_storage` | on | `local-path` StorageClass |
| `network_policy` | on | NetworkPolicy enforcement |
| `cpus`, `memory` | no limit | Sidecar limits, such as `2` and `4g` |
| `ports` | none | `[IP:]HOST:CONTAINER[/tcp\|udp]`, default loopback TCP; other addresses only in global or personal settings |
| `manifests` | none | Project directory of YAML and `HelmChart` applied at start and on change, mounted read-only; may not leave the project |
| `registry_mirrors` | none | `{"docker.io": ["https://mirror.example"]}`, without credentials |
| `extra_args` | none | Extra `k3s server` flags |
| `version` | pinned | A `rancher/k3s` tag such as `v1.33.5-k3s1` |
| `ready_timeout` | 180 | Seconds to wait for a Ready node |

Changing anything except `lifetime`, `persistent_data` and `ready_timeout`
recreates the sidecar on the same data, and the box with it: a running box refuses
the launch until `agent-box stop`. With only `ports` changed it accepts the launch
and keeps its ports, unless it publishes a non-loopback port you removed. A failed check or image pull leaves the old
sidecar running. To open an Ingress from your browser use `traefik` with
`"ports": ["8080:80"]` at `http://127.0.0.1:8080`, or `kubectl port-forward` in the
box. k3s cannot downgrade data: run `agent-box stop --cluster-data` before an
older `version`. The CNI is k3s's flannel; Cilium cannot run rootless.

## Lifetime and data

The data is the volume `agent-box-k3s-<workspace id>`, shared by host and box
sessions. **`agent-box stop --cluster-data` permanently deletes the cluster and its
data** and its kubeconfig; if unexpected files block removal, inspect them and
retry. Once data was kept, a later `persistent_data: false`
refuses to reuse it.

| Event | Cluster | Data |
| --- | --- | --- |
| Box ends, `lifetime: persistent` | keeps running | kept |
| Last consumer ends, `lifetime: box` | stopped | kept unless `persistent_data` is off |
| `agent-box --host stop` | stops when host sessions end, unless a box uses it | creation-time policy |
| `agent-box stop` | stopped | kept, unless `persistent_data` is off |
| `agent-box stop --cluster-data` | removed | deleted |
| `agent-box workspaces rm` / `prune` | removed | deleted after you confirm |
| `enabled` turned off | stopped when the next box is created | kept |
| `agent-box uninstall` | removed | kept |
| `agent-box uninstall --purge` | removed | listed and deleted after confirmation or `--yes` |

`agent-box stop`, workspace removal and uninstall refuse while host sessions are
running: end them with `agent-box --host stop`. One project has one cluster across
state directories: end sessions and `agent-box stop` from the profile that started
it before switching. If a stop is interrupted, retry it from that profile. A box
that ends on its own, or a killed host runner, is noticed at the next agent-box
command for the project; an idle cluster uses about 500 MB until then.

## Trust boundary

> [!IMPORTANT]
> The agent is cluster-admin. Privileged pods, `hostPath: /`, `hostPID` and
> `hostNetwork` land in the **sidecar**, not on your host: your home and extra
> mounts are not there. Root in a pod is root in the sidecar's user namespace,
> which maps to your own user.

Pods have the same outbound network as the box, and a privileged pod has a wider
kernel surface than the box, comparable to the `podman` group. The kubeconfig holds
the admin certificate, kept with mode 0600 in
`~/.local/share/agent-box/runtime/workspaces/<id>/k3s/` and mounted read-only.

## Requirements and troubleshooting

cgroup v2 with `cpu`, `cpuset`, `io`, `memory` and `pids` delegated to your user
(the first launch names a missing one; on systemd add a `user@.service` drop-in
with `Delegate=cpu cpuset io memory pids` and log in again), rootless Podman with
pasta (5 or later), amd64 or arm64.

`agent-box doctor` checks the cluster from the box (`k3s cluster: OK ...` or
`disabled`).

- **Not ready in time.** The message ends with the sidecar log; a slow first
  start, such as pulling Traefik, may need a larger `ready_timeout`.
- **`kubectl` connection refused.** The sidecar was recreated or stopped after the
  box started: `agent-box stop` and relaunch.
- **A name is taken.** agent-box never touches an `agent-box-k3s-…` container,
  network or volume it did not create; rename or remove it.
