"""Reconcile durable per-item intent with the observed host file."""

from pathlib import Path

from external_state import fixed_external, fixed_host_config
from setup_edits import apply_edit, digest, encoded, json_object, render, restore_edit, text_of
from setup_inventory import LIMIT
from setup_state import read_bytes, replace, save


HOST_KINDS = {"session-hook", "antigravity-hook", "claude-status", "cc-widget", "codex-status"}


def validated_target(kind, path):
    return fixed_host_config(path) if kind in HOST_KINDS else fixed_external(path)


def canonical_target(item):
    path = Path(item["target"])
    if not path.is_absolute() or validated_target(item["kind"], path) != path:
        raise ValueError("recorded setup target moved")
    return path


def settle(root, raw, journal, record, name):
    item = record["items"][name]
    target = canonical_target(item)
    data = read_bytes(target)
    operation = item.get("operation")
    if not operation:
        if digest(data) != item["applied"]:
            # Reconstructing a restoration without writing tests ownership of
            # the individual entry even after unrelated host changes.
            if digest(data) == item["original"]:
                raise ValueError("owned configuration reverted independently")
            if restore_edit(data, item) == data:
                raise ValueError("owned entry was independently removed")
        return raw
    if digest(data) == operation["before"]:
        if operation["action"] == "restore":
            after = restore_edit(data, item)
        else:
            change = apply_edit(item["kind"], data, item["desired"])
            if change is None:
                raise ValueError("pending setup edit no longer has an original")
            after, _ = change
        # An older pending intent can name the former whole-document rendering.
        # Only replay those bytes when the durable intent authenticates them.
        if (digest(after) != operation["after"] and after is not None
                and item["kind"] in ("session-hook", "antigravity-hook", "claude-status", "cc-widget")):
            after = encoded(render(json_object(text_of(after))), data)
        if digest(after) != operation["after"]:
            raise ValueError("pending setup edit has changed")
        replace(target, data, after, host_config=item["kind"] in HOST_KINDS)
    elif digest(data) != operation["after"]:
        raise ValueError("pending setup edit conflicts with the host file")
    if digest(read_bytes(target)) != operation["after"]:
        raise ValueError("host write could not be verified")
    if operation["action"] == "restore":
        del record["items"][name]
    else:
        del item["operation"]
    return save(root, raw, journal)


def prepare(root, raw, journal, record, surfaces):
    """Record the complete selection and expected host bytes before any edit."""
    for name, item in list(record["items"].items()):
        if item.get("operation"):
            raw = settle(root, raw, journal, record, name)
    if record.get("pending_selection"):
        raw = finish_selection(root, raw, journal, record)
    virtual = {}
    pending = []
    for name, kind, target, desired in surfaces:
        target = validated_target(kind, target)
        if name in record["items"]:
            if target != canonical_target(record["items"][name]):
                raise ValueError(f"{name} is owned in a different target file; tear it down first")
            raw = settle(root, raw, journal, record, name)
            continue
        before = virtual[target] if target in virtual else read_bytes(target)
        change = apply_edit(kind, before, desired)
        if change is None:
            continue
        after, item = change
        if len(after) > LIMIT:
            raise ValueError("edited settings exceed reader size limit")
        item.update(target=str(target), operation={"action": "apply",
                    "before": item["original"], "after": item["applied"]})
        pending.append([name, item])
        virtual[target] = after
    record["pending_selection"] = pending
    record["desired"] = sorted(set(record["desired"]) | {name for name, *_ in surfaces})
    raw = save(root, raw, journal)
    return finish_selection(root, raw, journal, record)


def finish_selection(root, raw, journal, record):
    while record.get("pending_selection"):
        name, item = record["pending_selection"].pop(0)
        if name in record["items"]:
            raise ValueError("pending selection overlaps existing ownership")
        record["items"][name] = item
        record.setdefault("apply_order", []).append(name)
        raw = save(root, raw, journal)
        raw = settle(root, raw, journal, record, name)
    return raw


def apply(root, raw, journal, record, name, kind, target, desired):
    if name in record["items"]:
        return settle(root, raw, journal, record, name)
    target = validated_target(kind, target)
    before = read_bytes(target)
    change = apply_edit(kind, before, desired)
    if change is None:
        return raw
    _, item = change
    item.update(target=str(target), operation=dict(action="apply", before=item["original"],
                                                   after=item["applied"]))
    record["items"][name] = item
    raw = save(root, raw, journal)
    return settle(root, raw, journal, record, name)


def teardown(root, raw, journal, record, name):
    item = record["items"][name]
    if item.get("operation"):
        if item["operation"]["action"] == "apply":
            # A crash before publication can be cancelled without replaying it.
            if digest(read_bytes(canonical_target(item))) == item["original"]:
                del record["items"][name]
                return save(root, raw, journal)
        raw = settle(root, raw, journal, record, name)
        if name not in record["items"]:
            return raw
    target = canonical_target(item)
    before = read_bytes(target)
    after = restore_edit(before, item)
    item["operation"] = dict(action="restore", before=digest(before), after=digest(after))
    raw = save(root, raw, journal)
    return settle(root, raw, journal, record, name)


def restore_all(root, raw, journal, selection=None):
    if selection is not None and selection not in journal["installations"]:
        if selection in journal.get("torn_down_keys", []):
            return []
        return ["unknown installation key: " + selection]
    issues = []
    for key in list(journal["installations"]):
        record = journal["installations"][key]
        if selection is not None and key != selection:
            continue
        if not record.get("teardown_requested"):
            record["teardown_requested"] = True
            record.pop("pending_selection", None)
            raw = save(root, raw, journal)
        names = list(reversed(record.get("apply_order", [])))
        names.extend(name for name in record["items"] if name not in names)
        for name in names:
            if name not in record["items"]:
                continue
            try:
                raw = teardown(root, raw, journal, record, name)
            except (OSError, ValueError) as error:
                issues.append(str(error))
                # Disk may contain a newly written intent. Continue only from
                # the verified copy, never from an uncommitted in-memory edit.
                from setup_state import load
                raw, journal = load(root)
                record = journal["installations"][key]
        if not record["items"]:
            receipts = journal.setdefault("torn_down_keys", [])
            if key not in receipts:
                receipts.append(key)
            del journal["installations"][key]
            raw = save(root, raw, journal)
    return issues
