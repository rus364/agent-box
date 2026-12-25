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
agent-box --no-browser codex       # no browser for this launch
```

Your own MCP servers and configuration stay. A same-named server is kept and
reported. If setup fails, the launcher says why and starts without a browser.

For MiniMax and Antigravity (`~/.gemini/config/mcp_config.json`), agent-box adds a
temporary entry to the profile's MCP file while a session runs and removes only unchanged entries. After an interrupted
launch, `config apply`, uninstall or the next enabled launch cleans it up;
`agent-box config check agy` reports conflicts. Close editors on the registry
first. For Freehand enable the browser globally, run `agent-box config apply` on
the host and check with `agent-box [--host] freehand mcp tools agent_box_browser`, or
ask Freehand to run `freehand mcp tools agent_box_browser` from its Bash tool. Each new Freehand MCP process starts a fresh
profile, so cookies do not survive between calls.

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

Automatically named files go to the session's output directory (under agent-box
state). A file only in the box's `/tmp` is not visible: put uploads in the project
or a mount. Detaching keeps the browser; agent exit and `agent-box stop` end it. If
`stop` reports a browser cleanup error, run it again.

## Checking and troubleshooting

`agent-box doctor` renders a page offline in the image when browsing is enabled; a
missing image is fetched by the next enabled session online. Then ask the agent to
open a local page and save a screenshot.

- **No Podman:** set up local rootless Podman. `--host` needs it only when the
  browser is enabled.
- **Download fails:** retry online or use `--no-browser`.
- **Host services:** the box needs an explicit [network](../networking.md) setting.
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
of both browsers with extension status: tick some or **All profiles**; with nothing
ticked, the last-used profile. Saved names are like `chrome:Default` or
`chromium:Profile 2`. No profile is copied or mounted.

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
browser receives it in the extension URL on its command line. If the token cannot
be read, the consent page opens with a 45-second deadline: approve it, check the
extension is enabled and current, and repeat (wait a minute after rotating the
token). Profiles whose directory cannot be resolved still ask.

To revoke: turn the setting off, then disconnect clients in **Manage clients** or
stop their sessions; **Rotate token** revokes old copies for new connections.
Turning personal access off applies to future launches.

The host, not the box, talks to the browser: the box gets only a per-session MCP
socket. Processes with access to your desktop account are not isolated from each
other.

Support is native Chrome or Chromium on a local Linux desktop with local rootless
Podman. SSH, Coder, headless or nested sessions, Snap or Flatpak browsers and
policies that block extensions are not supported; use the isolated browser.
