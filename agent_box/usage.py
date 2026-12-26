"""Subscription usage reporting for the current account."""
from __future__ import annotations

import hashlib
import json
import http.client
import math
import os
import re
import selectors
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import Future
from datetime import datetime
from functools import partial
from pathlib import Path
from threading import Thread
from typing import Any

from .atomicio import atomic_write_json, read_json
from .errors import AgentBoxError, FILE_RACE_DELAYS, SharedFileConflict, retried
from .paths import CLAUDE_HOME, CODEX_HOME, XDG_CACHE_HOME, env_path
from . import agy, mcode_account, paths, usage_auth, usage_display, usage_process
from .usage_display import COLOR_OFF as COLOR_OFF, colorize as colorize
from .usage_config import COLORS, GROUP_PREFIX, OUTPUT_MULTIPLE, POOLS, Layout
from .usage_display import Block, Segment

PROVIDERS = ("codex", "claude", "mcode", "agy")

PLACEHOLDER_USAGE = "—/— · —/—"
#: Where Claude usage is cached, whether it arrived over OAuth or in a
#: status-line payload. Both writers and the reader share this one path.
CLAUDE_USAGE_CACHE = XDG_CACHE_HOME / "claude-code/rate-limits.json"
STATUSLINE_SEPARATOR = usage_display.SEPARATOR
CONTEXT_COLOR = usage_display.ansi_color(usage_display.CONTEXT)
PROVIDER_COLORS = {provider: usage_display.ansi_color(color)
                   for provider, color in usage_display.PROVIDERS.items()}
CLAUDE_COLOR = PROVIDER_COLORS["claude"]
CODEX_COLOR = PROVIDER_COLORS["codex"]
MCODE_COLOR = PROVIDER_COLORS["mcode"]
CUSTOM_COLOR = usage_display.ansi_color(next(iter(usage_display.CUSTOM.values())))
CUSTOM_PLACEHOLDER = "—"
CUSTOM_TIMEOUT_SECONDS = 5
CUSTOM_CACHE_TTL = 60
CUSTOM_MAX_WIDTH = 40
#: Redraws keep an old observation until its window resets, because usage left
#: can only be lower than shown. It is marked once a reader could be misled.
STALE_MARK = "~"
STALE_MARK_SECONDS = 600
#: Script text carries no reset time that could end its validity earlier.
STALE_SCRIPT_SECONDS = 3600
#: Each Antigravity refresh starts its CLI, unlike the plain requests of other providers.
AGY_BACKGROUND_SECONDS = 300
CUSTOM_MAX_BYTES = 8192
CUSTOM_MAX_SEGMENTS = len(usage_display.CUSTOM)
_CUSTOM_CACHE_MISS = object()
CUSTOM_HEADER = "agent-box-usage-v1"
CUSTOM_MINIMAX_ID = "minimax"
_CUSTOM_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_CLAUDE_MODEL_WINDOW = re.compile(r"seven_day_[a-zA-Z0-9_-]{1,64}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Bearer tokens and refresh bodies must stay at the selected endpoint.
        return None


def open_http(url: str, *, headers: dict[str, str] | None = None, data: bytes | None = None, timeout: float = 15):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    return urllib.request.build_opener(NoRedirect).open(request, timeout=timeout)


def http_json(url: str, *, headers: dict[str, str] | None = None, data: bytes | None = None, timeout: float = 15) -> Any:
    with open_http(url, headers=headers, data=data, timeout=timeout) as response:
        return json.load(response)


def refresh_request(url, body):
    try:
        return http_json(url, headers={"Content-Type": "application/json", "User-Agent": "claude-cli (external, cli)"},
                         data=json.dumps(body).encode(), timeout=5)
    except urllib.error.HTTPError as exc:
        raise AgentBoxError(f"Claude token refresh failed: HTTP {exc.code}; sign in with Claude if authorization was rejected") from None
    except (OSError, http.client.HTTPException):
        raise AgentBoxError("Claude token refresh failed: network error") from None
    except ValueError:
        raise AgentBoxError("Claude token refresh returned an invalid response") from None


def compact_time(seconds: float) -> str:
    s = max(0, int(seconds))
    if s >= 86400:
        return f"{s // 86400}d{(s % 86400) // 3600}h"
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60}m"
    return f"{s // 60}m"


def format_codex_usage(data: Any) -> str:
    rate = data.get("rate_limit", {}) if isinstance(data, dict) else {}
    windows = [w for w in (rate.get("primary_window"), rate.get("secondary_window")) if isinstance(w, dict)]
    short = next((w for w in windows if w.get("limit_window_seconds") is not None and float(w["limit_window_seconds"]) <= 86400), None)
    week = next((w for w in windows if w.get("limit_window_seconds") is not None and float(w["limit_window_seconds"]) > 86400), None)
    if short is None and week is None:
        raise AgentBoxError("response carried no recognizable rate-limit windows")

    def remaining(w: Any) -> str:
        return "—" if not isinstance(w, dict) or w.get("used_percent") is None else str(int(100 - float(w["used_percent"])))

    def reset(w: Any) -> str:
        return "—" if not isinstance(w, dict) or w.get("reset_after_seconds") is None else compact_time(float(w["reset_after_seconds"]))

    return f"{remaining(short)}/{remaining(week)} · {reset(short)}/{reset(week)}"


def parse_epoch(value: Any) -> float | None:
    if finite(value):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        return datetime.fromisoformat(text).timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def normalize_claude_usage(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"rate_limits": {}}
    if isinstance(data.get("rate_limits"), dict):
        return {"rate_limits": data["rate_limits"]}

    def window(w: Any) -> dict[str, Any] | None:
        if not isinstance(w, dict):
            return None
        return {"used_percentage": w.get("used_percentage", w.get("utilization")), "resets_at": parse_epoch(w.get("resets_at"))}

    return {"rate_limits": {name: window(value) for name, value in data.items()
                            if name == "five_hour" or name.startswith("seven_day")}}


