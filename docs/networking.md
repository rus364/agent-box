# Workspace networking

Use **Workspace box → Network** in `agent-box config` for publications, selected
host services and network mode. Changes apply to the next box; stop a running one
first. A launch with network options prints the traffic direction and the address
your application must listen on.

## Publish a service

```sh
agent-box --publish 8080:3000 codex
agent-box --publish 5353:5353/udp shell
agent-box --publish '[::1]:8080:3000' codex
```

The first example serves an application at `http://127.0.0.1:8080` on this
computer. It must listen on `0.0.0.0:3000` in the box, not only on its localhost
(`[::]:3000` for an IPv6 publication).

`box.network.ports` and `box.k3s.ports` take lists of
`[IP:]HOST:CONTAINER[/tcp|udp]`, defaulting to **127.0.0.1 and TCP**. Ports are
1-65535, without ranges or automatic choice; IPv6 addresses need brackets.
Overlapping binds, including wildcard and enabled k3s conflicts, are refused.
A busy host port fails the launch. TCP and UDP are separate.

To reach a service from other computers, bind another address, for example
`--publish 0.0.0.0:8080:3000`; host routing and firewall rules still apply. Only
your global or personal settings and launch flags may publish beyond loopback.
`--publish` never targets k3s: k3s ports are `box.k3s.ports`, see
[k3s settings](integrations/k3s.md#settings).

## Reach a host service

```sh
agent-box --host-port 5432:15432 codex
```

`HOST:WORKSPACE[/tcp|udp]` forwards a host localhost listener to the box: here the
box reaches the host's `127.0.0.1:5432` at `127.0.0.1:15432`. Every process in the
box can use it. `host.containers.internal` need not reach loopback-only services.
Forwarding requires Podman's pasta backend. A workspace port cannot serve both
a publication and a forward for the same protocol. The k3s API forward reserves
its workspace TCP port.

## Share the host network

```sh
agent-box --network=host codex
```

`box.network.mode` is `default` or `host`. Host mode shares localhost and ports
while keeping the box's filesystem and user namespace; applications listening on
all addresses may become visible to other computers. It rejects publications and
host forwards (clear saved lists with `--no-publish --no-host-ports`). k3s keeps
its own network and publications. The box reaches its API directly.
`--network=host` differs from `--host`, which runs the agent
without a box and refuses all network flags.

## Settings and running boxes

| Setting | Default | Where it can be set |
| --- | --- | --- |
| `box.network.mode` | `default` | Global, personal, `--network` |
| `box.network.ports` | `[]` | Global, personal, project (loopback only), `--publish` |
| `box.network.host_ports` | `[]` | Global, personal, `--host-port` |
| `box.k3s.ports` | `[]` | Global, personal, project (loopback only) |

Repeated `--publish` or `--host-port` replaces the saved list for this launch;
`--no-publish` and `--no-host-ports` clear it. Never set and clear the same list
together. `--network=default` restores Podman's normal backend for this launch.

A running box keeps its network, so a changed mode, publication or forward needs
`agent-box stop` and a new launch. You can join a box that has temporary loopback
publications without flags. A box with host networking, host forwards or
non-loopback publications that saved settings do not allow refuses the join:
repeat the original option or stop it. For [k3s ports](integrations/k3s.md#settings)
there is no launch flag. Stop the box if it still publishes a non-loopback port
you removed.

For [nested containers](nested-podman.md#network-and-storage-boundaries), publish
at both layers: inner `-p 0.0.0.0:18080:8080` and outer
`agent-box --publish 8080:18080`. Desktop browsers use the host network and the
[agent browser](integrations/browser.md) shares the box network or, with `--host`,
the host network. Opening a URL publishes nothing.
