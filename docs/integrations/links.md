# Web links and CLI callbacks

In a box, `xdg-open` (also `BROWSER`) prints HTTP(S) links on stderr, so CLIs that
open a browser to sign in keep working and their JSON output stays clean.
`agent-box links open URL` does the same. With host access enabled, agent-box can
open links on your desktop and route a localhost sign-in callback back into the
box, locally or through SSH or Coder. It is separate from the
[agent browser](browser.md) and Remote Control.

Configure **Workspace box → Web links** (global or personal settings; a repository
cannot enable it):

| Setting | Default | Purpose |
| --- | --- | --- |
| `box.links.enabled` | off | Expose the broker and prepare callback routes |
| `box.links.open_browser` | off | Open links with the local desktop browser |
| `box.links.ssh_destination` | empty | Workstation SSH alias or `user@server` |
| `box.links.coder_workspace` | empty | Coder workspace, optionally `owner/workspace.agent` |

`--links` and `--no-links` override enabled access when creating a box.

The broker belongs to the whole box, so every process in it can use it. Changing
it needs `agent-box stop`. Detached sessions keep it until the box ends. Browser
profiles and host commands are not exposed. Nested boxes have no broker and
only print links. If the broker fails to start, agent-box warns and prints
links. The next join or attachment retries forwarding. If the broker loses its
settings, agent-box restores forwarding only when the current global and
personal settings allow links and the box has the broker socket mount. A
one-time `--links` grant alone cannot restore lost settings.

Automatic opening stays off until the box stops if any session is remote or
headless or the broker lost its settings. If agent-box cannot disable automatic
opening for a remote or headless session, it refuses the join or attachment.

## Local workstation

For a loopback URL or OAuth `redirect_uri`, agent-box forwards the same host port
to the box before showing the link. Free both IPv4 and IPv6 ports for `localhost`,
only the named address for `127.0.0.1` or `[::1]`. This also applies to workstation
tunnels. Host networking usually needs no relay. With `open_browser` off, open
the URL yourself.

## Remote server over SSH

```text
workstation browser → workstation loopback → SSH tunnel → server loopback → agent-box → box → CLI
```

Set `ssh_destination` to an alias from the **workstation's** SSH config (it may use
`ProxyJump`). Without it, agent-box suggests one from `SSH_CONNECTION` or asks you
to set it. It prints a command like this, to run **on the workstation** and keep
running until sign-in ends:

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:42121:127.0.0.1:42121 dev-alias
```

Then open the URL unchanged. Remote and headless launches never open the server's
browser.

## Coder workspace

Set `coder_workspace` or use `CODER_WORKSPACE_NAME`. Run the printed command on the
workstation and wait for `Ready!` before opening the URL:

```bash
coder port-forward alice/myworkspace.main --tcp 127.0.0.1:42121:42121
```

Coder targets IPv4 in the workspace. Even with host networking, agent-box
bridges that port to an explicit IPv6 callback. On an IPv4-only workstation,
use a `127.0.0.1` callback.

## Limits and diagnosis

- Routes expire after five minutes (asking again renews), at most 16 routes and
  16 connections each. Keep long-running web apps open with your own port forward.
- A busy port is an error: free it or restart the CLI with another callback port.
- Only HTTP(S) URLs up to 8 KiB without embedded credentials, whitespace or
  ambiguous `redirect_uri` work. CLIs that launch a browser directly or use
  custom schemes need their own flow. Device-code sign-in just shows its URL.
- Authorization URLs stay in the live output; agent-box does not log them.
- With links disabled no route starts. Cached tokens still work.
- If a CLI hides stderr without a terminal, run its sign-in from `agent-box shell`.

Check the opener in a box:

```bash
agent-box shell -c 'command -v xdg-open; xdg-open https://example.invalid/'
```
