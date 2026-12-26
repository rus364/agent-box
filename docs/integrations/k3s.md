# k3s cluster

Off by default. Each enabled project gets its own single-node
[k3s](https://k3s.io) cluster in a rootless Podman sidecar next to the box. The
agent can deploy and test with `kubectl` and `helm` without needing credentials
for another cluster. The box gets no extra privilege.

## Enabling it

Turn on **Workspace box → k3s cluster → enabled** (`box.k3s.enabled`), globally or
for one project:

```bash
agent-box config set --project box.k3s.enabled=true
agent-box build              # optional, fetch the k3s image first
agent-box --k3s codex        # or --no-k3s (flags save nothing)
```

The first launch starts the cluster and waits for a Ready node. In the box the
kubeconfig is read-only at `~/.kube/k3s.yaml`, selected by `KUBECONFIG`, with
context `agent-box`; a host `k3s.yaml` you forward conflicts with it, rename it or
disable k3s. `kubectl` and `helm` come from the `kubernetes` image group (on by
default).

The same setting applies to `--host`, which then needs local rootless Podman and
`kubectl` (and `helm` if used). Host and box share the cluster; agent-box sets
`KUBECONFIG` for the agent only and leaves your shell and `~/.kube/config` alone.
A failed host `/readyz` check stops launch. MiniMax `acp` and foreground
`app-server` use the cluster. Login, proxy and daemon management skip it.
Host sessions retain ordinary Kubernetes access. Over SSH the API listens on
the host running agent-box.

The first active session sets the project's choice and later sessions follow it.
End host sessions before `agent-box stop` to change that choice. After an
update stop older host sessions that share k3s or could stop it on exit.
Inside a managed box `--host` inherits its choice. Nested boxes get no cluster,
even with `--k3s`.

```json
{"version": 2, "box": {"k3s": {"enabled": true, "traefik": true, "ports": ["8080:80"], "manifests": "deploy/k3s"}}}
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
| `cpus`, `memory` | no limit | Sidecar limits as strings, such as `"2"` and `"4g"` |
| `ports` | none | `[IP:]HOST:CONTAINER[/tcp\|udp]`, default loopback TCP; other addresses only in global or personal settings |
| `manifests` | none | Read-only project directory of YAML and `HelmChart` applied at start and on change. No `..`, commas or links outside the project |
| `registry_mirrors` | none | `{"docker.io": ["https://mirror.example"]}` in `registries.yaml`. Use credential-free HTTP(S) URLs and a state path without commas |
| `extra_args` | none | Server flags such as `["--cluster-cidr=10.60.0.0/16"]` |
| `version` | pinned | A `rancher/k3s` tag such as `v1.33.5-k3s1` or empty for the pinned digest |
| `ready_timeout` | 180 | Seconds to wait for a Ready node (30–1800) |

Stop and relaunch to apply changed settings. If you change only `ports`, the
next launch joins the running box and warns that it keeps its current ports.
It refuses to join if the box still publishes a non-loopback port you removed.

A changed sidecar recipe recreates the sidecar on the same volume. A failed
host check or image pull before replacement leaves the old sidecar running.
Back up data and run `agent-box stop --cluster-data` before a downgrade.
The default CNI is flannel. Cilium needs privileges outside rootless Podman.

With Traefik, `"ports": ["8080:80"]` exposes an Ingress at `http://127.0.0.1:8080`.
The API alone gives no route to ClusterIP addresses. A `kubectl port-forward`
listener in the box needs a [workspace publication](../networking.md#publish-a-service)
and a matching bind address for host access on the default network.

## Lifetime and data

The data is the volume `agent-box-k3s-<workspace id>`, shared by host and box
sessions. **`agent-box stop --cluster-data` permanently deletes the cluster and its
data** and its kubeconfig; if unexpected files block removal, inspect them and
retry. Retained or unverified data requires `persistent_data: true`.

A successful host reservation or box creation commits retention, even if the
agent then fails. A failed start with `lifetime: box` rolls back only its own
new sidecar start and new disposable data. A persistent cluster can remain after
a failed host check. Both stop commands use the recorded policy.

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
it before switching, even after reboot. Retry interrupted stops from that profile.
The next project command detects an exited box or killed host runner. A surviving
host agent still counts as a consumer.

## Trust boundary

> [!IMPORTANT]
> The agent is cluster-admin. Privileged pods, `hostPath: /`, `hostPID` and
> `hostNetwork` land in the **sidecar**, not on your host: your home and extra
> mounts are not there. Root in a pod is root in the sidecar's user namespace,
> which maps to your own user.

Pods can reach external networks. A privileged pod has a wider
kernel surface than the box, comparable to the `podman` group. The kubeconfig holds
the admin certificate, kept with mode 0600 in
`~/.local/share/agent-box/runtime/workspaces/<id>/k3s/` and mounted read-only.

## Requirements and troubleshooting

cgroup v2 with `cpu`, `cpuset`, `io`, `memory` and `pids` delegated to your user
(the first launch names a missing one; on systemd add a `user@.service` drop-in
with `Delegate=cpu cpuset io memory pids` and log in again), local rootless Podman
5 or later and amd64 or arm64. Only the isolated box's API forward needs pasta.

`agent-box doctor` checks the cluster from the box (`k3s cluster: OK ...` or
`disabled`).

- **Not ready in time.** The message ends with the sidecar log; a slow first
  start, such as pulling Traefik, may need a larger `ready_timeout`.
- **`kubectl` connection refused.** The sidecar was recreated or stopped after the
  box started: `agent-box stop` and relaunch.
- **A name is taken.** agent-box never touches an `agent-box-k3s-…` container,
  network or volume it did not create; rename or remove it.
