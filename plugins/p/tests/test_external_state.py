"""Setup and workflow state must never be created in a Git tree or its metadata."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from external_state import UnsafePath, external_path
from p_harness import source


class ExternalStateTests(unittest.TestCase):
    def test_repository_layouts_reject_missing_leaves_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout, linked, bare, separate, metadata = (
                root / name for name in ("checkout", "linked", "bare", "separate", "metadata")
            )
            def git(*args):
                subprocess.run(["git", *map(str, args)], check=True, capture_output=True)
            git("init", checkout)
            git("-C", checkout, "-c", "user.name=fixture", "-c",
                "user.email=fixture", "commit", "--allow-empty", "-m", "fixture")
            git("-C", checkout, "worktree", "add", "--detach", linked)
            git("init", "--bare", bare)
            git("init", "--separate-git-dir", metadata, separate)
            from setup_state import setup_lock, setup_root
            layouts = (checkout, linked, bare, bare / "objects", separate,
                       metadata, metadata / "refs", checkout / ".git" / "objects")
            for number, parent in enumerate(layouts):
                alias = root / f"alias-{number}"
                if os.name == "nt":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(parent)],
                                   capture_output=True, check=True)
                else:
                    alias.symlink_to(parent, target_is_directory=True)
                for candidate in (parent, alias):
                    missing = candidate / "new" / "state"
                    with self.subTest(candidate=candidate), patch.dict(os.environ, {
                        "GIT_DIR": str(root / "unused"), "P_UPDATE_STATE_DIR": str(missing),
                        "LOCALAPPDATA": str(missing), "XDG_STATE_HOME": str(missing),
                    }):
                        before = set(parent.rglob("*"))
                        with self.assertRaises(UnsafePath):
                            external_path(missing)
                        with self.assertRaises(UnsafePath), setup_lock(setup_root()):
                            self.fail("unsafe setup lock acquired")
                        with self.assertRaises(source.SourceError), source.lock(source.state_root()):
                            self.fail("unsafe source lock acquired")
                        self.assertEqual(before, set(parent.rglob("*")))
            self.assertEqual(root.resolve() / "outside", external_path(root / "outside"))
