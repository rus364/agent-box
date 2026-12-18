"""Global display layout and stable IDs shared by the editor and renderers."""
import copy
import re
import uuid

from . import usage_display
from .errors import AgentBoxError

STORAGE = ("agents", "claude", "statusline", "usage_layout")
POOLS = {"agy": "Gemini", "agy-third-party": "Third-party"}
LABELS = {"claude": "Claude", "codex": "Codex", "mcode": "MiniMax",
          "agy": "Antigravity Gemini", "agy-third-party": "Antigravity third-party",
          "custom": "Custom usage"}
COLORS = {**usage_display.PROVIDERS, "agy-third-party": usage_display.AGY_THIRD_PARTY,
          "custom": usage_display.CUSTOM["magenta"]}
SWITCHES = {key: f"{key}_usage" for key in LABELS} | {"agy-third-party": "agy_usage"}
MAX_COMMANDS = 8
COMMAND_ID = re.compile(r"command:[a-z0-9][a-z0-9_-]{0,31}")
GROUP_PREFIX = "group:"


def color_value(value):
    if isinstance(value, str):
        if value in usage_display.CUSTOM:
            return usage_display.CUSTOM[value]
        if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            return value.lower()
    raise AgentBoxError("Usage color must be a palette name or #RRGGBB")


def valid_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 32
            and name.isprintable() and name == name.strip())


def valid_command(command):
    return (isinstance(command, str) and 0 < len(command) <= 4096
            and bool(command.strip()) and all(c.isprintable() or c == "\t" for c in command))


def _distinct_refs(values, known):
    return (isinstance(values, list) and all(isinstance(value, str) and value in known for value in values)
            and len(values) == len(set(values)))


def checked_layout(data):
    """Fail before a bad layout can be used or written. Errors omit command data."""
    if not isinstance(data, dict) or data.keys() - {"commands", "groups", "order", "colors", "disabled_pools"}:
        raise AgentBoxError("Usage layout must be an object with supported fields")
    commands, groups, colors = (data.get(key, {}) for key in ("commands", "groups", "colors"))
    if not isinstance(commands, dict) or len(commands) > MAX_COMMANDS:
        raise AgentBoxError(f"Usage supports up to {MAX_COMMANDS} named commands")
    names = set()
    for key, row in commands.items():
        if not (isinstance(key, str) and COMMAND_ID.fullmatch(key) and isinstance(row, dict)
                and row.keys() <= {"name", "command", "enabled"}
                and valid_name(row.get("name")) and valid_command(row.get("command"))
                and type(row.get("enabled", False)) is bool):
            raise AgentBoxError("Invalid named Usage command. Check its ID, name, one-line command and enable switch")
        name = row["name"].casefold()
        if name in names:
            raise AgentBoxError("Usage command names must be unique")
        names.add(name)
    indicators = set(LABELS) | commands.keys()
    if not isinstance(groups, dict):
        raise AgentBoxError("Usage groups must be an object")
    available = indicators - {"custom"}
    names.clear()
    for name, members in groups.items():
        if (not valid_name(name) or name.casefold() in names or not members
                or not _distinct_refs(members, available)):
            raise AgentBoxError("Usage groups need unique names and distinct, known indicator IDs")
        names.add(name.casefold())
        available.difference_update(members)
    top = available | {"custom"} | {GROUP_PREFIX + name for name in groups}
    if not _distinct_refs(data.get("order", []), top):
        raise AgentBoxError("Usage order must contain distinct, known standalone indicator or group IDs")
    if not isinstance(colors, dict) or colors.keys() - indicators:
        raise AgentBoxError("Usage colors must refer to known indicator IDs")
    for color in colors.values():
        color_value(color)
    if not _distinct_refs(data.get("disabled_pools", []), POOLS):
        raise AgentBoxError("Invalid disabled Antigravity pool IDs")
    return copy.deepcopy({key: value for key, value in data.items() if value})


