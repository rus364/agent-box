# Agent browser

The optional `agent_box_browser` MCP server gives Claude, Codex, MiniMax,
Antigravity and Freehand an isolated headless Chromium (Playwright's official image,
pinned by digest). Each agent session gets its own container and in-memory profile,
in a box and with `--host`.

## Enabling it

**Workspace box → Browser → Enabled** (`box.browser.enabled`, off by default,
also settable per project). The first launch downloads the image; the workspace
image is not rebuilt.

```bash
agent-box codex
agent-box --host claude
agent-box --no-browser codex       # no isolated browser for this launch
```

Your own MCP servers and configuration stay. A same-named server is kept and
reported. If setup fails, the launcher says why and starts without a browser.

MiniMax (`mcp.json`) and Antigravity (`~/.gemini/config/mcp_config.json`) share
temporary entries across sessions. Each session gets only its granted tools.
Close registry editors before launching. Cleanup removes only unchanged entries.
After an interruption, use `config apply` or relaunch with browsing enabled.
If ownership is unclear, inspect the reported record and registry.

For Freehand, enable the browser globally and run `agent-box config apply` on the
host. Check with `agent-box [--host] freehand mcp tools agent_box_browser`.
From Freehand's Bash tool use `freehand mcp call agent_box_browser` with a listed
tool and its arguments. Each MCP process starts a fresh profile. Project settings
or `--no-browser` can withhold access despite the shared registration.

## What it can reach

| Resource | Behavior |
| --- | --- |
| Profile | Cookies and storage are not kept |
| Network | The box's network and localhost; with `--host`, the host's |
| Files | The project and your extra mounts with their access modes, plus a session output directory |
| Credentials | None from your desktop or the box; no browser profile or home mounted |

The container drops capabilities with `no-new-privileges`; Chromium runs without
its own sandbox, so the container is the boundary. Do not trust page content.
Read-write project mounts let the browser change files. This is **not** your
signed-in desktop browser; see [personal browser](#personal-desktop-browser).

Find automatically named files under `browser/<session>/output` in the workspace
runtime or `runtime/host-browser-output/<workspace>/<session>` in host state.
The browser cannot see the box's private `/tmp`. Put uploads in the project
or a mount. Detaching keeps the browser; agent exit and `agent-box stop` end it. If
`stop` reports a browser cleanup error, run it again.

## Checking and troubleshooting

`agent-box doctor` renders a page offline in the image when browsing is enabled; a
missing image is fetched by the next enabled session online. Then ask the agent to
open a local page and save a screenshot.

- **No Podman:** both browsers need local rootless Podman, even with `--host`.
- **Download fails:** retry online. Use `--no-browser` to skip the isolated
  browser and `--no-personal-browser` to skip desktop access.
- **Host loopback services:** choose a [network route](../networking.md).
- **Broker unavailable:** restart the session; its log is next to the output
  directory (host Freehand: `runtime/host-sessions/<workspace>/browser/<session>/broker.log`).

Support is local Linux with local rootless Podman. Remote or VM-backed Podman,
SELinux and arm64 are not verified. Proxy and custom CA settings are not copied into
the browser.

## Personal desktop browser

**Host → Personal browser → Enabled** adds `agent_box_personal_browser`, which drives
your own Chrome or Chromium through the
[Playwright extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm).
It is off by default and `.agent-box.json` cannot enable it; use global or
[personal project settings](../configuration.md#personal-project-settings).
`--[no-]personal-browser` overrides it for one launch. Freehand gets only the isolated browser.

**Browser** picks the preference (Auto prefers Chrome). **Profiles** lists profiles
of both browsers with extension status. Tick some or **All profiles**. A bare
directory name uses the preferred browser. An empty selection uses its last
profile. No profile is copied or mounted.

```bash
agent-box --personal-browser codex
agent-box --personal-browser --personal-browser-profile "chrome:Default,chromium:Default" claude
agent-box --personal-browser --personal-browser-profile all claude   # or: last
agent-box config set --global host.personal_browser.enabled=true 'host.personal_browser.profiles=["all"]'
agent-box config proposal apply
agent-box config set --personal 'host.personal_browser.profiles=["chrome:Profile 1"]'
agent-box config set --personal --reset host.personal_browser.profiles
agent-box config set --personal host.personal_browser.enabled=false
```

`--personal-browser-profile` alone does not enable access. A running session keeps
its profiles; start a new one to change them.

**Consent grants access to the whole signed-in profile**, not one tab. By default
the first browser tool opens the extension's consent page; approve it and pick a
tab. **Manage clients** in the extension lists and disconnects clients. A tab
belongs to one client at a time.

### Several profiles

Several profiles make one MCP server: each tool takes a `profile` argument and
`browser_profiles` lists them. A profile's browser starts on first use; a closed
one is opened. A failing profile leaves the others working. A profile without the
extension opens its install page once and asks you to install it (agent-box never
installs it); repeat the call afterwards. Disabled extensions are named. **All
profiles** is read at each launch, and missing selected profiles are named and
skipped.

With one profile, tools have no `profile` argument, and the extension is checked at
launch. If it is missing, agent-box opens the store page and the session starts
without this server: install, then start again. If disabled, enable it at
`chrome://extensions`. Profile selection and this check read the browser's `Local
State`, `Preferences` and `Secure Preferences` on the host; saved data cannot prove
the extension is loaded.

### Connect without confirmation

**Host → Personal browser → Connect without confirmation** (off) skips the consent
click for new sessions. It can be set per project:

```bash
agent-box config set --global host.personal_browser.auto_connect=true
agent-box config proposal apply
agent-box config set --personal host.personal_browser.auto_connect=true   # or false
```

**While it is on, any session with personal browser access can act in the chosen
signed-in profiles without a click.** For each connection agent-box reads only this
extension's token from the profile's storage on the host and never saves it; the
browser receives it in the extension URL on its command line. The extension's
management page may open to create the token. If the token cannot
be read, the consent page opens with a 45-second deadline: approve it, check the
extension is enabled and current, and repeat (wait a minute after rotating the
token). Profiles whose directory cannot be resolved still ask.

To revoke access, disable personal browsing and **stop affected sessions**.
Disabling auto-connect alone restores consent for new sessions. After a disconnect,
a running session can reconnect on the next call using its original policy and
the current token. **Rotate token** invalidates old copies for new connections.

The host, not the box, talks to the browser: the box gets only a per-session MCP
socket. Processes with access to your desktop account are not isolated from each
other.

Support is native Chrome or Chromium on a local Linux desktop with local rootless
Podman. SSH, Coder, headless or nested sessions, Snap or Flatpak browsers and
policies that block extensions are not supported; use the isolated browser.
