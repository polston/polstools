"""Standalone workflow mirror readers shared by hooks and installed widgets."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat

if __package__:
    from .external_state import external_path, fixed_external
else:
    from external_state import external_path, fixed_external

HARNESS_SESSION_VARS = (
    ("claude", ("CLAUDE_CODE_SESSION_ID",)),
    ("codex", ("CODEX_SESSION_ID", "CODEX_THREAD_ID")),
    ("antigravity", ("ANTIGRAVITY_CONVERSATION_ID",)),
)
SESSION_ENV_VARS = tuple(name for _, names in HARNESS_SESSION_VARS for name in names)


def workflow_root(env=None, home=None):
    env = os.environ if env is None else env
    if env.get("RETRO_HOME"):
        return Path(env["RETRO_HOME"])
    home = Path.home() if home is None else Path(home)
    current = home / ".local" / "share" / "retro"
    legacy = home / ".retro"

    def contains_history(root):
        store = root / "workflow"
        return any((store / name).is_file() for name in (
            "workflow.sqlite", "workflow.sqlite-journal", "workflow.sqlite-wal",
            "workflow.sqlite-shm", "nudge-state.json", "nudge-state-v2.json",
        ))

    if contains_history(legacy):
        if contains_history(current):
            raise ValueError("both workflow histories exist; select one with RETRO_HOME or --store")
        return legacy
    return current


def retro_nudge_path(env=None):
    env = os.environ if env is None else env
    store = None
    if not env.get("RETRO_HOME"):
        binding = Path(__file__).resolve().with_name("workflow-store.txt")
        try:
            mode = binding.lstat().st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(mode):
                raise ValueError("invalid workflow store binding")
            store = Path(mirror_bytes(binding)[0].decode("utf-8").strip())
            if not store.is_absolute():
                raise ValueError("workflow store binding must be absolute")
            store = fixed_external(store)
    if store is None:
        store = external_path(workflow_root(env) / "workflow")
    return fixed_external(store / "nudge-state.json")


def _parse_iso_utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def legacy_badge(*, env=None, now=None):
    env = os.environ if env is None else env
    if env.get("P_STATUSLINE_NUDGE") == "0":
        return ""
    try:
        cache_path = retro_nudge_path(env)
        info = os.lstat(cache_path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return ""
        payload = json.loads(mirror_bytes(cache_path)[0].decode("utf-8"))
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
        return ""
    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
    ):
        return ""
    current = (
        _parse_iso_utc(now)
        if isinstance(now, str)
        else (now.astimezone(timezone.utc) if isinstance(now, datetime) else datetime.now(timezone.utc))
    )
    if current is None:
        return ""
    due_count = 0
    due_raw = payload.get("due_timestamps")
    if isinstance(due_raw, list):
        for item in due_raw:
            parsed = _parse_iso_utc(item)
            if parsed is not None and parsed <= current:
                due_count += 1
    noisy_raw = payload.get("noisy_categories")
    noisy_count = (
        len([item for item in noisy_raw if isinstance(item, str) and item.strip()])
        if isinstance(noisy_raw, list)
        else 0
    )
    parts = []
    if due_count > 0:
        parts.append(f"{due_count} due")
    if noisy_count > 0:
        parts.append(f"{noisy_count} noisy")
    return f" [{', '.join(parts)}]" if parts else ""


def mirror_bytes(path):
    """Return bounded bytes and an identity tied to an observed replacement."""
    def signature(info):
        if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_size > 65536:
            raise ValueError("uncertain mirror identity")
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    before = signature(path.lstat())
    with path.open("rb") as handle:
        # Windows reports different ctime semantics for path and open-handle stat.
        # Compare ctime across the two path observations below.
        if signature(os.fstat(handle.fileno()))[:4] != before[:4]:
            raise ValueError("mirror changed")
        data = handle.read(65537)
    if len(data) != before[2] or signature(path.lstat()) != before:
        raise ValueError("mirror changed")
    return data, before + [hashlib.sha256(data).hexdigest()]


def read_nudge(store, now=None):
    """Return time-dependent observations without consulting the workflow database."""
    try:
        data = json.loads(mirror_bytes(store / "nudge-state-v2.json")[0])
        if (type(data.get("schema_version")) is not int or data["schema_version"] != 2
                or not isinstance(data.get("due_timestamps"), list)
                or not isinstance(data.get("pilot_timestamps"), list)):
            return None
        last = data["last_retro_at"]
        if last is not None and _parse_iso_utc(last) is None:
            return None
        current = now or datetime.now(timezone.utc)
        due = [_parse_iso_utc(value) for value in data["due_timestamps"]]
        pilots = [_parse_iso_utc(value) for value in data["pilot_timestamps"]]
        if None in due or None in pilots:
            return None
        try:
            coherent = mirror_bytes(store / "nudge-state.json")[1] == data["generation"]
        except (OSError, ValueError):
            coherent = False
        return {"last_retro_at": last,
                "due_count": sum(t <= current for t in due) if coherent else 0,
                "pilot_count": sum(t <= current for t in pilots) if coherent else 0}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
