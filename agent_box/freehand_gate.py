"""A literal command grammar shared by the isolated pre_bash hook and the event reader."""
import json
from pathlib import Path
import re
import sys


FORMS = ("freehand mcp tools scope [TOOL], freehand mcp call scope TOOL ['JSON'] "
         "or freehand mcp call scope TOOL - <<'DELIM'")
INSTRUCTIONS = (
    f"Freehand Bash accepts only {FORMS}. Use single spaces and bare tool names without mcp__scope__. "
    "Pass a JSON object. For file contents and other large or quote-heavy arguments, use the quoted "
    "here-document. Start JSON on the next line and end with DELIM alone on the final line. "
    r"In one-line 'JSON', use JSON escapes for apostrophes (\u0027), "
    "shell operators (; & | < >), dollar signs and backticks."
)
PREFIX = INSTRUCTIONS + "\n\n"
_COMMAND = re.compile(
    r"freehand mcp (tools|call) scope(?: ([a-z_]+))?"
    r"(?: '([^'\x00-\x1f;&|<>$\x60]*)'| - <<'(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)')?"
)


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


def command_parts(command):
    """Keep literal stdin out of shell text even for invalid JSON. None for the tail means no closer."""
    header, _, body = command.partition("\n")
    match = _COMMAND.fullmatch(header)
    if not match or not (delimiter := match["delimiter"]):
        return match, None, command[len(header):]
    # Bash stops at the first exact line, including at EOF. The preceding LF belongs to stdin.
    marker = f"\n{delimiter}\n"
    end = (command + "\n").find(marker)
    if end < 0:
        return match, body, None
    return match, command[len(header) + 1:end + 1], command[end + len(marker):]


def parse_command(command, allowed):
    if not isinstance(command, str):
        raise ValueError
    match, body, tail = command_parts(command)
    if not match or tail != "":
        raise ValueError
    action, tool, raw, _ = match.groups()
    if body is not None:
        raw = body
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
