"""Helpers shared by the updater, the doctor and the adapters.

Copied from bin/p-update and bin/p-doctor so both can later use one definition.
"""
from __future__ import annotations

from external_state import external_path

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

PARTIAL_SUFFIX = ".p-update-partial"
SNAPSHOT_RETENTION_SECONDS = 30 * 24 * 3600
CONTENT_IGNORED_PARTS = {"__pycache__", ".in_use", ".git", ".DS_Store"}


def run_utf8(argv, **kwargs):
    """Run like subprocess.run, decoding text as strict UTF-8 in this thread.

    On Windows, text-mode capture decodes inside communicate()'s reader
    threads, where a decode error is printed and dropped and the output comes
    back as None. Capturing bytes and decoding here raises UnicodeDecodeError
    to the caller on every platform.
    """
    encoding = kwargs.pop("encoding", None)
    text = kwargs.pop("text", False) or encoding is not None
    if not text:
        return subprocess.run(argv, **kwargs)
    encoding = encoding or "utf-8"
    if isinstance(kwargs.get("input"), str):
        kwargs["input"] = kwargs["input"].encode(encoding)
    completed = subprocess.run(argv, **kwargs)
    for name in ("stdout", "stderr"):
        value = getattr(completed, name)
        if isinstance(value, bytes):
            value = value.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
            setattr(completed, name, value)
    return completed


def _is_file(path):
    try:
        return Path(path).is_file()
    except OSError:
        return False


def find_executable(name, prefix, extra_candidates=()):
    """Locate a harness executable.

    An override environment variable (prefix + NAME) wins and must name a
    file. Otherwise PATH, then ~/.local/bin/<name> on POSIX, then the
    extra_candidates paths (the platform fallbacks the adapter knows).
    """
    override = os.environ.get(prefix + name.upper())
    if override:
        candidate = Path(override)
        return str(candidate) if _is_file(candidate) else None
    found = shutil.which(name)
    if found:
        return found
    if os.name != "nt":
        candidate = Path.home() / ".local" / "bin" / name
        if _is_file(candidate):
            return str(candidate)
    return next((str(path) for path in map(Path, extra_candidates) if _is_file(path)), None)


def tree_digest(root):
    """Map each file under root (POSIX relative path) to its SHA-256.

    Harness bookkeeping (in-use markers, bytecode caches, VCS metadata) is not
    plugin content and is ignored.
    """
    root = Path(root)
    digest = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (
            any(part in CONTENT_IGNORED_PARTS for part in relative.parts)
            or path.suffix == ".pyc"
            or not path.is_file()
        ):
            continue
        digest[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def atomic_copytree(source, target):
    """Copy source to target so target is either absent or complete."""
    source, target = Path(source), external_path(target)
    staging = target.with_name(target.name + PARTIAL_SUFFIX)
    external_path(staging)
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging, symlinks=True)
    os.replace(staging, external_path(target))


def snapshot_child(root, name):
    directory = external_path(root)
    child = directory / name
    if not name or Path(name).name != name or child.resolve().parent != directory or child.is_symlink():
        raise ValueError("snapshot path escaped its owned directory")
    if child.exists() and getattr(child.lstat(), "st_file_attributes", 0) & 0x400:
        raise ValueError("snapshot cannot be a reparse point")
    return child


def _snapshots(root):
    """Complete version directories; staging copies are never snapshots."""
    root = Path(root)
    if not root.is_dir():
        return []
    for stale in root.glob("*" + PARTIAL_SUFFIX):
        shutil.rmtree(snapshot_child(root, stale.name), ignore_errors=True)
    return sorted(path for path in root.iterdir() if path.is_dir())


def prune_superseded(roots, keep, ledger, now=None):
    """Delete version directories superseded longer ago than the retention window.

    A version is first recorded in the ledger file when it is found no longer
    in keep; it is removed from every root once that record is older than
    SNAPSHOT_RETENTION_SECONDS. Versions in keep are never removed. Returns
    the pruned version names, sorted.
    """
    now = time.time() if now is None else now
    roots = [external_path(root) for root in roots]
    ledger_path = external_path(ledger)
    from setup_state import read_bytes, replace
    from .source import _rmtree
    previous = read_bytes(ledger_path)
    recorded = json.loads(previous) if previous is not None else {}
    if not isinstance(recorded, dict) or any(type(value) not in (int, float) for value in recorded.values()):
        raise ValueError("unrecognized snapshot retention ledger")
    present = {path.name for root in roots for path in _snapshots(root)}
    recorded = {name: when for name, when in recorded.items() if name in present and name not in keep}
    pruned = []
    failed = []
    for name in sorted(present - set(keep)):
        first_seen = recorded.setdefault(name, now)
        if now - first_seen >= SNAPSHOT_RETENTION_SECONDS:
            targets = [snapshot_child(root, name) for root in roots]
            for target in targets:
                if target.exists():
                    try:
                        _rmtree(target)
                    except OSError:
                        pass  # Another root can still be cleaned up.
            if any(target.exists() or target.is_symlink() for target in targets):
                failed.append(name)
                continue
            recorded.pop(name)
            pruned.append(name)
    payload = (json.dumps(recorded, indent=2, sort_keys=True) + "\n").encode()
    replace(ledger_path, previous, payload)
    if failed:
        raise OSError("could not remove expired snapshots: " + ", ".join(failed))
    return pruned
