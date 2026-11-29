import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
import runpy


SCRIPT = Path(__file__).resolve().parents[1] / "skills/sparring-skills/scripts/check_version.py"


class SparVersionTests(unittest.TestCase):
    def test_preflight_uses_one_manifest_and_requires_a_verified_match(self):
        check = runpy.run_path(str(SCRIPT))["check"]
        with TemporaryDirectory() as folder:
            manifest = Path(folder) / "plugin.json"
            manifest.write_text('{"version":"1.2.0"}', encoding="utf-8")
            for body, expected in [(b'{"version":"1.2.0"}', 0), (b'{"version":"1.3.0"}', 1),
                                   (b'{}', 2), (b'not json', 2), (None, 2)]:
                with self.subTest(body=body):
                    fetch = Mock(side_effect=TimeoutError() if body is None else None,
                                 return_value=io.BytesIO(body or b""))
                    self.assertEqual(check(manifest, fetch), expected)
                    fetch.assert_called_once()
