# Clipboard images

Paste PNG images into interactive box sessions of Claude Code, Codex, MiniMax
Code, Antigravity and Freehand with **Ctrl+V**. It is built in: no setting and no
rebuild. New launches and `agent-box attach` use it.

The host needs `wl-paste` (`wl-clipboard`) on Wayland or `xclip` on X11, which
agent-box does not install. Copy an image, focus the agent's prompt and press
Ctrl+V. agent-box reads only `image/png`, copies it into the box and pastes its
path as an attachment; submit the prompt as usual.

- It works with tmux or `--no-tmux` and external API sessions. Shell sessions,
  batch commands, redirected input or output and launches nested in a box do not
  use it. `--host` uses each CLI's own clipboard support.
- It needs a local desktop terminal and refuses SSH sessions. A phone or Remote
  Control client cannot trigger it.
- A missing tool, no desktop, a non-PNG clipboard or a full store prints a
  message only when you press Ctrl+V, and the key passes through. Ctrl+V inside
  pasted text stays text. If your terminal consumes Ctrl+V, rebind it.

## Copying text

Programs in tmux sessions can write text to the desktop clipboard if your terminal
accepts OSC 52 writes. They cannot read it. An existing session picks this up
after a relaunch, once no other session shares its tmux server.

## Limits and storage

A paste is at most 16 MiB and 16,384 pixels per side (67,108,864 pixels). Images
are stored in `/tmp/agent-box-clipboard-UID` in the box (files 0600), at most 32
files or 128 MiB per box. A full store refuses new images; it never deletes one.
The store disappears with the box, unless you mounted `/tmp` or that directory
from the host. Anything a CLI copies into its history, and the provider's
retention, are outside agent-box.

Agents in the box can read the images you paste. Nothing else from the host
clipboard is exposed, and no display socket or clipboard tool is mounted.
