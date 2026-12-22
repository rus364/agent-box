"""Subscription limits in phone-sized rows for Telegram."""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html import escape

from . import notify, usage
from .config_menu import column_prefix, display_width
from .usage_config import GROUP_PREFIX, LABELS

ROW_WIDTH = 28
BAR_CELLS = 8
UNAVAILABLE = "no data"
HEADER = "Limit left · resets in"
_POOLS = {"agy": [], "agy-third-party": ["3p"]}
# Scripts may print the same shape as the built-in providers: 95/98 · 3h29m/5d14h.
_SCRIPT = re.compile(r"(~?)((?:\d{1,3}|[∞—])(?:/(?:\d{1,3}|[∞—]))*) · ((?:[\ddhm]+|—)(?:/(?:[\ddhm]+|—))*)")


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
        return _unlimited(name)
    reset = "" if window.get("unstarted") else usage.compact_time(window["reset_at"] - now)
    return _line(name, int(window["remaining"]), reset)


def _unlimited(name):
    return f"{name:<6}   ∞"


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
        old, values, resets = match.groups()
        values, resets = values.split("/"), resets.split("/")
        if len(values) == len(resets) and all(value in "∞—" or int(value) <= 100 for value in values):
            rows = []
            for index, (value, reset) in enumerate(zip(values, resets)):
                # A missing value still occupies its original window.
                if value != "—":
                    name = ("5h", "week")[index] if len(values) == 2 else f"#{index + 1}"
                    rows.append(_unlimited(old + name) if value == "∞" else
                                _line(old + name, int(value), "" if reset == "—" else reset))
            return rows
    return [text] if text and text != usage.CUSTOM_PLACEHOLDER else []


def _rows(windows, now):
    current = [window for window in windows if usage.current_window(window, now)]
    return [_row(window, now) for window in sorted(current, key=lambda w: (w["seconds"], w["models"]))]


def _wrap(text):
    while text:
        line = column_prefix(text, ROW_WIDTH)
        yield line
        text = text[len(line):]


def _section(title, rows, note=""):
    title = "\n".join(_wrap(title))
    heading = f"<b>{escape(title)}</b>"
    if not rows:
        yield f"{heading}\n{UNAVAILABLE}", len(title) + 1 + len(UNAVAILABLE)
        return
    if note:
        note = (" · " if display_width(title + note) + 3 <= ROW_WIDTH else "\n") + note
    # Telegram counts visible characters. Split before escaping so every part
    # has complete rows, entities and a heading identifying the provider.
    size = len(title) + len(note) + 1
    capacity = notify.TELEGRAM_TEXT_LIMIT - len(HEADER) - 2 - size
    body = "\n".join(line for row in rows for line in _wrap(row))
    while body:
        chunk, body = notify._take_text_chunk(body, capacity)
        chunk = chunk.removesuffix("\n")
        yield f"{heading}{note}\n<code>{escape(chunk)}</code>", size + len(chunk)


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
    return f"{usage.compact_time(now - snapshot['observed_at'])} old"


def render(entries, now):
    """Messages for (label, limits) pairs in display order; a script gives its text, a provider a snapshot."""
    sections = []
    for label, limits in entries:
        if isinstance(limits, str):
            sections.extend(_section(label, _script_rows(limits)))
        else:
            sections.extend(_section(label, _rows(limits["windows"], now), _age(limits, now)))
    if not sections:
        return ["No limits are enabled in agent-box config → Usage."]

    header = f"<i>{HEADER}</i>"
    parts = [header]
    size = len(HEADER)
    for section, length in sections:
        if size + 2 + length > notify.TELEGRAM_TEXT_LIMIT:
            parts.append(header)
            size = len(HEADER)
        parts[-1] += "\n\n" + section
        size += 2 + length
    return parts


def _keys(layout):
    """Every enabled indicator in the configured order, so the answer follows the other usage displays."""
    for row in layout.rows():
        keys = layout.groups[row[len(GROUP_PREFIX):]] if row.startswith(GROUP_PREFIX) else [row]
        yield from (key for key in keys if layout.enabled(key))


def messages():
    layout = usage.configured_usage_layout()
    keys = list(_keys(layout))
    sources = {key: "agy" if key in _POOLS else key for key in keys if key not in layout.commands}
    providers = list(dict.fromkeys(sources.values()))
    with ThreadPoolExecutor(max_workers=len(providers) + 1) as pool:
        scripts = pool.submit(usage._command_blocks, layout, report=None, redraw=False)
        snapshots = dict(zip(providers, pool.map(_snapshot, providers)))
    try:
        blocks = scripts.result()
    except Exception:
        blocks = {}

    entries = []
    for key in keys:
        if key in sources:
            limits = snapshots[sources[key]]
            if key in _POOLS:
                limits = {**limits, "windows": [w for w in limits["windows"] if w["models"] == _POOLS[key]]}
            entries.append((LABELS.get(key, key), limits))
        elif block := blocks.get(key):
            shown = block.members.values() or ([block.placeholder] if block.placeholder else [])
            entries.extend((segment.label, segment.text) for segment in shown)
        else:
            entries.append((layout.commands[key]["name"], ""))
    return render(entries, time.time())