class Layout:
    def __init__(self, data):
        self.commands = data.get("commands", {})
        self.groups = data.get("groups", {})
        self.order = data.get("order", [])
        self.colors = data.get("colors", {})
        self.disabled_pools = data.get("disabled_pools", [])

    def to_dict(self):
        return checked_layout(vars(self))

    def label(self, key):
        return self.commands[key]["name"] if key in self.commands else LABELS[key]

    def color(self, key):
        if key in self.colors:
            return color_value(self.colors[key])
        return COLORS.get(key, COLORS["custom"])

    def enabled(self, key, switches):
        if key.startswith(GROUP_PREFIX):
            return any(self.enabled(member, switches) for member in self.groups[key[len(GROUP_PREFIX):]])
        if key in self.commands:
            return self.commands[key].get("enabled", False)
        return switches[SWITCHES[key]] and key not in self.disabled_pools

    def toggle(self, key, switches):
        if key in self.commands:
            self.commands[key]["enabled"] = not self.enabled(key, switches)
        elif key in POOLS:
            if self.enabled(key, switches):
                self.disabled_pools.append(key)
            else:
                if key in self.disabled_pools:
                    self.disabled_pools.remove(key)
                if not switches["agy_usage"]:
                    self.disabled_pools = [pool for pool in POOLS if pool != key]
                    switches["agy_usage"] = True
        else:
            switches[SWITCHES[key]] = not switches[SWITCHES[key]]

    def group(self, key):
        return next((name for name, members in self.groups.items() if key in members), "")

    def rows(self):
        grouped = {member for members in self.groups.values() for member in members}
        defaults = [key for key in (*LABELS, *sorted(self.commands)) if key not in grouped]
        groups = (GROUP_PREFIX + name for name in sorted(self.groups))
        return list(dict.fromkeys([*self.order, *defaults, *groups]))

    def move(self, key, step, switches, group=""):
        rows = self.groups[group] if group else self.rows()
        enabled = [index for index, item in enumerate(rows) if self.enabled(item, switches)]
        index = rows.index(key)
        if index not in enabled:
            return False
        destination = enabled.index(index) + step
        if not 0 <= destination < len(enabled):
            return False
        other = enabled[destination]
        rows[index], rows[other] = rows[other], rows[index]
        if not group:
            self.order = rows
        return True

    def regroup(self, key, group):
        old = self.group(key)
        if old == group:
            return
        rows = self.rows()
        if old:
            previous = GROUP_PREFIX + old
            self.groups[old].remove(key)
            index = rows.index(previous)
            if self.groups[old]:
                rows.insert(index + 1, key)
            else:
                del self.groups[old]
                rows[index] = key
        if group:
            if group not in self.groups:
                rows[rows.index(key)] = GROUP_PREFIX + group
                self.groups[group] = []
            else:
                rows.remove(key)
            self.groups[group].append(key)
        self.order = rows

    def dissolve_group(self, name):
        rows = self.rows()
        index = rows.index(GROUP_PREFIX + name)
        rows[index:index + 1] = self.groups.pop(name)
        self.order = rows

    def add_command(self, name, command):
        key = "command:" + uuid.uuid4().hex
        used = {self.color(existing) for existing in self.commands}
        # MAX_COMMANDS leaves a free palette color before each addition.
        self.colors[key] = next(name for name, color in usage_display.CUSTOM.items() if color not in used)
        self.order = [*self.rows(), key]
        self.commands[key] = {"name": name, "command": command, "enabled": False}
        return key

    def remove_command(self, key):
        self.regroup(key, "")
        self.order = [item for item in self.order if item != key]
        self.colors.pop(key, None)
        del self.commands[key]

    def provider_enabled(self, provider, switches):
        if provider == "agy":
            return any(self.enabled(key, switches) for key in POOLS)
        return self.enabled(provider, switches)
