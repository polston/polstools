"""Shared types and the adapter contract."""
from __future__ import annotations

import json
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

# One installed copy of p in a harness: its version, the directory the harness
# loads it from, and the scope it was installed in (None when not scoped).
Copy = namedtuple("Copy", ["version", "root", "scope"])

# Where an update obtains p from: the checkout, the plugin directory inside
# it, the owned marketplace root, and the version and commit obtained.
Source = namedtuple(
    "Source", ["repo_root", "plugin_dir", "marketplace_root", "version", "commit"]
)


# One doctor check: a key such as "<harness>.obsolete", a status (PASS, FAIL,
# SKIP), a one-line summary, and the fix to print for a FAIL.
Check = namedtuple("Check", ["key", "status", "summary", "fix"])
Check.__new__.__defaults__ = ("",)


def marketplace_version(root):
    """The version of p in the marketplace catalog under root, or None."""
    try:
        path = Path(root) / ".claude-plugin" / "marketplace.json"
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
        entries = value.get("plugins") if isinstance(value, dict) else None
        entry = next(
            item for item in entries or []
            if isinstance(item, dict) and item.get("name") == "p"
        )
        version = entry.get("version")
        return version if isinstance(version, str) and version else None
    except (OSError, ValueError, StopIteration, TypeError):
        return None


class AdapterError(RuntimeError):
    """A harness could not be read or updated; the message says why."""


def _shown(argument):
    """An argument as printed output may carry it: an absolute path is cut to
    its last two parts, because output never names a local directory."""
    text = str(argument)
    path = Path(text)
    if not path.is_absolute():
        return text
    return ".../" + "/".join(path.parts[-2:])


class Context:
    """What an adapter may use: a command runner, the dry-run flag, the
    environment mapping and an output stream.

    run(argv, mutates=False) always runs reads. Under dry run a mutating
    command is recorded in self.plan and printed as a PLAN line, not run.
    """

    def __init__(self, run, dry_run=False, env=None, out=None, prefix="P_UPDATE_"):
        self._runner = run
        self.dry_run = dry_run
        self.env = {} if env is None else env
        # Prefix of the environment override that names a harness executable:
        # P_UPDATE_<NAME> for the updater, P_DOCTOR_<NAME> for the doctor.
        self.prefix = prefix
        self.out = sys.stdout if out is None else out
        self.plan = []

    def run(self, argv, mutates=False, **kwargs):
        argv = list(argv)
        if mutates and self.dry_run:
            self.plan.append(argv)
            shown = " ".join([Path(argv[0]).name] + [_shown(a) for a in argv[1:]])
            print("PLAN " + shown, file=self.out)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return self._runner(argv, **kwargs)


class HarnessAdapter:
    """Contract for one harness. Subclass, set name and label, implement
    locate, copies and install; finish and doctor_checks are optional."""

    name = ""    # lowercase; also the P_UPDATE_<NAME> / P_DOCTOR_<NAME> override
    label = ""   # the name printed to the operator
    # The shorter name the doctor's messages use; None means use label.
    doctor_label = None
    # Where the doctor lists this harness's checks: lower first, then by name.
    doctor_order = 100
    # The harness command that lists plugins, quoted in the doctor's fix text.
    list_command = "plugin list --json"

    def locate(self, ctx):
        """Return the harness executable, or None when it is not installed."""
        raise NotImplementedError

    def copies(self, ctx, exe):
        """Return the list of Copy p has in this harness; [] means no p.
        Raise AdapterError when the harness cannot be read."""
        raise NotImplementedError

    def plugins(self, ctx, exe):
        """Return every plugin the harness lists, each a dict with the keys
        id, version, enabled, root and scope. Raise AdapterError when the
        harness cannot be read. For p, the version and root agree with copies."""
        raise NotImplementedError

    def expected_version(self, ctx, exe):
        """The p version the harness's registered local marketplace offers, or
        None when it has none to compare with. Raise AdapterError when unreadable."""
        return None

    def install(self, ctx, exe, source, copies):
        """Install p from source. Raise AdapterError on failure. Under dry run
        write no file; mutating commands go through ctx.run(..., True)."""
        raise NotImplementedError

    def finish(self, ctx, exe, source, copies):
        """Harness-specific follow-up after a good install; returns lines."""
        return []

    def doctor_checks(self, ctx, exe, plugins):
        """Harness-specific doctor checks; returns checks."""
        return []
