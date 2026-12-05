"""Bounded hook worker. Loaded only from the pinned standalone archive."""

import hashlib
import json
from pathlib import Path
import sys

from setup_inventory import bounded, document, recorded_install, strict_json


def dispatch(root, harness, key, payload):
    if len(payload) > 65536:
        raise ValueError("hook payload exceeds limit")
    event = strict_json(payload.decode("utf-8"))
    event_name = "hookEventName" if harness == "antigravity" else "hook_event_name"
    if not isinstance(event, dict) or event.get(event_name) != "SessionStart":
        raise ValueError("invalid hook payload")
    record = document(root / "ownership.json")["installations"][key]
    if record["harness"] != harness or "session-hook" not in record["items"]:
        raise ValueError("unknown registration")
    if record.get("teardown_requested") or record["items"]["session-hook"].get("operation"):
        raise ValueError("pending hook edit")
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
    response = namespace["handle"](event, Path(record["store"]), harness)
    if response is None:
        return b"{}" if harness == "antigravity" else b""
    if not isinstance(response, dict):
        raise ValueError("invalid hook response")
    encoded = json.dumps(response, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > 4096:
        raise ValueError("hook response exceeds limit")
    return encoded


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
        from setup_journal import restore_all
        from setup_state import load, setup_lock
        if len(args) > 2:
            return 2
        with setup_lock(root):
            raw, journal = load(root)
            errors = restore_all(root, raw, journal, args[1] if len(args) == 2 else None)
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
