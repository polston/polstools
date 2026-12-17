"""Interrupted upgrades may resume with a different release inventory."""

from contextlib import chdir
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import venv

from home_env import home_vars

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import external_state
import setup_bundle as bundle
import setup_cli


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, home_vars(home), RETRO_HOME=str(Path(home) / "retro")))

    def test_reconcile_repairs_owned_launcher_modes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {name: b"launcher" for name in bundle.POSIX_EXECUTABLES}
            bundle.publish_assets(root, files)
            for name in files:
                target = root / name
                target.chmod(0o600)
                with self.subTest(name=name):
                    if os.name == "nt":
                        modes = {root / key: 0o700 for key in files}
                        modes[target] = 0o600
                        with patch.object(bundle, "os", wraps=os) as platform, \
                                patch.object(bundle, "external_path", side_effect=lambda path: path), \
                                patch.object(type(root), "stat", lambda path: Mock(st_mode=modes[path])), \
                                patch.object(type(root), "chmod", lambda path, mode: modes.update({path: mode})):
                            platform.name = "posix"
                            platform.access.return_value = True
                            self.check_mode_repair(root, files, name)
                            self.assertEqual(0o700, modes[target])
                    else:
                        self.check_mode_repair(root, files, name)
                        self.assertEqual(0o700, target.stat().st_mode & 0o777)

    def check_mode_repair(self, root, files, name):
        with self.assertRaisesRegex(ValueError, "recovery bundle launcher is not executable: " + name):
            bundle.verify_files(root, files)
        bundle.publish_assets(root, files)
        bundle.verify_files(root, files)

    def assert_teardown_refused(self, root, marker):
        commands = ([[bundle.windows_shell(), *bundle.WINDOWS_FLAGS, root / "p-setup-teardown.ps1"],
                     [root / "p-setup-teardown.cmd"]] if os.name == "nt"
                    else [[root / "p-setup-teardown"]])
        for command in commands:
            with self.subTest(entry=command[-1]):
                result = subprocess.run([*command, "--verify"], capture_output=True, timeout=8)
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt" or sys.platform == "linux", "requires GNU realpath")
    def test_posix_teardown_checks_relative_and_absolute_entry_points(self):
        git = external_state.windows_git() if os.name == "nt" else Path(shutil.which("git")).resolve()
        shell = (next(parent / "bin/sh.exe" for parent in git.parents if (parent / "bin/sh.exe").is_file())
                 if os.name == "nt" else "/bin/sh")
        for relocated in ("setup", "runtime"):
            with self.subTest(relocated=relocated), tempfile.TemporaryDirectory() as temp:
                base = Path(temp).resolve()
                setup, runtime = base / "setup", base / "runtime"
                setup.mkdir()
                runtime.mkdir()
                prefix = (subprocess.check_output([shell, "-c", 'cygpath -u "$1"', "sh", base],
                                                  text=True).strip() if os.name == "nt" else str(base))
                pin = prefix + "/runtime/python"
                (runtime / "python").write_bytes(("#!/bin/sh\ntouch " + shlex.quote(prefix + "/called")).encode())
                (runtime / "python").chmod(0o700)
                (setup / "python.pin").write_bytes(pin.encode())
                (setup / "setup.pyz").touch()
                git_path = (subprocess.check_output([shell, "-c", 'cygpath -u "$1"', "sh", git],
                                                    text=True).strip() if os.name == "nt" else str(git))
                script = bundle.posix_teardown(lambda name: git_path if name == "git" else "/usr/bin/" + name,
                                               prefix + "/setup", pin)
                (setup / "p-setup-teardown").write_bytes(script.encode())
                (setup / "p-setup-teardown").chmod(0o700)
                entries = [(prefix + "/setup/p-setup-teardown", base), ("./p-setup-teardown", setup),
                           ("setup/p-setup-teardown", base)]
                marker = base / "called"

                def run(entry, cwd):
                    return subprocess.run([shell, "-c", 'exec "$1"', "sh", entry], cwd=cwd).returncode

                for entry, cwd in entries:
                    self.assertEqual(0, run(entry, cwd))
                    self.assertTrue(marker.is_file())
                    marker.unlink()
                repo = base / "checkout"
                subprocess.run([git, "init", "-q", repo], check=True)
                original = base / relocated
                if relocated == "setup":
                    elsewhere = original.rename(base / "elsewhere")
                    self.assertNotEqual(0, run("./p-setup-teardown", elsewhere))
                    self.assertFalse(marker.exists())
                    elsewhere.rename(original)
                moved = original.rename(repo / relocated)
                if os.name == "nt":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", original, moved],
                                   capture_output=True, check=True)
                else:
                    original.symlink_to(moved, target_is_directory=True)
                for entry, cwd in entries:
                    self.assertNotEqual(0, run(entry, cwd))
                    self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_hook_bounds_stalled_pin_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            launcher = bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve())
            source = launcher.read_text(encoding="utf-8-sig")
            read = "$pin = [IO.File]::ReadAllText($pinFile)"
            self.assertIn(read, source)
            launcher.write_text(source.replace(read, "[IO.File]::WriteAllText((Join-Path $root 'entered'), [string]$PID)\n"
                                                "    [Threading.Thread]::Sleep(10000)\n    " + read),
                                encoding="utf-8-sig")
            (root / "setup.pyz").write_text("from pathlib import Path\nPath('called').touch()")
            result = subprocess.run([bundle.windows_shell(), *bundle.WINDOWS_FLAGS, launcher, "--harness",
                                     "antigravity", "--installation-key", "0" * 32],
                                    input=b"", capture_output=True, timeout=4, check=True)
            self.assertEqual(b"{}", result.stdout)
            pid = int((root / "entered").read_text())
            subprocess.run([bundle.windows_shell(), "-NoProfile", "-Command",
                            f"$p = Get-Process -Id {pid} -ErrorAction SilentlyContinue\n"
                            "if ($p -and -not $p.WaitForExit(1500)) { exit 1 }\nexit 0"],
                           capture_output=True, timeout=4, check=True)
            self.assertFalse((root / "called").exists())

    @unittest.skipUnless((sys.platform, "claude") in setup_cli.HOOKS, "native hook unsupported")
    def test_dormant_hook_still_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            root = base / "setup"
            common = ["--setup-root", str(root), "--store", str(base / "store")]
            identity = {"id": "p@polstools", "version": "1", "root": str(setup_cli.PLUGIN)}
            with patch.dict(os.environ, home_vars(temp), CLAUDE_CONFIG_DIR=str(base / "claude"),
                            CODEX_HOME=str(base / "codex")), patch.object(
                    setup_cli, "enabled_install", return_value=identity), patch.object(
                    setup_cli, "recorded_install", return_value=identity):
                self.assertEqual(0, setup_cli.main(["apply", "--hook", *common]))
                key, = bundle.load(root)[1]["installations"]
                self.assertEqual(0, setup_cli.main(["apply", "--harness", "codex", "--statusline", *common]))
                self.assertEqual(0, setup_cli.main(["teardown", "--installation-key", key, *common]))
                self.assertEqual(0, setup_cli.main(["check", "--harness", "codex", *common]))
                bundle.verify_assets(root, include_hook=False)
                launcher, = root.glob("session-start.*")
                launcher.write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "content changed"):
                    bundle.verify_assets(root, include_hook=False)

    def test_status_only_bundle_skips_hook_dependencies(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(
            bundle, "system_utility", wraps=bundle.system_utility
        ) as utilities:
            root = Path(temp).resolve()
            bundle.install(root, setup_cli.PLUGIN, Path(sys.executable).resolve(), include_hook=False)
            bundle.verify_assets(root, include_hook=False)
            self.assertFalse(any(root.glob("session-start.*")))
            self.assertNotIn(("timeout",), [call.args for call in utilities.call_args_list])

    @unittest.skipUnless(sys.platform == "linux", "requires native Linux utilities")
    def test_hook_uses_verified_profile_utilities_and_requires_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            profile = root / "run/current-system/sw/bin"
            profile.mkdir(parents=True)
            shutil.copy2(shutil.which("timeout"), profile / "timeout")
            for name in ("realpath", "git", "env", "cmp"):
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
            with patch.dict(os.environ, home_vars(temp), APPDATA=str(data),
                            POLSTOOLS_PYTHON=str(python), PATH=""), patch.object(sys, "executable", ""):
                self.assertEqual(bundle.pin_python(), python.resolve())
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
            with patch.dict(os.environ, home_vars(base),
                            CLAUDE_CONFIG_DIR=str(config)), patch.object(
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
            self.assert_teardown_refused(root, marker)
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
            self.assert_teardown_refused(root, marker)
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
