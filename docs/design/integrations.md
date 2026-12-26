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

Private copies keep changes off the host. Git, `gh` and `glab` get writable
snapshots at creation. Short-lived registry, kubeconfig and cloud credentials
refresh on launch with the box's original selection. Only the cloud tools need
writable copies for renewal.

- **GitHub token** forwarding requires opt-in to avoid granting every box access
  just because `gh` is signed in. Passing it by name keeps it out of argv.
- **GitLab.** Keyring tokens are read with the host `glab` against a minimal
  private config. Refresh tokens never enter a box, because sharing a rotating one
  could invalidate the host or another box.
- **Registries** preserve each client's lookup order to avoid changing which
  login wins. **Kubeconfigs** stay separate because identical context names
  could otherwise route commands to another cluster.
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
key fingerprints. For candidate selection see the
[native launch contract](native-launch.md).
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
--podman on` checks it inside an enabled box without a model (use `off` for a
disabled box). `sh tests/smoke_nested_podman.sh` in an enabled box checks a real
build, run, ports and volumes (it downloads Alpine).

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

These opt-in checks use disposable fixtures and synthetic accounts.

- With Codex and `agy` on PATH, run the mixed workflow from the host checkout.
  Codex and MiniMax coordinators test MCP transport. Claude and Antigravity
  exercise the launcher. `--landing github` simulates a PR.

  ```sh
  python3 tests/smoke_mixed_workflow.py --run --mode host --coordinator codex --landing local
  ```

  In a disposable box, `--mode box` requires `--work-store` pointing to an empty
  private bind outside home. For `--coordinator agy` also pass `--agy-home
  /tmp/ab-flow-agy`. Set that path as the fixture user's home in `/etc/passwd`.
  It must contain only an empty writable `.gemini` bind. Use mode 0700 for both
  directories. Only that coordinator accepts `--reviewer mcode`.
- With Node and `mcode` on PATH, `python3 tools/mcode_memory_fixture.py`
  compares parent and child memory policies. Separate IDs alone cannot prove
  independent review.
- `AGY_GATEWAY_TEST_BINARY=/path/to/agy PYTHONPATH=tests python3 -m unittest
  test_agy_gateway.GatewayStreamTests.test_native_gateway_streams_to_the_same_loopback_routes`
  checks Gateway requests with the real binary.
