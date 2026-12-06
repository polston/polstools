"""Isolate test home and application state directories across platforms.

On Windows, Python's Path.home() and os.path.expanduser read USERPROFILE
(then HOMEDRIVE plus HOMEPATH), never HOME, so a test environment that sets
only HOME leaves a child process with no home directory at all.
"""

import os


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