def format_claude_usage(data: Any, now: float | None = None) -> str:
    now = time.time() if now is None else now
    rate = normalize_claude_usage(data).get("rate_limits", {})

    def fmt(w: Any) -> tuple[str, str]:
        if not isinstance(w, dict):
            return "—", "—"
        used = w.get("used_percentage", w.get("utilization"))
        reset_at = parse_epoch(w.get("resets_at"))
        if used is None or reset_at is None or reset_at <= now:
            return "—", "—"
        return str(int(100 - float(used))), compact_time(reset_at - now)

    a, ar = fmt(rate.get("five_hour"))
    b, br = fmt(rate.get("seven_day"))
    return f"{a}/{b} · {ar}/{br}"


def compact_tokens(count: float) -> str:
    n = max(0, int(count))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{round(n / 1_000)}k"
    return str(n)


def finite(value: Any) -> bool:
    """A usable payload number. ``json.loads`` accepts ``Infinity`` and ``1e400``,
    which ``int()`` and ``time.localtime`` then refuse by raising."""
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def format_line_counts(added: int, removed: int) -> str:
    return f"+{added}/−{removed}"


def format_context_window(data: Any, now: float | None = None) -> str:
    """Session context, prompt cache and edits, from a Claude status-line payload.

    Claude Code computes all of it itself and ships it in the status-line JSON
    (``context_window``, ``prompt_cache``, ``cost``), so agent-box neither
    reads the transcript nor asks the API for it -- and, because a status line
    is a plain shell command whose output only reaches the terminal, none of it
    costs session context. Cumulative session in/out tokens are left out on
    purpose: only the transcript has them, and cache reads dominate the sum.

    Each part is dropped on its own when its fields are missing or unusable,
    so the segment is empty before the first assistant message of a session.
    """
    if not isinstance(data, dict):
        return ""
    return " · ".join(part for part in (
        context_usage(data.get("context_window")),
        prompt_cache_state(data.get("prompt_cache"), time.time() if now is None else now),
        session_line_counts(data.get("cost")),
    ) if part)


def prompt_cache_state(cache: Any, now: float) -> str:
    """When the cached prefix goes cold, or what rebuilding it will cost.

    The expiry is a clock time, not a countdown: Claude Code redraws the status
    line only on session events, so a countdown would freeze while the session
    idles -- exactly when whether the cache is still warm matters.
    """
    if not isinstance(cache, dict) or cache.get("caching_observed") is not True:
        return ""
    warm = cache.get("warm")
    expires = cache.get("expires_at")
    if warm is True:
        if not finite(expires):
            return ""
        if expires > now:
            try:
                return f"cache →{time.strftime('%H:%M', time.localtime(expires))}"
            except (OverflowError, OSError, ValueError):
                return ""
    elif warm is not False:
        return ""
    rebuild = cache.get("recache_tokens_if_cold")
    if finite(rebuild) and rebuild > 0:
        return f"cache cold · {compact_tokens(rebuild)}"
    return "cache cold"


def session_line_counts(cost: Any) -> str:
    """Lines Claude Code changed this session; it does not reset on commit."""
    if not isinstance(cost, dict):
        return ""
    counts = [
        value if isinstance(value, int) and value > 0 else 0
        for value in (cost.get("total_lines_added"), cost.get("total_lines_removed"))
    ]
    return format_line_counts(*counts) if any(counts) else ""


def context_usage(window: Any) -> str:
    if not isinstance(window, dict):
        return ""
    used = window.get("used_percentage")
    total = window.get("context_window_size")
    tokens = window.get("total_input_tokens")
    if not (finite(used) and finite(total) and finite(tokens)) or total <= 0:
        return ""
    return f"ctx {int(used)}% · {compact_tokens(tokens)}/{compact_tokens(total)}"


def join_segments(*segments: str) -> str:
    """Join the non-empty status-line segments agent-box has to show."""
    return STATUSLINE_SEPARATOR.join(segment for segment in segments if segment)


def configured_usage_layout():
    from .config import effective_config

    try:
        return Layout(effective_config(include_project=False).usage)
    except AgentBoxError:
        # A broken snapshot must not turn opted-out network requests back on.
        return Layout({})


def _read_together(reads, *, foreground=0):
    """Leave Ctrl-C free to unwind Claude's credential locks and exit during other reads."""
    if len(reads) < 2:
        return [read() for read in reads]
    results = [Future() for _ in reads]

    def run(read, result):
        try:
            result.set_result(read())
        except BaseException as exc:
            result.set_exception(exc)

    # ThreadPoolExecutor joins even at interpreter shutdown, including stalled HTTP requests.
    for index, read in enumerate(reads):
        if index != foreground:
            Thread(target=run, args=(read, results[index]), daemon=True).start()
    results[foreground].set_result(reads[foreground]())
    return [result.result() for result in results]


def _read_sources(reads, report, *, concurrently):
    """Each read's result; their diagnostics follow in display order, not in order of arrival."""
    messages = [[] for _ in reads]

    calls = [partial(read, found.append if report is not None else None) for read, found in zip(reads, messages)]
    results = _read_together(calls) if concurrently else [call() for call in calls]
    for found in messages:
        for message in found:
            report(message)
    return results


def usage_snapshots(providers, **options):
    """Each provider's snapshot in the given order, read at the same time."""
    providers = tuple(providers)
    reads = [partial(usage_snapshot, provider, **options) for provider in providers]
    return _read_together(reads, foreground=providers.index("claude") if "claude" in providers else 0)


