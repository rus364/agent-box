"""Edit the shared Usage draft through the configuration menu's controls."""
from .config_menu import column_prefix
from .errors import AgentBoxError
from .usage_config import (
    GROUP_PREFIX, MAX_COMMANDS, OUTPUT_LINE, OUTPUT_MULTIPLE, Layout, color_value, valid_command, valid_name,
)
from .usage_display import CUSTOM


def edit_layout(data, choose, input_value, check):
    layout = Layout(data)

    def name_prompt(title, current, names):
        value = input_value(title, current, False)
        if value is not None:
            if not valid_name(value):
                raise AgentBoxError("Use a printable name of 1–32 characters without surrounding spaces")
            if value.casefold() in {name.casefold() for name in names}:
                raise AgentBoxError("Name already in use")
        return value

    def command_prompt(current):
        value = input_value("One-line shell command", current, allow_tabs=True)
        if value is not None and not valid_command(value):
            raise AgentBoxError("Enter one nonempty shell command line of up to 4096 characters")
        return value

    def candidates():
        return [key for key in layout.rows() if not key.startswith(GROUP_PREFIX) and not layout.multiple(key)]

    def add_group():
        options = candidates()
        if not options:
            raise AgentBoxError("No standalone built-in or one-line indicators available")
        name = name_prompt("New rotation group name", "", layout.groups)
        if name is None:
            return
        help_text = "Choose at least one member. The group takes the first selected member's position."
        details = [f"{indicator_details(key)}\n{help_text}" for key in options]
        members = check(options, f"Members of {name}", [], details,
                        labels=[indicator_row(key) for key in options])
        if members is None:
            return
        if not members:
            raise AgentBoxError("Choose at least one member to create a rotation group")
        for key in members:
            layout.regroup(key, name)
        return GROUP_PREFIX + name

    def output_prompt(current):
        selected = choose(["One line", "Multiple values"], "Script output", current == OUTPUT_MULTIPLE,
                          explanation="Multiple values use the agent-box-usage-v1 format and rotate on their own.")
        return (OUTPUT_LINE, OUTPUT_MULTIPLE)[selected] if selected is not None else None

    def select_group(key):
        current = layout.group(key)
        names = list(layout.groups)
        selected = choose(["Standalone", *(f"Group: {name}" for name in names), "New group"], "Rotation group",
                          1 + names.index(current) if current else 0)
        if selected is None:
            return
        name = (["", *names][selected] if selected <= len(names)
                else name_prompt("New rotation group name", "", names))
        if name is not None:
            layout.regroup(key, name)

    def select_color(key):
        colors = ["Default", *CUSTOM, "Custom #RRGGBB"]
        current = layout.colors.get(key, "Default")
        selected = choose(colors, "Color", colors.index(current) if current in colors else len(colors) - 1)
        if selected == 0:
            layout.colors.pop(key, None)
        elif selected is not None:
            value = colors[selected] if selected < len(colors) - 1 else input_value(
                "Color (#RRGGBB)", layout.color(key), False)
            if value is not None:
                color_value(value)
                layout.colors[key] = value

    def reorder_error(key, step, group=""):
        if layout.move(key, step, group):
            return ""
        if not layout.enabled(key):
            return "Enable a member to move this group" if key.startswith(GROUP_PREFIX) else "Enable this indicator to move it"
        return "No enabled neighbor in that direction"

    def indicator(key):
        selected, notice = 0, ""
        while True:
            is_command = key in layout.commands
            active = layout.enabled(key)
            group = layout.group(key)
            actions = [
                ("Disable" if active else "Enable", lambda: layout.toggle(key)),
                (f"Color ({layout.color(key)})", lambda: select_color(key)),
            ]
            if not layout.multiple(key):
                actions.append((f"Rotation group ({group or 'standalone'})", lambda: select_group(key)))
            explanation = notice
            if is_command:
                explanation = notice or ("Status-line redraws run enabled scripts when their "
                                         "60-second cache is missing or expired.")
                mode = "multiple values" if layout.multiple(key) else "one line"
                actions += [("Edit name", None), ("Edit command", None),
                            (f"Output ({mode})", None), ("Remove command", None)]
            selected = choose([label for label, _ in actions], layout.label(key),
                              min(selected, len(actions) - 1), explanation=explanation)
            if selected is None:
                return
            label, action = actions[selected]
            notice = ""
            try:
                if action:
                    action()
                    if layout.group(key) != group:
                        return
                    continue
                row = layout.commands[key]
                if label == "Remove command":
                    if choose(["Keep command", "Remove command"], layout.label(key)) == 1:
                        layout.remove_command(key)
                        return
                elif label == "Edit name":
                    value = name_prompt("Indicator name", row["name"], (r["name"] for k, r in layout.commands.items() if k != key))
                    if value is not None:
                        row["name"] = value
                elif label.startswith("Output"):
                    value = output_prompt(row.get("output", OUTPUT_LINE))
                    if value == OUTPUT_MULTIPLE:
                        if group:
                            layout.regroup(key, "")
                            notice = f"Left group {group}: multiple values rotate on their own."
                        row["output"] = value
                    elif value == OUTPUT_LINE:
                        row.pop("output", None)
                else:
                    value = command_prompt(row["command"])
                    if value is not None:
                        row["command"] = value
            except AgentBoxError as exc:
                notice = str(exc)

    def indicator_row(key):
        return ("[on] " if layout.enabled(key) else "[off] ") + layout.label(key)

    def wrap_detail(label):
        # Full help wraps by character count. Keep wide names within the minimum width.
        first_line = column_prefix(label, 39)
        rest = label[len(first_line):]
        return f"{first_line}\n{rest}" if rest else first_line

    def indicator_details(key):
        kind = "Script" if key in layout.commands else "Built-in"
        return wrap_detail(f"{kind} · {layout.label(key)}")

    def group_details(name, members):
        labels = [name, *(indicator_row(member) for member in members)]
        return "\n".join(wrap_detail(label) for label in labels)

    def group_menu(key):
        name = key[len(GROUP_PREFIX):]
        selected, notice = 0, ""
        actions = ["Add member", "Dissolve group"]
        while name in layout.groups:
            members = layout.groups[name]

            def group_rows(banner=""):
                rows = [indicator_row(member) for member in members] + actions
                details = [indicator_details(member) for member in members] + [""] * len(actions)
                if banner:
                    details = ["\n".join(filter(None, (banner, detail))) for detail in details]
                return rows, details

            def reorder(at, step):
                if at >= len(members):
                    return None
                member = members[at]
                if problem := reorder_error(member, step, name):
                    return problem
                return (*group_rows(), members.index(member))

            rows, details = group_rows(notice)
            selected = choose(rows, f"Rotation group {name}", min(selected, len(rows) - 1),
                              details=details, reorder=reorder)
            if selected is None:
                return
            notice = ""
            if selected < len(members):
                member = members[selected]
                indicator(member)
                selected = members.index(member) if member in members else min(selected, len(members) - 1)
                continue
            action = actions[selected - len(members)]
            if action == "Dissolve group":
                if choose(["Keep group", "Dissolve group"], f"Dissolve {name}?",
                          explanation="Members become standalone in their current order.") == 1:
                    layout.dissolve_group(name)
                    return
            elif action == "Add member":
                options = candidates()
                if not options:
                    notice = "No standalone indicators available"
                    continue
                picked = choose([indicator_row(option) for option in options], f"Add member to {name}",
                                details=[indicator_details(option) for option in options])
                if picked is not None:
                    layout.regroup(options[picked], name)
                    selected += 1

    selected, notice = 0, ""
    help_text = ("Use Left/Right to reorder enabled items; moves skip disabled rows. "
                 "Open an indicator or group to edit it. New script indicators start disabled. "
                 "Open a group or press ? for its members.")
    while True:
        keys = []

        def main_rows(banner=""):
            keys[:] = layout.rows()
            rows, details = [], []
            for key in keys:
                if key.startswith(GROUP_PREFIX):
                    name = key[len(GROUP_PREFIX):]
                    members = layout.groups[name]
                    state = "[on]" if layout.enabled(key) else "[off]"
                    names = ", ".join(layout.label(member) for member in members)
                    rows.append(f"{state} ({len(members)}) {name} · {names}")
                    details.append(group_details(name, members))
                else:
                    rows.append(indicator_row(key))
                    details.append(indicator_details(key))
            rows += ["+ Add indicator", "+ Add rotation group"]
            details += ["Add a named shell script.", "Name a group and choose its standalone members."]
            details = ["\n".join(part for part in (banner, detail, help_text) if part) for detail in details]
            return rows, details

        def reorder(at, step):
            if at >= len(keys):
                return None
            key = keys[at]
            if problem := reorder_error(key, step):
                return problem
            rows, details = main_rows()
            return rows, details, keys.index(key)

        rows, details = main_rows(notice)
        selected = choose(rows, "Usage", min(selected, len(rows) - 1), details=details, reorder=reorder)
        if selected is None:
            return layout.to_dict()
        notice = ""
        if selected == len(keys):
            if len(layout.commands) == MAX_COMMANDS:
                notice = f"Usage supports up to {MAX_COMMANDS} named commands"
                continue
            try:
                name = name_prompt("Indicator name", "", (row["name"] for row in layout.commands.values()))
                if name is None:
                    continue
                command = command_prompt("")
                if command is None:
                    continue
                output = output_prompt(OUTPUT_LINE)
                if output is not None:
                    key = layout.add_command(name, command)
                    if output == OUTPUT_MULTIPLE:
                        layout.commands[key]["output"] = output
                    selected = layout.rows().index(key)
            except AgentBoxError as exc:
                notice = str(exc)
        elif selected == len(keys) + 1:
            try:
                if key := add_group():
                    selected = layout.rows().index(key)
            except AgentBoxError as exc:
                notice = str(exc)
        else:
            key = keys[selected]
            if key.startswith(GROUP_PREFIX):
                group_menu(key)
            else:
                indicator(key)
                if group := layout.group(key):
                    key = GROUP_PREFIX + group
            rows = layout.rows()
            if key in rows:
                selected = rows.index(key)
