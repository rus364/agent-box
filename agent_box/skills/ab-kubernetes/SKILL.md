---
name: ab-kubernetes
description: Work with Kubernetes and Helm from agent-box, including the project's own k3s cluster, forwarded kubeconfigs, locally built images and failed rollouts. Use for kubectl, helm, manifests, charts and cluster debugging.
---

# ab-kubernetes

## Know which cluster you are on

Before the first command that changes anything, and again after switching kubeconfig or context, run `kubectl config current-context` and `kubectl cluster-info` with the same `--kubeconfig` and `--context` as that command: without them you check the default cluster, not the one you are about to change.

- agent-box sets `KUBECONFIG` to one file with the context `agent-box` when the project has its own k3s cluster. You are its admin: deploy, experiment and break things freely. Its data survives restarts by default, so ask before you delete namespaces or volumes that you did not create.
- Any other context is a real cluster, forwarded from the owner's `~/.kube`. Read freely. Change it only when the user asked for that change on that cluster, and name the cluster in your report.
- Forwarded files are never merged. Pass `--kubeconfig ~/.kube/NAME`, plus `--context NAME` when the file has several. In a box every managed kubeconfig is read-only, so `kubectl config use-context` and `set-context` fail; pass `--context` and `-n` instead.
- No `kubectl` or `helm` in the box: the tool group `kubernetes` is off, which k3s does not turn on. Ask the user to enable `box.tools.kubernetes` and rebuild the image.
- No cluster and the task needs one: ask the user to turn on `box.k3s.enabled` for the project or launch with `--k3s`. Do not start k3s, kind or minikube yourself.

## Get a locally built image into the project cluster

The cluster has its own image store and does not see Podman's. Do not push to a public registry for this. Load the image through a privileged pod in the project cluster, never in another one. The first line stops when `KUBECONFIG` is not the file agent-box made for this project; then ask the user. This needs Podman (tool group `podman`):

```bash
case "$KUBECONFIG" in "$HOME/.kube/k3s.yaml"|*/k3s/kubeconfig) ;; *) echo "not the project cluster"; false ;; esac &&
command -v podman &&
kubectl --context agent-box apply -f - <<'Y'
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
kubectl --context agent-box -n kube-system wait --for=condition=Ready pod/image-loader --timeout=90s &&
podman save localhost/app:dev | kubectl --context agent-box -n kube-system exec -i image-loader -- chroot /node /bin/ctr -n k8s.io images import -
```

- Use the full name `localhost/app:dev` in manifests, with a tag other than `latest`: `latest` or no tag makes Kubernetes pull and fail with `ErrImagePull`. Otherwise set `imagePullPolicy: IfNotPresent`.
- After rebuilding under the same tag, load it again and run `kubectl rollout restart`. Delete the loader pod when done.

## Reach a service

Run `kubectl port-forward svc/NAME LOCAL:PORT` in the background and stop it afterwards. Pods cannot reach ports of the box, and the box cannot reach pod or service addresses directly. Traefik and metrics-server are off by default, so an Ingress or `kubectl top` needs `box.k3s.traefik` or `box.k3s.metrics_server`.

## Change and check

- Preview with `kubectl diff -f FILE` or `kubectl apply --dry-run=server -f FILE`. Client dry-run misses admission and schema errors.
- Wait for the result instead of sleeping: `kubectl rollout status deploy/NAME --timeout=120s`, `kubectl wait --for=condition=Ready pod -l app=NAME --timeout=120s`. An `apply` that succeeded proves only that the API accepted it.
- Selectors of Deployments and most StatefulSet fields are immutable. Ask before deleting and recreating a workload with data.
- Check `kubectl auth can-i VERB RESOURCE -n NS` before blaming a manifest for `Forbidden`.

## Find why a pod fails

1. `kubectl get pods -o wide`, then `kubectl describe pod NAME`: read the events at the end first.
2. `Pending`: resources, node selectors, taints or an unbound PVC. `ImagePull`: name, tag, pull secret. `CrashLoopBackOff`: `kubectl logs NAME --previous`, then exit code; 137 with `OOMKilled` is the memory limit.
3. Running but unreachable: `kubectl get endpointslices -l kubernetes.io/service-name=SVC`. Empty means the selector or readiness probe, not the network.
4. No shell in the image: `kubectl debug -it POD --image=busybox:1.37 --target=CONTAINER`.

## Helm

Check `helm version --short` first: version 4 changed flags.

- Render before installing: `helm lint CHART` and `helm template NAME CHART -f values.yaml`.
- Use `helm upgrade --install NAME CHART -n NS --create-namespace --rollback-on-failure --timeout 5m`. Helm 3 calls that flag `--atomic`.
- `--reuse-values` ignores new chart defaults; prefer passing the full values file, or `--reset-then-reuse-values`.
- Helm never upgrades or deletes CRDs from a chart's `crds/` directory.
- A release stuck in `pending-upgrade`: check `helm history NAME`, then `helm rollback NAME REVISION`.
- Dry runs print Secrets. Add `--hide-secret` before showing the output.

Never print Secret values, kubeconfig contents or tokens into the conversation.