def collect_usage_blocks(payload=None, *, report=None):
    """Apply one layout to explicit reads and cache-only redraws."""
    layout = configured_usage_layout()

    def subscription(provider, collect, report):
        options = {"report": report} if report is not None else {}
        try:
            if payload is None:
                text = collect(**options)
            else:
                text = claude_usage_from_payload(payload) if provider == "claude" else ""
                text = text or format_snapshot(_statusline_snapshot(provider))
        except Exception:
            if report is not None:
                report(f"{provider}: Cannot read subscription usage. Check agent-box usage {provider} --json.")
            text = PLACEHOLDER_USAGE
        return {provider: Segment(text, layout.color(provider))}

    def antigravity(report):
        try:
            observed = _agy_display(payload, allow_refresh=payload is None, report=report)
        except Exception:
            if report is not None:
                report("agy: Cannot read subscription usage. Check agent-box usage agy --json.")
            observed = {}
        return {key: Segment(observed[key].text if observed.get(key) else PLACEHOLDER_USAGE,
                             layout.color(key), POOLS[key]) for key in pools}

    # Claude goes first so its refresh runs on the calling thread.
    reads = [partial(subscription, provider, collect) for provider, collect in (
        ("claude", claude_usage), ("codex", codex_usage), ("mcode", mcode_usage),
    ) if layout.enabled(provider)]
    pools = [key for key in POOLS if layout.enabled(key)]
    if pools:
        reads.append(antigravity)
    reads.append(lambda report: _command_blocks(layout, report=report, redraw=payload is not None))
    # A redraw only reads caches; an explicit command waits on a separate service for each source.
    *found, commands = _read_sources(reads, report, concurrently=payload is None)
    values = {key: segment for group in found for key, segment in group.items()}
    values.update({key: block.members[key] for key, block in commands.items() if not block.rotates})
    blocks = []
    for key in layout.rows():
        if key.startswith(GROUP_PREFIX):
            slots = tuple(layout.groups[key[len(GROUP_PREFIX):]])
            blocks.append(Block(key, {m: values[m] for m in slots if m in values}, rotates=True, slots=slots))
        elif key in commands:
            blocks.append(commands[key])
        elif key in values:
            blocks.append(Block(key, {key: values[key]}))
        elif layout.multiple(key):
            blocks.append(Block(key, {}, rotates=True))
    return blocks


def _command_source(layout, key):
    command = layout.commands[key]["command"]
    multiple = layout.multiple(key)
    identity = f"{key}\0{OUTPUT_MULTIPLE}" if multiple else key
    return paths.named_usage_cache(key), command, _command_key(f"{identity}\0{command}"), multiple


def _command_blocks(layout, *, report, redraw):
    def named(key):
        cache, command, fingerprint, multiple = _command_source(layout, key)
        if redraw:
            value, _ = _cached_command_usage(cache, fingerprint, structured=multiple)
            if value is _CUSTOM_CACHE_MISS:
                from . import usage_refresh

                usage_refresh.start(key, cache)
                value = None
            busy = False
        else:
            value, busy = _command_usage(cache, command, fingerprint, structured=multiple)
        label = layout.commands[key]["name"]
        placeholder = Segment(CUSTOM_PLACEHOLDER, layout.color(key), label)
        diagnostic = None
        if report is not None and not value:
            reason = "refresh is busy" if busy else "check exit status, output and the five-second timeout"
            diagnostic = f"{label}: Usage unavailable ({reason})."
        value = value or _retained_command_usage(cache, fingerprint, structured=multiple)
        if multiple:
            members = {f"{fingerprint}:{item['id']}":
                       Segment(item["text"], usage_display.CUSTOM[item["color"]], item["id"])
                       for item in value or [] if not (layout.enabled("mcode") and item["id"] == CUSTOM_MINIMAX_ID)}
            return Block(key, members, rotates=True, placeholder=None if value else placeholder), diagnostic
        segment = Segment(value, layout.color(key), label) if value else placeholder
        return Block(key, {key: segment}), diagnostic

    selected = [key for key in sorted(layout.commands) if layout.enabled(key)]
    results = ([named(key) for key in selected] if redraw else
               _read_together([partial(named, key) for key in selected]))
    if report is not None:
        for _, diagnostic in results:
            if diagnostic:
                report(diagnostic)
    return {block.key: block for block, _ in results}


def usage_segments(payload=None):
    return [usage_display.render_segment(segment) for block in collect_usage_blocks(payload)
            for segment in (block.members.values() or ([block.placeholder] if block.placeholder else []))]


def _command_key(command):
    return hashlib.sha256(command.encode(errors="surrogatepass")).hexdigest()


def _command_usage(cache, command, key, *, structured):
    value, _ = _cached_command_usage(cache, key, structured=structured)
    if value is not _CUSTOM_CACHE_MISS:
        return value, False
    try:
        return _refresh_command_usage(cache, command, key, structured=structured), False
    except TimeoutError:
        value, _ = _cached_command_usage(cache, key, structured=structured)
        return (None, True) if value is _CUSTOM_CACHE_MISS else (value, False)
    except (OSError, AgentBoxError):
        return _command_values(command, {}, structured)[0], False


def _read_command_cache(cache, key):
    """The private record of this exact command and its write time, or an empty record."""
    try:
        with open(cache, encoding="utf-8",
                  opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and info.st_nlink == 1):
                cached = json.loads(stream.read(CUSTOM_MAX_BYTES * 4))
                if isinstance(cached, dict) and cached.get("command") == key:
                    return cached, info.st_mtime
    except (OSError, ValueError, RecursionError):
        pass
    return {}, 0


def _checked_command_values(value, structured):
    return _structured_values(value, {})[0] if structured else _command_text(value) or None


def _cached_command_usage(cache, key, *, keep_colors=False, structured=True):
    cached, written = _read_command_cache(cache, key)
    if "values" in cached and time.time() - written < CUSTOM_CACHE_TTL:
        if cached["values"] is None:
            return None, {}
        if value := _checked_command_values(cached["values"], structured):
            return value, {}
    return _CUSTOM_CACHE_MISS, _cached_command_colors(cached.get("colors")) if keep_colors else {}


def _last_command_values(cache, key):
    """The last successful output and when it was observed, across later failures."""
    cached, written = _read_command_cache(cache, key)
    if cached.get("values") is not None:
        return cached["values"], written
    observed = cached.get("last_observed_at")
    return (cached.get("last_values"), observed) if finite(observed) else (None, 0)


def _retained_command_usage(cache, key, *, structured):
    values, observed = _last_command_values(cache, key)
    age = time.time() - observed
    value = _checked_command_values(values, structured) if age < STALE_SCRIPT_SECONDS else None
    if not value or age < STALE_MARK_SECONDS:
        return value
    if structured:
        return [{**row, "text": STALE_MARK + row["text"]} for row in value]
    return STALE_MARK + value


