# Shared memory (Funes)

To let all five agents search earlier work, open `agent-box config` on the
host, check **Agents → General → Shared memory (Funes)** and save. The global
setting `agents.funes` defaults to off. Projects cannot enable it. If you first
enable it inside a `--host` session, the menu saves your choice. Run
`agent-box config apply` in a host terminal outside agent-box to select storage
using that terminal's `FUNES_HOME`.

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

Start an ordinary agent on the host or in a new workspace box. Automatic
discovery of the [shared skill](skills.md) can vary by model. You can ask
directly by saying “Use `ab-memory` to find out how we fixed the deployment
timeout in our last Codex session.”

You can also search from the command line.

```bash
agent-box funes status
agent-box funes recall "deployment timeout"
agent-box funes get SESSION_ID --from 12 --to 18
agent-box funes sessions
```

Use the session ID and turn numbers from a hit. Try the original language if
hits are sparse. New indexes use the multilingual model. Existing local
indexes keep their own model.

Keep Claude skill links and MiniMax external skill discovery enabled for
automatic discovery. If the Claude profile lacks the `ab-memory` skill,
agent-box can append a short search hint for that session without changing
the profile. This also works when you return to the default profile after
applying settings with a different `CLAUDE_CONFIG_DIR`. If you also pass
`--append-system-prompt-file`, combining the two
[prompt options](https://code.claude.com/docs/en/cli-reference#system-prompt-flags)
requires Claude Code 2.1.283 or newer. Resumed chats can keep their earlier
prompt until compaction. If you prefer to leave discovery off, give the
agent the commands directly. Freehand gets its own copy in its normal skills directory.

A workspace box started inside another box gets no Funes mounts. Search in
the outer workspace or on the host. Running `agent-box --host` inside the
outer workspace uses that workspace's existing read-only mounts.

In ordinary Antigravity conversations, Funes enables
[session reads](antigravity.md#native-sandbox-reads) for the launch snapshot
and, on the host, the private `active` file, the `read/` directory with its
model cache and the selected `memory/` directory. In a box the two read-only
mount destinations replace those host paths. This leaves the rest of the
standalone Funes home outside the grant. You can use search with Antigravity
workflow permissions off. Relaunch after switching stores so the sandbox
can read the new selection.

## What gets indexed

Ordinary launches, including `ext NAME`, start a background refresh on the
host. It converts new and changed transcripts in the configured Claude Code
projects and Codex sessions and archives, plus Antigravity CLI conversation
logs on the host and in this state profile's workspaces. This includes prior
history and sessions started outside agent-box in those homes. Separate
thinking blocks are skipped. MiniMax Code and Freehand only search. Managed
workflow roles don't start refreshes. Native helpers can share the ordinary
session's history.

Refresh follows the launch's `CODEX_HOME` and `CLAUDE_CONFIG_DIR`, including
`--env` overrides. In a box, keep those profiles under host bind mounts.
If the host cannot map a profile or another mount hides its history,
agent-box warns and skips that source. Use a mounted directory or start the
agent with `--host`. To refresh a custom profile later, select it again.
If a profile directory was replaced while a box was running, stop the box
and relaunch so it sees the current directory.

An initial import can take time. When you select an existing index, the
first refresh also checks its model in the local cache for use in boxes.
Replacing `memory/chunks.lance` triggers a fresh import and model check.
Searches use the index built so far. A launch during another refresh leaves
it running. Changes since the scan, including your current conversation,
are picked up on a later launch. Check `agent-box funes status` for errors.
If some files cannot be read or converted, the others can still be indexed.
Refresh skips symbolic links and files with multiple hard links. Use real
directories and independent transcript copies. Fix permissions or install
`jq` if needed, then launch again.

If setup fails, check disk space, network access and `jq`, then run
`agent-box config apply` **from a host terminal outside agent-box**.
That command skips Funes setup inside a session, including a `--host` session.

## Storage and turning it off

Host setup selects the local `~/.funes` or the absolute `FUNES_HOME` in the
host environment. A bound, redirected or unsupported store is left alone.
agent-box also uses a separate local index for homes inside agent-box
configuration, state or agent profiles. An independent writable mount of a
profile can still expose its contents, even with shared memory off.
Check `agent-box funes status` on the host for the chosen path. Apply again
if you change the host path or bind the store.
agent-box never binds or pushes a memory. Your own Funes integrations stay
in place and can independently publish a store if you later bind it.

The reader, model cache, converters, refresh records and any separate index
live under `~/.local/state/agent-box-private/<profile>/funes`, keyed by the
launcher's state directory. Changing `AGENT_BOX_STATE_DIR` or `XDG_DATA_HOME`
for the agent alone does not switch its memory. Boxes get read-only mounts
of the reader with its cache and the selected `memory/` directory. The
integration shares no Hub credentials, standalone plugin registry or raw
Antigravity directories.
If a workspace or writable mount also covers all or part of the shared
index, narrow the workspace or mount, use `:ro` for an extra mount or move
the Funes home and apply again.

Clear the checkbox and save to stop new refreshes and remove the unchanged
managed skill. If a refresh is still writing, wait for it to finish and
retry the change or uninstall from a host terminal outside agent-box.
Previously indexed turns can outlive their source transcripts. Scoped role
tools exclude the default home, the current absolute `FUNES_HOME` (even if
bound) and previously selected stores after you switch stores or turn memory
off. A box receives only the exclusions that apply to its mounts. Ordinary
processes can still access files through independent mounts.

If the only known home in a Git repository was in a worktree that moved
or disappeared, use the main checkout as the workspace root. While Git
still lists the old worktree path, agent-box can match the same files
in other checkouts. A shell started above the repository can miss this
match because agent-box doesn't scan the workspace for repositories.

`agent-box uninstall --purge` removes private state, including the separate
index. It preserves standalone Funes homes. If a standalone home is inside
a directory marked for deletion, move it elsewhere before retrying purge.

After changing access, save your work and run `agent-box stop` in each
affected workspace, then relaunch. Running boxes retain their original
mounts until stopped. If you switch memories, an old box refuses searches
and status until it has the selected memory mounted. Reopen host sessions
to pick up the new setting.
