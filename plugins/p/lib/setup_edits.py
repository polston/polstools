"""Declarative setup edits and restoration of owned entries."""

import base64
import difflib
import hashlib
import json
from pathlib import Path
import re

from status_widget import set_profile_widget, restore_profile_widgets
from codex_status import read_codex_status, restore_codex_status, set_codex_status
import terminal_settings


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def json_object(text):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate JSON key")
        return value
    doc = json.loads(text or "{}", object_pairs_hook=unique)
    if not isinstance(doc, dict):
        raise ValueError("settings must be a JSON object")
    return doc


def text_of(data):
    return (data or b"").decode("utf-8-sig")


def encoded(text, old):
    return text.encode("utf-8-sig" if old and old.startswith(b"\xef\xbb\xbf") else "utf-8")


def render(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


_space = re.compile(r"[ \t\r\n]*")
_decoder = json.JSONDecoder()


def members(text, opening):
    """Yield key/index, member start, value start and end in a validated container."""
    obj = text[opening] == "{"
    pos = _space.match(text, opening + 1).end()
    index = 0
    while text[pos] not in "}]":
        start = pos
        if obj:
            key, end = _decoder.raw_decode(text, pos)
            colon = _space.match(text, end).end()
            pos = _space.match(text, colon + 1).end()
        else:
            key = index
        _, end = _decoder.raw_decode(text, pos)
        yield key, start, pos, end
        pos = _space.match(text, end).end()
        if text[pos] == ",":
            pos = _space.match(text, pos + 1).end()
        index += 1


def splice(text, path, action, value=None):
    """Edit a single member. All offsets refer to the original source text."""
    text = text or "{}\n"
    opening = _space.match(text).end()
    for step in path[:-1]:
        opening = next(pos for key, _, pos, _ in members(text, opening) if key == step)
    entries = list(members(text, opening))
    key = path[-1]
    index = next((i for i, entry in enumerate(entries) if entry[0] == key), len(entries))
    if action == "remove":
        _, start, _, end = entries[index]
        if index:
            start = text.index(",", entries[index - 1][3], start)
        elif len(entries) > 1:
            start = opening + 1
            end = text.index(",", end, entries[1][1]) + 1
        return text[:start] + text[end:]
    content = json.dumps(value, ensure_ascii=True)
    if action == "replace":
        _, _, start, end = entries[index]
        return text[:start] + content + text[end:]
    if isinstance(key, str):
        content = json.dumps(key) + ": " + content
    if not entries:
        pos = opening + 1
    else:
        # Mirror the whitespace preceding the adjacent member.
        neighbor = min(index, len(entries) - 1)
        boundary = opening if not neighbor else text.index(",", entries[neighbor - 1][3])
        separator = "," + text[boundary + 1:entries[neighbor][1]]
        if index == len(entries):
            pos = entries[-1][3]
            content = separator + content
        else:
            pos = entries[index][1]
            content += separator
    return text[:pos] + content + text[pos:]


def hook_path(doc, kind):
    group = "hooks" if kind == "session-hook" else "polstools-session-start"
    section = doc.get(group, {})
    if not isinstance(section, dict):
        raise ValueError("invalid hook group")
    events = section.get("SessionStart", [])
    if not isinstance(events, list):
        raise ValueError("invalid SessionStart hook list")
    return group, section, events


def apply_edit(kind, data, desired):
    text = text_of(data)
    if kind == "codex-status":
        if read_codex_status(text) == tuple(desired):
            return None
        updated, prior = set_codex_status(text, desired)
    elif kind == "terminal":
        updated, prior = terminal_settings.apply(text)
        if not prior:
            return None
    elif kind in ("session-hook", "antigravity-hook"):
        doc = json_object(text)
        group, section, events = hook_path(doc, kind)
        if desired in events:
            return None
        prior = {"hooks" if kind == "session-hook" else "group": group in doc,
                 "event": "SessionStart" in section}
        if group not in doc:
            updated = splice(text, [group], "insert", {"SessionStart": [desired]})
        elif "SessionStart" not in section:
            updated = splice(text, [group, "SessionStart"], "insert", [desired])
        else:
            updated = splice(text, [group, "SessionStart", len(events)], "insert", desired)
    elif kind == "cc-widget":
        doc = json_object(text)
        result, prior = set_profile_widget(doc, desired)
        if doc == result:
            return None
        if prior:
            raise ValueError("existing Claude widget needs its original ownership record")
        line = next(i for i, row in enumerate(result["lines"]) if row != doc["lines"][i])
        updated = splice(text, ["lines", line, len(doc["lines"][line])], "insert", desired)
    elif kind == "claude-status":
        doc = json_object(text)
        if "statusLine" in doc:
            if doc["statusLine"] == desired:
                return None
            raise ValueError("existing Claude status provider requires its owned widget")
        prior = {"present": False}
        updated = splice(text, ["statusLine"], "insert", desired)
    else:
        raise ValueError("unknown setup edit")
    after = encoded(updated, data)
    # A minimal inverse delta recovers the exact original formatting whenever
    # the file still has its applied digest. Otherwise edit the single item.
    old = data or b""
    matcher = difflib.SequenceMatcher(None, after.splitlines(True), old.splitlines(True),
                                      autojunk=False)
    old_lines = old.splitlines(True)
    inverse = [[i, j, base64.b64encode(b"".join(old_lines[k:l])).decode()]
               for tag, i, j, k, l in matcher.get_opcodes() if tag != "equal"]
    return after, dict(kind=kind, desired=desired, prior=prior, original=digest(data),
                       applied=digest(after), inverse=inverse)


def hook_commands(node):
    if isinstance(node, list):
        for entry in node:
            yield from hook_commands(entry)
    elif isinstance(node, dict):
        for name, value in node.items():
            if name == "command" and isinstance(value, str):
                yield value
            else:
                yield from hook_commands(value)


def restore_edit(data, item):
    if digest(data) == item["original"]:
        return data
    if data is None:
        if "target" in item:
            target = Path(item["target"])
            if not target.exists() and not target.is_symlink():
                return None
        raise ValueError("owned settings disappeared")
    if digest(data) == item["applied"] and not item.get("legacy"):
        if item["original"] is None:
            return None
        lines = data.splitlines(True)
        for i, j, previous in reversed(item["inverse"]):
            lines[i:j] = [base64.b64decode(previous, validate=True)]
        result = b"".join(lines)
        if digest(result) != item["original"]:
            raise ValueError("journal inverse failed verification")
        return result
    kind, desired, prior = item["kind"], item["desired"], item["prior"]
    text = text_of(data)
    if kind == "codex-status":
        if read_codex_status(text) != tuple(desired):
            raise ValueError("owned Codex status line changed")
        updated = restore_codex_status(text, prior)
    elif kind == "terminal":
        updated = terminal_settings.restore(text, prior)
    elif kind in ("session-hook", "antigravity-hook"):
        if not text:
            raise ValueError("empty hook settings")
        doc = json_object(text)
        group, section, events = hook_path(doc, kind)
        owned = desired["hooks"][0] if kind == "session-hook" else desired
        command = owned["command"]
        key = command.partition(" --installation-key ")[2]
        sections = doc.values() if kind == "antigravity-hook" else [section]
        marker = re.compile(r"(?<!\S)--installation-key\s+" + re.escape(key) + r"(?![\w-])")
        matches_command = [value for hooks in sections for value in hook_commands(hooks)
                           if value == command or (key and marker.search(value))]
        if not matches_command:
            return data
        if matches_command != [command]:
            raise ValueError("owned SessionStart registration changed")
        if kind == "session-hook":
            matches = [(i, j) for i, event in enumerate(events)
                       if isinstance(event, dict) and isinstance(event.get("hooks"), list)
                       for j, entry in enumerate(event["hooks"]) if entry == owned]
            if len(matches) != 1:
                raise ValueError("owned SessionStart registration changed")
            i, j = matches[0]
            if len(events[i]["hooks"]) > 1:
                path = [group, "SessionStart", i, "hooks", j]
                return encoded(splice(text, path, "remove"), data)
        if events.count(desired) != 1:
            raise ValueError("owned SessionStart registration changed")
        path = [group, "SessionStart", events.index(desired)]
        if len(events) == 1 and not prior["event"]:
            path.pop()
            if len(section) == 1 and not prior["hooks" if kind == "session-hook" else "group"]:
                path.pop()
        updated = splice(text, path, "remove")
    elif kind == "cc-widget":
        doc = json_object(text)
        if restore_profile_widgets(doc, desired, prior) is None:
            raise ValueError("owned Claude widget changed")
        line = next(i for i, row in enumerate(doc["lines"]) if desired in row)
        updated = splice(text, ["lines", line, doc["lines"][line].index(desired)], "remove")
        for saved in sorted(prior, key=lambda entry: (entry["line"], entry["index"])):
            updated = splice(updated, ["lines", saved["line"], max(0, saved["index"])],
                             "insert", saved["widget"])
    elif kind == "claude-status":
        doc = json_object(text)
        if not prior.get("present") and "statusLine" not in doc:
            return data
        if doc.get("statusLine") != desired:
            raise ValueError("owned Claude status line changed")
        if prior.get("present"):
            updated = splice(text, ["statusLine"], "replace", prior["value"])
        else:
            updated = splice(text, ["statusLine"], "remove")
    else:
        raise ValueError("unknown setup edit")
    return encoded(updated, data)
