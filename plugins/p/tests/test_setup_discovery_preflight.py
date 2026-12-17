"""Exercise setup through the documented shell launcher and Python entry point."""
import json
from contextlib import chdir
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
        from home_env import home_vars
        self.enterContext(patch.dict(os.environ, home_vars(self.base)))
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

    def test_python_entry_rejects_checkout_store_before_creating_registry(self):
        state = self.base / "state"
        with patch.dict(os.environ, LOCALAPPDATA=str(state), XDG_STATE_HOME=str(state),
                        CLAUDE_CONFIG_DIR=str(self.base / "claude")):
            registry = setup_cli.registry_path().parent
            with self.assertRaisesRegex(ValueError, "outside repositories"):
                setup_cli.main(["apply", "--hook", "--store", str(self.unsafe),
                                "--setup-root", str(self.setup)])
            self.assertFalse(registry.exists())
            self.assertFalse(self.setup.exists())

    def launcher(self, options, env, cwd=None, trace=False, launcher=None):
        shell = shutil.which("sh")
        if not shell and os.name == "nt":
            shell = str(Path(shutil.which("git")).parents[1] / "bin/sh.exe")
        return subprocess.run([shell, *(["-x"] if trace else []), str(launcher or PLUGIN / "bin/python-launcher"), "-B",
                               (PLUGIN / "bin/p-setup").as_posix(), *options],
                              cwd=cwd, env=env, capture_output=True, timeout=30)

    @unittest.skipUnless(os.name == "nt", "Windows Git installation layout")
    def test_program_files_git_without_mingw_mount(self):
        script = (PLUGIN / "bin/python-launcher").read_text()
        launcher = self.base / "launcher"
        script = script.replace("if system_utility git; then", "if false; then")
        script = script.replace("trusted_windows_git /mingw64/bin/git.exe",
                                "trusted_windows_git /missing/git.exe")
        launcher.write_bytes(script.encode())
        env = dict(os.environ, POLSTOOLS_PYTHON=sys.executable)
        result = self.launcher(["check"], env, launcher=launcher, trace=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(b"/Git/cmd/git.exe", result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows short path aliases")
    def test_short_appdata_interpreter(self):
        import ctypes
        root = self.base / "application data"
        candidate = root / "uv/python/fixture/python.exe"
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b'#!/bin/sh\necho 1\n')
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, len(buffer))
        if not 0 < length < len(buffer) or "~" not in Path(buffer.value).name:
            self.skipTest("short name unavailable")
        env = dict(os.environ, APPDATA=buffer.value, LOCALAPPDATA=buffer.value,
                   POLSTOOLS_PYTHON="", POLSTOOLS_STATE_DIR=str(self.setup))
        result = self.launcher(["check"], env)
        self.assertEqual((0, b"1"), (result.returncode, result.stdout.strip()), result.stderr)

    def test_reconcile_uses_recorded_store_with_ambiguous_defaults(self):
        from home_env import home_vars
        from test_setup import LauncherTests

        fixture = LauncherTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        shutil.copytree(PLUGIN, fixture.plugin, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for manifest in ("plugin.json", ".claude-plugin/plugin.json"):
            (fixture.plugin / manifest).write_text('{"name":"p","version":"2"}')
        env = dict(os.environ, **home_vars(self.base))
        env.update(CLAUDE_CONFIG_DIR=str(fixture.config), POLSTOOLS_STATE_DIR=str(self.setup))
        env.pop("RETRO_HOME", None)
        for root in (".retro", ".local/share/retro"):
            workflow = self.base / root / "workflow"
            workflow.mkdir(parents=True)
            (workflow / "workflow.sqlite").touch()
        for options in (["apply", "--hook", "--store", str(self.base / "store")], ["reconcile"]):
            result = self.launcher(options, env)
            self.assertEqual(0, result.returncode, result.stderr)

    def test_widget_preflight_without_perl(self):
        # Utilities are resolved from fixed system directories. Mask Perl at
        # that lookup boundary so this also exercises hosts that ship it.
        script = (PLUGIN / "bin/python-launcher").read_text()
        launcher = self.base / "launcher"
        launcher.write_bytes(script.replace("system_utility() {", "system_utility() {\n"
                                            '  [ "$1" != perl ] || return 1').encode())
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\nexit 1\n')
        candidate.chmod(0o700)
        marker = self.base / "calls"
        from home_env import home_vars
        env = dict(os.environ, **home_vars(self.base))
        env.update(POLSTOOLS_PYTHON=str(candidate), MARKER=marker.as_posix(),
                   RETRO_HOME=str(self.base / "retro"), CLAUDE_CONFIG_DIR=str(self.base))
        for parent in (self.repo, self.base):
            for quote in ("'", '"'):
                widget = parent / "widget \u2603 settings.json"
                settings = {"statusLine": {"command": f"ccstatusline --config {quote}{widget}{quote}"}}
                (self.base / "settings.json").write_text(json.dumps(settings))
                result = self.launcher(["apply", "--harness", "claude", "--statusline"],
                                       env, launcher=launcher)
                self.assertEqual(parent == self.base, marker.exists(), result.stderr)
                if parent == self.repo:
                    self.assertEqual(2, result.returncode)
                marker.unlink(missing_ok=True)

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

    def test_ignored_harness_files_reach_python_but_ignored_state_does_not(self):
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        marker = self.base / "calls"
        env = dict(os.environ, MARKER=marker.as_posix(), POLSTOOLS_PYTHON=str(candidate),
                   POLSTOOLS_STATE_DIR=str(self.setup), RETRO_HOME=str(self.base / "retro"),
                   CODEX_HOME=str(self.repo), CLAUDE_CONFIG_DIR=str(self.repo))
        ignore = self.repo / ".gitignore"
        ignore.write_text("*\n")
        alias = self.base / "alias"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", alias, self.repo],
                           capture_output=True, check=True)
        else:
            alias.symlink_to(self.repo, target_is_directory=True)
        result = self.launcher(["apply", "--hook"], dict(env, CLAUDE_CONFIG_DIR=str(alias)))
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertFalse(marker.exists())
        for harness, filename in (("claude", "settings.json"), ("codex", "config.toml")):
            options = ["apply", "--harness", harness, "--hook"]
            ignore.write_text("*\n")
            result = self.launcher(options, env)
            self.assertTrue(marker.exists(), result.stderr)
            marker.unlink()
            result = self.launcher(options, dict(env, POLSTOOLS_STATE_DIR=str(self.unsafe)))
            self.assertEqual(2, result.returncode)
            self.assertFalse(marker.exists())
            target = self.repo / filename
            target.touch()
            ignore.write_text("*\n!" + filename + "\n")
            self.assertEqual(2, self.launcher(options, env).returncode)
            self.assertFalse(marker.exists())
            subprocess.run(["git", "-C", self.repo, "add", "--", filename], check=True)
            ignore.write_text("*\n")
            self.assertEqual(2, self.launcher(options, env).returncode)
            self.assertFalse(marker.exists())

    def test_nested_profiles_and_redundant_separators_before_python(self):
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        marker = self.base / "calls"
        inner = self.repo / "profile"
        inner.mkdir()
        (inner / "settings.json").touch()
        subprocess.run(["git", "-C", self.repo, "add", "profile/settings.json"], check=True)
        subprocess.run(["git", "init", "-q", inner], check=True)
        # Use a private ignore rule so the outer worktree cannot inherit it.
        (inner / ".git/info/exclude").write_text("/*\n")
        rules = self.repo / ".gitignore"
        rules.write_text("/profile/*\n")

        def check(root, harness, accepted):
            spelling = root.as_posix() + "//./"
            env = dict(os.environ, MARKER=marker.as_posix(), POLSTOOLS_PYTHON=str(candidate),
                       POLSTOOLS_STATE_DIR=str(self.setup), RETRO_HOME=str(self.base / "retro"),
                       CODEX_HOME=spelling, CLAUDE_CONFIG_DIR=spelling)
            result = self.launcher(["apply", "--harness", harness, "--hook"], env)
            self.assertEqual(accepted, marker.exists(), result.stderr)
            if not accepted:
                self.assertEqual(2, result.returncode)
            marker.unlink(missing_ok=True)

        check(inner, "claude", False)
        subprocess.run(["git", "-C", self.repo, "rm", "--cached", "profile/settings.json"], check=True)
        rules.write_text("/profile/settings.json\n")
        check(inner, "claude", False)
        rules.write_text("/profile/*\n")
        plain = self.base / "plain"
        plain.mkdir()
        for root in (inner, plain):
            for harness in ("claude", "codex"):
                check(root, harness, True)

    def test_launcher_preflight_precedes_first_python_invocation(self):
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        marker = self.base / "calls"
        env = dict(os.environ, POLSTOOLS_PYTHON=str(candidate), POLSTOOLS_STATE_DIR="",
                   HOME=str(self.base), USERPROFILE=str(self.base), CLAUDE_CONFIG_DIR="", CODEX_HOME="",
                   LOCALAPPDATA=str(self.base), XDG_STATE_HOME=str(self.base), STATUSLINE_STATE_DIR="",
                   MARKER=marker.as_posix())

        def run(options, **overrides):
            return self.launcher(options, dict(env, **overrides))

        # All missing destinations have the same existing ancestor. The
        # interpreter has its own check after preflight completes.
        result = self.launcher(["check"], env, trace=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn(b"//HEAD", result.stderr)
        self.assertEqual(2, sum(b"GIT_DISCOVERY_ACROSS_FILESYSTEM=1" in line and line.endswith(b" rev-parse --git-dir")
                                for line in result.stderr.splitlines()))
        self.assertGreaterEqual(len(marker.read_text().splitlines()), 1)
        marker.unlink()
        claude = self.base / "claude"
        claude.mkdir()
        widget = (self.repo / "widget settings.json").as_posix()
        for separator in (" ", "="):
            command = f'ccstatusline --config{separator}"{widget}"'
            (claude / "settings.json").write_text(json.dumps({"statusLine": {"command": command}}))
            result = run(["apply", "--harness", "claude", "--statusline"], CLAUDE_CONFIG_DIR=str(claude))
            self.assertEqual(2, result.returncode, result.stderr)
            self.assertFalse(marker.exists())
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
        (self.base / ".retro").mkdir()
        (self.base / ".retro/metrics.jsonl").touch()
        workflow = self.base / ".local/share/retro/workflow"
        workflow.parent.mkdir(parents=True)
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", workflow, self.repo],
                           capture_output=True, check=True)
        else:
            workflow.symlink_to(self.repo, target_is_directory=True)
        for options, overrides in (
            (["apply"], {"RETRO_HOME": "", "STATUSLINE_STATE_DIR": external}),
            (["apply"], {"STATUSLINE_STATE_DIR": bad, "RETRO_HOME": external}),
            (["reconcile"], {"STATUSLINE_STATE_DIR": bad, "RETRO_HOME": external}),
            (["check"], {"XDG_STATE_HOME": bad, "LOCALAPPDATA": bad}),
            (["apply", "--setup-root", external, "--store", external],
             {"XDG_STATE_HOME": bad, "LOCALAPPDATA": bad}),
            (["check"], {"POLSTOOLS_STATE_DIR": bad}),
            (["check", "--setup-root", bad], {}),
            (["apply", "--hook"], {"RETRO_HOME": bad}),
            ([], {"RETRO_HOME": bad}),
            (["--harness=codex"], {"HOME": bad, "USERPROFILE": bad, "CODEX_HOME": external,
                                   "RETRO_HOME": ""}),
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

    def test_linked_setup_lock_rejected_before_probe(self):
        target = self.repo / "lock-target"
        target.touch()
        marker = self.base / "calls"
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        env = dict(os.environ, POLSTOOLS_STATE_DIR=str(self.setup), POLSTOOLS_PYTHON=str(candidate),
                   HOME=str(self.base), USERPROFILE=str(self.base), CLAUDE_CONFIG_DIR="", CODEX_HOME="",
                   RETRO_HOME=str(self.base / "retro"), MARKER=marker.as_posix())
        self.setup.mkdir()
        lock = self.setup / "setup.lock"
        try:
            lock.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", lock, self.repo],
                           capture_output=True, check=True)
        result = self.launcher(["check"], env)
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn(b"requires external state and target paths", result.stderr)
        self.assertFalse(marker.exists())

    def test_linked_host_files_rejected_before_probe(self):
        target = self.repo / "host-file"
        target.touch()
        marker = self.base / "calls"
        candidate = self.base / "python"
        candidate.write_bytes(b'#!/bin/sh\necho called >> "$MARKER"\necho 1\n')
        candidate.chmod(0o700)
        env = dict(os.environ, POLSTOOLS_STATE_DIR=str(self.setup), POLSTOOLS_PYTHON=str(candidate),
                   HOME=str(self.base), USERPROFILE=str(self.base), CLAUDE_CONFIG_DIR="", CODEX_HOME="",
                   RETRO_HOME=str(self.base / "retro"), MARKER=marker.as_posix())
        for harness, path in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json"),
                              ("codex", ".codex/config.toml"), ("antigravity", ".gemini/config/hooks.json")):
            with self.subTest(harness=harness, path=path):
                host_file = self.base / path
                host_file.parent.mkdir(parents=True, exist_ok=True)
                try:
                    host_file.symlink_to(target)
                except OSError as error:
                    if getattr(error, "winerror", None) != 1314:
                        raise
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", host_file, target.parent],
                                   capture_output=True, check=True)
                result = self.launcher(["apply", "--harness", harness], env)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertIn(b"requires external state and target paths", result.stderr)
                self.assertFalse(marker.exists())
                if host_file.is_junction():
                    host_file.rmdir()
                else:
                    host_file.unlink()

    def test_launcher_selects_only_requested_profiles_before_probe(self):
        linked = self.base / ".claude"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", linked, self.repo],
                           check=True, capture_output=True)
        else:
            linked.symlink_to(self.repo, target_is_directory=True)
        (self.repo / "settings.json").write_text("{}")
        codex = self.base / "codex"
        scope = json.dumps([{"harness": "codex", "config_root": codex.as_posix(),
                             "root": (self.base / "plugin").as_posix(), "version": "2"}])
        env = dict(os.environ, HOME=str(self.base), USERPROFILE=str(self.base), CLAUDE_CONFIG_DIR="",
                   CODEX_HOME=str(codex), XDG_STATE_HOME=str(self.base), LOCALAPPDATA=str(self.base),
                   POLSTOOLS_PYTHON=sys.executable, POLSTOOLS_STATE_DIR=str(self.setup),
                   STATUSLINE_STATE_DIR=str(self.base / "legacy"), RETRO_HOME=str(self.base / "retro"))
        result = self.launcher(["reconcile", "--scope", scope], env)
        self.assertEqual(0, result.returncode, result.stderr)
        with patch.dict(os.environ, env), patch.object(setup_cli, "enabled_install", return_value={
            "root": str(PLUGIN), "version": "2"
        }):
            self.assertEqual(0, setup_cli.main(["apply", "--harness", "codex", "--hook"]))
        key, = json.loads((self.setup / "dispatch.json").read_bytes())["installations"]
        result = self.launcher(["teardown", "--installation-key", key], env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({}, json.loads((self.setup / "dispatch.json").read_bytes())["installations"])
        for options, overrides in ((["apply"], {}), (["teardown", "--harness=claude"], {}),
                                   (["reconcile", "--scope", scope], {"CODEX_HOME": str(self.repo)})):
            result = self.launcher(options, dict(env, **overrides))
            self.assertEqual(2, result.returncode, result.stderr)
            self.assertIn(b"requires external state and target paths", result.stderr)

    def test_setup_discovers_only_external_uv_python(self):
        marker = self.base / "calls"
        roots = ("APPDATA", "LOCALAPPDATA") if os.name == "nt" else ("HOME",)
        executable = "python.exe" if os.name == "nt" else "bin/python3"
        layout = Path("uv/python") if os.name == "nt" else Path(".local/share/uv/python")
        env = dict(os.environ, APPDATA=str(self.base / "roaming"), LOCALAPPDATA=str(self.base / "local"),
                   HOME=str(self.base),
                   USERPROFILE=str(self.base), POLSTOOLS_PYTHON="", POLSTOOLS_STATE_DIR=str(self.setup),
                   CLAUDE_CONFIG_DIR=str(self.base / "claude"), MARKER=marker.as_posix())
        for key in roots:
            for root, cwd, trusted in ((self.base / key, self.repo, True),
                                       (self.repo, self.base / key, False),
                                       (self.base / key, self.base if os.name == "nt" else self.base / key, True)):
                with self.subTest(key=key, root=root, cwd=cwd):
                    marker.unlink(missing_ok=True)
                    candidate = root / layout / "cpython-3.12" / executable
                    candidate.parent.mkdir(parents=True, exist_ok=True)
                    candidate.write_bytes(b'#!/bin/sh\necho "$1 $2 $3 $4" >> "$MARKER"\nexec "$TEST_PYTHON" "$@"\n')
                    candidate.chmod(0o700)
                    result = self.launcher(["check"], dict(env, TEST_PYTHON=Path(sys.executable).as_posix(),
                                                           **{key: str(root)}), cwd)
                    if trusted:
                        self.assertEqual(0, result.returncode, result.stderr)
                        self.assertIn(b"Owned installations:", result.stdout)
                        self.assertEqual(["-I -S -B -c", "-I -S -B -B"], marker.read_text().splitlines())
                    else:
                        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt", "Windows Codex installation layout")
    def test_standalone_reader_requires_trusted_spelling_and_target(self):
        from external_state import fixed_external

        programs = self.base / "local/Programs"
        link = programs / "OpenAI/Codex/bin"
        project = programs / "project"
        project.mkdir(parents=True)
        link.parent.mkdir(parents=True)
        configured = self.base / "configured"
        releases = Path("packages/standalone/releases/0.1.0-win/bin")
        default = self.base / ".codex" / releases
        repository = default.parent.parent / "checkout"
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
        checkout = programs / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        for spelling, target, accepted in (
            (link, default, True),
            (link, configured / releases, True),
            (link, self.base / ".codex/other", False),
            (link, repository / "bin", False),
            (project / "bin", default, False),
            (checkout / "bin", default, False),
        ):
            with self.subTest(spelling=spelling, target=target):
                target.mkdir(parents=True, exist_ok=True)
                binary = target / "codex.exe"
                binary.write_bytes(b"MZ")
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", spelling, target],
                               check=True, capture_output=True)
                try:
                    with patch.dict(os.environ, PATH="", CODEX_HOME=str(configured),
                                    P_UPDATE_CODEX=str(spelling / "codex.exe")), chdir(project):
                        if accepted:
                            found = setup_inventory.codex_inventory_reader()
                            self.assertEqual(str(binary.resolve()), found)
                            self.assertEqual(binary.resolve(), fixed_external(found))
                        else:
                            with self.assertRaises(ValueError):
                                setup_inventory.codex_inventory_reader()
                finally:
                    spelling.rmdir()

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