def _cached_command_colors(hints):
    colors = {}
    if isinstance(hints, dict):
        for key, color in hints.items():
            if (_CUSTOM_ID.fullmatch(key) and isinstance(color, str)
                    and color in usage_display.CUSTOM and color not in colors.values()):
                colors[key] = color
    return colors


def _command_values(command, colors, structured):
    if structured:
        return _structured_values(run_usage_command(command), colors)
    return _command_text(run_usage_command(command, structured=False)) or None, {}


def _refresh_command_usage(cache, command, key, *, structured):
    from .runtime import host_coordination_lock

    cache.parent.mkdir(parents=True, exist_ok=True)
    # Cache publication replaces the data inode, so refreshes share a separate lock.
    lock = cache.with_name(f".{cache.name}.locks") / "refresh"
    with host_coordination_lock(lock, timeout=CUSTOM_TIMEOUT_SECONDS + 1):
        value, colors = _cached_command_usage(cache, key, keep_colors=structured, structured=structured)
        if value is _CUSTOM_CACHE_MISS:
            value, colors = _command_values(command, colors, structured)
            record = {"command": key, "values": value, "colors": colors}
            if value is None:
                # The failure stays cached for its cooldown, but redraws can still show the last output.
                record["last_values"], record["last_observed_at"] = _last_command_values(cache, key)
            try:
                atomic_write_json(cache, record, 0o600)
            except OSError:
                pass
        return value


def _command_text(value):
    if not isinstance(value, str):
        return ""
    text = "".join(character for character in value if character.isprintable()).strip()
    return text if len(text) <= CUSTOM_MAX_WIDTH else text[:CUSTOM_MAX_WIDTH - 1] + "…"


def _structured_values(value, colors):
    if not isinstance(value, list):
        return None, colors
    values, assignments, reserved = [], {}, set()
    palette = usage_display.CUSTOM
    for row in value:
        if not isinstance(row, dict):
            continue
        key = row.get("id")
        text = _command_text(row.get("text"))
        if not isinstance(key, str) or not _CUSTOM_ID.fullmatch(key) or key in assignments or not text:
            continue
        color = row.get("color")
        if isinstance(color, str) and color in palette and color not in reserved:
            reserved.add(color)
        else:
            color = None
        values.append({"id": key, "text": text})
        assignments[key] = color
        if len(values) == CUSTOM_MAX_SEGMENTS:
            break

    if not values:
        return None, colors

    # Give live IDs first claim on cache slots, then carry missing IDs if they fit.
    for key in colors:
        if len(assignments) == CUSTOM_MAX_SEGMENTS:
            break
        assignments.setdefault(key, None)

    # Explicit requests already hold their colors. Reuse the remaining hints
    # before picking colors for new IDs or IDs displaced by a request.
    for key, requested in assignments.items():
        color = colors.get(key)
        if requested is None and color is not None and color not in reserved:
            assignments[key] = color
            reserved.add(color)
    unused = (color for color in palette if color not in reserved)
    for key, color in assignments.items():
        if color is None:
            assignments[key] = next(unused)
    for row in values:
        row["color"] = assignments[row["id"]]
    return values, assignments


def run_usage_command(command, *, structured=True):
    """Bound stdout and elapsed time even if a child inherits the shell's pipe."""
    try:
        with (usage_process.child(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True) as process,
              selectors.DefaultSelector() as selector):
            deadline = time.monotonic() + CUSTOM_TIMEOUT_SECONDS
            output = bytearray()
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.select(max(0, deadline - time.monotonic())):
                chunk = os.read(process.stdout.fileno(), CUSTOM_MAX_BYTES + 1 - len(output))
                if not chunk:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                    break
                output.extend(chunk)
                if len(output) > CUSTOM_MAX_BYTES or time.monotonic() >= deadline:
                    raise ValueError
            else:
                raise ValueError
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if process.returncode:
        return None
    # Keep splitlines' delimiters for the first line and pass the JSON through unchanged.
    line, *body = re.split(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]",
                           output.decode(errors="replace").lstrip(), maxsplit=1)
    if structured:
        if line.strip() != CUSTOM_HEADER:
            return None
        try:
            records = json.loads(body[0] if body else "")
            return records if isinstance(records, list) else None
        except (ValueError, RecursionError):
            return None
    return line


def parse_payload(payload: str) -> dict[str, Any]:
    try:
        obj = json.loads(payload)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _display_snapshot(provider, report, **options):
    snapshot = usage_snapshot(provider, **options)
    if report is not None and snapshot.get("error"):
        report(snapshot["error"])
    return snapshot


def mcode_usage(*, allow_refresh=True, report=None) -> str:
    return format_snapshot(_display_snapshot("mcode", report, allow_refresh=allow_refresh))


def codex_usage(*, report=None) -> str:
    return format_snapshot(_display_snapshot("codex", report))


def _current_claude_rates(rates, now):
    current = {}
    for name, window in rates.items():
        supported = name in ("five_hour", "seven_day") or _CLAUDE_MODEL_WINDOW.fullmatch(name)
        if not supported or not isinstance(window, dict):
            continue
        used = window.get("used_percentage", window.get("utilization"))
        reset = parse_epoch(window.get("resets_at"))
        if finite(used) and reset is not None and reset > now:
            current[name] = {"used_percentage": used, "resets_at": reset}
    return current


def claude_usage_from_payload(obj: dict[str, Any]) -> str:
    """Publish current native windows and format any general limits for the redraw."""
    rates = obj.get("rate_limits")
    if not isinstance(rates, dict):
        return ""
    now = time.time()
    current = _current_claude_rates(rates, now)
    if not current:
        return ""

    from . import usage_refresh

    normalized = {"rate_limits": current}
    cached, observed = _read_usage_cache(CLAUDE_USAGE_CACHE, bounded=True)
    try:
        publish_age = min(30, _usage_cache_ttl("claude"))
    except ValueError:
        publish_age = 30
    if cached != normalized or now - observed >= publish_age:
        usage_refresh.start("claude-payload", CLAUDE_USAGE_CACHE,
                            payload={"data": normalized, "observed_at": now})
    if "five_hour" not in current and "seven_day" not in current:
        return ""
    return format_claude_usage(normalized, now)


