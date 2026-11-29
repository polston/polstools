from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN_ROOT / "skills/sparring-skills/scripts/check_version.py"


def _make_plugin(root: Path, *, version_json: str = '{"version":"1.2.0"}',
                 source_json: str | None = '{"remote":"https://github.com/example-org/example-repo","ref":"release"}') -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "plugin.json"
    manifest.write_text(version_json, encoding="utf-8")
    if source_json is not None:
        profiles = root / "profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        (profiles / "update-source.json").write_text(source_json, encoding="utf-8")
    return manifest


class SparVersionTests(unittest.TestCase):
    def test_preflight_reads_update_source_and_requires_verified_match(self):
        mod = runpy.run_path(str(SCRIPT))
        check = mod["check"]
        expected_url = (
            "https://api.github.com/repos/example-org/example-repo"
            "/contents/plugins/p/plugin.json?ref=release"
        )
        with TemporaryDirectory() as folder:
            manifest = _make_plugin(Path(folder))
            for body, expected in [
                (b'{"version":"1.2.0"}', 0),
                (b'{"version":"1.3.0"}', 1),
                (b'{}', 2),
                (b'not json', 2),
                (None, 2),
            ]:
                with self.subTest(body=body):
                    fetch = Mock(
                        side_effect=TimeoutError() if body is None else None,
                        return_value=io.BytesIO(body or b""),
                    )
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = check(manifest, fetch, env={})
                    self.assertEqual(rc, expected)
                    fetch.assert_called_once()
                    request = fetch.call_args.args[0]
                    self.assertEqual(request.full_url, expected_url)
                    if expected == 1:
                        self.assertNotIn("p:update", out.getvalue())
                        self.assertIn("p-update", out.getvalue())
                        self.assertIn("update skill", out.getvalue())

    def test_skip_opt_out_avoids_network_but_validates_local_config(self):
        mod = runpy.run_path(str(SCRIPT))
        main = mod["main"]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            _make_plugin(root)

            for argv, env in [
                (["--skip-version-check"], {}),
                ([], {"P_SPAR_SKIP_VERSION_CHECK": "1"}),
            ]:
                with self.subTest(argv=argv, env=env):
                    fetch = Mock(side_effect=AssertionError("network must not be called"))
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = main(argv, plugin_root=root, fetch=fetch, env=env)
                    self.assertEqual(rc, 0)
                    self.assertIn("SKIP", out.getvalue())
                    fetch.assert_not_called()

            # Corrupted local manifest or unsupported update-source.json still fails closed.
            bad_manifest_root = root / "bad_manifest"
            _make_plugin(bad_manifest_root, version_json='{}')
            fetch = Mock()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--skip-version-check"], plugin_root=bad_manifest_root, fetch=fetch, env={}), 2)
            fetch.assert_not_called()

            bad_remote_root = root / "bad_remote"
            _make_plugin(bad_remote_root, source_json='{"remote":"https://example.invalid/repo","ref":"main"}')
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--skip-version-check"], plugin_root=bad_remote_root, fetch=fetch, env={}), 2)
            fetch.assert_not_called()

    def test_relocated_plugin_copy_runs_check_version_cleanly(self):
        with TemporaryDirectory() as folder:
            relocated = Path(folder) / "relocated_p"
            shutil.copytree(PLUGIN_ROOT, relocated)
            rel_script = relocated / "skills/sparring-skills/scripts/check_version.py"
            env = {k: v for k, v in os.environ.items() if k != "P_SPAR_SKIP_VERSION_CHECK"}
            res = subprocess.run(
                [sys.executable, "-B", str(rel_script), "--skip-version-check"],
                cwd=relocated,
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SKIP", res.stdout)


if __name__ == "__main__":
    unittest.main()
