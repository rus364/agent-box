"""Read a foreground MiniMax scout's own turn. Outer task summaries can include progress."""
import contextlib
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
from .workflow_state import checkout_key, open_directory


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


def parent(db):
    # Bash has no session ID. Require a single active root lease owned by the
    # launched CLI in this workspace, even with multiple open conversations.
    pid = os.environ[mcode.SCOUT_PID]
    require(os.environ.get(mcode.BROKER) and not os.environ.get(BASELINE_ENV) and re.fullmatch(r"[1-9][0-9]*", pid))
    rows = db.execute("""
        SELECT s.session_id, s.extra_data_json FROM local_runtime_sessions s
        JOIN local_runtime_session_locks l USING(session_id)
        WHERE s.session_kind='conversation' AND s.archived=0 AND s.parent_session_id IS NULL
          AND s.status='started' AND s.workspace_dir=? AND l.owner_kind='turn'
          AND l.owner_id LIKE ? AND l.expires_at_ms>? LIMIT 2
        """, (str(Path.cwd()), f"turn-lease:{pid}:%", time.time_ns() // 1000000)).fetchall()
    (session, raw), = rows
    settings = parse_shared_json(raw)
    require(settings["effectiveModel"] in mcode.BUILTIN_MODELS and settings["toolCallMode"] == "native"
            and settings["advisor"]["enabled"] is False)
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
        with mcode_account.session_database(profile(config, candidate)) as db:
            parent(db)
        return True
    except (*INVALID, AgentBoxError):
        return False


def child_turn(db, owner, title, spec):
    rows = db.execute("""
        SELECT record_json FROM local_runtime_background_tasks
        WHERE kind='subagent' AND owner_session_id=? AND json_extract(record_json,'$.description')=? LIMIT 2
        """, (owner, title)).fetchall()
    (raw,), = rows
    task = parse_shared_json(raw)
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


def messages(home, history):
    # History paths are relative to the selected account. Follow no links
    # underneath it and never print raw messages or provider diagnostics.
    parts = Path(history).parts
    require(len(parts) == 4 and not Path(history).is_absolute() and ".." not in parts)
    with contextlib.ExitStack() as stack:
        folder = stack.enter_context(open_directory(home.resolve(strict=True)))
        for part in ("v2", "sessions", *parts):
            folder = stack.enter_context(open_directory(part, folder))
        content = text_delivery.read_record_file(folder, "messages.jsonl", RESPONSE_LIMIT + 1, UNVERIFIED)
    require(len(content) <= RESPONSE_LIMIT)
    for line in content.splitlines():
        yield parse_shared_json(line)


def answer(rows, owner, child, turn, model, artifact, pages):
    first = next(rows, None)
    require(first and first["turn_id"] == turn and first["message"]["role"] == "user")
    # 0.8.8 prepends a runtime reminder with the session IDs, clock and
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
        else:
            require(msg["stopReason"] == "stop" and all(part["type"] in ("thinking", "text") for part in parts))
            reply, = (part["text"] for part in parts if part["type"] == "text")
    require(page == len(pages) and isinstance(reply, str) and reply.strip())
    return reply.encode()


def result(config, ident):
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
            owner = parent(db)
            history, child, turn, model = child_turn(db, owner, task_call(artifact)["description"], spec)
        return answer(messages(home, history), owner, child, turn, model, artifact, pages)
    except (*INVALID, IndexError, AgentBoxError):
        raise AgentBoxError(UNVERIFIED) from None
