"""The Claude Code adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from p_harness import common
from p_harness.base import AdapterError, Copy, HarnessAdapter, _shown, marketplace_version

PLUGIN_ID = "p@polstools"
MARKETPLACE = "polstools"
COMMAND_TIMEOUT = 600  # seconds for one harness CLI command
QUERY_TIMEOUT = 60     # seconds for a harness CLI read
SCOPES = {"user", "project", "local", "managed"}

from p_harness.base import Check  # noqa: E402


def _label(argv):
    """A command as an error may name it: no executable path, no local path."""
    return " ".join([Path(str(argv[0])).stem] + [_shown(a) for a in argv[1:]])


def _same_path(left, right):
    def norm(value):
        return os.path.normcase(str(Path(str(value)).resolve()))
    return norm(left) == norm(right)


def _inside(child, parent):
    def norm(value):
        return os.path.normcase(str(Path(str(value)).resolve()))
    child, parent = norm(child), norm(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _safe_scope(scope):
    return scope if scope in SCOPES else "user"


def _root(item):
    """The folder Claude Code loads a listed plugin from."""
    return item.get("readFromFolder") or item.get("installPath") or ""


def normalize_plugins(payload):
    """The listing as the doctor reads it: id, version, enabled, root, scope."""
    if not isinstance(payload, list):
        raise ValueError("Claude plugin list JSON must be an array")
    return [{
        "id": item.get("id") or item.get("pluginId") or "",
        "version": item.get("version") or "",
        "enabled": bool(item.get("enabled")),
        "root": _root(item),
        "scope": item.get("scope") or "user",
    } for item in payload if isinstance(item, dict)]


class ClaudeAdapter(HarnessAdapter):
    setup_harness = "claude"
    name = "claude"
    label = "Claude Code"
    doctor_label = "Claude"
    doctor_order = 10

    def locate(self, ctx):
        extras = [Path.home() / ".local" / "bin" / "claude.exe"]
        return common.find_executable(self.name, ctx.prefix, extras)

    def _run(self, ctx, argv, mutates=False, timeout=COMMAND_TIMEOUT):
        """Run a command; a failure becomes an AdapterError naming the command."""
        try:
            completed = ctx.run(
                argv, mutates=mutates, text=True, encoding="utf-8",
                capture_output=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise AdapterError(
                "%s did not finish within %d seconds" % (_label(argv), timeout)
            ) from error
        except UnicodeError as error:
            raise AdapterError("%s output is not valid UTF-8" % _label(argv)) from error
        except OSError as error:
            raise AdapterError("%s could not run" % _label(argv)) from error
        if completed.returncode != 0:
            # The command's own output is not repeated: it can quote a local
            # directory, and output never names one.
            raise AdapterError("%s exited %d" % (_label(argv), completed.returncode))
        return completed

    def _json(self, ctx, argv):
        completed = self._run(ctx, argv, timeout=QUERY_TIMEOUT)
        try:
            return json.loads(completed.stdout)
        except ValueError as error:
            raise AdapterError("%s returned invalid JSON" % _label(argv)) from error

    def _entries(self, ctx, exe):
        payload = self._json(ctx, [exe, "plugin", "list", "--json"])
        if not isinstance(payload, list):
            raise AdapterError("Claude Code plugin list has an unsupported shape")
        return [item for item in payload
                if isinstance(item, dict) and item.get("id") == PLUGIN_ID]

    def copies(self, ctx, exe):
        found = []
        for item in self._entries(ctx, exe):
            found.append(Copy(str(item.get("version") or ""), _root(item), item.get("scope") or "user"))
        return found

    def plugins(self, ctx, exe):
        payload = self._json(ctx, [exe, "plugin", "list", "--json"])
        try:
            return normalize_plugins(payload)
        except ValueError as error:
            raise AdapterError("Claude Code plugin list has an unsupported shape") from error

    def expected_version(self, ctx, exe):
        payload = self._json(ctx, [exe, "plugin", "marketplace", "list", "--json"])
        if not isinstance(payload, list):
            raise AdapterError("Claude Code marketplace list has an unsupported shape")
        row = next((item for item in payload
                    if isinstance(item, dict) and item.get("name") == MARKETPLACE), None)
        if row and row.get("source") in {"directory", "local"}:
            return marketplace_version(row.get("path") or row.get("installLocation") or "")
        return None

    def _marketplace_is_owned(self, ctx, exe, source):
        payload = self._json(ctx, [exe, "plugin", "marketplace", "list", "--json"])
        if not isinstance(payload, list):
            raise AdapterError("Claude Code marketplace list has an unsupported shape")
        row = next((item for item in payload
                    if isinstance(item, dict) and item.get("name") == MARKETPLACE), None)
        if not row or row.get("source") != "directory":
            return False
        path = row.get("path") or row.get("installLocation")
        return bool(path) and _same_path(path, source.marketplace_root)

    def install(self, ctx, exe, source, copies):
        # Never `marketplace remove`: it uninstalls p. `marketplace add` for a
        # registered name re-points it and keeps the installed plugin.
        if not self._marketplace_is_owned(ctx, exe, source):
            self._run(ctx, [exe, "plugin", "marketplace", "add", str(source.marketplace_root)],
                      mutates=True)
        self._run(ctx, [exe, "plugin", "marketplace", "update", MARKETPLACE], mutates=True)
        scopes = []
        for copy in copies:
            scope = _safe_scope(copy.scope)
            if scope not in scopes:
                scopes.append(scope)
        for scope in scopes:
            self._run(ctx, [exe, "plugin", "update", PLUGIN_ID, "--scope", scope], mutates=True)
        if ctx.dry_run:
            return
        for item in self._entries(ctx, exe):
            folder = item.get("readFromFolder")
            if folder and not _inside(folder, source.repo_root):
                raise AdapterError(
                    "Claude Code loads p from a folder outside the obtained copy")

    def finish(self, ctx, exe, source, copies):
        argv = [sys.executable, "-B", str(Path(source.plugin_dir) / "bin" / "statusline-ctl"),
                "profile-sync"]
        try:
            completed = ctx.run(
                argv, mutates=True, text=True, encoding="utf-8",
                capture_output=True, check=False)
        except (OSError, UnicodeError):
            code = 2
        else:
            code = completed.returncode
        if ctx.dry_run:
            return []
        if code == 0:
            return ["PASS status indicator synchronized from the updated copy"]
        if code == 1:
            return ["SKIP status indicator: p does not manage the Claude statusline"]
        return ["FAIL status indicator could not be synchronized; run the statusline-check skill"]

    def doctor_checks(self, ctx, exe, plugins):
        """The obsolete plugin id check; plugins are the doctor's normalized
        entries (id, version, enabled, root, scope)."""
        installed = [item for item in plugins if item.get("id") == PLUGIN_ID]
        scope = _safe_scope(installed[0].get("scope", "user")) if installed else "user"
        obsolete = sorted({
            item.get("id") for item in plugins
            if isinstance(item.get("id"), str)
            and item["id"].endswith("@polstools") and item["id"] != PLUGIN_ID
        })
        if not obsolete:
            return [Check("claude.obsolete", "PASS",
                          "Claude has no obsolete polstools plugin IDs", "")]
        fix = "Run " + ", then ".join(
            "`claude plugin uninstall %s --scope %s`" % (item, scope) for item in obsolete
        ) + "."
        return [Check("claude.obsolete", "FAIL",
                      "Claude still registers obsolete IDs: %s" % ", ".join(obsolete), fix)]


ADAPTER = ClaudeAdapter()
