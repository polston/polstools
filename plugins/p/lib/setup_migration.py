"""Import only legacy rollback entries bound to a verified historical target."""

import hashlib
from pathlib import Path

from external_state import external_path, fixed_host_config, fixed_host_config_root
from setup_edits import digest, encoded, json_object, render, text_of
from setup_runtime import legacy_receipts
from setup_state import load, read_bytes, save, setup_lock


def retain_legacy(root, backup, data):
    """Retain immutable v1 evidence without inferring a settings target."""
    from setup_state import replace
    receipt = root / "legacy" / (hashlib.sha256(data).hexdigest() + ".json")
    before = read_bytes(receipt)
    if before is not None and before != data:
        raise ValueError("retained legacy evidence changed")
    if read_bytes(backup) != data:
        raise ValueError("legacy rollback changed before import")
    replace(receipt, before, data)
    if read_bytes(receipt) != data:
        raise ValueError("retained legacy evidence failed verification")


def import_owned(root, ctl, identified=None, scope=None):
    targets = ctl.paths()
    backup = external_path(targets["rollback"])
    if not backup.is_file():
        return 0
    original = read_bytes(backup)
    rollback = ctl.load_rollback(backup)
    if original != read_bytes(backup):
        raise ValueError("legacy rollback changed while reading")
    # Unmodified v1 didn't record the settings file for each value. An
    # equality match in a different profile cannot establish ownership.
    historical = dict(rollback.get("targets", {}))
    for name, path in (identified or {}).items():
        if name not in ("claude", "codex", "ccstatusline") or not Path(path).is_absolute():
            raise ValueError("invalid original legacy target")
        target = fixed_host_config(path)
        if name in historical and historical[name] != str(target):
            raise ValueError("identified target contradicts recorded legacy path")
        historical[name] = str(target)
        targets[name] = target
    from setup_cli import default_setup_root, handler_digest, owner_for, record_for
    from setup_inventory import enabled_install
    import setup_bundle
    from workflow_badge import workflow_root
    verified_update = scope is not None and any("root" in entry for entry in scope)
    unresolved = []
    with setup_lock(root):
        retain_legacy(root, backup, original)
        raw, journal = load(root)
        signature = digest(str(backup).encode("utf-8") + b"\0" + original)
        receipts = legacy_receipts(journal.get("legacy_imports", {}))
        shared = receipts.get(signature, {})
        previous = receipts.get(digest(original), {})
        imported = journal.setdefault("legacy_imports", {}).setdefault(signature, {})
        for harness, kind in (("claude", "claude-status"), ("codex", "codex-status"),
                              ("ccstatusline", "cc-widget")):
            legacy_default = rollback["schema"] == 1 and harness in ("claude", "codex")
            if not rollback.get("managed", {}).get(harness, legacy_default):
                continue
            h = "claude" if harness == "ccstatusline" else harness
            if scope is not None and not any(entry["harness"] == h for entry in scope):
                continue
            config_file = historical.get(h) or targets[h]
            fixed_host_config(config_file)
            config = fixed_host_config_root(h, Path(config_file).parent)
            if scope is not None and not any(
                entry["harness"] == h and Path(entry["config_root"]) == config for entry in scope
            ):
                continue
            if harness in shared:
                if harness in historical and shared[harness]["target"] != historical[harness]:
                    raise ValueError("legacy target contradicts its durable import")
                continue
            # Older receipts only identify the content. Honor them for their
            # original target, or until an ambiguous rollback is identified.
            if harness in previous and (harness not in historical or
                                        historical[harness] == previous[harness]["target"]):
                continue
            bound = historical.get(harness)
            target = Path(bound) if bound and Path(bound).is_absolute() else None
            owner = owner_for(root, h, config, target)
            if owner is None:
                owner = default_setup_root() if verified_update else root
            if owner != root:
                continue
            if not bound or not Path(bound).is_absolute():
                unresolved.append(harness)
                continue
            path = fixed_host_config(bound)
            if str(path) != bound:
                unresolved.append(harness)
                continue
            if harness == "ccstatusline":
                claude = ctl.load_claude(Path(config_file))
                status = claude.get("statusLine")
                if not status or ctl.ccstatusline_config_path(status, targets) != path:
                    unresolved.append(harness)
                    continue
            try:
                identity = enabled_install(h, config)
            except (ValueError, OSError, KeyError):
                unresolved.append(harness)
                continue
            if verified_update and not any(
                entry["harness"] == h and Path(entry["config_root"]) == config
                and entry["root"] == identity["root"] and entry["version"] == identity["version"]
                for entry in scope
            ):
                continue
            key, record = record_for(journal, h, config)
            if record and kind in record["items"]:
                unresolved.append(harness)
                continue
            data = read_bytes(path)
            if data is None:
                unresolved.append(harness)
                continue
            text = text_of(data)
            if harness == "codex":
                desired = rollback["applied"]["codex"]
                prior = rollback["previous"]["codex"]
                if ctl.read_codex_status(text) != tuple(desired):
                    unresolved.append(harness)
                    continue
                restored = ctl.restore_codex_status(text, prior)
            elif harness == "claude":
                doc = json_object(text)
                desired = rollback["applied"]["claude"]
                prior = rollback["previous"]["claude"]
                if doc.get("statusLine") != desired:
                    unresolved.append(harness)
                    continue
                if prior["present"]:
                    doc["statusLine"] = prior["value"]
                else:
                    doc.pop("statusLine")
                restored = render(doc)
            else:
                desired = rollback["applied"]["cc_widget"]
                prior = rollback["previous"]["cc_widgets"]
                restored_doc = ctl.restore_profile_widgets(json_object(text), desired, prior)
                if restored_doc is None:
                    unresolved.append(harness)
                    continue
                restored = render(restored_doc)
            pointer = Path(identity["root"])
            if record is None:
                record = {"harness": h, "config_root": str(config), "items": {},
                          "identity": identity, "pointer": str(pointer),
                          "handler_digest": handler_digest(pointer), "desired": [],
                          "store": str(external_path(workflow_root() / "workflow"))}
                journal["installations"][key] = record
            setup_bundle.install(root, Path(ctl.PLUGIN_ROOT), setup_bundle.pin_python(),
                                 include_hook=setup_bundle.journal_has_hook(journal))
            if read_bytes(backup) != original or read_bytes(path) != data:
                raise ValueError("legacy settings changed during import")
            record["items"][kind] = {"kind": kind, "target": str(path), "prior": prior,
                                     "desired": desired, "original": digest(encoded(restored, data)),
                                     "applied": digest(data), "legacy": True}
            imported[harness] = {"target": str(path), "installation_key": key}
            raw = save(root, raw, journal)
            if load(root)[0] != raw:
                raise ValueError("legacy import could not be verified")
            legacy_receipts({signature: {harness: imported[harness]}})
    if unresolved:
        print("Unresolved legacy ownership:", ", ".join(unresolved))
    return int(bool(unresolved))
