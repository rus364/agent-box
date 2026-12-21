"""A literal command grammar shared by the isolated pre_bash hook and the event reader."""
import json
from pathlib import Path
import re
import sys


FORMS = "freehand mcp tools scope [TOOL] or freehand mcp call scope TOOL ['JSON']"
INSTRUCTIONS = (
    f"Freehand Bash accepts only {FORMS}. Use bare tool names without mcp__scope__. "
    "Use one space between arguments and a single-quoted JSON object on one line. "
    r"Use JSON escapes for apostrophes (\u0027), shell operators (; & | < >), dollar signs and backticks."
)
PREFIX = INSTRUCTIONS + "\n\n"
_COMMAND = re.compile(r"freehand mcp (tools|call) scope(?: ([a-z_]+))?(?: '([^'\x00-\x1f;&|<>$\x60]*)')?")


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_number(value):
    raise ValueError


def json_object(raw):
    # Both the check and the consumer must see one unambiguous object.
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_number)
    if not isinstance(value, dict):
        raise ValueError
    return value


def parse_command(command, allowed):
    match = _COMMAND.fullmatch(command) if isinstance(command, str) else None
    if not match:
        raise ValueError
    action, tool, raw = match.groups()
    if tool and tool not in allowed:
        raise ValueError
    if action == "tools":
        if raw is not None:
            raise ValueError
        return None, None
    if not tool:
        raise ValueError
    return tool, json_object(raw if raw is not None else "{}")


def main(private, allowed):
    # A rejected hook is independent evidence even if the CLI loses its tool_end.
    (private / "tool-called").touch()
    try:
        event = json_object(sys.stdin.buffer.read().decode("utf-8"))
        if event.get("event") != "pre_bash":
            raise ValueError
    except (ValueError, RecursionError):
        (private / "tool-failed").touch()
        print(INSTRUCTIONS, file=sys.stderr)
        return 1
    try:
        parse_command(event.get("command"), allowed)
    except (ValueError, RecursionError):
        # A refused command never runs. Count it so the reader can match
        # every refusal it reports with one this gate actually made.
        with open(private / "tool-refused", "a") as refused:
            refused.write("1\n")
        print(INSTRUCTIONS, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), set(sys.argv[2:])))
