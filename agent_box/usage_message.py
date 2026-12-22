"""Subscription limits as one Telegram message that fits a phone."""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape

from . import usage
from .usage_config import LABELS

BAR_CELLS = 8
UNAVAILABLE = "no data"
HEADER = "<i>Limit left · resets in</i>"
_POOLS = (("agy", []), ("agy-third-party", ["3p"]))
# Scripts may print the same shape as the built-in providers: 95/98 · 3h29m/5d14h.
_SCRIPT = re.compile(r"((?:\d{1,3}|—)(?:/(?:\d{1,3}|—))*) · ((?:[\ddhm]+|—)(?:/(?:[\ddhm]+|—))*)")


def _window_name(window):
    seconds = window["seconds"]
    if window["models"] and window["models"] != ["3p"]:
        return window["models"][0].replace("_", " ")[:6].capitalize()
    if seconds == 604800:
        return "week"
    return f"{seconds // 86400:.0f}d" if seconds >= 86400 else f"{seconds / 3600:.0f}h"


def _row(window, now):
    name = _window_name(window)
    if window.get("unlimited"):
        return f"{name:<6}   ∞"
    reset = "" if window.get("unstarted") else usage.compact_time(window["reset_at"] - now)
    return _line(name, int(window["remaining"]), reset)


def _line(name, percent, reset):
    # Only an untouched limit looks full and only an exhausted one looks empty.
    filled = round(percent * BAR_CELLS / 100)
    if 0 < percent < 100:
        filled = min(BAR_CELLS - 1, max(1, filled))
    bar = "█" * filled + "░" * (BAR_CELLS - filled)
    # Every bar has the same number of cells, so glyphs wider than digits on some
    # phones shift all reset times alike.
    return f"{name:<6}{percent:>3}% {bar} {reset}".rstrip()


def _script_rows(text):
    match = _SCRIPT.fullmatch(text)
    if match:
        values, resets = (part.split("/") for part in match.groups())
        if len(values) == len(resets) and all(value == "—" or int(value) <= 100 for value in values):
            return [_line("", int(value), "" if reset == "—" else reset)
                    for value, reset in zip(values, resets) if value != "—"]
    return [text] if text else []


def _rows(windows, now):
    current = [window for window in windows if usage.current_window(window, now)]
    return [_row(window, now) for window in sorted(current, key=lambda w: (w["seconds"], w["models"]))]


def _section(title, rows, note=""):
    if not rows:
        return f"<b>{escape(title)}</b>\n{UNAVAILABLE}"
    return f"<b>{escape(title)}</b>{note}\n<code>{escape(chr(10).join(rows))}</code>"


def _snapshot(provider):
    try:
        return usage.usage_snapshot(provider, allow_refresh=True)
    except Exception:
        # One provider's failure must not hide the others.
        return {"provider": provider, "fresh": False, "observed_at": 0, "windows": []}


def _age(snapshot, now):
    """Name the age of retained limits; a failed refresh must not look current."""
    if snapshot.get("fresh") or not snapshot["windows"]:
        return ""
    return f" · {usage.compact_time(now - snapshot['observed_at'])} old"


def render(snapshots, commands, now):
    sections = []
    for snapshot in snapshots:
        windows, note = snapshot["windows"], _age(snapshot, now)
        if snapshot["provider"] != "agy":
            sections.append(_section(LABELS[snapshot["provider"]], _rows(windows, now), note))
            continue
        for key in snapshot.get("pools", [key for key, _ in _POOLS]):
            models = dict(_POOLS)[key]
            sections.append(_section(LABELS[key], _rows([w for w in windows if w["models"] == models], now), note))
    sections.extend(_section(label, _script_rows(text)) for label, text in commands)
    if not sections:
        return "No limits are enabled in agent-box config → Usage."
    return "\n\n".join([HEADER, *sections])


def message():
    layout = usage.configured_usage_layout()
    providers = [provider for provider in ("claude", "codex", "mcode", "agy") if layout.provider_enabled(provider)]
    with ThreadPoolExecutor(max_workers=len(usage.PROVIDERS) + 1) as pool:
        scripts = pool.submit(usage._command_blocks, layout, report=None, redraw=False)
        snapshots = list(pool.map(_snapshot, providers))
    for snapshot in snapshots:
        if snapshot["provider"] == "agy":
            snapshot["pools"] = [key for key, _ in _POOLS if layout.enabled(key)]
    try:
        commands = [(segment.label, segment.text) for block in scripts.result().values()
                    for segment in block.members.values()]
    except Exception:
        commands = []
    return render(snapshots, commands, time.time())
