"""Wrap-up notice helper and hook script for managed workers approaching their time limit.

Runs under python -B -I -S -X utf8 with standard-library built-ins only so every
tool call or model invocation pays minimal startup overhead and the worker
cannot break imports.
"""
import json
import os
import sys
import time


def format_limit(seconds):
    """Format a timeout or remaining duration concisely for assignments, notices and errors."""
    if float(seconds).is_integer():
        seconds = int(seconds)
    if seconds >= 60 and seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    if seconds >= 60:
        return f"{seconds:g} seconds ({seconds / 60:.1f} minutes)"
    return f"{seconds:g} second" + ("" if seconds == 1 else "s")


def worker_wrap_up_notice(remaining):
    """Message sent once to a managed worker shortly before its hard time limit."""
    if remaining <= 0:
        left = "less than a second left"
    else:
        rounded = round(remaining) if remaining >= 1 else remaining
        left = f"about {format_limit(rounded)} left"
    return (f"Time limit notice: {left} before this run is stopped. "
            "Stop starting new work. Leave edited files consistent and return your final report now, "
            "listing finished work, remaining work and checks not run.")


def claim_notice(state_path, *, now=None):
    """Return the wrap-up notice text once the notice time arrives, else None."""
    with open(state_path, encoding="utf-8") as stream:
        state = json.load(stream)
    current = time.monotonic() if now is None else now
    if current < state["notice_at"]:
        return None
    try:
        fd = os.open(state["sent_path"], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    os.close(fd)
    return worker_wrap_up_notice(state["deadline"] - current)


def notice_output(state_path, fmt="post_tool_use", *, now=None):
    """Return hook JSON for the selected output format, or None for no output."""
    if fmt not in ("post_tool_use", "pre_invocation"):
        return None
    message = claim_notice(state_path, now=now)
    if message is None:
        return "{}" if fmt == "pre_invocation" else None
    if fmt == "pre_invocation":
        return json.dumps({"injectSteps": [{"ephemeralMessage": message}]})
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": message,
        }
    })


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    try:
        if len(args) != 2:
            return 0
        payload = notice_output(args[0], args[1])
        if payload is not None:
            sys.stdout.write(payload + "\n")
            sys.stdout.flush()
    except Exception:
        # Never fail a tool call or model invocation because of a timing-notice error.
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
