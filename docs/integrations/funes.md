# Shared memory (Funes)

To let all five agents search earlier work, open `agent-box config` on the
host, check **Agents → General → Shared memory (Funes)** and save. The global
setting `agents.funes` defaults to off. Projects cannot enable it.

**Every process in an enabled box can read the shared history across projects.**
It can include prompts, code, tool output and secrets. Text an agent retrieves
can reach its model provider, including a named API. Enable this only for
projects and providers you trust with that history.

## Setup and search

Use x86-64 or arm64 Linux with `jq` in the host system PATH. Applying the
setting downloads and verifies pinned copies of [Funes](https://github.com/huggingface/funes)
and its [official converters](https://github.com/huggingface/funes-integrations).
The first refresh that needs embeddings downloads the model. Allow about
680 MiB on x86-64 for the binary and multilingual model, plus space for the
index and temporary conversions. No Hub account or separate plugin setup is needed.

Start an ordinary agent on the host or in a new workspace box. Ask it to find
a past decision or use these commands directly.

```bash
agent-box funes status
agent-box funes recall "deployment timeout"
agent-box funes get SESSION_ID --from 12 --to 18
agent-box funes sessions
```

Use the session ID and turn numbers from a hit. Try the original language if
hits are sparse. New indexes use the multilingual model. Existing local
indexes keep their own model. The [shared skill](skills.md) is `ab-funes`.
Keep Claude skill links and MiniMax external skill discovery enabled for
automatic discovery. If you prefer to leave those off, give the agent the
commands directly. Freehand gets its own copy in its normal skills directory.

## What gets indexed

Ordinary launches, including `ext NAME`, start a background refresh on the
host. It converts new and changed transcripts in the configured Claude Code
projects and Codex sessions and archives, plus Antigravity CLI conversation
logs on the host and in this state profile's workspaces. This includes prior
history and sessions started outside agent-box in those homes. Separate
thinking blocks are skipped. MiniMax Code and Freehand only search. Managed
workflow roles don't start refreshes. Native helpers can share the ordinary
session's history.

An initial import can take time. Searches use the index built so far. A launch
during another refresh leaves it running. Changes since the scan, including
your current conversation, are picked up on a later launch. If a download or
setup fails, check disk space, network access and `jq`, then run
`agent-box config apply` on the host. Indexing failures retry on the next launch.

## Storage and turning it off

Host setup selects the local `~/.funes` or the absolute `FUNES_HOME` in the
host environment. A bound, redirected or unsupported store is left alone and
gets a separate local index. Check `agent-box funes status` on the host for
the chosen path. Apply again if you change the host path or bind the store.
agent-box never binds or pushes a memory. Your own Funes integrations stay
in place and can independently publish a store if you later bind it.

The reader, model cache, converters, refresh records and any separate index
live under `~/.local/state/agent-box-private/<profile>/funes`, keyed by the
agent-box state directory. Boxes get read-only mounts of the reader with its
cache and the selected `memory/` directory. The integration shares no Hub
credentials, standalone plugin registry or raw Antigravity directories.

Clear the checkbox and save to stop automatic refreshes and remove the
unchanged managed skill. This keeps existing data. Previously indexed turns
can outlive their source transcripts. `agent-box uninstall --purge` removes
agent-box private state, including the separate index. The standalone
Funes home stays in place.

After changing access, save your work and run `agent-box stop` in each
affected workspace, then relaunch. Running boxes retain their original
mounts until stopped. Reopen host sessions to pick up the new setting.
