---
name: ab-containers
description: Build, run, inspect and copy container images with Podman and Skopeo from agent-box, including nested rootless containers. Use for Containerfiles, podman, docker commands, compose files, registries and image debugging.
---

# ab-containers

Podman and Skopeo are separate tool groups: check `command -v podman skopeo`. In a box ask the user to enable missing groups in `agent-box config`, stop the box and relaunch. In a host session ask them to install the tool on the host.

## Which Podman

- In a box: nested, rootless, no daemon, Docker, socket or systemd. Use `podman` for `docker`; do not install Docker. Keep outputs in the project. To retain images and volumes across boxes, enable `box.podman.persistent_data` for both.
- In a host session it is the user's own: touch only what you created; never `system prune`, `system reset` or `rm -a`.

## Box limits

- Do not rely on `--memory` or `--cpus` for limit tests. No Quadlet, systemd units or privileged workloads, and no Kubernetes in Podman (use the project cluster, `ab-kubernetes`).
- [Publish both layers](https://github.com/rus364/agent-box/blob/main/docs/nested-podman.md#network-and-storage-boundaries) with inner `-p 0.0.0.0:18080:8080` and outer `agent-box --publish 8080:18080` on relaunch. Outer publication cannot reach inner `127.0.0.1`. A box on host networking needs only inner publication.
- Containers resolve each other by name only on a shared network (`podman network create NET`, then `--network NET`). Reach a box-published port from another container with `--network host`.

## Build and run

- Use full image names (`docker.io/library/alpine:3.23`) and tag local ones `localhost/NAME:TAG`.
- Name test containers, use `--rm`, remove your networks and volumes.
- Wait for the service (poll the port or `podman wait --condition=healthy NAME`); on early exit read `podman logs NAME` and `podman inspect --format '{{.State.ExitCode}} {{.State.Error}}' NAME`.
- Secrets: `podman build --secret id=NAME,src=FILE` for builds or `podman run --env=NAME` at runtime. Never put secrets in `ARG`, `ENV` or `--env=NAME=VALUE`.
- Root's files on a bind mount are yours; with another `USER` add `--userns=keep-id`.

## Images without pulling

```bash
skopeo inspect docker://docker.io/library/alpine:3.23            # digest, labels, architecture
skopeo inspect --config docker://REGISTRY/NAME:TAG               # entrypoint, env, user
skopeo list-tags docker://REGISTRY/NAME
skopeo copy --all docker://SOURCE docker://TARGET                # keeps every architecture
```

Without `--all`, copy takes only your architecture. Run `skopeo delete` or push to shared registries only when asked.

## Logins

Forwarded logins are read-only. To refresh them, ask the user to renew on the host and relaunch. For your own login pass `--authfile /tmp/auth.json` everywhere. Never print the auth file.
