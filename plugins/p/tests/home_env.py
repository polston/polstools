"""Isolate test home and application state directories across platforms.

On Windows, Python's Path.home() and os.path.expanduser read USERPROFILE
(then HOMEDRIVE plus HOMEPATH), never HOME, so a test environment that sets
only HOME leaves a child process with no home directory at all.
"""

import importlib.util
import os
from pathlib import Path
import sys

HARNESS_CONTROL_VARS = ("P_SKILL_HARNESS", "P_SKILL_PROFILE")
_SESSION_ENV_VARS = None


def session_env_vars():
    """Return canonical harness session env var names from lib/workflow_badge.py."""
    global _SESSION_ENV_VARS
    if _SESSION_ENV_VARS is not None:
        return _SESSION_ENV_VARS
    module = sys.modules.get("workflow_badge") or sys.modules.get("lib.workflow_badge")
    if module is None:
        lib_dir = Path(__file__).resolve().parents[1] / "lib"
        spec = importlib.util.spec_from_file_location(
            "_home_env_workflow_badge", lib_dir / "workflow_badge.py"
        )
        module = importlib.util.module_from_spec(spec)
        original_path = sys.path[:]
        sys.path.insert(0, str(lib_dir))
        try:
            spec.loader.exec_module(module)
        finally:
            sys.path[:] = original_path
    _SESSION_ENV_VARS = tuple(module.SESSION_ENV_VARS)
    return _SESSION_ENV_VARS


def strip_harness_env(env, extra=()):
    """Return a shallow copy of env without harness session IDs or control vars."""
    cleaned = dict(env)
    for name in (*session_env_vars(), *HARNESS_CONTROL_VARS, *extra):
        cleaned.pop(name, None)
    return cleaned


def home_vars(path):
    """Keep home and per-user application data under the supplied test directory."""
    path = str(path)
    found = {"HOME": path, "USERPROFILE": path, "LOCALAPPDATA": os.path.join(path, "local"),
             "APPDATA": os.path.join(path, "roaming"), "XDG_STATE_HOME": os.path.join(path, "state")}
    if os.name == "nt":
        drive, rest = os.path.splitdrive(path)
        found.update(HOMEDRIVE=drive, HOMEPATH=rest or "\\")
        # Every environment built with a home also starts Python children,
        # and Python 3.9 on Windows cannot seed its hash without SYSTEMROOT.
        if os.environ.get("SYSTEMROOT"):
            found["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return found