def claude_usage(*, allow_refresh=True, report=None) -> str:
    return format_snapshot(_display_snapshot("claude", report, allow_refresh=allow_refresh))


def _agy_remaining_percent(fraction):
    percent = fraction * 100
    whole = round(percent)
    boundary = whole / 100
    # Compare in the source scale so the multiply cannot move a quota across a whole percent.
    if fraction == boundary:
        return whole
    if percent == whole:
        return math.nextafter(percent, math.inf if fraction > boundary else 0)
    return percent


def _agy_quota_observations(data, observed_at):
    """Keep source fractions for the cache and normalize relative reset times once."""
    if not isinstance(data, dict):
        return
    candidates = []
    if isinstance(quota := data.get("quota"), dict):
        candidates = [(key, "", bucket) for key, bucket in quota.items()]
    else:
        command = data.get("command")
        response = command.get("data") if isinstance(command, dict) else None
        groups = response.get("groups") if isinstance(response, dict) else None
        for group in groups if isinstance(groups, list) else ():
            if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
                continue
            candidates.extend((bucket.get("id"), group.get("name"), bucket) for bucket in group["buckets"]
                              if isinstance(bucket, dict))
    for name, group, bucket in candidates:
        if not isinstance(name, str) or not isinstance(bucket, dict):
            continue
        label = bucket.get("window") or name.rsplit("-", 1)[-1]
        if label not in ("5h", "weekly"):
            continue
        fraction = bucket.get("remaining_fraction")
        if not finite(fraction):
            continue
        fraction = max(0, min(1, fraction))
        if name.startswith("3p-") or group == "Claude and GPT models":
            models = ["3p"]
        elif name.startswith("gemini-") or group == "Gemini Models":
            models = []
        else:
            continue
        reset_time = bucket.get("reset_time")
        reset_seconds = bucket.get("reset_in_seconds")
        has_relative_reset = finite(reset_seconds)
        unstarted = (fraction >= 1 and reset_time in (None, "")
                     and not (has_relative_reset and reset_seconds > 0))
        reset = parse_epoch(reset_time)
        if reset is None and not unstarted and has_relative_reset:
            reset = observed_at + reset_seconds
        if reset is None and not unstarted:
            continue
        window = {"seconds": 18000 if label == "5h" else 604800,
                  "remaining": _agy_remaining_percent(fraction), "reset_at": reset, "models": models}
        if unstarted:
            window["unstarted"] = True
        yield fraction, window


def agy_usage_windows(data, observed_at):
    return [window for _, window in _agy_quota_observations(data, observed_at)]


def agy_model_windows(windows, model):
    # An empty models list represents the Gemini pool for agy, rather than a shared window.
    if model.startswith("gemini-"):
        return [window for window in windows if window.get("models") == []]
    if model.startswith(("claude-", "gpt-")):
        return [window for window in windows if window.get("models") == ["3p"]]
    return []


def _agy_file_identity():
    root = paths.CONTAINER_AGY_ROOT
    if root.is_symlink() or paths.agy_settings_path(root).parent.is_symlink():
        return None
    tokens = agy.oauth_file_fingerprints(root)
    if not tokens:
        return None
    # The persistent cache can be shared by boxes with separate profile mounts.
    info = root.stat()
    return hashlib.sha256(repr((info.st_dev, info.st_ino, tokens)).encode()).hexdigest()


def _agy_native_cache():
    """Quota of a login kept in the system credential store, which leaves no token file to key by.

    A redraw cannot afford to ask Antigravity who is signed in, so it shows the
    account the last refresh recorded. The next background refresh replaces it.
    """
    root = paths.CONTAINER_AGY_ROOT
    info = root.stat() if root.exists() else None
    name = hashlib.sha256(repr((info and (info.st_dev, info.st_ino), "native")).encode()).hexdigest()
    return paths.AGY_USAGE_CACHE_DIR / f"{name}.json"


def _cache_agy_usage(cache, observations, observed, account=None):
    quota = {}
    for fraction, window in observations:
        pool = "3p" if window["models"] else "gemini"
        label = "weekly" if window["seconds"] > 86400 else "5h"
        quota[f"{pool}-{label}"] = {"remaining_fraction": fraction,
                                    "reset_time": window["reset_at"]}
    try:
        atomic_write_json(cache, {"quota": quota, "observed_at": observed,
                                  **({"account": account} if account else {})}, 0o600)
    except OSError:
        pass


def _agy_payload_windows(obj):
    # A running pane can still report its original account after a profile login changes.
    return agy_usage_windows(obj, time.time()) if isinstance(obj.get("quota"), dict) else []


def _agy_display(payload, *, allow_refresh=True, report=None):
    windows = _agy_payload_windows(payload) if payload is not None else []
    if not windows:
        snapshot = (_statusline_snapshot("agy") if payload is not None else
                    _display_snapshot("agy", report, allow_refresh=allow_refresh))
        return _agy_segments(snapshot["windows"], time.time(), observed=snapshot.get("observed_at"))
    return _agy_segments(windows, time.time())


def _usage_read(operation, cache_only):
    """Redraws never wait for a save. An account change during renewal must stay visible."""
    return retried(operation, SharedFileConflict, delays=() if cache_only else FILE_RACE_DELAYS,
                   lasting=mcode_account.RenewalConflict)


