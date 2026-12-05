"""Exercise setup through the documented shell launcher and Python entry point."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
import setup_cli
import setup_inventory


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.setup = self.base / "setup"
        self.unsafe = self.repo / "missing" / "state"

    def test_apply_rejects_selected_destinations_before_discovery_probe_or_lock(self):
        with patch.dict(os.environ, {"POLSTOOLS_STATE_DIR": str(self.setup),
                                     "RETRO_HOME": str(self.unsafe)}), patch.object(
            setup_cli, "enabled_install"
        ) as inventory, patch.object(setup_cli.setup_bundle, "pin_python") as probe, patch.object(
            setup_cli, "setup_lock"
        ) as lock:
            for options in (["--hook"], ["--statusline", "--store", str(self.unsafe)],
                            ["--legacy-target", f"claude={self.unsafe}"],
                            ["--hook", "--legacy-target", f"codex={self.unsafe}"]):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    setup_cli.main(["apply", *options])
            for call in (inventory, probe, lock):
                call.assert_not_called()
            self.assertFalse(self.setup.exists())
            self.assertFalse(self.unsafe.parent.exists())

    def launcher(self, options, env, cwd=None):
        shell = shutil.which("sh")
        if not shell and os.name == "nt":
            shell = str(Path(shutil.which("git")).parents[1] / "bin/sh.exe")
        return subprocess.run([shell, str(PLUGIN / "bin/python-launcher"), "-B",
                               (PLUGIN / "bin/p-setup").as_posix(), *options],
                              cwd=cwd, env=env, capture_output=True, timeout=30)

    def test_archive_local_python_never_runs_during_setup(self):
        archive = self.base / "archive"
        bindir = archive / "bin"
        bindir.mkdir(parents=True)
        marker = self.base / "calls"
        for name in ("python", "python3"):
            candidate = bindir / name
            candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
            candidate.chmod(0o700)
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"],
                   POLSTOOLS_STATE_DIR=str(self.setup), HOME=str(self.base),
                   USERPROFILE=str(self.base), RETRO_HOME=str(self.base / "retro"),
                   CLAUDE_CONFIG_DIR=str(self.base / "claude"), CODEX_HOME=str(self.base / "codex"),
                   MARKER=marker.as_posix())
        for override in ("", str(bindir / "python")):
            for options in (["check"], ["apply", "--store", str(self.base / "store")]):
                with self.subTest(options=options, override=override):
                    result = self.launcher(options, dict(env, POLSTOOLS_PYTHON=override), archive)
                    self.assertFalse(marker.exists())
                    if options == ["check"]:
                        self.assertIn(b"Owned installations:", result.stdout, result.stderr)
                    else:
                        self.assertEqual(2, result.returncode)
                        self.assertIn(b"--store requires", result.stderr)

    def test_launcher_preflight_precedes_first_python_invocation(self):
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        marker = self.base / "calls"
        env = dict(os.environ, POLSTOOLS_PYTHON=str(candidate), POLSTOOLS_STATE_DIR="",
                   HOME=str(self.base), USERPROFILE=str(self.base), CLAUDE_CONFIG_DIR="", CODEX_HOME="",
                   LOCALAPPDATA=str(self.base), XDG_STATE_HOME=str(self.base), MARKER=marker.as_posix())

        def run(options, **overrides):
            return self.launcher(options, dict(env, **overrides))

        self.assertEqual(0, run(["check"]).returncode)
        self.assertGreaterEqual(len(marker.read_text().splitlines()), 1)
        marker.unlink()
        bare = self.base / "bare"
        metadata = self.base / "metadata"
        worktree = self.base / "linked"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        subprocess.run(["git", "init", "-q", "--separate-git-dir", str(metadata),
                        str(self.base / "checkout")], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=fixture", "-c",
                        "user.email=fixture", "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "--detach",
                        str(worktree)], check=True)
        alias = self.base / "alias"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias),
                            str(metadata / "refs")], capture_output=True, check=True)
        else:
            alias.symlink_to(metadata / "refs", target_is_directory=True)
        for directory in (bare / "objects", metadata / "refs", worktree, alias):
            target = directory / "missing" / "state"
            with self.subTest(directory=directory):
                self.assertEqual(2, run(["check", "--setup-root", str(target)]).returncode)
                self.assertFalse(marker.exists())
                self.assertFalse(target.parent.exists())
        bad = str(self.unsafe)
        external = str(self.base / "store")
        for options, overrides in (
            (["check"], {"XDG_STATE_HOME": bad, "LOCALAPPDATA": bad}),
            (["check"], {"POLSTOOLS_STATE_DIR": bad}),
            (["check", "--setup-root", bad], {}),
            (["apply", "--hook"], {"RETRO_HOME": bad}),
            (["apply", "--hook", f"--store={bad}"], {}),
            (["apply", "--legacy-target", f"claude={bad}"], {}),
            (["apply", "--harness", "codex", "--hook"], {"CODEX_HOME": bad, "RETRO_HOME": external}),
            (["apply", "--harness=claude", "--hook"], {"CLAUDE_CONFIG_DIR": bad, "RETRO_HOME": external}),
            (["apply", "--harness", "antigravity", "--hook"],
             {"HOME": bad, "USERPROFILE": bad, "RETRO_HOME": external}),
        ):
            with self.subTest(options=options, overrides=overrides):
                self.assertEqual(2, run(options, **overrides).returncode)
                self.assertFalse(marker.exists())
                self.assertFalse(self.unsafe.parent.exists())

    @unittest.skipUnless(os.name == "nt", "Windows Codex installation layout")
    def test_native_codex_fallback_after_unusable_path_candidates(self):
        from p_harness.adapters.codex import windows_candidates
        with patch.dict(os.environ, {"P_UPDATE_CODEX": "relative", "PATH": str(self.repo),
                                     "LOCALAPPDATA": str(self.base)}):
            (self.repo / "codex.exe").write_bytes(b"MZ")
            candidate, = windows_candidates()
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b"stub")
            with self.assertRaises(ValueError):
                setup_inventory.codex_inventory_reader()
            candidate.write_bytes(b"MZ")
            self.assertEqual(str(candidate), setup_inventory.codex_inventory_reader())
