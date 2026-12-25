# Networking design

Why the [workspace networking](../networking.md) interface looks as it does
(task [#48](https://github.com/rus364/agent-box/issues/48), implemented in
[#50](https://github.com/rus364/agent-box/issues/50)). Users asked for both traffic
directions, loopback by default, explicit control of LAN exposure and explicit
reauthorization of temporary access. Settings name a service and its destination
so nobody needs pasta options.

The host, the box, the k3s sidecar, cluster pods and nested containers usually have
separate network namespaces, so a port number alone does not name a route.

## Alternatives

| Option | Decision |
| --- | --- |
| Move or rename only k3s ports | Rejected: it publishes no box application and changes a public key for nothing. |
| One menu with separate destinations | Chosen: box publications, k3s publications, host services and mode in one place, reusing existing editors. `box.k3s.ports` keeps its key, with no second copy. |
| Generic target and routing schema | Deferred: selectors add complexity without helping the two common cases. |
| Host network for everything | Rejected as default: shared localhost and port collisions lose isolation without need. Kept as an explicit option. |

## Decisions

- Omitted address and protocol always mean `127.0.0.1` and TCP, regardless of
  Podman's host default. A non-loopback address is an explicit choice of the host
  user, never of a project, and there is no global allow-LAN switch that would
  reinterpret old mappings.
- Host services use `HOST:WORKSPACE`, host side first like publications, rendered as
  pasta `-T`/`-U` together with the k3s API forward. An unsupported backend is
  diagnosed, never silently replaced, and there are no raw pasta arguments.
- Repeated flags replace the saved list, so exposure never accumulates by accident.
- No ranges or automatic ports: add them when a use case justifies the interface.
- A running box never changes its network. A join checks Podman's actual mode and
  bindings, not only the saved policy, and never widens access silently: temporary
  host access must be requested again. Running sessions are never interrupted.
- Host mode still is a container, but shares localhost and ports, so loopback
  defaults do not protect applications that listen on `0.0.0.0`; the UI says so.
  It rejects publications and forwards rather than ignoring them. The k3s sidecar
  never uses host mode; a host-mode box reaches its API directly.
- Port conflicts are checked up front, but the actual bind is authoritative. An
  existing listener is never killed and a requested port never changed.
- Messages name the destination, address, protocol, port and the address the
  application must listen on, and separate a busy port from a missing application.

## Limits of validation

The design was checked on one Linux host with rootless Podman and pasta. A second
computer on the LAN, firewalls, remote Podman, VPNs, proxies and other backends or
platforms were not tested.