def _agy_snapshot(no_cache, allow_refresh, *, cache_only=False, lookups=2):
    from .runtime import (
        PROVIDER_API_KEY_ENV, provider_transport_environment, runtime_config_base,
        strip_unforwarded_agy_credentials,
    )

    cached_windows, observed = [], 0
    identity = account = status = None
    try:
        bundled = agy.in_managed_workspace()
        config = runtime_config_base()
        if bundled and not (getattr(config, "_agy_state_mounted", False) and agy.state_mounted()):
            raise AgentBoxError(agy.STATE_UNAVAILABLE)
        env = dict(os.environ)
        if _usage_read(agy.native_model_provider, cache_only) == "gemini":
            if not agy.native_api_key(config, env, bundled=bundled):
                raise AgentBoxError(agy.API_KEY_REQUIRED)
            raise AgentBoxError("API-key billing has no Antigravity subscription quota")
        identity = _usage_read(_agy_file_identity, cache_only)
        cache = paths.AGY_USAGE_CACHE_DIR / f"{identity}.json" if identity else _agy_native_cache()
        try:
            saved = _read_usage_cache(cache, bounded=True)[0] if cache_only else read_json(cache)
            if isinstance(saved, dict) and finite(saved.get("observed_at")):
                observed = saved["observed_at"]
                cached_windows = agy_usage_windows(saved, observed)
                account = saved.get("account")
        except (OSError, ValueError, RecursionError):
            pass
        now = time.time()
        ttl = int(os.environ.get("AGY_USAGE_CACHE_TTL", "60"))
        complete = bool(cached_windows) and all(current_window(window, now) for window in cached_windows)
        # Without a token file only a redraw may trust the cache; other callers verify the account first.
        if (not no_cache and complete and 0 <= now - observed < ttl and (identity or cache_only)
                and identity == _usage_read(_agy_file_identity, cache_only)):
            return {"provider": "agy", "fresh": True, "source": "cache", "observed_at": observed,
                    "windows": cached_windows}
        if cache_only:
            result = {"provider": "agy", "observed_at": observed,
                      "windows": [window for window in cached_windows if current_window(window, now)]}
            if not complete or not 0 <= now - observed < max(ttl, AGY_BACKGROUND_SECONDS):
                result["refresh_cache"] = str(cache.absolute())
            return result
        if not allow_refresh:
            cached_windows = []
            raise AgentBoxError("No fresh cached Antigravity usage")
        executable = agy.executable(bundled=bundled)
        if not executable:
            raise AgentBoxError("'agy' not found on PATH")
        if bundled:
            agy.check_local_image_mounts()
            strip_unforwarded_agy_credentials(config, env)
        assignments = config.box.env.overlay(environ=env).set
        env = agy.native_probe_environment(provider_transport_environment(config, env))
        env.update({name: assignments[name] for name in PROVIDER_API_KEY_ENV if name in assignments})

        # A failed check says nothing about the account, so the saved quota stays for redraws.
        login_check_failed = "Cannot check the Antigravity login. Retry the command"

        def discard_cached_quota():
            nonlocal cached_windows
            cached_windows = []
            cache.unlink(missing_ok=True)  # Redraws trust this file without asking Antigravity.

        check_login = partial(agy.oauth_status_fingerprint, executable, env, run=usage_process.run)
        status = check_login() if identity is None else None
        if status == agy.UNKNOWN_LOGIN:
            raise AgentBoxError(login_check_failed)
        if identity is None and account != status:
            discard_cached_quota()
        if identity is None and status is None:
            raise AgentBoxError("Sign in with agy login to check subscription quota")
        result = usage_process.run([executable, "usage", "--json"], input="", env=env,
                                   text=True, capture_output=True, timeout=10)
        if result.returncode:
            if "sign in" in result.stderr.lower():
                discard_cached_quota()
                raise AgentBoxError("Sign in with agy login to check subscription quota")
            raise AgentBoxError("Antigravity usage command failed")
        after = check_login() if status is not None else None
        if after == agy.UNKNOWN_LOGIN:
            raise AgentBoxError(login_check_failed)
        if identity != _usage_read(_agy_file_identity, cache_only) or after != status:
            discard_cached_quota()
            # Its quota belongs to neither account: ask again for the one signed in now.
            if lookups > 1:
                return _agy_snapshot(True, allow_refresh, lookups=lookups - 1)
            raise AgentBoxError("Antigravity login changed during usage lookup")
        data = json.loads(result.stdout)
        now = time.time()
        observations = list(_agy_quota_observations(data, now))
        if not observations:
            raise AgentBoxError("No recognizable Antigravity usage windows")
        _cache_agy_usage(cache, observations, now, account=status)
        windows = [window for _, window in observations]
        return {"provider": "agy", "fresh": True, "source": "live", "observed_at": now, "windows": windows}
    except subprocess.TimeoutExpired as exc:
        error = (f"Antigravity usage timed out after {exc.timeout} seconds. "
                 "Check connectivity and run agy usage --json directly.")
    except (AgentBoxError, OSError, ValueError, RecursionError) as exc:
        error = str(exc) if isinstance(exc, AgentBoxError) else "Cannot read Antigravity usage"

    if cached_windows:
        try:
            if (identity is None and not status) or identity != _usage_read(_agy_file_identity, cache_only):
                cached_windows = []
        except (AgentBoxError, OSError, ValueError):
            cached_windows = []
    return {"provider": "agy", "fresh": False, "source": "cache" if cached_windows else "unavailable",
            "observed_at": observed if cached_windows else 0, "windows": cached_windows, "error": f"agy: {error}"}


def agy_usage(*, allow_refresh=True, report=None):
    return format_snapshot(_display_snapshot("agy", report, allow_refresh=allow_refresh))


def usage_windows(provider, data, observed_at):
    """Normalize budget windows without discarding model-specific restrictions."""
    windows = []
    if not isinstance(data, dict):
        return windows
    if provider == "agy":
        return agy_usage_windows(data, observed_at)
    if provider == "mcode":
        return mcode_account.windows(mcode_account.quota(data))
    if provider == "codex":
        rates = data.get("rate_limit") or {}
        if not isinstance(rates, dict):
            return windows
        candidates = [(w, []) for w in (rates.get("primary_window"), rates.get("secondary_window"))]
        for raw, models in candidates:
            if not isinstance(raw, dict):
                continue
            used = raw.get("used_percent")
            duration = raw.get("limit_window_seconds")
            reset = raw.get("reset_at")
            if reset is None and finite(raw.get("reset_after_seconds")):
                reset = observed_at + raw["reset_after_seconds"]
            if all(map(finite, (used, duration, reset))):
                windows.append({"seconds": duration, "remaining": max(0, min(100, 100 - used)),
                                "reset_at": reset, "models": models})
    elif provider == "claude":
        rates = data.get("rate_limits", data)
        if not isinstance(rates, dict):
            return windows
        for name, raw in rates.items():
            if not isinstance(raw, dict) or not (name == "five_hour" or name.startswith("seven_day")):
                continue
            used = raw.get("used_percentage", raw.get("utilization"))
            reset = parse_epoch(raw.get("resets_at"))
            if not all(map(finite, (used, reset))):
                continue
            models = [name[len("seven_day_"):]] if name.startswith("seven_day_") else []
            windows.append({"seconds": 18000 if name == "five_hour" else 604800,
                            "remaining": max(0, min(100, 100 - used)), "reset_at": reset, "models": models})
    return windows


