"""Recover only a widget bearing this plugin's ownership metadata."""

import copy

PROFILE_OWNER = "skill-activation-v1"


def _owned_profile_widget(widget):
    metadata = widget.get("metadata") if isinstance(widget, dict) else None
    return isinstance(metadata, dict) and metadata.get("p.owner") == PROFILE_OWNER


def set_profile_widget(settings, widget):
    updated = copy.deepcopy(settings)
    previous = []
    for line_index, line in enumerate(updated["lines"]):
        kept = []
        for widget_index, current in enumerate(line):
            if _owned_profile_widget(current):
                previous.append(
                    {"line": line_index, "index": widget_index, "widget": current}
                )
            else:
                kept.append(current)
        updated["lines"][line_index] = kept
    target_line = next(
        (index for index, line in enumerate(updated["lines"]) if line), 0
    )
    updated["lines"][target_line].append(copy.deepcopy(widget))
    return updated, previous


def restore_profile_widgets(settings, applied, previous):
    current = []
    for line_index, line in enumerate(settings["lines"]):
        for widget_index, widget in enumerate(line):
            if _owned_profile_widget(widget):
                current.append((line_index, widget_index, widget))
    if len(current) != 1 or current[0][2] != applied:
        return None
    restored = copy.deepcopy(settings)
    del restored["lines"][current[0][0]][current[0][1]]
    for item in sorted(previous, key=lambda value: (value["line"], value["index"])):
        line_index = item.get("line")
        widget_index = item.get("index")
        widget = item.get("widget")
        if (
            not isinstance(line_index, int)
            or not isinstance(widget_index, int)
            or not isinstance(widget, dict)
        ):
            raise ValueError("rollback metadata contains an invalid profile widget")
        if line_index < 0 or line_index >= len(restored["lines"]):
            raise ValueError("rollback profile widget line is invalid")
        restored["lines"][line_index].insert(
            min(max(widget_index, 0), len(restored["lines"][line_index])), widget
        )
    return restored
