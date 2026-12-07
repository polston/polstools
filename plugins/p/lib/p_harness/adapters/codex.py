"""The Codex adapter: everything the updater and the doctor know about Codex.

Codex copies a plugin into a versioned cache directory on `plugin add`, and a
reinstall (`plugin remove`, then `plugin add`) replaces that cache, so every
existing p snapshot is first copied to a durable recovery directory and any
removed version is restored afterwards. A marker file records that p was
removed and not yet added back, so a later run can finish an interrupted
reinstall.
"""
from __future__ import annotations

from collections import ChainMap
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from external_state import external_path
from p_harness import base, common
from p_harness.common import PARTIAL_SUFFIX, SNAPSHOT_RETENTION_SECONDS  # noqa: F401

PLUGIN_ID = "p@polstools"
MARKETPLACE = "polstools"
LIST_ARGS = ("plugin", "list", "--marketplace", MARKETPLACE, "--json")
COMMAND_TIMEOUT = 600  # seconds for one Codex command
QUERY_TIMEOUT = 60     # seconds for a Codex read
NATIVE_REGION_BEGIN = "# p-skill-activation begin"
CONFIG_TABLE_RE = re.compile(
    r"""^\s*\[\s*(plugins|hooks\s*\.\s*state)\s*\.\s*(?:"([^"]+)"|'([^']+)')\s*\]"""
)
_LIB_ROOT = Path(__file__).resolve().parents[2]


Check = base.Check


# ---- locations -----------------------------------------------------------

def _setting(env, key):
    """An environment value: the context's mapping first, then the process."""
    return (env or {}).get(key) or os.environ.get(key)


def codex_home(env=None):
    return Path(_setting(env, "CODEX_HOME") or (Path.home() / ".codex"))


def cache_root(env=None):
    """Where Codex keeps p's versioned cache copies."""
    return codex_home(env) / "plugins" / "cache" / MARKETPLACE / "p"


def state_root(env=None):
    return codex_home(env) / "p-update"


def backup_root(env=None):
    return state_root(env) / "cache-snapshots"


def readd_marker(env=None):
    """Present while p has been removed from Codex and not yet added back."""
    return state_root(env) / "codex-readd-pending"


def installed_root(item, env=None):
    """The directory Codex loads an installed plugin from: an explicit
    installed-path field, else the versioned cache copy. `source.path` is where
    the plugin came from, never what is installed."""
    explicit = item.get("installedPath")
    if explicit:
        return str(explicit)
    version = item.get("version")
    if not version:
        return ""
    name = item.get("name") or str(item.get("pluginId") or "").split("@", 1)[0] or "p"
    marketplace = item.get("marketplaceName") or MARKETPLACE
    home = codex_home(env)
    return str(home / "plugins" / "cache" / marketplace / name / str(version))


