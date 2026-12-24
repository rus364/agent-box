# Agent browser

The optional `agent_box_browser` MCP server gives Claude, Codex, MiniMax, Antigravity and Freehand an isolated
headless Chromium. Playwright MCP and Chromium come together in one official
image, pinned by digest. Each agent session gets its own browser container and
in-memory profile, in both ordinary workspace mode and native `--host` mode.

The host launcher owns Podman. A workspace agent connects over a private Unix
socket to a fixed MCP server; it receives no Podman socket or general host
command endpoint. Native host agents use stdio directly except for Freehand,
which also uses a session socket. Browser control has no
published TCP listener.

## Enabling it

Open `agent-box config`, then **Workspace box → Browser → Enabled**
(`box.browser.enabled`). Projects may override the isolated-browser setting.
It is off by default. First enabled launch downloads the pinned image; subsequent
launches reuse it. Enabling it does not rebuild the workspace image.

```bash
agent-box codex
agent-box --host claude
agent-box --no-browser codex
agent-box --host --no-browser claude
```

Access is scoped to the current invocation. User-owned Claude/Codex configuration
and other MCP servers remain intact. `--no-browser` does no browser image/start
work. If setup fails, the launcher explains the error and starts without browsing.

MiniMax Code 0.8.8 reads MCP servers from its profile. For the lifetime of
the launch, agent-box adds a local client to that profile's `mcp.json`.
A second session can see the registration but receives only its own tools.
The client checks the parent process before connecting. On final exit
agent-box removes its unchanged entries. An empty registry and lock file
can remain. Existing servers with the same name are preserved and reported.
Paths in your own server commands must be available where MiniMax runs.

Antigravity uses a temporary MCP entry in `~/.gemini/config/mcp_config.json`
for each requested browser. The registry is shared by concurrent sessions.
Its local client checks the parent PID and presents an empty tool list to any
session without that browser grant. Isolated and personal browser grants are
checked independently. Existing servers with either name are kept, including
those identical to an agent-box client. `agent-box config check agy` and
browser-enabled launches report a conflict when a reserved name points to a
different embedded client or an interpreter agent-box cannot verify. The checks
read the stored command without running it. The last observer removes only
unchanged entries the launcher recorded adding. After an interrupted launch,
`agent-box config apply`, uninstall or the next browser-enabled launch can
clean up an abandoned registration. If an intervening edit makes the
interrupted write ambiguous, agent-box preserves the registry and reports the
ownership record for inspection. Close edits to the registry before
restarting integrated sessions.

Freehand 0.1.6 reads `mcp_servers` only from `~/.freehand/config.json`.
Enable the browser globally and run `agent-box config apply` on the host.
Apply preserves any existing server named `agent_box_browser` and reports
a conflict. The shared registration contains no session path. In either mode
an enabled conversation or direct browser MCP command receives a socket.
A project can disable access,
and `--no-browser` withholds the socket even with the registration present.
Freehand receives only the isolated browser integration.

Check discovery with `agent-box [--host] freehand mcp tools agent_box_browser`.
Ask Freehand to run `freehand mcp tools agent_box_browser` from its Bash tool,
then use `freehand mcp call agent_box_browser` with a listed tool and arguments
to navigate to a local test page. Each new MCP process gets a fresh isolated
profile. Do not rely on cookies or page state surviving separate calls.

## What it does and does not touch

| Resource | Behavior |
| --- | --- |
| Browser runtime | Official Playwright MCP image, acquired by host Podman |
| Cookies/local storage | Isolated, non-persistent profile per MCP process |
| Workspace networking | Same network namespace as that workspace, including its localhost |
| Native host networking | Host networking; host localhost services are reachable |
| Files | Project at its absolute path, explicitly selected extra mounts with their access modes, session output directory |
| Credentials and desktop profiles | Not inherited from workspace credential mounts; no personal profile/cookie store mount |
| Artifacts | Automatically named files go to the session output directory; explicit relative filenames follow the MCP workspace root |
| Concurrency | Independent browser containers and profiles per agent session |

