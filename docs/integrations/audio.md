# Host audio

Off by default and global only. When enabled, workspace boxes get the host's
sound server, so an agent CLI inside the box can use the microphone and
speakers. Claude Code uses this for voice dictation (`/voice`). Inside the box the
ALSA default device goes through the image's PulseAudio plugin to the host's
socket at `/run/user/<uid>/pulse/native`, served by PipeWire or PulseAudio.

## Enabling it

```bash
agent-box config    # Workspace box → Audio: Space toggles it on
agent-box build     # once, if the image predates the audio client layer
agent-box claude
```

In Claude Code run `/voice`. Dictation also needs a Claude.ai login; it is not
available with an API key.

The host needs a PulseAudio-compatible server: PulseAudio itself or PipeWire's
`pipewire-pulse`, which desktop distributions run by default. If
`/run/user/<uid>/pulse/native` is not a socket when a box is created, the box
starts without sound, and every launch prints a warning while that lasts.

The socket is part of the box's identity. After turning the switch on or off,
a stopped workspace box is recreated on the next launch; a running one refuses
the launch as incompatible until you stop it with `agent-box stop`. With the
switch on, the same happens when the socket appears or disappears while a box
is running, for example when the sound server is started or stopped.

## What it exposes

Everything in the box shares one trust boundary, so the agent, the tools it
runs and the project's own code can all:

- record from any host input device;
- play through the host's speakers;
- control the sound server, including volumes and default devices.

The PulseAudio protocol does not separate these, so there is no
microphone-only mode. `/dev/snd` is never passed through. Leave the switch off
unless you use voice in the box.

## Codex voice during a long turn

In Codex CLI 0.178.0, voice can hand a request to an active text turn. The TUI
hides that turn's commentary through completion, even after `/voice` closes.
An explicit typed answer sent through the async message tool can appear after
voice closes. While voice is active, Codex can hold even a final answer until
the turn finishes. See the [Codex 0.178.0 TUI source](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/tui/src/chatwidget/realtime.rs).

Close `/voice`, ask for a typed status, and let the active turn finish. Use a
fresh text turn if the answer is still missing. Terminal silence alone cannot
tell you whether a managed worker stopped. If its launcher exited, wait for the
original execution if available and reconcile the checkout before delegating again.

## Antigravity remote microphone

Antigravity CLI 1.5.30 provides `agy mic-serve` to serve this machine’s
microphone to a CLI on another host. It listens on loopback
(`127.0.0.1:4713`) by default. See `agy mic-serve --help` on the microphone
host. The **Audio** switch above shares the sound server with local workspace
processes and does not start the remote microphone server.