def windows_candidates(env=None):
    local = Path(_setting(env, "LOCALAPPDATA") or Path.home())
    return [local / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"]


# ---- cache snapshots -----------------------------------------------------

def reconcile_cache_versions(cache, backup):
    cache, backup = Path(cache), Path(backup)
    restored = []
    if not backup.is_dir():
        return restored
    external_path(cache).mkdir(parents=True, exist_ok=True)
    common._snapshots(cache)
    for source in common._snapshots(backup):
        target = cache / source.name
        if not target.exists():
            common.atomic_copytree(source, target)
            restored.append(source.name)
    return restored


@contextmanager
def preserve_cache_versions(cache, backup):
    cache, backup = Path(cache), Path(backup)
    reconcile_cache_versions(cache, backup)
    external_path(backup).mkdir(parents=True, exist_ok=True)
    for source in common._snapshots(cache):
        target = backup / source.name
        if not target.exists():
            common.atomic_copytree(source, target)
    try:
        yield
    finally:
        reconcile_cache_versions(cache, backup)


def prune_superseded_snapshots(cache, backup, keep, now=None):
    """Delete snapshots superseded longer ago than the retention window from
    the cache and the recovery directory; versions in keep are never removed."""
    return common.prune_superseded(
        [cache, backup], keep, Path(backup) / "superseded.json", now=now
    )


# ---- reading Codex -------------------------------------------------------

def _label(argv):
    return " ".join([Path(str(argv[0])).stem] + [base._shown(a) for a in argv[1:]])


def _run(ctx, argv, mutates=False, timeout=COMMAND_TIMEOUT):
    try:
        completed = ctx.run(
            argv, mutates=mutates, text=True, encoding="utf-8",
            capture_output=True, check=False, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise base.AdapterError(
            "%s did not finish within %d seconds" % (_label(argv), timeout)
        ) from error
    except UnicodeError as error:
        raise base.AdapterError("%s output is not valid UTF-8" % _label(argv)) from error
    except OSError as error:
        raise base.AdapterError("%s could not be run" % _label(argv)) from error
    if completed.returncode != 0:
        raise base.AdapterError("%s exited %d" % (_label(argv), completed.returncode))
    return completed


def _run_json(ctx, argv):
    completed = _run(ctx, argv, timeout=QUERY_TIMEOUT)
    try:
        return json.loads(completed.stdout)
    except ValueError as error:
        raise base.AdapterError("%s returned invalid JSON" % _label(argv)) from error


def native_region_present(env=None):
    """True when Codex config holds p's skill-activation region, which lists
    exact skill paths inside one cached p version."""
    merged = dict(os.environ)
    merged.update(env or {})
    spec = importlib.util.spec_from_file_location(
        "skill_activation_for_codex_adapter", str(_LIB_ROOT / "skill_activation.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        text = module.codex_config_path(merged).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return False
    return any(line.rstrip() == NATIVE_REGION_BEGIN for line in text.splitlines())


def _same_directory(first, second):
    def norm(value):
        try:
            return os.path.normcase(str(Path(value).resolve()))
        except OSError:
            return os.path.normcase(str(value))
    return norm(first) == norm(second)


def normalize_plugins(payload, env=None):
    """The listing as the doctor reads it: id, version, enabled, root, scope."""
    if not isinstance(payload, dict) or not isinstance(payload.get("installed"), list):
        raise ValueError("Codex plugin list JSON must contain installed[]")
    return [{
        "id": item.get("pluginId") or item.get("id") or "",
        "version": item.get("version") or "",
        "enabled": bool(item.get("enabled")),
        "root": installed_root(item, env),
        "scope": "user",
    } for item in payload["installed"] if isinstance(item, dict)]


# ---- config checks -------------------------------------------------------

def codex_config_ids(path):
    """Plugin IDs Codex config.toml still holds plugin or hook-state tables for."""
    ids = set()
    with Path(path).open(encoding="utf-8-sig") as handle:
        for line in handle:
            match = CONFIG_TABLE_RE.match(line)
            if match:
                key = match.group(2) or match.group(3)
                ids.add(key.split(":", 1)[0] if "state" in match.group(1) else key)
    return ids


def codex_config_checks(path):
    path = Path(path)
    if not path.is_file():
        return [Check("codex.config_state", "PASS", "Codex has no config file to hold stale p state")]
    try:
        ids = codex_config_ids(path)
    except (OSError, UnicodeError):
        return [Check("codex.config_state", "ERROR", "Codex config cannot be read")]
    obsolete = sorted(item for item in ids if item.endswith("@polstools") and item != PLUGIN_ID)
    if not obsolete:
        return [Check(
            "codex.config_state", "PASS",
            "Codex config holds no plugin or hook state for obsolete polstools IDs",
        )]
    return [Check(
        "codex.config_state", "FAIL",
        "Codex config still holds plugin or hook-state tables for obsolete IDs: %s"
        % ", ".join(obsolete),
        "With Codex closed, delete the [plugins.\"<id>\"] and [hooks.state.\"<id>:...\"] "
        "tables for those IDs from Codex config.toml.",
    )]


# ---- the adapter ---------------------------------------------------------

class CodexAdapter(base.HarnessAdapter):
    setup_harness = "codex"
    name = "codex"
    label = "Codex"
    doctor_order = 20
    list_command = " ".join(LIST_ARGS)

    def locate(self, ctx):
        extras = windows_candidates(ctx.env) if os.name == "nt" else []
        found = common.find_executable(self.name, ctx.prefix, extras)
        if found:
            for candidate in extras:
                try:
                    if Path(found) == candidate or (candidate.is_file() and candidate.samefile(found)):
                        from setup_inventory import checked_codex_executable, windows_codex_roots
                        roots = windows_codex_roots(ChainMap(ctx.env, os.environ))
                        resolved = checked_codex_executable(found, roots)
                        return str(resolved) if resolved.is_file() else None
                except (OSError, ValueError):
                    return None
        return found

    def copies(self, ctx, exe):
        payload = _run_json(ctx, [exe, *LIST_ARGS])
        items = payload.get("installed") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise base.AdapterError("Codex plugin list has an unsupported shape")
        found = [i for i in items if isinstance(i, dict) and i.get("pluginId") == PLUGIN_ID]
        if len(found) > 1:
            raise base.AdapterError("Codex reports %d p installations" % len(found))
        return [
            base.Copy(str(item.get("version") or ""), installed_root(item, ctx.env), None)
            for item in found
        ]

    def plugins(self, ctx, exe):
        payload = _run_json(ctx, [exe, *LIST_ARGS])
        try:
            return normalize_plugins(payload, ctx.env)
        except ValueError as error:
            raise base.AdapterError("Codex plugin list has an unsupported shape") from error

    def expected_version(self, ctx, exe):
        payload = _run_json(ctx, [exe, "plugin", "marketplace", "list", "--json"])
        rows = payload.get("marketplaces") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise base.AdapterError("Codex marketplace list has an unsupported shape")
        row = next((r for r in rows if isinstance(r, dict) and r.get("name") == MARKETPLACE), None)
        source = row.get("marketplaceSource") if row else None
        if isinstance(source, dict) and source.get("sourceType") == "local":
            return base.marketplace_version(row.get("root") or "")
        return None

    def needs_recovery(self, ctx, exe):
        """True when an earlier update removed p and never added it back."""
        if not readd_marker(ctx.env).is_file():
            return False
        try:
            return self.copies(ctx, exe) == []
        except base.AdapterError:
            return False

    def _repoint_marketplace(self, ctx, exe, source):
        payload = _run_json(ctx, [exe, "plugin", "marketplace", "list", "--json"])
        rows = payload.get("marketplaces") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise base.AdapterError("Codex marketplace list has an unsupported shape")
        row = next(
            (r for r in rows if isinstance(r, dict) and r.get("name") == MARKETPLACE), None
        )
        return row, lambda: self._apply_marketplace(ctx, exe, source, row)

    def _apply_marketplace(self, ctx, exe, source, row):
        if row is not None and _same_directory(row.get("root") or "", source.marketplace_root):
            return
        if row is not None:
            _run(ctx, [exe, "plugin", "marketplace", "remove", MARKETPLACE], mutates=True)
        _run(ctx, [exe, "plugin", "marketplace", "add", str(source.marketplace_root)], mutates=True)

    def _readd(self, ctx, exe, apply_marketplace, marker):
        try:
            apply_marketplace()
            _run(ctx, [exe, "plugin", "add", PLUGIN_ID], mutates=True)
        except base.AdapterError as error:
            raise base.AdapterError(
                "%s after p was removed, so Codex has no p installed now; "
                "run `codex plugin add %s` once the cause is fixed" % (error, PLUGIN_ID)
            ) from error
        if not ctx.dry_run:
            marker.unlink(missing_ok=True)

    def install(self, ctx, exe, source, copies):
        env = ctx.env
        cache, backup, marker = cache_root(env), backup_root(env), readd_marker(env)
        if not copies:
            if not marker.is_file():
                raise base.AdapterError("Codex has no p installed and no interrupted update to finish")
            _, apply_marketplace = self._repoint_marketplace(ctx, exe, source)
            if ctx.dry_run:
                self._readd(ctx, exe, apply_marketplace, marker)
                return
            reconcile_cache_versions(cache, backup)
            try:
                self._readd(ctx, exe, apply_marketplace, marker)
            finally:
                reconcile_cache_versions(cache, backup)
            return

        version = copies[0].version
        if not ctx.dry_run:
            reconcile_cache_versions(cache, backup)
        if not version:
            raise base.AdapterError("Codex does not report p's installed version; refusing removal")
        held = (cache / version).is_dir() or (ctx.dry_run and (backup / version).is_dir())
        if not held:
            raise base.AdapterError(
                "Codex cache snapshot for installed p %s is missing; refusing removal" % version
            )
        _, apply_marketplace = self._repoint_marketplace(ctx, exe, source)
        if ctx.dry_run:
            _run(ctx, [exe, "plugin", "remove", PLUGIN_ID], mutates=True)
            self._readd(ctx, exe, apply_marketplace, marker)
            return
        with preserve_cache_versions(cache, backup):
            external_path(marker)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("pending\n", encoding="utf-8")
            _run(ctx, [exe, "plugin", "remove", PLUGIN_ID], mutates=True)
            self._readd(ctx, exe, apply_marketplace, marker)

    def prune(self, ctx, copies, held):
        if ctx.dry_run or not copies:
            return []
        cache, backup = cache_root(ctx.env), backup_root(ctx.env)
        keep = {copy.version for copy in copies if copy.version}
        for path in held:
            for directory in (cache, backup):
                try:
                    relative = Path(path).resolve().relative_to(directory.resolve())
                except ValueError:
                    continue
                if relative.parts:
                    keep.add(relative.parts[0])
        removed = prune_superseded_snapshots(cache, backup, keep)
        return ["PASS pruned Codex snapshots superseded over 30 days ago: " + ", ".join(removed)] if removed else []

    def finish(self, ctx, exe, source, copies):
        lines = []
        if not copies:
            return lines
        env = ctx.env
        if native_region_present(env):
            argv = [
                sys.executable, "-B",
                str(Path(copies[0].root) / "bin" / "skill-profile-ctl"), "sync-native",
            ]
            try:
                completed = ctx.run(
                    argv, mutates=True, text=True, encoding="utf-8",
                    capture_output=True, check=False,
                )
                code = completed.returncode
            except (OSError, UnicodeError):
                code = 2
            if not ctx.dry_run:
                if code == 0:
                    lines.append("PASS Codex skill-activation entries regenerated from the updated copy")
                else:
                    lines.append(
                        "FAIL Codex skill-activation entries could not be regenerated; "
                        "run skill-profile-ctl sync-native"
                    )
        return lines

    def doctor_checks(self, ctx, exe, plugins):
        obsolete = sorted({
            item.get("id") for item in plugins
            if isinstance(item.get("id"), str)
            and item["id"].endswith("@polstools") and item["id"] != PLUGIN_ID
        })
        if obsolete:
            checks = [Check(
                "codex.obsolete", "FAIL",
                "Codex still registers obsolete IDs: %s" % ", ".join(obsolete),
                "Run " + ", then ".join("`codex plugin remove %s`" % i for i in obsolete) + ".",
            )]
        else:
            checks = [Check(
                "codex.obsolete", "PASS", "Codex has no obsolete polstools plugin IDs"
            )]
        checks.extend(codex_config_checks(codex_home(ctx.env) / "config.toml"))
        return checks


ADAPTER = CodexAdapter()
