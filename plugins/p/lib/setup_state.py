"""Private setup state and compare-before-replace persistence primitives."""

from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import tempfile
import time

from external_state import external_path
from setup_inventory import LIMIT, document, strict_json


def windows_local_appdata():
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        path = ctypes.create_unicode_buffer(32768)
        # CSIDL_LOCAL_APPDATA, current user, no creation.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, path):
            raise ValueError("local application data is unavailable")
        base = path.value
    if not Path(base).is_absolute():
        raise ValueError("local application data must be absolute")
    return Path(base)


def setup_root():
    if os.name == "nt":
        base = windows_local_appdata()
    else:
        base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    if not Path(base).is_absolute():
        raise ValueError("setup state root must be absolute")
    return external_path(Path(base) / "polstools" / "setup")


def read_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def flush_directory(directory):
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def replace(path, before, after):
    """Publish only while the canonical target and expected bytes still agree."""
    target = external_path(path)
    if target != path or read_bytes(target) != before:
        raise ValueError("target changed before staging")
    if before == after:
        return
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if after is None:
        if external_path(path) != target or read_bytes(target) != before:
            raise ValueError("target changed before removal")
        target.unlink()
    else:
        fd, name = tempfile.mkstemp(prefix=".p-setup-", dir=target.parent)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(after)
                handle.flush()
                os.fsync(handle.fileno())
            if before is not None:
                temp.chmod(target.stat().st_mode & 0o777)
            if external_path(path) != target or read_bytes(target) != before:
                raise ValueError("target changed before replacement")
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    flush_directory(target.parent)
    if read_bytes(target) != after:
        raise ValueError("target changed during verification")


class LockBusy(ValueError):
    pass


def setup_lock(root, timeout=15):
    return file_lock(root / "setup.lock", timeout)


@contextmanager
def file_lock(path, timeout):
    """Use a kernel-held lock that is released on process exit."""
    if external_path(path) != path:
        raise ValueError("lock target moved")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if external_path(path) != path:
        raise ValueError("lock target moved")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = time.monotonic() + timeout
        while True:
            try:
                acquire()
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockBusy("lock is busy")
                time.sleep(0.05)
        yield


def load(root):
    path = external_path(root / "ownership.json")
    if path != root / "ownership.json":
        raise ValueError("ownership journal moved")
    raw = read_bytes(path)
    if raw is None:
        return None, {"version": 1, "installations": {}}
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate ownership journal key")
        return obj
    data = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("installations"), dict):
        raise ValueError("unrecognized setup journal")
    receipts = data.get("torn_down_keys", [])
    if not isinstance(receipts, list) or not all(isinstance(key, str) for key in receipts):
        raise ValueError("invalid teardown receipts")
    for record in data["installations"].values():
        if (not isinstance(record, dict) or not isinstance(record.get("items"), dict)
                or not all(isinstance(item, dict) for item in record["items"].values())
                or not isinstance(record.get("pending_selection", []), list)
                or not isinstance(record.get("apply_order", []), list)):
            raise ValueError("unrecognized installation ownership record")
    return raw, data


def dispatch_records(data):
    active = {}
    prospective = {}
    for key, record in data["installations"].items():
        hook = record["items"].get("session-hook")
        pending = any(name == "session-hook" for name, _ in record.get("pending_selection", []))
        if record.get("teardown_requested") or (hook is None and not pending):
            continue
        fields = ("harness", "config_root", "pointer", "handler_digest", "store")
        entry = {field: record[field] for field in fields if field in record}
        identity = record.get("identity", {})
        entry["identity"] = {field: identity[field] for field in
                             ("id", "root", "version", "inventory_reader") if field in identity}
        prospective[key] = entry
        if hook is not None and not hook.get("operation"):
            active[key] = entry
    # Check capacity before a pending hook can change its host file.
    dispatch_bytes(prospective)
    return active


def dispatch_bytes(records):
    result = json.dumps({"installations": records}, sort_keys=True, separators=(",", ":"),
                        allow_nan=False).encode()
    if len(result) > LIMIT:
        raise ValueError("dispatch records exceed hook reader size limit")
    return result


def publish_dispatch(path, previous, records):
    encoded = dispatch_bytes(records)
    if previous != encoded:
        replace(path, previous, encoded)
    if document(path) != {"installations": records}:
        raise ValueError("dispatch records failed hook reader verification")
    return encoded


def save(root, previous, data):
    encoded = (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()
    path = root / "dispatch.json"
    if external_path(path) != path:
        raise ValueError("dispatch file moved")
    active = dispatch_records(data)
    if path.exists() and not path.is_file():
        raise ValueError("dispatch target must be a regular file")
    prior = read_bytes(path)
    # Revoke removed hooks before journal publication. Activate new hooks only
    # after durable ownership. A retry can finish either interrupted write.
    if prior is not None:
        try:
            existing = strict_json(prior)["installations"]
            if not isinstance(existing, dict):
                raise ValueError("invalid dispatch registrations")
        except (ValueError, KeyError, TypeError, RecursionError):
            journal_raw, _ = load(root)
            if previous is None or journal_raw != previous:
                raise ValueError("verified ownership required to repair dispatch")
            # Unreadable mirrors authorize no hooks until ownership is durable.
            existing = {}
        if existing.keys() - active.keys():
            if read_bytes(root / "ownership.json") != previous:
                raise ValueError("ownership journal changed before revocation")
            retained = {key: existing[key] for key in existing if key in active}
            prior = publish_dispatch(path, prior, retained)
    replace(root / "ownership.json", previous, encoded)
    publish_dispatch(path, prior, active)
    return encoded
