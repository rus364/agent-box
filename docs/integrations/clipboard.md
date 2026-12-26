# Clipboard images

Paste PNG images into interactive box sessions of Claude Code, Codex, MiniMax
Code, Antigravity and Freehand with **Ctrl+V**. It is built in: no setting and no
rebuild. New launches and `agent-box attach` use it.

The host needs `wl-paste` (`wl-clipboard`) on Wayland or `xclip` on X11, which
agent-box does not install. Copy an image, focus the agent's prompt and press
Ctrl+V. agent-box reads only `image/png`, copies it into the box and pastes its
path as an attachment; submit the prompt as usual.

- It works with tmux or `--no-tmux` and external API sessions. Shell sessions,
  batch commands, redirected stdin or stdout and launches nested in a box do not
  use it. `--host` uses each CLI's own clipboard support.
- It needs a local desktop terminal and refuses SSH sessions. A phone or Remote
  Control client cannot trigger it.
- On failure (including timeout), Ctrl+V passes through with a message.
  Wayland never falls back to X11. Ctrl+V inside pasted text stays text. If
  your terminal consumes Ctrl+V, rebind it.

## Copying text

Programs in tmux sessions can write text to the desktop clipboard if your terminal
accepts OSC 52 writes. They cannot read it. An existing session picks this up
after a relaunch, once no other session shares its tmux server.

## Limits and storage

Reads time out after three seconds, transfers after five. PNG limits are 16 MiB,
16,384 pixels per side and 67,108,864 pixels total. The box stores images in
`/tmp/agent-box-clipboard-UID` (0700, files 0600). Leftover partial files count
toward the 32-file and 128 MiB limits per box user. A full store refuses new
images without deleting old ones. A busy store or one containing links can
also block paste. Remove unneeded files only after checking their contents.

The store disappears with the box, unless you mounted `/tmp` or that directory
from the host. Anything a CLI copies into its history, and the provider's
retention, are outside agent-box.

Agents in the box can read the images you paste. Nothing else from the host
clipboard is exposed, and no display socket or clipboard tool is mounted.
