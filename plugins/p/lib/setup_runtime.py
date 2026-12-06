"""Bounded hook worker. Loaded only from the pinned standalone archive."""

import hashlib
import json
from pathlib import Path
import stat
import sys

from external_state import UnsafePath, external_path, fixed_external
from setup_inventory import bounded, document, recorded_install, strict_json


def dispatch(root, harness, key, payload):
    if len(payload) > 65536:
        raise ValueError("hook payload exceeds limit")
    event = strict_json(payload.decode("utf-8"))
    event_name = "hookEventName" if harness == "antigravity" else "hook_event_name"
    if not isinstance(event, dict) or event.get(event_name) != "SessionStart":
        raise ValueError("invalid hook payload")
    record = document(root / "dispatch.json")["installations"][key]
    if record["harness"] != harness:
        raise ValueError("unknown registration")
    if recorded_install(record) != record["identity"]:
        raise ValueError("installation changed")
    pointer = Path(record["pointer"])
    if not pointer.is_absolute() or pointer.resolve(strict=True) != pointer:
        raise ValueError("pointer changed")
    handler = pointer / "lib" / "session_start.py"
    code = bounded(handler)
    installed = Path(record["identity"]["root"])
    if installed != pointer:
        installed_code = bounded(installed / "lib/session_start.py")
        if hashlib.sha256(installed_code).hexdigest() != record["handler_digest"]:
            raise ValueError("installed handler differs from the recorded pointer")
    if hashlib.sha256(code).hexdigest() != record["handler_digest"]:
        raise ValueError("handler changed")
    # The digest is recorded during reconciliation and never learned at
    # session start. The handler receives the pre-parsed event and bound store.
    namespace = {"__name__": "polstools_session_start"}
    exec(compile(code, str(handler), "exec"), namespace)
    try:
        store = fixed_external(record["store"])
    except UnsafePath:
        return b"{}" if harness == "antigravity" else b""
    response = namespace["handle"](event, store, harness)
    if response is None:
        return b"{}" if harness == "antigravity" else b""
    if not isinstance(response, dict):
        raise ValueError("invalid hook response")
    encoded = json.dumps(response, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > 4096:
        raise ValueError("hook response exceeds limit")
    return encoded


def setup_directory(path):
    if path.exists() and not path.is_dir():
        raise ValueError("setup root must be a directory")
    return path


def registry_path():
    from setup_state import setup_root as default_setup_root
    return default_setup_root().parent / "known-setup-roots.json"


def registry_lock():
    from setup_state import file_lock
    return file_lock(registry_path().with_suffix(".lock"), 15)


def legacy_receipts(local):
    """Merge durable journal receipts while the caller holds the registry lock."""
    from setup_state import read_bytes, replace
    path = fixed_external(registry_path().with_name("legacy-imports.json"))
    raw = read_bytes(path)
    shared = strict_json(raw) if raw is not None else {}
    if not isinstance(shared, dict) or any(not isinstance(receipts, dict) for receipts in shared.values()):
        raise ValueError("invalid legacy import registry")
    changed = False
    for signature, receipts in local.items():
        for harness, receipt in receipts.items():
            known = shared.setdefault(signature, {})
            if harness in known and known[harness] != receipt:
                raise ValueError("conflicting legacy import receipts")
            if harness not in known:
                known[harness] = receipt
                changed = True
    if changed:
        replace(path, raw, json.dumps(shared, sort_keys=True).encode())
    return shared


def verify_empty_dispatch(root):
    try:
        path = fixed_external(root / "dispatch.json")
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("dispatch.json must be a regular file")
        mirror = document(path)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError("restore missing ownership.json to verify dispatch.json") from error
    if mirror != {"installations": {}}:
        raise ValueError("restore missing ownership.json before teardown of dispatch.json")


def teardown_owned(root, selection):
    from setup_journal import restore_all
    from setup_state import load
    raw, journal = load(root)
    if raw is None:
        verify_empty_dispatch(root)
    if journal.get("legacy_imports"):
        legacy_receipts(journal["legacy_imports"])
    for key, record in journal["installations"].items():
        if selection is None or key == selection:
            fixed_external(record["config_root"])
            # restore_all revalidates each owned target before restoring it.
    return restore_all(root, raw, journal, selection)


def registered_roots():
    from setup_state import read_bytes
    path = registry_path()
    if external_path(path) != path:
        raise ValueError("setup registry moved")
    raw = read_bytes(path)
    values = json.loads(raw) if raw is not None else []
    if not isinstance(values, list):
        raise ValueError("invalid setup registry")
    roots = set()
    for value in values:
        if not isinstance(value, str) or not Path(value).is_absolute() or external_path(value) != Path(value):
            raise ValueError("invalid registered setup directory")
        roots.add(setup_directory(Path(value)))
    return raw, roots


def update_registry(root, include):
    from setup_state import replace
    raw, roots = registered_roots()
    if include:
        if external_path(root) != root:
            raise ValueError("setup directory moved")
        roots.add(setup_directory(root))
    else:
        if root in roots and not (root / "ownership.json").exists():
            verify_empty_dispatch(root)
        roots.discard(root)
    data = json.dumps(sorted(map(str, roots))).encode() if roots else None
    replace(registry_path(), raw, data)


def entry():
    root = Path(sys.argv[0]).resolve().parent
    args = sys.argv[1:]
    if args == ["verify"]:
        import setup_journal
        return 0
    if args == ["teardown", "--verify"]:
        from setup_journal import restore_all
        return 0
    if args[:1] == ["teardown"]:
        from setup_state import load, setup_lock
        if args[1:2] == ["--installation-key"] and len(args) == 3:
            selection = args[2]
        elif len(args) <= 2:
            selection = args[1] if len(args) == 2 else None
        else:
            return 2
        with registry_lock(), setup_lock(root):
            errors = teardown_owned(root, selection)
            if not errors and not load(root)[1]["installations"]:
                update_registry(root, False)
        for issue in errors:
            print(issue, file=sys.stderr)
        return int(bool(errors))
    if len(args) != 4 or args[0] != "--harness" or args[2] != "--installation-key":
        return 2
    # The native parent bounds interpreter startup, input and work together.
    try:
        result = dispatch(root, args[1], args[3], sys.stdin.buffer.read(65537))
    except Exception:
        return 1
    sys.stdout.buffer.write(result)
    return 0
