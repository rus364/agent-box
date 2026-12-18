"""Edit the shared Usage draft through the configuration menu's controls."""
from .errors import AgentBoxError
from .usage_config import GROUP_PREFIX, MAX_COMMANDS, Layout, color_value, valid_command, valid_name
from .usage_display import CUSTOM


def edit_layout(blocks, choose, input_value):
    layout = Layout(blocks["usage_layout"])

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

    def move(key, step, group=""):
        if not layout.move(key, step, blocks, group):
            raise AgentBoxError("No enabled neighbor in that direction")

    def indicator(key):
        selected, notice = 0, ""
        while True:
            is_command = key in layout.commands
            active = layout.enabled(key, blocks)
            group = layout.group(key)
            actions = [
                ("Disable" if active else "Enable", lambda: layout.toggle(key, blocks)),
                (f"Color ({layout.color(key)})", lambda: select_color(key)),
            ]
            if key != "custom":
                actions.append((f"Rotation group ({group or 'standalone'})", lambda: select_group(key)))
            if active:
                actions += [("Move up", lambda: move(key, -1, group)),
                            ("Move down", lambda: move(key, 1, group))]
            if is_command:
                actions += [("Edit name", None), ("Edit command", None), ("Remove command", None)]
            selected = choose([label for label, _ in actions], layout.label(key),
                              min(selected, len(actions) - 1), explanation=notice)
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
                else:
                    value = command_prompt(row["command"])
                    if value is not None:
                        row["command"] = value
            except AgentBoxError as exc:
                notice = str(exc)

    def indicator_row(key):
        return ("[on] " if layout.enabled(key, blocks) else "[off] ") + layout.label(key)

    def group_menu(key):
        name = key[len(GROUP_PREFIX):]
        selected, notice = 0, ""
        while name in layout.groups:
            members = layout.groups[name]
            actions = ["Move group up", "Move group down", "Add member", "Dissolve group"]
            rows = [indicator_row(member) for member in members] + actions
            selected = choose(rows, f"Rotation group {name}", min(selected, len(rows) - 1), explanation=notice)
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
                candidates = [row for row in layout.rows() if row != "custom" and not row.startswith(GROUP_PREFIX)]
                if not candidates:
                    notice = "No standalone indicators available"
                    continue
                picked = choose([indicator_row(row) for row in candidates], f"Add member to {name}")
                if picked is not None:
                    layout.regroup(candidates[picked], name)
                    selected += 1
            else:
                try:
                    move(key, -1 if action == "Move group up" else 1)
                except AgentBoxError as exc:
                    notice = str(exc)

    selected, notice = 0, ""
    while True:
        keys = layout.rows()
        rows = [
            ("[on] " if layout.enabled(key, blocks) else "[off] ") + f"Group: {key[len(GROUP_PREFIX):]}"
            if key.startswith(GROUP_PREFIX) else indicator_row(key)
            for key in keys
        ]
        selected = choose([*rows, "Add named command"], "Usage / Indicators and order",
                          min(selected, len(rows)), explanation=notice or
                          "Edit an indicator or group. New commands start disabled with an available palette color. "
                          "Moves skip disabled rows.")
        if selected is None:
            blocks["usage_layout"] = layout.to_dict()
            return
        notice = ""
        if selected == len(keys):
            if len(layout.commands) == MAX_COMMANDS:
                notice = f"Usage supports up to {MAX_COMMANDS} named commands"
                continue
            try:
                name = name_prompt("Indicator name", "", (row["name"] for row in layout.commands.values()))
                if name is not None:
                    command = command_prompt("")
                    if command is not None:
                        key = layout.add_command(name, command)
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
