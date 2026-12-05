"""Declarative setup edits and restoration of owned entries."""

import base64
import difflib
import hashlib
import json
from pathlib import Path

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


def hook_list(doc, create=False):
    hooks = doc.setdefault("hooks", {}) if create else doc.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("invalid hooks section")
    events = hooks.setdefault("SessionStart", []) if create else hooks.get("SessionStart", [])
    if not isinstance(events, list):
        raise ValueError("invalid SessionStart hook list")
    return events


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
    elif kind == "session-hook":
        doc = json_object(text)
        prior = {"hooks": "hooks" in doc, "event": "SessionStart" in doc.get("hooks", {})}
        events = hook_list(doc, create=True)
        if desired in events:
            return None
        events.append(desired)
        updated = render(doc)
    elif kind == "antigravity-hook":
        doc = json_object(text)
        group = "polstools-session-start"
        prior = {"group": group in doc}
        group_doc = doc.setdefault(group, {})
        if not isinstance(group_doc, dict):
            raise ValueError("invalid Antigravity hook group")
        prior["event"] = "SessionStart" in group_doc
        events = group_doc.setdefault("SessionStart", [])
        if not isinstance(events, list):
            raise ValueError("invalid Antigravity SessionStart hooks")
        if desired in events:
            return None
        events.append(desired)
        updated = render(doc)
    elif kind == "cc-widget":
        doc = json_object(text)
        result, prior = set_profile_widget(doc, desired)
        if doc == result:
            return None
        if prior:
            raise ValueError("existing Claude widget needs its original ownership record")
        updated = render(result)
    elif kind == "claude-status":
        doc = json_object(text)
        if "statusLine" in doc:
            if doc["statusLine"] == desired:
                return None
            raise ValueError("existing Claude status provider requires its owned widget")
        prior = {"present": False}
        doc["statusLine"] = desired
        updated = render(doc)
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


def restore_edit(data, item):
    if digest(data) == item["original"]:
        return data
    if data is None:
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
    elif kind == "session-hook":
        doc = json_object(text)
        events = hook_list(doc)
        if desired not in events:
            # An additive hook may already be gone after native uninstall.
            # A surviving reference to the same installation needs review.
            key = desired["hooks"][0]["command"].rsplit(" --installation-key ", 1)
            if len(key) == 2 and key[1] not in text:
                return data
            raise ValueError("owned SessionStart registration changed")
        if events.count(desired) != 1:
            raise ValueError("owned SessionStart registration changed")
        events.remove(desired)
        if not events and not prior["event"]:
            del doc["hooks"]["SessionStart"]
        if not doc["hooks"] and not prior["hooks"]:
            del doc["hooks"]
        updated = render(doc)
    elif kind == "antigravity-hook":
        doc = json_object(text)
        group = "polstools-session-start"
        group_doc = doc.get(group, {})
        events = group_doc.get("SessionStart", []) if isinstance(group_doc, dict) else None
        key = desired["command"].rsplit(" --installation-key ", 1)
        if isinstance(events, list) and desired not in events and len(key) == 2 and key[1] not in text:
            return data
        if not isinstance(events, list) or events.count(desired) != 1:
            raise ValueError("owned Antigravity SessionStart hook changed")
        events.remove(desired)
        if not events and not prior["event"]:
            del group_doc["SessionStart"]
        if not group_doc and not prior["group"]:
            del doc[group]
        updated = render(doc)
    elif kind == "cc-widget":
        doc = restore_profile_widgets(json_object(text), desired, prior)
        if doc is None:
            raise ValueError("owned Claude widget changed")
        updated = render(doc)
    elif kind == "claude-status":
        doc = json_object(text)
        if not prior.get("present") and "statusLine" not in doc:
            return data
        if doc.get("statusLine") != desired:
            raise ValueError("owned Claude status line changed")
        if prior.get("present"):
            doc["statusLine"] = prior["value"]
        else:
            del doc["statusLine"]
        updated = render(doc)
    else:
        raise ValueError("unknown setup edit")
    return encoded(updated, data)
