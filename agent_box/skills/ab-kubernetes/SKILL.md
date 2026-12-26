---
name: ab-kubernetes
description: Work with Kubernetes and Helm from agent-box, including the project's own k3s cluster, forwarded kubeconfigs, locally built images and failed rollouts. Use for kubectl, helm, manifests, charts and cluster debugging.
---

# ab-kubernetes

## Which cluster

Before the first change and after switching kubeconfig or context, run `kubectl config current-context` and `kubectl cluster-info` with the same `--kubeconfig` and `--context` as the change, else you check the default cluster.

- Confirm that `KUBECONFIG` selects the project k3s file (`~/.kube/k3s.yaml` in a box) and context `agent-box`. A context name alone proves nothing. You are admin there. Data persists by default. Ask before deleting namespaces or volumes you did not create.
- Treat every other target as external. Change only what the user requested for that cluster and name it in your report.
- Forwarded files stay separate. Use `--kubeconfig ~/.kube/NAME --context NAME -n NS`. Managed box files are read-only, so `use-context` and `set-context` fail.
- No `kubectl` or `helm`: in a box ask the user to enable `box.tools.kubernetes`, stop the box and relaunch (enabling k3s alone does not install them); in a host session ask them to install the tool on the host. No cluster: ask for `box.k3s.enabled` or `--k3s`; do not start k3s, kind or minikube.

## Local images in the project cluster

The cluster does not see Podman's images. Do not push to a public registry; load through a privileged pod, only in the project cluster (node `agent-box-k3s-ID`; the script stops elsewhere, then ask). Requires `box.tools.podman`.

```bash
(
set -eu -o pipefail
command -v podman
k() { kubectl --context agent-box "$@"; }
case "$(k get nodes -o name)" in node/agent-box-k3s-*) ;; *) echo "not the project cluster"; exit 1 ;; esac
k apply -f - <<'Y'
apiVersion: v1
kind: Pod
metadata: {name: image-loader, namespace: kube-system}
spec:
  containers:
  - name: loader
    image: docker.io/library/busybox:1.37
    command: [sleep, infinity]
    securityContext: {privileged: true}
    volumeMounts: [{name: node, mountPath: /node}]
  volumes: [{name: node, hostPath: {path: /}}]
Y
k -n kube-system wait --for=condition=Ready pod/image-loader --timeout=90s
podman save localhost/app:dev | k -n kube-system exec -i image-loader -- chroot /node /bin/ctr -n k8s.io images import -
)
```

- Use `localhost/app:dev` in manifests with a non-`latest` tag and `imagePullPolicy: IfNotPresent`. With `latest` or no tag the default can force a pull.
- After a rebuild, load again and `kubectl --context agent-box rollout restart deploy/NAME`. Finish with `kubectl --context agent-box -n kube-system delete pod image-loader`.

## Reach a service

Run `kubectl port-forward svc/NAME LOCAL:PORT` in the background, then stop it. The API gives no direct route to pods or services. For host access publish the box port with a matching bind address. Built-in `box.k3s.traefik` (Ingress) and `box.k3s.metrics_server` (`kubectl top`) default off.

## Change and check

- Preview with `kubectl diff -f FILE` or `kubectl apply --dry-run=server -f FILE`. Client dry-run misses admission and schema errors.
- Wait, do not sleep: `kubectl rollout status deploy/NAME --timeout=120s`, `kubectl wait --for=condition=Ready pod -l app=NAME --timeout=120s`. A successful apply only means the API accepted it.
- Deployment selectors and most StatefulSet fields are immutable; ask before recreating a workload with data.
- Check `kubectl auth can-i VERB RESOURCE -n NS` before blaming a manifest for `Forbidden`.

## Find why a pod fails

1. `kubectl get pods -o wide`, then `kubectl describe pod NAME`: read the events at the end first.
2. `Pending`: resources, node selectors, taints or an unbound PVC. `ImagePull`: name, tag, pull secret. `CrashLoopBackOff`: `kubectl logs NAME --previous`, then exit code; 137 with `OOMKilled` is the memory limit.
3. Running but unreachable: `kubectl get endpointslices -l kubernetes.io/service-name=SVC`. If empty, check selectors and readiness first.
4. No shell in the image: `kubectl debug -it POD --image=busybox:1.37 --target=CONTAINER`.

## Helm

Check `helm version --short`: version 4 changed flags.

- Render before installing: `helm lint CHART` and `helm template NAME CHART -f values.yaml`.
- Use `helm upgrade --install NAME CHART -n NS --create-namespace --rollback-on-failure --timeout 5m`. Helm 3 calls that flag `--atomic`.
- `--reuse-values` ignores new chart defaults: pass full values or `--reset-then-reuse-values`.
- Helm leaves CRDs from the chart’s `crds/` directory alone on upgrade and uninstall.
- Stuck `pending-upgrade`: `helm history NAME`, `helm rollback NAME REVISION`.
- Dry runs print Secrets. Add `--hide-secret` before showing the output.

Never print Secret values, kubeconfig contents or tokens into the conversation.
