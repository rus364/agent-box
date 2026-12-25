---
name: ab-containers
description: Build, run, inspect and copy container images with Podman and Skopeo from agent-box, including nested rootless containers. Use for Containerfiles, podman, docker commands, compose files, registries and image debugging.
---

# ab-containers

Podman and Skopeo are separate tool groups: check `command -v podman skopeo`, else ask the user to enable it in `agent-box config` and rebuild.

## Which Podman

- In a box: nested, rootless, no daemon, Docker, socket or systemd. Use `podman` for `docker`; do not install Docker. Data vanishes with the box unless `box.podman.persistent_data`.
- In a host session it is the user's own: touch only what you created; never `system prune`, `system reset` or `rm -a`.

## Box limits

- `--memory` and `--cpus` are not enforced. No Quadlet, systemd units or privileged workloads, and no Kubernetes in Podman (use the project cluster, `ab-kubernetes`).
- `-p 8080:8080` publishes to the box; the user's browser also needs a relaunch with `agent-box --publish 8080:8080` (not for an inner `127.0.0.1:` binding). Host networking needs only the inner one.
- Containers resolve each other by name only on a `podman network create` network; reach a box-published port from another container with `--network host`.

## Build and run

- Use full image names (`docker.io/library/alpine:3.23`) and tag local ones `localhost/NAME:TAG`.
- Name test containers, use `--rm`, remove your networks and volumes.
- Wait for the service (poll the port or `podman wait --condition=healthy NAME`); on early exit read `podman logs` and `podman inspect --format '{{.State.ExitCode}} {{.State.Error}}' NAME`.
- Secrets: `podman build --secret id=NAME,src=FILE` or `--env NAME`, never `ARG`, `ENV` or `--env NAME=VALUE`.
- Root's files on a bind mount are yours; with another `USER` add `--userns=keep-id`.

## Images without pulling

```bash
skopeo inspect docker://docker.io/library/alpine:3.23            # digest, labels, architecture
skopeo inspect --config docker://REGISTRY/NAME:TAG               # entrypoint, env, user
skopeo list-tags docker://REGISTRY/NAME
skopeo copy --all docker://SOURCE docker://TARGET                # keeps every architecture
```

Without `--all`, copy takes only your architecture. Delete or push to shared registries only when asked.

## Logins

Forwarded logins are read-only, so `podman login` fails: ask the user to renew on the host and relaunch. For your own login pass `--authfile /tmp/auth.json` everywhere. Never print the auth file.
