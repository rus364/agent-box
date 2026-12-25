# Integration design notes

For contributors: decisions and reasons behind the integrations. User behavior is
on the [integration pages](../integrations/README.md).

## Clipboard images

Ctrl+V is on without a setting, an exception to off-by-default, because only a host
keystroke authorizes one bounded PNG transfer; there is no ambient clipboard access
and no container-callable capability. The image goes over a separate `podman exec`
into a private store, not through a mounted display socket, which would give box
code the host clipboard. CLIs receive a bracketed path, which they attach as an
image; this needs no change to existing box runtimes.

## Credential copies

Git, `gh`, `glab`, registry, kubeconfig and cloud credentials reach a box as
filtered private copies, never bind mounts of host files: the host stays the source
of truth and box changes are discarded. Git, `gh` and `glab` copies are writable;
the others are read-only unless a tool must write refreshed tokens. A box keeps its creation-time selection, and copies that
expire quickly (registries, kubeconfigs, cloud) are re-rendered at every launch.

- **GitHub token** is forwarded by name, so it never appears in argv. An earlier
  design forwarded it whenever `gh` was authenticated, which gave every box a
  credential nobody asked for.
- **GitLab.** Keyring tokens are read with the host `glab` against a minimal
  private config. Refresh tokens never enter a box, because sharing a rotating one
  could invalidate the host or another box.
- **Registries** and **kubeconfigs** are never merged: merged lookups silently take
  the first match and can reach the wrong registry or cluster.
- **AWS.** Cache file names follow AWS CLI v2 internals (`SSOTokenLoader`,
  `generate_login_cache_key`), which are private conventions; revalidate them when
  the CLI changes. Live SSO, refresh, role assumption and EKS need a separately
  authorized check.

## Notifications

The bot token stays on the host. A host service holds the destination and proxy,
and boxes get a read-only event directory with a per-session grant, so a box never
sees the token. Services shared by sessions use the first launcher's Podman store
and TLS trust, which must therefore match.

## Remote Control

- One private app-server per session, on a Unix socket only. The one-per-`CODEX_HOME`
  slot is a lock: two servers on one identity conflict. For the same reason,
  with Codex Remote Control enabled in agent-box, host `config apply` disables the
  native daemon's Remote Control without touching its process.
- The first transport probe is short so a slow connection does not delay the TUI;
  explicit `--remote-control` waits longer because pairing only happens before it
  starts. The remote client cannot carry `--add-dir`, so an explicit fallback goes
  local with the checkout grants.
- Codex rejects remote `/resume` with explicit permission overrides, so bypass is
  opt-in. Overrides stay on both server and client: dropping them on one side would
  silently change new-thread permissions.

## Web links

The broker socket lives in a private directory under `/tmp`, which also works on
Coder and headless hosts without `/run/user/<uid>`. Its policy file is outside the
mounted directory, so the box cannot change it. Callbacks reach the box through
`podman exec`, needing no published ports or pasta.

## External API providers

Routes and records carry the API name and an endpoint fingerprint, never keys or
key fingerprints. A native child runs on the session's endpoint and key, so a
candidate on another API runs managed. A native review is recorded on trust.
Claude's Agent tool accepts only model aliases and the session effort variable
overrides profile effort, which is why `ext` maps aliases to the session model.

## Host audio

The box gets the host PulseAudio socket, not `/dev/snd`: raw devices would contend
with the host sound server, and the socket works with PipeWire or PulseAudio.

## Nested Podman

The image gives Codex's bundled `bwrap` an empty file-capability set when the
`podman` group is on, so ambient capabilities clear when it runs and its sandbox
starts; clearing them around the whole Codex process would break nested user
namespaces under `no-new-privileges`. `python3 tests/smoke_codex_sandbox.py
--podman on|off` checks it without a model. `sh tests/smoke_nested_podman.sh` in an
enabled box checks a real build, run, ports and volumes (it downloads Alpine).

## Developing agent-box inside agent-box

In a box with the `podman` group, keep the outer shell open and install the source
checkout into its own environment, so the mounted launcher stays available:

```sh
uv venv .venv
uv pip install --python .venv/bin/python --editable .
.venv/bin/agent-box build
.venv/bin/agent-box shell -c 'id; podman info'
python3 tests/run_suite.py
.venv/bin/agent-box selftest
```

Inner builds and boxes use the inner engine, never the host's. Their records live in
`~/.local/share/agent-box-launcher-<namespace>` inside the container, unless
`AGENT_BOX_STATE_DIR` is set; notification and workflow state stay shared. The first
inner launch builds an image. Tests that apply configuration must keep the runner's
path isolation, because agent directories mounted from the host are the host's files.

## Real CLI checks

These are opt-in and run disposable fixtures, not real accounts:

- `python3 tests/smoke_mixed_workflow.py --help` drives a tracked task through the
  installed CLIs.
- `AGY_GATEWAY_TEST_BINARY=/path/to/agy PYTHONPATH=tests python3 -m unittest
  test_agy_gateway.GatewayStreamTests.test_native_gateway_streams_to_the_same_loopback_routes`
  checks Gateway requests with the real binary.
