"""Antigravity (the agy command line) as an update harness."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from p_harness import common
from p_harness.base import AdapterError, Check, Copy, HarnessAdapter

PLUGIN_ID = "p@polstools"
QUERY_TIMEOUT = 60      # seconds for a plugin list
INSTALL_TIMEOUT = 300   # seconds for a plugin install
# Antigravity imports with these names, or whose source is this repository,
# are earlier polstools plugins; every other import belongs to someone else.
FORMER_PLUGIN_NAMES = frozenset({"statusline"})
POLSTOOLS_SOURCE_RE = re.compile(r"polston/polstools|/polstools/")

# Same fields as the doctor's own check record.

_RUN_KWARGS = dict(text=True, encoding="utf-8", capture_output=True, check=False)


def agy_config_root():
    """Antigravity keeps imported plugins and its config under this directory."""
    return Path.home() / ".gemini" / "config"


def normalize_agy_plugins(payload):
    """Normalize `agy plugin list [--json]` across legacy and current CLI shapes.

    Legacy Antigravity returns `{"imports": [{name, source, components, ...}]}`
    and current Antigravity `--json` returns a JSON array of plugin objects
    `[{name, enabled, version, source, path, skills, ...}]`. Version is always
    verified from the installed copy's `plugin.json` when present.
    """
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict) and isinstance(payload.get("imports"), list):
        items = payload["imports"]
    else:
        raise ValueError("Antigravity plugin list JSON must be a list or contain imports[]")
    result = []
    config_path = agy_config_root() / "config.json"
    enabled_map = {}
    if config_path.is_file():
        try:
            with config_path.open(encoding="utf-8") as handle:
                cfg = json.load(handle)
            if not isinstance(cfg, dict):
                raise ValueError("config.json is not an object")
            enabled_map = cfg.get("plugins") or {}
            if not isinstance(enabled_map, dict):
                enabled_map = {}
        except (OSError, ValueError):
            pass
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        raw_path = item.get("path")
        root = Path(raw_path) if isinstance(raw_path, str) and raw_path else (
            agy_config_root() / "plugins" / name
        )
        version = ""
        manifest_path = root / "plugin.json"
        if manifest_path.is_file():
            try:
                with manifest_path.open(encoding="utf-8") as handle:
                    mdata = json.load(handle)
                if not isinstance(mdata, dict):
                    raise ValueError("plugin.json is not an object")
                version = mdata.get("version") or ""
                if not isinstance(version, str):
                    version = ""
            except (OSError, ValueError):
                pass
        if isinstance(item.get("enabled"), bool):
            enabled = item["enabled"]
        else:
            enabled = True
            if name in enabled_map and isinstance(enabled_map[name], dict):
                enabled = enabled_map[name].get("enabled", True)
        source = item.get("source")
        ours = name in FORMER_PLUGIN_NAMES or (
            isinstance(source, str) and bool(POLSTOOLS_SOURCE_RE.search(source)))
        if name == "p":
            plugin_id = PLUGIN_ID
        elif ours:
            plugin_id = name + "@polstools"
        else:
            plugin_id = "agy:" + name
        components = item.get("components")
        if components is None and isinstance(item.get("skills"), list):
            components = ["skills"]
        result.append({
            "id": plugin_id,
            "version": version,
            "enabled": enabled,
            "root": str(root) if root.is_dir() else "",
            # Where the copy is held even when that directory is gone.
            "held": str(root),
            "scope": "user",
            "components": components,
        })
    return result


def _run_list(ctx, executable, args):
    try:
        return ctx.run(
            [executable, *args], timeout=QUERY_TIMEOUT, **_RUN_KWARGS)
    except subprocess.TimeoutExpired as error:
        raise AdapterError(
            "agy plugin list did not finish within %d seconds" % QUERY_TIMEOUT) from error
    except UnicodeError as error:
        raise AdapterError("agy plugin list output is not valid UTF-8") from error
    except OSError as error:
        raise AdapterError("agy could not be run") from error


def query_agy(ctx, executable):
    """The parsed `agy plugin list` payload; AdapterError when unreadable."""
    completed = _run_list(ctx, executable, ["plugin", "list", "--json"])
    if completed.returncode != 0 or not (completed.stdout or "").strip():
        completed = _run_list(ctx, executable, ["plugin", "list"])
    if completed.returncode != 0:
        raise AdapterError("agy plugin list exited %d" % completed.returncode)
    out = (completed.stdout or "").strip()
    if out in {"No imported plugins.", "No installed plugins."}:
        return {"imports": []}
    try:
        return json.loads(out)
    except ValueError as error:
        raise AdapterError("agy plugin list output is not valid JSON") from error


def list_plugins(ctx, executable):
    """Every plugin Antigravity holds, in the doctor's normalized form."""
    try:
        return normalize_agy_plugins(query_agy(ctx, executable))
    except (ValueError, TypeError) as error:
        raise AdapterError("agy plugin list has an unexpected shape") from error


class AntigravityAdapter(HarnessAdapter):
    setup_harness = "antigravity"
    name = "agy"
    label = "Antigravity"
    doctor_order = 30
    list_command = "plugin list"

    def locate(self, ctx):
        # The doctor has no fallback location for agy beyond PATH and ~/.local/bin.
        return common.find_executable(self.name, ctx.prefix, ())

    def plugins(self, ctx, exe):
        return list_plugins(ctx, exe)

    def copies(self, ctx, exe):
        held = [item for item in list_plugins(ctx, exe) if item.get("id") == PLUGIN_ID]
        if len(held) > 1:
            raise AdapterError("Antigravity reports more than one p")
        return [Copy(item["version"], item["root"] or item["held"], None) for item in held]

    def install(self, ctx, exe, source, copies):
        argv = [exe, "plugin", "install", str(source.plugin_dir)]
        try:
            completed = ctx.run(argv, mutates=True, timeout=INSTALL_TIMEOUT, **_RUN_KWARGS)
        except subprocess.TimeoutExpired as error:
            raise AdapterError(
                "agy plugin install did not finish within %d seconds" % INSTALL_TIMEOUT
            ) from error
        except UnicodeError as error:
            raise AdapterError("agy plugin install output is not valid UTF-8") from error
        except OSError as error:
            raise AdapterError("agy could not be run") from error
        if completed.returncode != 0:
            raise AdapterError("agy plugin install exited %d" % completed.returncode)

    def doctor_checks(self, ctx, exe, plugins):
        obsolete = sorted({
            item.get("id") for item in plugins
            if isinstance(item.get("id"), str)
            and item["id"].endswith("@polstools")
            and item["id"] != PLUGIN_ID
        })
        if not obsolete:
            return [Check(
                "agy.obsolete", "PASS",
                "%s has no obsolete polstools plugin IDs" % self.label,
            )]
        commands = [
            "`agy plugin uninstall %s`" % item.replace("@polstools", "") for item in obsolete
        ]
        return [Check(
            "agy.obsolete", "FAIL",
            "%s still registers obsolete IDs: %s" % (self.label, ", ".join(obsolete)),
            "Run " + ", then ".join(commands) + ".",
        )]


ADAPTER = AntigravityAdapter()
