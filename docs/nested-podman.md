# Nested rootless Podman

Enable **Workspace box → Image tools → Podman** (`box.tools.podman`, off by
default, also settable per project). Stop the running box first; the next one
rebuilds the image and gets the new permissions.

```sh
podman info
podman build -t localhost/my-app .
podman run --rm -p 127.0.0.1:8080:8080 localhost/my-app
```

There is no daemon and no host Podman socket. Images keep ownership by several
UIDs, and images built inside support another level of nesting; rebuild if the
host's subordinate ID range changes. Cgroup limits, systemd or Quadlet supervision
and privileged workloads are not supported.

## Network and storage boundaries

A nested `-p` publishes into the **box's** network. Inner `--network=host` shares
that network. To reach the host, publish at both layers with inner
`-p 0.0.0.0:18080:8080` and outer
`agent-box --publish 8080:18080`. With `--network=host` on the box, an inner
publication lands on the host. See [workspace networking](networking.md).

Bind mounts can use paths visible in the box. Images, build cache, containers and
named volumes live in the host volume `agent-box-podman-<workspace id>`, separate
from your host engine. Its backing filesystem must support rootless overlay.
`agent-box workspaces` shows each volume's size and project. A volume of that name
that agent-box did not create is refused.

`box.podman.persistent_data` (off) decides how long the data lives:

| Event | off (default) | on |
| --- | --- | --- |
| The box goes away (last session ended, `agent-box stop`) | deleted | kept |
| `agent-box stop --podman-data` | deleted | deleted |
| `agent-box uninstall` | listed, kept | listed, kept |
| `agent-box uninstall --purge` | deleted after you confirm or pass `--yes` | same |

With the default, each box starts with empty storage and repeats pulls and builds;
turn it on for a project whose cache is worth keeping. A box keeps the setting it
was created with, and data carries into the next box only if both keep it. Purge
also lists and deletes volumes from other or unknown state directories.

Running inner containers keep the box alive. Stop them or run `agent-box stop`
from the parent environment to end them all.

## Outer permissions

The box keeps `--userns=keep-id`, `--cap-drop=all` and `no-new-privileges`, and adds:

- `SETUID` and `SETGID` for `newuidmap` and `newgidmap`;
- `/dev/net/tun` for userspace networking (`slirp4netns`);
- `unmask=/proc/*` so inner namespaces can mount proc;
- `chroot` and `sethostname` allowances in a private copy of the seccomp profile.

It never adds `SYS_ADMIN`, privileged mode or the host engine's socket or storage.
Nested containers are part of the box's trust boundary. The host needs rootless
Podman with subordinate IDs, an errno-default seccomp allowlist and
`/dev/net/tun`; SELinux or AppArmor may restrict more, and agent-box does not
change them.

With this group on, Codex's command sandbox works beside nested Podman after the
image is rebuilt and the box recreated. Sandbox restrictions still apply, so
nested Podman may need to run outside the sandbox under your approval policy.

## Doctor

`agent-box doctor` reports the nested Podman version, rootless mode, storage,
runtime, cgroups and network, and tests a user namespace. Each Podman command
has 20 seconds. With a local agent-box, `alpine:3.23` or `busybox:latest` image
it tests writable storage offline, otherwise that check is `SKIPPED`. It does
not test builds, networking or volumes.
