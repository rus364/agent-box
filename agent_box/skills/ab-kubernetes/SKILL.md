---
name: ab-kubernetes
description: Work with Kubernetes and Helm from agent-box, including the project's own k3s cluster, forwarded kubeconfigs, locally built images and failed rollouts. Use for kubectl, helm, manifests, charts and cluster debugging.
---

# ab-kubernetes

## Which cluster

Before the first change and after switching kubeconfig or context, run `kubectl config current-context` and `kubectl cluster-info` with the same `--kubeconfig` and `--context` as the change, else you check the default cluster.

- Context `agent-box` (in `KUBECONFIG`) is the project's own k3s: you are admin, experiment freely, but its data persists, so ask before deleting namespaces or volumes you did not create.
- Any other context is a real cluster from the owner's `~/.kube`: read freely, change only what the user asked for on that cluster and name it in your report.
- Files are not merged: pass `--kubeconfig ~/.kube/NAME` and `--context`. Box kubeconfigs are read-only, so `use-context` fails; pass `--context` and `-n`.
- No `kubectl` or `helm`: ask the user to enable `box.tools.kubernetes` and rebuild (k3s does not). No cluster: ask for `box.k3s.enabled` or `--k3s`; do not start k3s, kind or minikube.

## Local images in the project cluster

The cluster does not see Podman's images. Do not push to a public registry; load through a privileged pod, only in the project cluster (node `agent-box-k3s-ID`; the script stops elsewhere, then ask). Needs Podman:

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

- Use `localhost/app:dev` in manifests with a tag other than `latest` (else it pulls and fails), or `imagePullPolicy: IfNotPresent`.
- After a rebuild, load again and `kubectl rollout restart`. Delete the loader pod when done.

## Reach a service

Run `kubectl port-forward svc/NAME LOCAL:PORT` in the background, then stop it. Pods cannot reach box ports, and the box cannot reach pod or service addresses. Ingress needs `box.k3s.traefik`; `kubectl top` needs `box.k3s.metrics_server`.

## Change and check

- Preview with `kubectl diff -f FILE` or `kubectl apply --dry-run=server -f FILE`. Client dry-run misses admission and schema errors.
- Wait, do not sleep: `kubectl rollout status deploy/NAME --timeout=120s`, `kubectl wait --for=condition=Ready pod -l app=NAME --timeout=120s`. A successful apply only means the API accepted it.
- Deployment selectors and most StatefulSet fields are immutable; ask before recreating a workload with data.
- Check `kubectl auth can-i VERB RESOURCE -n NS` before blaming a manifest for `Forbidden`.

## Find why a pod fails

1. `kubectl get pods -o wide`, then `kubectl describe pod NAME`: read the events at the end first.
2. `Pending`: resources, node selectors, taints or an unbound PVC. `ImagePull`: name, tag, pull secret. `CrashLoopBackOff`: `kubectl logs NAME --previous`, then exit code; 137 with `OOMKilled` is the memory limit.
3. Running but unreachable: `kubectl get endpointslices -l kubernetes.io/service-name=SVC`. Empty means the selector or readiness probe, not the network.
4. No shell in the image: `kubectl debug -it POD --image=busybox:1.37 --target=CONTAINER`.

## Helm

Check `helm version --short`: version 4 changed flags.

- Render before installing: `helm lint CHART` and `helm template NAME CHART -f values.yaml`.
- Use `helm upgrade --install NAME CHART -n NS --create-namespace --rollback-on-failure --timeout 5m`. Helm 3 calls that flag `--atomic`.
- `--reuse-values` ignores new chart defaults: pass full values or `--reset-then-reuse-values`.
- Helm never upgrades or deletes `crds/`.
- Stuck `pending-upgrade`: `helm history NAME`, `helm rollback NAME REVISION`.
- Dry runs print Secrets. Add `--hide-secret` before showing the output.

Never print Secret values, kubeconfig contents or tokens into the conversation.