Workspace outputs live under the workspace runtime's `browser/<session>/output`.
Host outputs live under `runtime/host-browser-output/<workspace>/<session>` in
agent-box's configured state directory. Host session metadata stays outside
the browser mount. Agent exit ends browser processes. Detaching from tmux
keeps them alive. Explicit workspace stop also cleans up owned browser
containers left by an interrupted supervisor. If browser cleanup fails,
`agent-box stop` still attempts to remove the box and stop its links and
cluster. It reports the error and exits with a nonzero status. Retry
`agent-box stop` to finish cleanup.

A file created only inside the workspace's writable layer or private `/tmp` is
not automatically visible to the sibling. Put uploads in the project or an
explicit shared mount. `--mount /path:ro` retains read-only access. Additional
paths are not inferred from symlinks or copied from credential mounts. MCP file
operations may use the selected binds outside the client cwd; the container
mount set and read-only flags enforce host file access, rather than MCP roots.

## Trust boundary

Browser pages run in a separate rootless container with a smaller mount set than
the agent workspace. Project files and network access are still real capabilities:
read-write project mounts allow modification, and host mode can reach host
services. Do not treat page content as trusted instructions.

The runtime drops capabilities and uses `no-new-privileges`. The official image
runs Chromium without its internal sandbox; the container is the isolation
boundary. No host X11/Wayland socket, complete home, Podman socket, or personal
browser profile is mounted by default. An explicitly broader extra mount grants
the access its path and mode describe.

This feature does **not** attach to the user's authenticated desktop browser.
Use the separate opt-in described under Personal desktop browser below. In particular, the Playwright
extension's tab chooser is not a one-tab permission boundary: its consent grants
browser-wide access. Isolated browsing never enables that extension or consent.

## Checking it

`agent-box doctor` performs a bounded offline Chromium render in the pinned
browser image when browsing is enabled. It uses no network and never pulls a
missing image. A missing image is diagnosed; enable browsing and start a session
online once to fetch it. An OK result proves that Chromium starts and renders,
not that any particular website or authenticated workflow succeeds.

Doctor, agent help and version queries start no session browser.

Claude/Codex should show the `agent_box_browser` server for an enabled session.
Ask the agent to navigate to a local test page and save a screenshot to verify
the whole MCP path. A registration listing alone is not that functional test.

## Troubleshooting

- **No Podman or unusable rootless setup:** install/configure local rootless
  Podman as the launch diagnostic describes. Host agents require Podman only
  when the browser capability is enabled.
- **First-use download fails/offline:** retry online or use `--no-browser`.
  The pinned image is reused once cached; no engine/backend fallback occurs.
- **Workspace localhost:** it is the workspace's localhost. Host services need
  the workspace's existing explicit network configuration.
- **Upload not found:** move it into the project/shared mount. A workspace-only
  `/tmp` path is not a host bind source.
- **Broker unavailable:** restart the agent session. Its private broker log is
  beside its output directory, except for host Freehand sessions, which keep
  `broker.log` under `runtime/host-sessions/<workspace>/browser/<session>/` in
  the agent-box state directory. An agent cannot reconnect to another session's
  browser by requesting an arbitrary host command.
- **Package changed while a workspace is running:** finish/stop and relaunch to
  adopt the new immutable runtime. Existing sessions are not rewritten.

## Limitation

Initial support is local Linux with local rootless Podman. Native host browsing
is headless and does not require a graphical desktop. Remote/VM-backed Podman,
SELinux relabeling requirements and architecture-specific image availability need
separate validation; a local amd64 test does not establish those combinations.
Proxy/custom-CA configuration inside the agent workspace is not automatically
copied into the browser container. No personal-browser or remote-desktop fallback
is attempted.

## Upgrading

Configure the browser through `box.browser.enabled`. The former
`box.tools.browser` field and its stored-format migrations are unsupported.
The browser is a separate sidecar, outside the workspace image tool list.
Workspace scripts needing a browser must use the MCP capability or install
their own project tooling. Existing built images are not modified in place.