def current_window(window, now):
    return bool(window.get("unlimited") or window.get("unstarted") or window["reset_at"] > now)


def _usage_cache_ttl(provider):
    return int(os.environ.get(f"{provider.upper()}_USAGE_CACHE_TTL", "60"))


def _read_usage_cache(cache, *, bounded=False):
    try:
        if bounded:
            # A malformed cache must not turn the callback into a pipe reader.
            with open(cache, encoding="utf-8",
                      opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK)) as stream:
                info = os.fstat(stream.fileno())
                if stat.S_ISREG(info.st_mode):
                    content = stream.read(256 * 1024 + 1)
                    if len(content) <= 256 * 1024:
                        return json.loads(content), info.st_mtime
            return {}, 0
        with cache.open(encoding="utf-8") as stream:
            return json.load(stream), os.fstat(stream.fileno()).st_mtime
    except (OSError, ValueError, RecursionError):
        return {}, 0


def _write_background_usage_cache(cache, data, started):
    def check_current():
        # A writer may have published while this write waited on the directory lock.
        _, observed = _read_usage_cache(cache, bounded=True)
        if observed >= started:
            raise OSError("A newer usage observation is already cached")

    try:
        atomic_write_json(cache, data, 0o600, before_replace=check_current)
    except OSError:
        return False
    return True


def _statusline_snapshot(provider):
    from . import usage_refresh
    from .external_launch import BASELINE_ENV, builtin_environment

    if os.environ.get(BASELINE_ENV):
        environment = builtin_environment(os.environ)
        snapshot = _builtin_snapshot(environment, provider, False, False, cache_only=True)
    else:
        environment = None
        snapshot = usage_snapshot(provider, allow_refresh=False, _cache_only=True)
    if "refresh_cache" in snapshot:
        usage_refresh.start(provider, Path(snapshot["refresh_cache"]), environment=environment)
    return snapshot


def _builtin_snapshot(environment, provider, no_cache, allow_refresh, *, transport_ready=False,
                      cache_only=False, background=False):
    import agent_box
    # worker_runtime pins the package before an editable checkout can change.
    launcher = Path(agent_box.__path__[0]) / paths.HOST_LAUNCHER.name
    # urllib, TLS, OAuth renewal and import-time paths all read the process
    # environment. Keep the coordinator's endpoint settings out of those reads.
    request = dict(provider=provider, no_cache=no_cache, allow_refresh=allow_refresh)
    if transport_ready:
        request["_transport_ready"] = True
    if cache_only:
        request["_cache_only"] = True
    if background:
        request["_background"] = True
    try:
        result = usage_process.run(
            [sys.executable, "-B", "-I", "-S", str(launcher), "_usage_snapshot"],
            env=environment, input=json.dumps(request), text=True, capture_output=True,
            start_new_session=True, interrupt=not (cache_only or background),
            timeout=0.6 if cache_only else 22 if background else None,
        )
        result.check_returncode()
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise AgentBoxError(f"Cannot read {provider} subscription usage in the original environment") from None


