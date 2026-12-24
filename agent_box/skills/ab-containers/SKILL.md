---
name: ab-containers
description: Build, run, inspect and copy container images with Podman and Skopeo from agent-box, including nested rootless containers. Use for Containerfiles, podman, docker commands, compose files, registries and image debugging.
---

# ab-containers

Podman and Skopeo are separate tool groups. Check `command -v podman skopeo` first; if the one you need is missing, ask the user to enable it in `agent-box config` and rebuild the image.

## Know which Podman you are using

- In a workspace box Podman is nested and rootless, with its own storage and no daemon. There is no Docker, no Docker socket and no systemd. Use `podman` where instructions say `docker`; do not install Docker.
- Its images, containers and volumes disappear with the box unless `box.podman.persistent_data` is on. Keep anything worth saving in the project.
- In a host session `podman` is the user's own. Touch only containers, images and volumes you created. Never run `podman system prune`, `podman system reset` or `rm -a` there.

## Limits inside a box

- `--memory` and `--cpus` are accepted but not enforced, so a test that depends on a limit proves nothing. Quadlet, systemd units and privileged workloads are unsupported.
- `-p 8080:8080` publishes to the box, not to the user's machine. For the user's browser the box must publish that port too, which needs a relaunch with `agent-box --publish 8080:8080`. An inner `127.0.0.1:` binding cannot be published further. A box with host networking needs only the inner publication.
- Containers reach each other by name only on a network you created: `podman network create NET`, then `--network NET`. To reach a port published in the box from another container, use `--network host`.
- Kubernetes in Podman does not work here. Use the project cluster and `ab-kubernetes`, if installed.

## Build and run well

- Write full image names: `docker.io/library/alpine:3.23`. A short name can prompt or resolve to another registry.
- Tag local images `localhost/NAME:TAG`.
- Name test containers and use `--rm`. Remove what you started, including networks and volumes.
- Wait for the service, not for time: poll its port or use `podman wait --condition=healthy NAME`.
- If a container exits at once, read `podman logs NAME` and `podman inspect --format '{{.State.ExitCode}} {{.State.Error}}' NAME`.
- Pass secrets with `podman build --secret id=NAME,src=FILE` or `--env NAME`, never with `ARG`, `ENV` or `--env NAME=VALUE`.
- A file written to a bind mount as root in the container belongs to your user. With another `USER`, add `--userns=keep-id`.

## Look at images without pulling them

```bash
skopeo inspect docker://docker.io/library/alpine:3.23            # digest, labels, architecture
skopeo inspect --config docker://REGISTRY/NAME:TAG               # entrypoint, env, user
skopeo list-tags docker://REGISTRY/NAME
skopeo copy --all docker://SOURCE docker://TARGET                # keeps every architecture
```

`skopeo copy` without `--all` copies only your architecture. `skopeo delete` and pushing to a shared registry change things for others; do them only when asked.

## Registry logins

Logins the owner forwarded are read-only files in the box, so `podman login` fails. Ask the user to renew the login on the host and launch agent-box again. For a login of your own, use `--authfile /tmp/auth.json` in every command. Never print the auth file.
