# Networking design

[Workspace networking](../networking.md) names each service and its destination
so users can choose the direction and scope without knowing pasta options.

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
- `--network=host` shares localhost and ports, so loopback defaults cannot protect
  applications listening on `0.0.0.0`. It rejects box publications and forwards.
  The k3s sidecar keeps its own network so its publications still work.
- Port conflicts are checked up front, but the actual bind is authoritative. An
  existing listener is never killed and a requested port never changed.
- A successful bind cannot prove an application is listening. Messages show
  both endpoints and the required listener so users can diagnose each side.