def usage_snapshot(provider, no_cache=False, *, allow_refresh=None, _transport_ready=False,
                   _cache_only=False, _background=False):
    """A failed refresh may retain evidence of exhaustion, never claim freshness."""
    # Only an explicit usage command should start mcode. Workflow reserve
    # checks and recovery continue to observe the existing login.
    if _cache_only or _background:
        allow_refresh = False
    elif allow_refresh is None:
        allow_refresh = provider != "mcode"
    if provider not in PROVIDERS:
        raise AgentBoxError("Unknown usage provider")
    from .external_launch import BASELINE_ENV, builtin_environment
    options = {"cache_only": True} if _cache_only else {"background": True} if _background else {}
    if os.environ.get(BASELINE_ENV):
        return _builtin_snapshot(builtin_environment(os.environ), provider, no_cache, allow_refresh, **options)
    if provider == "agy":
        return _agy_snapshot(no_cache, allow_refresh or _background, cache_only=_cache_only)
    config = None
    if provider == "mcode":
        from .runtime import runtime_config_base
        try:
            config = runtime_config_base()
            environment = mcode_account.configured_environment(config)
            directory = mcode_account.profile_directory(environment)

            def subscription_login():
                # A save between reads can switch from a subscription to API-key billing.
                raw, _ = mcode_account.read_shared_file(directory / "config.yaml")
                if mcode_account.billing_key(raw or b"", environment):
                    raise AgentBoxError("API-key billing has no Token Plan quota")
                return mcode_account.login(directory, environment, allow_refresh=allow_refresh, allow_expired=_cache_only)

            login = _usage_read(subscription_login, _cache_only)
        except (OSError, AgentBoxError, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, AgentBoxError) else "cannot read billing source"
            return {"provider": provider, "fresh": False, "source": "unavailable", "observed_at": 0,
                    "windows": [], "error": f"mcode: {reason}"}
        cache = XDG_CACHE_HOME / f"agent-box/mcode-usage/{login.identity}.json"
    else:
        cache = XDG_CACHE_HOME / "codex/usage.json" if provider == "codex" else CLAUDE_USAGE_CACHE
    now = time.time()
    cached, observed = _read_usage_cache(cache, bounded=_cache_only or _background)
    ttl = _usage_cache_ttl(provider)
    cached_windows = usage_windows(provider, cached, observed)
    if not cached_windows:
        cached, observed = {}, 0
    current_windows = []
    if not no_cache and cached_windows and now - observed < ttl:
        current_windows = [window for window in cached_windows if current_window(window, now)]
        if len(current_windows) == len(cached_windows):
            return {"provider": provider, "fresh": True, "source": "cache", "observed_at": observed,
                    "windows": current_windows}
    if _cache_only:
        result = {"provider": provider, "observed_at": observed,
                  "windows": [window for window in cached_windows if current_window(window, now)]}
        # Only an explicit command renews an expired MiniMax login, so a background request would just fail.
        if provider != "mcode" or login.expires > now * 1000:
            result["refresh_cache"] = str(cache.absolute())
        return result
    try:
        if not _transport_ready:
            from .runtime import provider_transport_environment, runtime_config_base

            environment = provider_transport_environment(config or runtime_config_base(), os.environ)
            if environment != os.environ:
                # A process-local environment keeps urllib proxy bypass and TLS
                # defaults consistent across the quota request and OAuth renewal.
                return _builtin_snapshot(environment, provider, no_cache, allow_refresh,
                                         transport_ready=True, **options)
        if provider == "mcode":
            url = login.quota_url
            headers = {"Authorization": "Bearer " + login.token, "Accept": "application/json"}
        elif provider == "codex":
            auth = env_path("CODEX_AUTH_PATH", CODEX_HOME / "auth.json")
            try:
                credentials = read_json(auth)
            except FileNotFoundError:
                raise AgentBoxError("Codex credentials missing; sign in with Codex") from None
            except OSError:
                raise AgentBoxError("Codex credentials unreadable") from None
            except ValueError:
                raise AgentBoxError("Codex credentials malformed") from None
            tokens = credentials.get("tokens") if isinstance(credentials, dict) else None
            if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
                raise AgentBoxError("Codex OAuth access token missing; sign in with Codex")
            headers = {"Authorization": "Bearer " + tokens["access_token"]}
            if tokens.get("account_id"):
                headers["chatgpt-account-id"] = str(tokens["account_id"])
            url = os.environ.get("CODEX_USAGE_URL", "https://chatgpt.com/backend-api/wham/usage")
        else:
            auth = env_path("CLAUDE_CREDENTIALS_PATH", CLAUDE_HOME / ".credentials.json")
            oauth = usage_auth.credentials(auth)["claudeAiOauth"]
            renewed = False
            if allow_refresh and usage_auth.expired(oauth):
                oauth = usage_auth.refresh(auth, oauth, refresh_request)
                renewed = True
            token = oauth["accessToken"]
            headers = {"Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20",
                       "Content-Type": "application/json", "User-Agent": "claude-cli (external, cli)"}
            url = os.environ.get("CLAUDE_CODE_CUSTOM_OAUTH_URL", "https://api.anthropic.com").rstrip("/") + "/api/oauth/usage"
        request_started = time.time() if _background else None
        try:
            if provider == "mcode":
                response = http_json(url, headers=headers, timeout=3)
                data = {"model_remains": [mcode_account.quota(response)]} if isinstance(response, dict) else {}
            else:
                data = http_json(url, headers=headers)
        except urllib.error.HTTPError as exc:
            if provider != "claude" or exc.code != 401 or not allow_refresh or renewed:
                raise
            oauth = usage_auth.refresh(auth, oauth, refresh_request, force=True)
            headers["Authorization"] = "Bearer " + oauth["accessToken"]
            data = http_json(url, headers=headers)
        now = time.time()
        windows = usage_windows(provider, data, now)
        if not windows:
            raise AgentBoxError("No recognizable usage windows")
        if provider == "mcode":
            # The two limits reset independently. Keep the expired field in
            # the cache to force a refresh, but only report live observations.
            windows = [window for window in windows if current_window(window, now)]
            if not windows:
                raise AgentBoxError("MiniMax returned only expired quota windows")
        if request_started is not None:
            _write_background_usage_cache(cache, data, request_started)
        else:
            try:
                atomic_write_json(cache, data, 0o600)
            except OSError:
                pass  # A read-only cache does not invalidate a successful live observation.
        return {"provider": provider, "fresh": True, "source": "live", "observed_at": now, "windows": windows}
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError, AgentBoxError) as exc:
        if isinstance(exc, AgentBoxError):
            error = str(exc)
        elif isinstance(exc, urllib.error.HTTPError):
            error = f"Usage request failed: HTTP {exc.code}"
        elif isinstance(exc, FileNotFoundError):
            error = "Credentials missing; sign in with the provider"
        elif isinstance(exc, PermissionError):
            error = "Credentials unreadable"
        elif isinstance(exc, (OSError, http.client.HTTPException)):
            error = "Usage request failed: network error"
        else:
            error = "Invalid usage response"
        return {"provider": provider, "fresh": False, "source": "cache" if cached else "unavailable",
                "observed_at": observed, "windows": cached_windows,
                "error": f"{provider}: {error}"}


def format_snapshot(snapshot):
    now = time.time()
    windows = snapshot["windows"]
    observed = snapshot.get("observed_at")
    if snapshot.get("provider") == "agy":
        pools = _agy_segments(windows, now, include_expired_pools=True, observed=observed)
        return " / ".join(f"{s.label} {s.text}" for s in pools.values()) or PLACEHOLDER_USAGE
    return _format_usage_windows([w for w in windows if not w["models"] and current_window(w, now)], now,
                                 observed=observed)


def _agy_segments(windows, now, *, include_expired_pools=False, observed=None):
    segments = {}
    for key, models in (("agy", []), ("agy-third-party", ["3p"])):
        pool = [w for w in windows if w["models"] == models]
        current = [w for w in pool if current_window(w, now)]
        if current or (include_expired_pools and pool):
            segments[key] = Segment(_format_usage_windows(current, now, observed=observed), COLORS[key], POOLS[key])
    return segments


def _format_usage_windows(windows, now, *, observed=None):
    def segment(weekly):
        window = next((w for w in windows if (w["seconds"] > 86400) == weekly), None)
        if window and window.get("unlimited"):
            return "∞", "—"
        if window and window.get("unstarted"):
            return str(int(window["remaining"])), "—"
        return (str(int(window["remaining"])), compact_time(window["reset_at"] - now)) if window else ("—", "—")
    a, ar = segment(False)
    b, br = segment(True)
    mark = STALE_MARK if windows and observed and now - observed >= STALE_MARK_SECONDS else ""
    return f"{mark}{a}/{b} · {ar}/{br}"
