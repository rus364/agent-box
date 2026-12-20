"""Read a foreground MiniMax scout's own turn. Outer task summaries can include progress."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from . import agent_profiles, mcode, mcode_account, text_delivery
from .atomicio import parse_shared_json
from .delegation import bootstrap, profile_instructions
from .errors import AgentBoxError
from .external_launch import BASELINE_ENV
from .provider_runner import RESPONSE_LIMIT
from .workflow_state import checkout_key, managed_storage_key, open_directory


ROLE = "ab-scout"
TOOLS = frozenset(("read", "glob", "grep"))
UNVERIFIED = "Cannot verify the complete MiniMax scout turn. Discard the reply. Do not replay a started task."
INVALID = (AttributeError, KeyError, TypeError, ValueError, OSError, sqlite3.Error, RecursionError, OverflowError)


def require(condition):
    if not condition:
        raise ValueError


def task_call(artifact):
    return dict(description=f"{ROLE} {artifact['id']}", prompt=bootstrap("scout", artifact),
                agent_name=ROLE, run_in_background=False)


def parent(db, home, spec):
    # Bash has no session ID. Require a single active root lease owned by the
    # launched CLI in this workspace, even with multiple open conversations.
    pid = os.environ[mcode.SCOUT_PID]
    require(os.environ.get(mcode.BROKER) and not os.environ.get(BASELINE_ENV) and re.fullmatch(r"[1-9][0-9]*", pid))
    rows = db.execute("""
        SELECT s.session_id, s.extra_data_json, s.history_relative_dir FROM local_runtime_sessions s
        JOIN local_runtime_session_locks l USING(session_id)
        WHERE s.session_kind='conversation' AND s.archived=0 AND s.parent_session_id IS NULL
          AND s.status='started' AND s.workspace_dir=? AND l.owner_kind='turn'
          AND l.owner_id LIKE ? AND l.expires_at_ms>? LIMIT 2
        """, (str(Path.cwd()), f"turn-lease:{pid}:%", time.time_ns() // 1000000)).fetchall()
    (session, raw, history), = rows
    settings = parse_shared_json(raw)
    require(settings["effectiveModel"] in mcode.BUILTIN_MODELS and settings["toolCallMode"] == "native"
            and settings["advisor"]["enabled"] is False)
    require("task" in verified_call(home, history, spec))
    return session


def profile(config, candidate):
    models = getattr(config, "_project_base", config).workflow.scout.models
    spec = agent_profiles.mcode_scout(models)
    require(spec and config.workflow.enabled and not candidate.get("api_provider")
            and all(spec.get(k) == candidate.get(k) for k in ("model", "effort", "speed")))
    home = mcode_account.profile_directory(os.environ)
    require(home == mcode_account.profile_directory(mcode_account.configured_environment(config)))
    require(agent_profiles.installed_profile_matches(home.resolve(strict=True), "mcode", "scout", None, spec, models))
    return home


def eligible(config, candidate):
    if not os.environ.get(mcode.SCOUT_PID) or not os.environ.get(mcode.BROKER):
        return False
    try:
        home = profile(config, candidate)
        with mcode_account.session_database(home) as db:
            parent(db, home, candidate)
        return True
    except (*INVALID, AgentBoxError):
        return False


def issuer(root, home, owner, spec):
    # The shared text store can span checkouts even when no handoff directory is set.
    selection = [str(Path(root).resolve()), str(Path.cwd()), str(home.resolve()), owner,
                 os.environ[mcode.SCOUT_PID], spec["model"], spec["effort"]]
    return hashlib.sha256(json.dumps(selection).encode()).hexdigest()


def handoff_issuer(config, root):
    try:
        models = getattr(config, "_project_base", config).workflow.scout.models
        spec = agent_profiles.mcode_scout(models)
        home = profile(config, spec)
        with mcode_account.session_database(home) as db:
            return issuer(root, home, parent(db, home, spec), spec)
    except (*INVALID, AgentBoxError):
        raise AgentBoxError("MiniMax scout session changed before dispatch. Use --managed.") from None


def child_turn(db, owner, title, spec):
    rows = db.execute("""
        SELECT record_json FROM local_runtime_background_tasks
        WHERE kind='subagent' AND owner_session_id=?
        """, (owner,))
    # The host SQLite need not include MiniMax's JSON functions. Stream
    # records and require exactly one match, even across repeated launches.
    records = (parse_shared_json(raw) for raw, in rows)
    task, = (item for item in records if item.get("description") == title)
    meta = task["metadata"]
    require(task["status"] == "succeeded" and not task["isDeleted"] and task["ownerSessionId"] == owner
            and meta["parentSessionId"] == owner and meta["executionMode"] == "foreground"
            and meta["resolvedAgentName"] == ROLE and meta["trustedBuiltin"] is False)
    child = meta["childSessionId"]
    require(child and child != owner and meta["subTurnId"])
    settings, definition, history = db.execute("""
        SELECT s.extra_data_json, d.definition_json, s.history_relative_dir FROM local_runtime_sessions s
        JOIN local_runtime_session_agent_definitions d USING(session_id)
        WHERE s.session_id=? AND s.parent_session_id=? AND s.workspace_dir=? AND s.session_kind='task'
          AND s.agent_name=? AND s.status='idle' AND s.error_code IS NULL AND s.archived=0
        """, (child, owner, str(Path.cwd()), ROLE)).fetchone()
    settings, definition = parse_shared_json(settings), parse_shared_json(definition)
    model = spec["model"].partition("#")[0]
    actual = definition["model"]
    tools = definition["capabilities"]
    require(settings["effectiveModel"] == model and settings["effectiveModelVariant"] == "thinking"
            and settings["effectiveModelThinking"]["effort"] == spec["effort"]
            and settings["toolCallMode"] == "native" and settings["advisor"]["enabled"] is False
            and actual["providerId"] == "minimax" and actual["modelId"] == model.split("/")[1]
            and actual["variant"] == "thinking" and actual["thinking"]["effort"] == spec["effort"]
            and definition["exactOwnerName"] == ROLE and set(tools["tools"]) == TOOLS and tools["mcpServers"] == [":none"]
            and definition["systemPrompt"].strip() == profile_instructions("scout"))
    return history, child, meta["subTurnId"], actual["modelId"]


def session_file(home, history, name):
    # History paths are relative to the selected account. Follow no links
    # underneath it and never print raw messages or provider diagnostics.
    parts = Path(history).parts
    require(len(parts) == 4 and not Path(history).is_absolute() and ".." not in parts)
    with contextlib.ExitStack() as stack:
        folder = stack.enter_context(open_directory(home.resolve(strict=True)))
        for part in ("v2", "sessions", *parts):
            folder = stack.enter_context(open_directory(part, folder))
        content = text_delivery.read_record_file(folder, name, RESPONSE_LIMIT + 1, UNVERIFIED)
    require(len(content) <= RESPONSE_LIMIT)
    return content


def verified_call(home, history, spec):
    # exec --model and --effort can leave the session's saved defaults unchanged.
    call = parse_shared_json(session_file(home, history, "llm-call.json"))
    require(call["schemaVersion"] == 1 and call["provider"] == "minimax"
            and call["model"] == spec["model"].partition("#")[0].split("/")[1]
            and call["thinkingLevel"] == spec["effort"])
    return {tool["name"] for tool in call["tools"]}


def answer(rows, owner, child, turn, model, artifact, pages):
    first = next(rows, None)
    require(first and first["turn_id"] == turn and first["message"]["role"] == "user")
    # MiniMax Code 0.8 prepends a runtime reminder with the session IDs, clock and
    # optional persona notice. Only the first closing tag delimits its input.
    block, = first["message"]["content"]
    require(block["type"] == "text")
    reminder, separator, prompt = block["text"].partition("\n</system-reminder>\n\n")
    header = (f"<system-reminder>\n<agent-context>\n  sessionId: {child}\n"
              f"  parentSessionId: {owner}\n  resultDelivery: runtime-managed. ")
    require(separator and reminder.startswith(header) and reminder.endswith(("</agent-context>", "</persona_missing>"))
            and prompt == bootstrap("scout", artifact))
    folder = Path(artifact["path"]).parent
    page = 0
    pending = {}
    reply = None
    for row in rows:
        require(reply is None and row["turn_id"] == turn)
        msg = row["message"]
        if msg["role"] == "toolResult":
            tool = pending.pop(msg["toolCallId"])
            require(msg["isError"] is False and msg["toolName"] == tool)
            if tool == "read" and page < len(pages):
                data = msg["details"]["textFile"]
                name, expected = pages[page]
                require(Path(data["path"]) == folder / name and data["truncatedByOutputLimit"] is False
                        and data["wholeFileAutoTruncated"] is False and data["content"].encode() == expected)
                # The model sees numbered lines, which can be clipped independently of textFile.
                lines = data["content"].removesuffix("\n").split("\n")
                shown = "".join(f"{n:6}→{line}\n" for n, line in enumerate(lines, 1))
                require(msg["content"] == [{"type": "text", "text": shown}])
                page += 1
            continue
        require(not pending and msg["role"] == "assistant" and msg["model"] == model and msg["provider"] == "minimax")
        parts = msg["content"]
        if msg["stopReason"] == "toolUse":
            for call in parts:
                if call["type"] == "toolCall":
                    require(call["name"] in TOOLS and call["id"] not in pending)
                    pending[call["id"]] = call["name"]
            require(pending)
            # A parallel call starts before the model receives this page,
            # regardless of the order in which tool results were logged.
            if page < len(pages):
                require(list(pending.values()) == ["read"])
        else:
            require(msg["stopReason"] == "stop" and all(part["type"] in ("thinking", "text") for part in parts))
            reply, = (part["text"] for part in parts if part["type"] == "text")
    require(page == len(pages) and isinstance(reply, str) and reply.strip())
    return reply.encode()


def result_checkout(ident, root):
    """Find the checkout named by a native handoff within the coordinator's Git family."""
    match = text_delivery.IDENTIFIER.fullmatch(ident)
    key = match["checkout"] if match else None
    if key and "." in key and key != checkout_key():
        from .git_workflow import worktree_inventory
        _, worktrees = worktree_inventory(root)
        matches = [path for path in worktrees if managed_storage_key(path) == key]
        if len(matches) != 1:
            raise AgentBoxError(UNVERIFIED)
        return matches[0]
    return root


