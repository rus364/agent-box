# Host audio

Off by default; set globally or in personal project settings. It gives boxes the
host's sound server, so an agent in the box can use the microphone and speakers.
Claude Code uses it for voice dictation (`/voice`).

```bash
agent-box config    # Workspace box → Audio
agent-box build     # once, if the image predates the audio client
agent-box claude
```

`/voice` also needs a Claude.ai login, not an API key. The host needs PulseAudio
or PipeWire's `pipewire-pulse`, serving `/run/user/<uid>/pulse/native`. If that
socket exists at creation, the box gets the socket directory and `PULSE_SERVER`.
Otherwise the launch warns and starts without sound. Run `agent-box stop` and
relaunch after changing the switch or to pick up a missing mount.

## What it exposes

Everything in the box can record from any input device, play through the speakers
and control the sound server, including volumes and default devices. PulseAudio
does not separate these, so there is no microphone-only mode. `/dev/snd` is never
passed through.

## Codex voice during a long turn

Codex CLI 0.178.0 can hide commentary even after voice closes and hold a final
answer while voice is active. Close `/voice`, ask for a typed status and let the
turn finish. Use a fresh text turn if the answer is still missing. Silence
does not mean a managed worker stopped: if its launcher exited, wait for the
original run if possible and check the checkout before delegating again.

## Antigravity remote microphone

`agy mic-serve` (1.5.30) serves this machine's microphone to Antigravity on another
host and listens on loopback (`127.0.0.1:4713`) by default; see
`agy mic-serve --help` on the microphone host. The **Audio** switch does not start
it.
