"""The source store: p obtained once, into a directory the updater owns.

Layout under the root:

    marketplace/                              the marketplace every harness is pointed at
      .claude-plugin/marketplace.json         catalog for Claude Code
      .agents/plugins/marketplace.json        catalog for Codex
      snapshots/<commit>/                     one immutable shallow clone per commit

Each catalog is the obtained commit's own, with only p's source rewritten to
point at that commit's snapshot. A complete snapshot never changes, so a
session that loads from one keeps valid files after later updates.
"""
from __future__ import annotations

import contextlib
import errno
import json
from urllib.parse import urlsplit, urlunsplit
import re
import os
from pathlib import Path
import shutil
import stat
import tempfile
import sys

from external_state import UnsafePath, external_path

from . import common
from .base import Source

PLUGIN_NAME = "p"
COMPLETE_MARKER = ".p-complete"
LOCK_NAME = "update.lock"
LEDGER_NAME = "snapshots-superseded.json"
CLAUDE_CATALOG = Path(".claude-plugin") / "marketplace.json"
AGENTS_CATALOG = Path(".agents") / "plugins" / "marketplace.json"


class SourceError(RuntimeError):
    """The source could not be obtained; the message says why."""


class LockHeld(SourceError):
    """Another update run holds the lock."""


def state_root(env=None):
    """The owned root: P_UPDATE_STATE_DIR, else the per-platform default."""
    env = os.environ if env is None else env
    override = env.get("P_UPDATE_STATE_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = env.get("LOCALAPPDATA")
        base = Path(base) if base else Path.home() / "AppData" / "Local"
        return base / "p" / "update"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "p" / "update"
    xdg = env.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "p" / "update"


def read_defaults(plugin_root):
    """(remote, ref) from the plugin's profiles/update-source.json."""
    path = Path(plugin_root) / "profiles" / "update-source.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data["remote"]), str(data["ref"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SourceError("the default update source could not be read (%s)" % type(error).__name__)


def _git(run, argv):
    try:
        return run(
            ["git"] + argv,
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
    except FileNotFoundError:
        raise SourceError("git is not available")
    except UnicodeDecodeError:
        raise SourceError("git printed output that is not UTF-8")


COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def shown_remote(remote):
    """A remote as output may name it: a URL without any login part, a local
    path by its final name only."""
    text = str(remote)
    if "://" in text:
        parts = urlsplit(text)
        host = parts.hostname or ""
        if parts.port:
            host = "%s:%d" % (host, parts.port)
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    if re.match(r"^[^/\@:]+@[^/\:]+:", text):  # login@host:path
        return text.split("@", 1)[1]
    return Path(text).name or text


def resolve_commit(remote, ref, run=common.run_utf8):
    """The full commit id a branch or tag of the remote points at."""
    done = _git(run, [
        "ls-remote", remote,
        "refs/heads/" + ref, "refs/tags/" + ref, "refs/tags/" + ref + "^{}",
    ])
    if done.returncode != 0:
        raise SourceError("the remote %s could not be reached" % shown_remote(remote))
    found = {}
    for line in (done.stdout or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            found[parts[1]] = parts[0]
    # A branch wins; an annotated tag's peeled commit beats the tag object.
    for name in ("refs/heads/" + ref, "refs/tags/" + ref + "^{}", "refs/tags/" + ref):
        if name in found:
            # The id names a directory later, so it must be a commit id and
            # nothing else.
            if not COMMIT_ID.fullmatch(found[name]):
                raise SourceError(
                    "the remote %s answered with something that is not a commit id"
                    % shown_remote(remote))
            return found[name]
    raise SourceError("the remote %s has no branch or tag %s" % (shown_remote(remote), ref))


def _rmtree(path):
    def writable(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(str(path), onerror=writable)


def _read_version(plugin_json):
    try:
        return str(json.loads(plugin_json.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError, TypeError):
        raise SourceError("the obtained copy of p has no readable version")


def _external(path):
    try:
        return external_path(path)
    except UnsafePath as error:
        raise SourceError(str(error)) from error


def _write_atomic(path, text):
    path = _external(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".p-update-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if _external(path) != path:
            raise SourceError("source store destination moved during publication")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _rewritten_catalog(snapshot, relative, commit):
    """The snapshot's catalog text with only p's source rewritten."""
    try:
        catalog = json.loads((snapshot / relative).read_text(encoding="utf-8"))
        entries = catalog["plugins"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SourceError("the obtained copy has no readable %s" % relative.as_posix())
    target = "./snapshots/%s/plugins/p" % commit
    for entry in entries:
        if isinstance(entry, dict) and entry.get("name") == PLUGIN_NAME:
            if isinstance(entry.get("source"), dict):
                entry["source"]["path"] = target
            else:
                entry["source"] = target
            break
    else:
        raise SourceError("the obtained copy lists no plugin named %s" % PLUGIN_NAME)
    return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


def _complete_snapshot(snapshots, remote, ref, commit, run):
    snapshot = snapshots / commit
    if (snapshot / COMPLETE_MARKER).is_file():
        return snapshot
    _external(snapshots).mkdir(parents=True, exist_ok=True)
    staging = snapshots / (commit + common.PARTIAL_SUFFIX)
    for leftover in (staging, snapshot):
        if leftover.exists():
            _rmtree(leftover)
    try:
        done = _git(run, [
            "-c", "core.autocrlf=false",
            "clone", "--quiet", "--depth", "1", "--branch", ref, remote, str(staging),
        ])
        if done.returncode != 0:
            raise SourceError("the remote %s could not be copied at %s" % (shown_remote(remote), ref))
        head = _git(run, ["-C", str(staging), "rev-parse", "HEAD"])
        if head.returncode != 0 or (head.stdout or "").strip() != commit:
            raise SourceError("the remote %s changed while it was being copied; run again" % shown_remote(remote))
        (staging / COMPLETE_MARKER).write_text(commit + "\n", encoding="utf-8")
        os.replace(str(staging), str(_external(snapshot)))
    except BaseException:
        if staging.exists():
            _rmtree(staging)
        raise
    return snapshot


def obtain(root, remote, ref, run=common.run_utf8):
    """Obtain the remote's ref into the owned root and point the catalog at it."""
    root = _external(root)
    commit = resolve_commit(remote, ref, run)
    marketplace = root / "marketplace"
    snapshot = _complete_snapshot(marketplace / "snapshots", remote, ref, commit, run)
    plugin_dir = snapshot / "plugins" / "p"
    version = _read_version(plugin_dir / "plugin.json")
    catalogs = {
        relative: _rewritten_catalog(snapshot, relative, commit)
        for relative in (CLAUDE_CATALOG, AGENTS_CATALOG)
    }
    for relative, text in catalogs.items():
        path = marketplace / relative
        try:
            if path.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        _write_atomic(path, text)
    return Source(snapshot, plugin_dir, marketplace, version, commit)


def _publish_lock(name, path, marker):
    try:
        os.link(name, _external(path))
        return
    except OSError as error:
        unsupported = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}
        if error.errno not in unsupported and getattr(error, "winerror", None) not in {1, 50, 1175}:
            raise

    # Publish the already flushed intent in one step. A pending sidecar
    # cannot prove ownership if v1 creates the sentinel before we do.
    destination = _external(path)
    if os.name == "nt":
        os.rename(name, destination)  # Windows refuses an existing destination.
        return

    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(name), -100, os.fsencode(destination), 1)
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(name), os.fsencode(destination), 4)
    else:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@contextlib.contextmanager
def lock(root):
    """Serialize new updaters and retain the exclusive sentinel understood by v1."""
    from setup_state import LockBusy, file_lock
    root = _external(root)
    path = _external(root / LOCK_NAME)
    if path != root / LOCK_NAME:
        raise SourceError("source lock path moved")
    marker = b"polstools source update lock v2\n"
    try:
        with file_lock(root / "update.guard", timeout=0):
            if path.exists():
                if path.read_bytes() != marker:
                    raise LockHeld("another p update is running")
                # All writers of this marker hold the kernel lock. Acquiring
                # it proves the prior v2 owner exited; an empty v1 lock is
                # deliberately never reclaimed.
                _external(path).unlink()
            fd, name = tempfile.mkstemp(prefix=".update-intent-", dir=root)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(marker)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    _publish_lock(name, path, marker)
                except FileExistsError as error:
                    raise LockHeld("another p update is running") from error
                except OSError as error:
                    raise SourceError("source store cannot publish its exclusive lock") from error
            finally:
                Path(name).unlink(missing_ok=True)
            try:
                yield
            finally:
                if _external(path).read_bytes() == marker:
                    path.unlink()
    except LockBusy as error:
        raise LockHeld("another p update is running") from error


def _current_commit(root):
    """The commit the catalog points at, or None."""
    try:
        catalog = json.loads((Path(root) / "marketplace" / CLAUDE_CATALOG).read_text(encoding="utf-8"))
        for entry in catalog["plugins"]:
            if entry.get("name") == PLUGIN_NAME:
                parts = str(entry["source"]).split("/")
                return parts[2] if len(parts) > 2 and parts[1] == "snapshots" else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _normalized(path):
    try:
        resolved = Path(str(path)).resolve()
    except (OSError, RuntimeError):
        resolved = Path(str(path)).absolute()
    return os.path.normcase(str(resolved))


def _inside(child, parent):
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def prune(root, keep, now=None):
    """Remove snapshots superseded for 30 days. A snapshot is kept when it is
    the catalog's current one, when it is named in keep (by commit id or by its
    path), or when any path in keep lies inside it."""
    root = _external(root)
    snapshots = root / "marketplace" / "snapshots"
    keep = [str(item) for item in keep]
    protected = set(keep)
    current = _current_commit(root)
    if current:
        protected.add(current)
    if snapshots.is_dir():
        kept_paths = [_normalized(item) for item in keep]
        for snapshot in snapshots.iterdir():
            here = _normalized(snapshot)
            if snapshot.is_dir() and any(_inside(item, here) for item in kept_paths):
                protected.add(snapshot.name)
    pruned = common.prune_superseded([snapshots], protected, root / LEDGER_NAME, now=now)
    for name in pruned:
        # git object files are read-only on Windows, which the shared helper
        # cannot delete; finish the removal here.
        if (snapshots / name).exists():
            _rmtree(common.snapshot_child(snapshots, name))
    return pruned