def result(config, ident, root):
    """A random handoff title selects the task, never the parent's inline rendition."""
    if not os.environ.get(mcode.BROKER) or not os.environ.get(mcode.SCOUT_PID):
        raise AgentBoxError(UNVERIFIED)
    artifact, pages = text_delivery.verified_pages(ident, config)
    try:
        require((text_delivery.IDENTIFIER.fullmatch(ident)["checkout"] or "") == checkout_key())
        models = getattr(config, "_project_base", config).workflow.scout.models
        spec = agent_profiles.mcode_scout(models)
        home = profile(config, spec)
        with mcode_account.session_database(home) as db:
            owner = parent(db, home, spec)
            require(artifact.get("issuer") == issuer(root, home, owner, spec))
            history, child, turn, model = child_turn(db, owner, task_call(artifact)["description"], spec)
        # MiniMax Code 0.8 advertises discovery even without MCP servers. Reject use in answer().
        tools = verified_call(home, history, spec)
        require("read" in tools and tools <= TOOLS | {"tool_search", "mcp_invoke"})
        lines = session_file(home, history, "messages.jsonl").splitlines()
        return answer(map(parse_shared_json, lines), owner, child, turn, model, artifact, pages)
    except (*INVALID, IndexError, AgentBoxError):
        raise AgentBoxError(UNVERIFIED) from None
