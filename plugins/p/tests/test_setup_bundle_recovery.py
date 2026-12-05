"""Interrupted upgrades may resume with a different release inventory."""

from contextlib import chdir
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import setup_bundle as bundle


class RecoveryTests(unittest.TestCase):
    def test_project_python_is_never_probed(self):
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            fake = Path.cwd() / ("python.cmd" if os.name == "nt" else "python")
            fake.write_text("@echo off\necho ran>marker\necho 1\n" if os.name == "nt"
                            else "#!/bin/sh\ntouch marker\necho 1\n")
            fake.chmod(0o700)
            with patch.dict(os.environ, POLSTOOLS_PYTHON=str(fake)):
                self.assertEqual(bundle.pin_python(), Path(sys.executable).resolve())
                with patch.object(sys, "executable", str(fake)), patch.dict(os.environ, PATH=temp):
                    with self.assertRaises(ValueError):
                        bundle.pin_python()
            self.assertFalse(Path("marker").exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_restricted_process_policy(self):
        plugin = Path(bundle.__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, patch.dict(
                os.environ, PSExecutionPolicyPreference="Restricted"):
            root = Path(temp).resolve()
            launcher = bundle.install(root, plugin, bundle.pin_python())
            standalone = root / "p-setup-teardown.cmd"
            self.assertIn("-ExecutionPolicy Bypass -File", standalone.read_text(encoding="mbcs"))
            subprocess.run([standalone, "--verify"], capture_output=True, check=True)
            cmd = bundle.command(launcher, "codex", "0" * 32)
            self.assertIn("-NonInteractive -ExecutionPolicy Bypass -File", cmd)
            cmd = "& " + bundle.command(launcher, "antigravity", "0" * 32)
            result = subprocess.run([bundle.windows_shell(), "-NoProfile", "-Command", cmd],
                                    input=b"", capture_output=True, check=True)
            self.assertEqual(result.stdout.strip(), b"{}")

    def interrupt(self, root, files, boundary):
        replace = bundle.replace

        def stop(path, before, after):
            replace(path, before, after)
            if path.name == boundary:
                raise OSError("interrupted")

        with patch.object(bundle, "replace", stop), self.assertRaises(OSError):
            bundle.publish_assets(root, files)

    def test_skipped_release(self):
        for boundary in ("setup-assets.json", "obsolete", "common"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                bundle.publish_assets(root, {"common": b"base"})
                self.interrupt(root, {"obsolete": b"A", "common": b"A"}, boundary)
                desired = {"common": b"B", "new": b"B"}
                self.interrupt(root, desired, "setup-assets.json")
                bundle.publish_assets(root, desired)
                bundle.verify_files(root, desired)
                self.assertFalse((root / "obsolete").exists())
                for name, data in desired.items():
                    self.assertEqual((root / name).read_bytes(), data)

    def test_conflicting_files(self):
        for name in ("obsolete", "new"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temp:
                root = Path(temp).resolve()
                self.interrupt(root, {"obsolete": b"A"}, "obsolete")
                (root / name).write_bytes(b"user")
                snapshot = {p: p.read_bytes() for p in root.iterdir()}
                with self.assertRaises(ValueError):
                    bundle.publish_assets(root, {"new": b"B"})
                self.assertEqual(snapshot, {p: p.read_bytes() for p in root.iterdir()})