## Personal desktop browser

**Host → Personal browser → Enabled** adds `agent_box_personal_browser` alongside
any isolated browser. It is off by default and `.agent-box.json` cannot enable
it. To enable it or choose other profiles for one project, use your
[personal project settings](../configuration.md#personal-project-settings). Like other integration switches, `--personal-browser` and
`--no-personal-browser` override the saved checkbox for one launch:

```bash
agent-box --personal-browser codex
agent-box --host --personal-browser claude
agent-box --no-personal-browser codex
```

**Browser** sets the preference for a bare profile directory or the last-used
profile. **Auto** prefers Chrome, then Chromium. A browser-qualified choice uses
the browser it names.

**Profiles** lists profiles from both installed browsers by name, directory and
extension status. Tick one, several, or **All profiles** to select every detected
profile. With nothing ticked, the preferred browser's last-used profile is used.
Install the
[official Playwright extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)
in each intended profile, or let agent-box open its page when it is needed. No
profile is copied or mounted.

To give every project all profiles and narrow that for one of them, set the
global choice and override it in the project's personal settings:

```bash
agent-box config set --global host.personal_browser.enabled=true 'host.personal_browser.profiles=["all"]'
agent-box config proposal apply
cd ~/code/shop
agent-box config set --personal 'host.personal_browser.profiles=["chrome:Profile 1"]'
agent-box config set --personal --reset host.personal_browser.profiles
```

The last command returns the project to the global choice. A project can also
turn access off with `host.personal_browser.enabled=false`.

Saved entries name the browser and the profile directory, such as
`chrome:Default` or `chromium:Profile 2`. A directory alone belongs to the
preferred browser. To choose for one launch, list them with commas,
or use `all`, or `last` for the browser's last-used profile:

```bash
agent-box --host --personal-browser --personal-browser-profile "Profile 1" codex
agent-box --personal-browser --personal-browser-profile "chrome:Default,chromium:Default" claude
agent-box --personal-browser --personal-browser-profile all claude
```

`--personal-browser-profile` does not enable access by itself; the saved checkbox
or `--personal-browser` must enable it. `--no-personal-browser` still disables
access. The option requires a nonempty value and leaves saved settings unchanged.
Start a new agent-box session to use the selection: attaching to an existing
session or reconnecting its extension keeps that session's original profiles.

### Several profiles

Several profiles still make one MCP server. Every browser tool gets a required
`profile` argument, and `browser_profiles` lists the available ones. The
session's own helper process passes each call to that profile's Playwright
container, which starts on the first call for the profile. By default the
extension asks for consent there. Calls to different profiles do not wait for each other. A failed or
disconnected profile leaves the others working, and its next call reconnects.
All containers stop with the session. A browser profile that is closed is opened first.

A profile without the extension stays available. The first call to it opens the
extension's installation page in that profile, once per session, and tells the
agent to ask you to install it. Install it there, and the repeated call connects
in the same session. A disabled extension gets an instruction to enable it.
agent-box never installs the extension itself: the browser requires your click.
The launch message and `browser_profiles` name the profiles that need this.

**All profiles** is resolved again at each launch, so it includes profiles added
later. Selected profiles that no longer exist are named and left out.
With a single profile, chosen or the only one found, the tools keep their usual
form without the `profile` argument, and the check happens at launch:

On enabled launches, both native `--host` and workspace-container mode check
extension registration on the host. If it is absent from a single selected profile's
saved metadata, agent-box opens the official store page in that browser/profile.
Install the extension there, then start a new agent-box session. That launch
continues without the personal-browser MCP server. A disabled registration gets
an instruction to enable it at `chrome://extensions` instead.

Profile selection and extension registration use `Local State`, `Preferences`
and `Secure Preferences` on the host. Automatic connection additionally reads the
Playwright extension's token from the selected profile's local storage. The
workspace receives neither the metadata nor the token. An empty selection is
resolved from last-used metadata when available and pinned for that launch.
Unknown/custom layouts, missing or unreadable metadata
and conflicting records produce an explicit installation link. A saved registration does not prove the extension is loaded
or allowed by browser policy; recently changed browser state may not yet be
saved. This is a metadata check, not a timeout-based connection test.

By default, the first browser tool opens the extension's consent page in the
chosen profile. Approve there and select the tab. Consent grants access to the
whole signed-in profile; tab groups are a convenience, not a per-tab security
boundary. Use the extension's **Manage clients** page to see and disconnect clients.
The page waits until you answer. If it asks you to update the extension, do so
at `chrome://extensions` and repeat the call.

### Connect without confirmation

Turn on **Connect without confirmation** under **Host → Personal browser** in
`agent-box config` to set the global default, or use `agent-box config --personal`
to override it for one project. The checkbox starts off. It applies to new
sessions in both launch modes and requires no additional setup. Use **Profiles**
in the same menu to narrow the selection. Profiles whose directory cannot be
resolved still ask for consent, and that page waits until you answer.

```bash
agent-box config set --global host.personal_browser.auto_connect=true
agent-box config proposal apply
agent-box config set --personal host.personal_browser.auto_connect=false
agent-box config set --personal --reset host.personal_browser.auto_connect
```

Use `agent-box config set --personal host.personal_browser.auto_connect=true` to
turn it on for one project even when the global setting is off.

While the checkbox is on, any session with personal browser access can act in
the chosen signed-in profiles without a click. For each connection, agent-box
reads only this extension's token from the profile's local storage on the host
and never saves it. On first use, it may open the extension's management page
so the extension can create its token. The browser receives the token in the
extension URL on its command line, as in the upstream flow.

The local storage format belongs to the browser. If agent-box cannot read the
token, the usual consent page opens with a 45-second connection
deadline. If the call fails, approve the page if one is asking in that profile,
check that the extension is enabled and up to date, and repeat the call. If you just rotated
the token, wait a minute before repeating the call so the browser can save it.

Turn off the checkbox to require consent in new sessions. Disconnect current
clients from the extension's **Manage clients** page, or stop their sessions to prevent
reconnection. **Rotate token** in the extension revokes other copies of the old
token for new connections. agent-box uses the new token once the browser saves it.

The existing pinned Playwright container supplies the MCP runtime. For personal
access its extension relay uses host loopback in both launch modes, because the
desktop browser runs on the host. A private host-owned opener carries only the
official extension connection URL; it cannot execute workspace commands or open
arbitrary URLs. The transient URL is passed to the browser normally, as in the
upstream extension flow, but is not saved in config or logged by agent-box.
Processes with access to your desktop account are not isolated from one another.
The workspace receives only its per-session MCP Unix socket, never the opener
socket, a browser profile or Podman control.

Each MCP process has its own relay and extension connection. A tab can belong
to one extension client at a time; other sessions should select other tabs.
Native MCP starts receive distinct container identities even when Codex resumes
another thread with the same prepared command. Exiting one cannot remove the
other's container. Existing launcher sessions keep their immutable runtime;
restart agent-box to adopt this lifecycle fix, then resume the conversation.
Exiting the MCP process stops its container/relay, while tmux detach keeps the
session alive. Disconnect or a browser restart interrupts browser operations. The next tool
request opens a fresh connection and reads the token again when automatic
connection was enabled at launch.
Exit/stop the agent session to prevent further connection requests.
Turning personal browser access off applies to future launches; disconnect
existing clients or stop their sessions to end current access. User tabs,
profiles and installed extensions are preserved.

Initial support is a native Chrome/Chromium installation on a local Linux
graphical desktop with local rootless Podman. SSH/Coder, nested/headless sessions,
Snap/Flatpak browsers and policies that prevent extension/debugger access are
unsupported. There is no fallback to another profile or remote debugging mode.
If the consent page cannot load, check the selected browser/profile and extension
installation; if policy blocks it, use isolated browsing. No host Node.js or
Playwright installation, manual MCP JSON or debug port is required.
