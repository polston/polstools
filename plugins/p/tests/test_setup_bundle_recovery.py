"""Interrupted upgrades may resume with a different release inventory."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import setup_bundle as bundle


class RecoveryTests(unittest.TestCase):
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
