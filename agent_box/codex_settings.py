"""Retire the unchanged Codex TOML callback and define its native turn hooks."""
import tomllib
from pathlib import Path

from .atomicio import read_shared_file, write_shared_text
from .errors import CodexRefreshError

NOTIFY_EVENTS = ("UserPromptSubmit", "Stop")
PERMISSION_EVENT = "PermissionRequest"
QUESTION_EVENT = "PreToolUse"
QUESTION_TOOLS = ("request_user_input", "request_user_input_async")
NOTIFY_HOOK = {"hooks": [{"type": "command", "command": "agent-box notify codex"}]}
DIALOG_HOOKS = {
    PERMISSION_EVENT: NOTIFY_HOOK,
    QUESTION_EVENT: {**NOTIFY_HOOK, "matcher": "^(" + "|".join(QUESTION_TOOLS) + ")$"},
}
NOTIFY_MARKER = "# BEGIN AGENT-BOX NOTIFY"
NOTIFY_BLOCK = (
    f"{NOTIFY_MARKER}\n"
    'notify = ["agent-box", "notify", "codex"]\n'
    "# END AGENT-BOX NOTIFY\n"
)


def retire_notify(path: Path) -> list[str]:
    """Remove only the exact leading block that agent-box installed."""
    if path.parent.is_symlink():
        return [f"warning: preserved symlinked Codex config: {path}"]
    try:
        original, info = read_shared_file(path, preserve_special=True)
    except OSError as exc:
        raise CodexRefreshError(f"Cannot read Codex config {path}; fix file access and retry "
                                "the launch or agent-box config apply") from exc
    if original is None:
        return [f"warning: preserved non-regular Codex config: {path}"] if info is not None else []
    try:
        source = original.decode("utf-8")
        data = tomllib.loads(source)
    except (UnicodeError, ValueError):
        raise CodexRefreshError(f"Cannot parse Codex config {path}; file preserved; repair its TOML "
                                "and retry the launch or agent-box config apply") from None
    if not source.startswith(NOTIFY_BLOCK):
        if "notify" in data or NOTIFY_MARKER in source:
            return [f"warning: preserved custom Codex notify in {path}; review it separately from the turn hooks"]
        return []
    try:
        write_shared_text(path, source[len(NOTIFY_BLOCK):], original, info)
    except OSError as exc:
        raise CodexRefreshError(f"Cannot update Codex notify in {path}; fix file access and retry "
                                "the launch or agent-box config apply") from exc
    return [f"removed agent-box notify in {path}"]
