"""Interrupted upgrades may resume with a different release inventory."""

from contextlib import chdir
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import external_state
import setup_bundle as bundle
import setup_cli


class RecoveryTests(unittest.TestCase):
    def test_status_only_bundle_skips_hook_dependencies(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            bundle, "system_utility", side_effect=AssertionError("unexpected hook dependency")
        ):
            root = Path(temp).resolve()
            bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve(), include_hook=False)
            bundle.verify_assets(root, include_hook=False)
            self.assertFalse(any(root.glob("session-start.*")))

    @unittest.skipUnless(sys.platform == "linux", "requires native Linux utilities")
    def test_hook_uses_verified_profile_utilities_and_requires_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            profile = root / "run/current-system/sw/bin"
            profile.mkdir(parents=True)
            shutil.copy2(shutil.which("timeout"), profile / "timeout")
            for name in ("realpath", "git", "env"):
                (profile / name).symlink_to(shutil.which(name))
            self.assertIn("/run/current-system/sw/bin", external_state.SYSTEM_BIN_DIRS)
            with patch.object(external_state, "SYSTEM_BIN_DIRS", (profile,)):
                launcher = bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve(),
                                          include_hook=True)
                bundle.verify_assets(root, include_hook=True)
                self.assertIn(str((profile / "timeout").resolve()), launcher.read_text())
                self.assertEqual((profile / "git").resolve(), external_state.system_utility("git"))
                (profile / "timeout").unlink()
                with self.assertRaisesRegex(ValueError, "timeout"):
                    bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve(),
                                   include_hook=True)

    @unittest.skipUnless(sys.platform == "linux", "requires native Linux launcher and FIFO")
    def test_nonregular_pin_returns_neutral_without_opening_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            launcher = bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve())
            pin = root / "python.pin"
            (root / "setup.pyz").write_text("print(123)")
            saved = pin.rename(root / "saved")
            for make_pin in (lambda: pin.symlink_to(saved), lambda: os.mkfifo(pin)):
                make_pin()
                result = subprocess.run(["/bin/sh", launcher, "--harness", "antigravity",
                                         "--installation-key", "0" * 32],
                                        capture_output=True, check=True, timeout=3)
                self.assertEqual(b"{}", result.stdout)
                pin.unlink()

    def test_project_python_is_never_probed(self):
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            bindir = Path.cwd() / "bin"
            bindir.mkdir()
            fake = bindir / ("python.cmd" if os.name == "nt" else "python")
            fake.write_text("@echo off\necho ran>marker\necho 1\n" if os.name == "nt"
                            else "#!/bin/sh\ntouch marker\necho 1\n")
            fake.chmod(0o700)
            with patch.dict(os.environ, POLSTOOLS_PYTHON=str(fake)):
                self.assertEqual(bundle.pin_python(), Path(sys.executable).resolve())
                with patch.object(sys, "executable", str(fake)), patch.dict(os.environ, PATH=str(bindir)):
                    with self.assertRaises(ValueError):
                        bundle.pin_python()
            self.assertFalse(Path("marker").exists())

    def test_pin_managed_python_from_home(self):
        with tempfile.TemporaryDirectory() as temp, chdir(temp):
            home = Path.cwd()
            data = home / "AppData"
            root = (data / "uv/python" if os.name == "nt" else home / ".local/share/uv/python") / "cpython-3.12"
            venv.EnvBuilder(symlinks=False).create(root)
            python = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")
            git = shutil.which("git")
            with patch.dict(os.environ, HOME=temp, USERPROFILE=temp, APPDATA=str(data),
                            POLSTOOLS_PYTHON=str(python), PATH=""), patch.object(sys, "executable", ""):
                self.assertEqual(bundle.pin_python(), python)
                subprocess.run([git, "init", "-q", str(root)], check=True)
                with self.assertRaises(ValueError):
                    bundle.pin_python()

    @unittest.skipUnless((sys.platform, "claude") in setup_cli.HOOKS, "native hook unsupported")
    def test_relocated_setup_directory_never_runs_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root, repo = base / "setup", base / "checkout"
            config = base / "claude"
            identity = {"id": "p@polstools", "version": "1", "root": str(setup_cli.PLUGIN)}
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(config)), patch.object(
                    setup_cli, "enabled_install", return_value=identity):
                self.assertEqual(0, setup_cli.main(["apply", "--hook", "--setup-root", str(root),
                                                   "--store", str(base / "store")]))
            key, = bundle.load(root)[1]["installations"]
            marker = base / "called"
            (root / "setup.pyz").write_text("from pathlib import Path\n"
                                            f"Path({str(marker)!r}).touch()\nprint('called')\n")
            shell = ([bundle.windows_shell(), *bundle.WINDOWS_FLAGS, root / "session-start.ps1"]
                     if os.name == "nt" else ["/bin/sh", root / "session-start.sh"])

            def invoke(harness):
                return subprocess.run([*shell, "--harness", harness, "--installation-key", key],
                                      input=b"", capture_output=True, timeout=4, check=True).stdout

            self.assertEqual(b"called", invoke("claude").strip())
            self.assertTrue(marker.is_file())
            marker.unlink()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            moved = root.rename(repo / "setup")
            if os.name == "nt":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(root), str(moved)],
                               capture_output=True, check=True)
            else:
                root.symlink_to(moved, target_is_directory=True)
            for harness, expected in (("claude", b""), ("codex", b""), ("antigravity", b"{}")):
                with self.subTest(harness=harness):
                    self.assertEqual(expected, invoke(harness))
                    self.assertFalse(marker.exists())

    def test_relocated_interpreter_never_runs_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            runtime = base / "runtime"
            venv.EnvBuilder(symlinks=False).create(runtime)
            python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")
            root = base / "setup"
            root.mkdir()
            bundle.install(root, setup_cli.PLUGIN, python)
            marker = base / "called"
            (root / "setup.pyz").write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()")
            shell = ([bundle.windows_shell(), *bundle.WINDOWS_FLAGS, root / "session-start.ps1"]
                     if os.name == "nt" else ["/bin/sh", root / "session-start.sh"])
            command = [*shell, "--harness", "antigravity", "--installation-key", "0" * 32]
            subprocess.run(command, capture_output=True, check=True)
            self.assertTrue(marker.exists())
            marker.unlink()
            repo = base / "checkout"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            moved = runtime.rename(repo / "runtime")
            if os.name == "nt":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(runtime), str(moved)],
                               capture_output=True, check=True)
            else:
                runtime.symlink_to(moved, target_is_directory=True)
            result = subprocess.run(command, capture_output=True, check=True)
            self.assertEqual(b"{}", result.stdout)
            self.assertFalse(marker.exists())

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
