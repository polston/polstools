import importlib.machinery
import importlib.util
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from home_env import home_vars, strip_harness_env


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_ROOT.parents[1]
CTL_PATH = PLUGIN_ROOT / "bin" / "statusline-ctl"
PROFILE_CTL_PATH = PLUGIN_ROOT / "bin" / "skill-profile-ctl"


def load_ctl():
    loader = importlib.machinery.SourceFileLoader("statusline_ctl", str(CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class StatuslineUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = load_ctl()

    def test_disk_full_after_first_replace_uses_prestaged_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", repo], check=True)
            (repo / ".gitignore").write_text("/*\n")
            targets = [repo / name for name in ("settings.json", "config.toml")]
            for target in targets:
                target.write_bytes(b"original")
            replace, stage = os.replace, self.ctl._stage_write
            destinations = []
            full = False
            def publish(source, destination):
                nonlocal full
                destinations.append(destination)
                if len(destinations) == 2:
                    full = True
                    raise OSError(errno.ENOSPC, "full")
                replace(source, destination)
            def allocate(*args):
                if full:
                    raise OSError(errno.ENOSPC, "full")
                return stage(*args)
            with mock.patch.object(os, "replace", side_effect=publish), mock.patch.object(
                self.ctl, "_stage_write", side_effect=allocate
            ), self.assertRaises(OSError) as failure:
                self.ctl.atomic_write_many([(target, b"updated", True) for target in targets])
            self.assertEqual(errno.ENOSPC, failure.exception.errno)
            self.assertEqual([*targets, targets[0]], destinations)
            self.assertEqual([b"original", b"original"], [target.read_bytes() for target in targets])
            self.assertEqual([], list(repo.glob(".*.tmp")))

    def test_apply_preserves_host_edit_before_staging(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {**home_vars(Path(tmp)), "STATUSLINE_STATE_DIR": tmp}, clear=True
        ):
            target = self.ctl.paths()
            settings = target["claude"]
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_bytes(b"{}")
            concurrent = b'{"theme":"dark"}'
            write_many = self.ctl.atomic_write_many

            def host_save(changes):
                settings.write_bytes(concurrent)
                return write_many(changes)

            with mock.patch.object(self.ctl, "atomic_write_many", side_effect=host_save):
                with self.assertRaisesRegex(OSError, "configuration changed"):
                    self.ctl.apply_config()
            self.assertEqual(settings.read_bytes(), concurrent)
            self.assertFalse(target["rollback"].exists())
            self.assertFalse(target["renderer"].exists())
            self.assertFalse(target["codex"].exists())

    @unittest.skipUnless(os.name == "nt", "requires Git for Windows")
    def test_powershell_profile_with_only_per_user_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = strip_harness_env(os.environ)
            env.update({**home_vars(root), "LOCALAPPDATA": tmp,
                        "POLSTOOLS_PYTHON": sys.executable, "P_STATUSLINE_NO_REFRESH": "1",
                        "P_SKILL_CONFIG_FILE": str(root / "profile.json"),
                        "P_SKILL_STATE_DIR": str(root / "sessions"), "COLUMNS": "200"})
            git_core = subprocess.check_output(["git", "--exec-path"], text=True).strip()
            git_bin = Path(git_core).parents[1] / "bin"
            candidate = root / "Programs/Git/cmd/git.exe"
            candidate.parent.mkdir(parents=True)
            shutil.copyfile(git_bin / "git.exe", candidate)
            env["PATH"] = str(git_bin) + os.pathsep + env["PATH"]
            # Substitute only the OS folder/registry sources in the fixture.
            renderer = PLUGIN_ROOT / "renderer" / "claude-statusline.ps1"
            script = renderer.read_text("utf-8").replace(
                "[Environment]::GetFolderPath($folder)",
                "if ($folder -eq 'LocalApplicationData') { $env:LOCALAPPDATA }",
            ).replace("foreach ($view in 'Registry64', 'Registry32')", "foreach ($view in @())")
            install = root / "renderer"
            install.mkdir()
            (install / renderer.name).write_text(script, encoding="utf-8-sig")
            shutil.copy(renderer.with_name("skill-profile-label.py"), install)
            shutil.copytree(PLUGIN_ROOT / "lib", root / "lib")
            shutil.copy(PLUGIN_ROOT / "profiles/skill-activation-v1.json", install)
            def render():
                return subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                     str(install / renderer.name)], input="{}", text=True, encoding="utf-8",
                    capture_output=True, cwd=root, env=env, check=True,
                ).stdout

            self.assertIn("p:h", render())
            candidate.unlink()
            self.assertIn("p:?", render())

    def test_claude_provider_recognizes_earlier_p_renderer_commands_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed = Path(tmp) / "installed-v1"
            installed.mkdir()
            owned = (installed / "claude-statusline.py", installed / "claude-statusline.ps1")
            for path in owned:
                path.write_text("", "utf-8")
            desired = {"type": "command", "command": "python3 \"" + owned[0].as_posix() + "\""}
            ps1 = owned[1].as_posix()
            cases = {
                "pwsh -NoProfile -File \"" + ps1 + "\"": "legacy",
                "powershell -NoProfile -ExecutionPolicy Bypass -File \"" + ps1 + "\"": "legacy",
                "/usr/bin/python3 " + owned[0].as_posix(): "legacy",
                "pwsh -NoProfile -File \"" + ps1 + "\" --extra": "external",
                "bash -c \"pwsh -File " + ps1 + "\"": "external",
                "pwsh -NoProfile -File \"" + str(Path(tmp) / "elsewhere.ps1") + "\"": "external",
                "my-renderer \"" + ps1 + "\"": "external",
            }
            for command, expected in cases.items():
                with self.subTest(command=command):
                    self.assertEqual(
                        self.ctl.claude_provider({"type": "command", "command": command}, desired, owned),
                        expected,
                    )

    def test_profile_rejects_renderer_paths_outside_the_renderer_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = json.loads((PLUGIN_ROOT / "profiles" / "aligned-v1.json").read_text("utf-8"))
            for key, value in (
                ("claudeRenderer", "../bin/statusline-ctl"),
                ("claudeRendererWindows", None),
                ("claudeRenderer", "renderer/../../outside.py"),
            ):
                with self.subTest(key=key, value=value):
                    broken = dict(profile, **{key: value})
                    path = Path(tmp) / "profile.json"
                    path.write_text(json.dumps(broken), "utf-8")
                    with self.assertRaises(ValueError):
                        self.ctl.load_profile(path)

    def test_claude_provider_recognizes_only_direct_ccstatusline(self):
        desired = {"type": "command", "command": "bundled"}
        self.assertEqual(self.ctl.claude_provider(desired, desired), "bundled")
        self.assertEqual(self.ctl.claude_provider(None, desired), "missing")
        self.assertEqual(
            self.ctl.claude_provider(
                {"type": "command", "command": "/usr/local/bin/ccstatusline"},
                desired,
            ),
            "ccstatusline",
        )
        self.assertEqual(
            self.ctl.claude_provider(
                {"type": "command", "command": "npx ccstatusline"}, desired
            ),
            "external",
        )


class StatuslineCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctl = load_ctl()

    def make_env(self, root):
        env = strip_harness_env(os.environ)
        env.pop("RETRO_HOME", None)
        env.pop("P_STATUSLINE_NUDGE", None)
        env.update(
            {
                "STATUSLINE_CLAUDE_SETTINGS": str(root / "claude-settings.json"),
                "STATUSLINE_CODEX_CONFIG": str(root / "codex-config.toml"),
                "STATUSLINE_STATE_DIR": str(root / "state"),
                "STATUSLINE_INSTALL_DIR": str(root / "install"),
                "STATUSLINE_CCSTATUSLINE_CONFIG": str(root / "ccstatusline.json"),
                "USERPROFILE": str(root / "profile-marker"),
                **home_vars(str(root / "profile-marker")),
                "LOCALAPPDATA": str(root / "local"), "XDG_STATE_HOME": str(root / "state"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def run_ctl(self, command, env, *options):
        return subprocess.run(
            [sys.executable, str(CTL_PATH), command, *options],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
        )

    def test_json_settings_round_trip_exact_bytes(self):
        hooks = b'"hooks":{"SessionStart": [ ]}'
        for prefix, newline in ((b"", b""), (b"\xef\xbb\xbf", b"\r\n")):
            for widget in (False, True):
                with self.subTest(prefix=prefix, widget=widget), tempfile.TemporaryDirectory() as tmp:
                    env = self.make_env(Path(tmp))
                    claude = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
                    target = claude
                    member = hooks
                    if widget:
                        claude.write_bytes(b'{"statusLine":{"command":"ccstatusline","type":"command"}}')
                        target = Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"])
                        member = b'"lines":[[{"type":"text","id":"keep"}]],"theme": "plain"'
                    original = prefix + b"{" + newline + member + newline + b"}" + newline
                    target.write_bytes(original)
                    for command in ("apply", "restore"):
                        result = self.run_ctl(command, env)
                        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                        if command == "apply":
                            self.assertNotEqual(target.read_bytes(), original)
                    self.assertEqual(target.read_bytes(), original)

    def test_apply_and_restore_refuse_a_different_profile(self):
        for variable in ("STATUSLINE_CODEX_CONFIG", "STATUSLINE_CLAUDE_SETTINGS"):
            with self.subTest(variable=variable), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.make_env(root)
                original = Path(env[variable])
                if variable == "STATUSLINE_CODEX_CONFIG":
                    original.write_text('[tui]\nstatus_line = ["model"]\n', encoding="utf-8")
                applied = self.run_ctl("apply", env)
                self.assertEqual(applied.returncode, 0, applied.stderr)
                other = root / ("other" + original.suffix)
                other.write_bytes(original.read_bytes())
                env[variable] = str(other)
                files = (other, original, Path(env["STATUSLINE_STATE_DIR"]) / self.ctl.ROLLBACK_NAME,
                         Path(env["STATUSLINE_CODEX_CONFIG"]), Path(env["STATUSLINE_CLAUDE_SETTINGS"]))
                before = {path: path.read_bytes() for path in files}
                for command in ("restore", "apply"):
                    result = self.run_ctl(command, env)
                    self.assertIn(result.returncode, (1, 2))
                    self.assertIn("rollback target", result.stderr)
                    self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_apply_is_atomic_idempotent_and_preserves_unrelated_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            private_key = "api" + "_key"
            claude_original = {
                "theme": "dark",
                private_key: "sentinel-private-value",
            }
            codex_original = (
                'model = "example"\n\n'
                '[plugins."keep"]\n'
                'enabled = true\n\n'
                '[tui]\n'
                'theme = "ansi"\n'
                'status_line = ["model", "context-used"]\n'
            )
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text(
                json.dumps(claude_original, indent=2) + "\n", encoding="utf-8"
            )
            Path(env["STATUSLINE_CODEX_CONFIG"]).write_bytes(codex_original.encode("utf-8"))

            first = self.run_ctl("apply", env)
            self.assertEqual(first.returncode, 0, first.stderr)
            first_claude = Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_bytes()
            first_codex = Path(env["STATUSLINE_CODEX_CONFIG"]).read_bytes()
            second = self.run_ctl("apply", env)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(
                Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_bytes(), first_claude
            )
            self.assertEqual(
                Path(env["STATUSLINE_CODEX_CONFIG"]).read_bytes(), first_codex
            )

            claude_now = json.loads(first_claude)
            self.assertEqual(claude_now["theme"], "dark")
            self.assertEqual(claude_now[private_key], "sentinel-private-value")
            codex_now = first_codex.decode("utf-8")
            self.assertIn('[plugins."keep"]\nenabled = true', codex_now)
            self.assertIn('[tui]\ntheme = "ansi"', codex_now)
            self.assertEqual(
                self.ctl.read_codex_status(codex_now),
                (
                    "model-with-reasoning",
                    "current-dir",
                    "git-branch",
                    "context-remaining",
                    "five-hour-limit",
                    "weekly-limit",
                ),
            )
            rollback = (root / "state" / "rollback-v1.json").read_text(
                encoding="utf-8"
            )
            self.assertNotIn("sentinel-private-value", rollback)
            self.assertFalse(list(root.rglob("*.tmp")))

            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            self.assertEqual(
                json.loads(Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_text("utf-8")),
                claude_original,
            )
            self.assertEqual(
                Path(env["STATUSLINE_CODEX_CONFIG"]).read_text("utf-8"),
                codex_original,
            )

    def test_apply_restores_both_configs_after_each_simulated_write_failure(self):
        for fail_on in range(1, 8):
            with self.subTest(fail_on=fail_on), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.make_env(root)
                claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
                codex_path = Path(env["STATUSLINE_CODEX_CONFIG"])
                claude_original = b'{"theme": "dark"}\n'
                codex_original = b'[tui]\nstatus_line = ["model"]\n'
                claude_path.write_bytes(claude_original)
                codex_path.write_bytes(codex_original)
                real_replace = self.ctl.os.replace
                calls = 0

                def fail_once(source, destination):
                    nonlocal calls
                    calls += 1
                    if calls == fail_on:
                        raise OSError("simulated replace failure")
                    return real_replace(source, destination)

                with mock.patch.dict(os.environ, env), mock.patch.object(
                    self.ctl.os, "replace", side_effect=fail_once
                ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                    io.StringIO()
                ):
                    self.assertEqual(self.ctl.main(["apply"]), 2)

                self.assertEqual(claude_path.read_bytes(), claude_original)
                self.assertEqual(codex_path.read_bytes(), codex_original)
                self.assertFalse((root / "state" / "rollback-v1.json").exists())
                self.assertFalse((root / "install" / "claude-statusline.ps1").exists())
                self.assertFalse((root / "install" / "claude-statusline.py").exists())
                self.assertFalse(list(root.rglob("*.tmp")))

    def test_sync_repairs_safe_drift_then_becomes_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text("{}\n", "utf-8")
            Path(env["STATUSLINE_CODEX_CONFIG"]).write_text("[tui]\n", "utf-8")

            first = self.run_ctl("sync", env)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("applied:", first.stdout)
            self.assertIn("aligned:", first.stdout)
            first_claude = Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_bytes()
            first_codex = Path(env["STATUSLINE_CODEX_CONFIG"]).read_bytes()

            second = self.run_ctl("sync", env)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertNotIn("applied:", second.stdout)
            self.assertEqual(
                Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_bytes(), first_claude
            )
            self.assertEqual(
                Path(env["STATUSLINE_CODEX_CONFIG"]).read_bytes(), first_codex
            )

    def test_sync_restores_original_value_after_repairing_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.make_env(Path(tmp))
            config = Path(env["STATUSLINE_CODEX_CONFIG"])
            original = b'[tui]\nstatus_line = ["model"]\n'
            config.write_bytes(original)
            applied = self.run_ctl("apply", env)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            aligned = config.read_bytes()
            config.write_bytes(original.replace(b"model", b"branch"))
            synced = self.run_ctl("sync", env)
            self.assertEqual(synced.returncode, 0, synced.stderr)
            self.assertEqual(config.read_bytes(), aligned)
            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(config.read_bytes(), original)

    def test_codex_edits_preserve_bom_and_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.make_env(Path(tmp))
            config = Path(env["STATUSLINE_CODEX_CONFIG"])
            original = (b'\xef\xbb\xbf# settings\r\n[tui]\r\nstatus_line = ["original"] # keep\r\n'
                        b'other = true\r\n')
            config.write_bytes(original)
            aligned = json.dumps(self.ctl.CODEX_STATUS_LINE).encode("utf-8")
            for command in ("apply", "sync"):
                with self.subTest(command=command):
                    result = self.run_ctl(command, env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(config.read_bytes(), original.replace(b'["original"]', aligned))
                    restored = self.run_ctl("restore", env)
                    self.assertEqual(restored.returncode, 0, restored.stderr)
                    self.assertEqual(config.read_bytes(), original)

    def test_apply_preserves_ccstatusline_layout_and_adds_only_owned_widget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            codex_path = Path(env["STATUSLINE_CODEX_CONFIG"])
            claude_original = {
                "theme": "dark",
                "statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"},
            }
            codex_original = '[tui]\nstatus_line = ["model"]\n'
            cc_original = {
                "version": 3,
                "lines": [
                    [
                        {"id": "model", "type": "model", "color": "cyan"},
                        {"id": "branch", "type": "git-branch", "color": "magenta"},
                    ],
                    [{"id": "clock", "type": "clock", "metadata": {"timezone": "UTC"}}],
                    [],
                ],
                "powerline": {"enabled": True, "separators": [">"], "separatorInvertBackground": [False], "startCaps": [], "endCaps": [], "autoAlign": False, "continueThemeAcrossLines": False},
            }
            claude_path.write_text(json.dumps(claude_original, indent=2) + "\n", "utf-8")
            codex_path.write_text(codex_original, "utf-8")
            cc_path = Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"])
            cc_path.write_text(json.dumps(cc_original, indent=2) + "\n", "utf-8")
            claude_bytes = claude_path.read_bytes()

            applied = self.run_ctl("apply", env)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertIn("ccstatusline preserved", applied.stdout)
            self.assertEqual(claude_path.read_bytes(), claude_bytes)
            self.assertTrue((Path(env["STATUSLINE_INSTALL_DIR"]) / "skill-profile-label.py").is_file())
            cc_now = json.loads(cc_path.read_text("utf-8"))
            owned = [
                widget
                for line in cc_now["lines"]
                for widget in line
                if (widget.get("metadata") or {}).get("p.owner") == "skill-activation-v1"
            ]
            self.assertEqual(len(owned), 1)
            self.assertEqual(cc_now["lines"][0][:-1], cc_original["lines"][0])
            self.assertEqual(cc_now["lines"][1:], cc_original["lines"][1:])
            self.assertEqual(cc_now["powerline"], cc_original["powerline"])
            rollback = json.loads(
                (root / "state" / "rollback-v1.json").read_text("utf-8")
            )
            self.assertFalse(rollback["managed"]["claude"])
            self.assertIsNone(rollback["applied"]["claude"])
            self.assertIsNone(rollback["previous"]["claude"])
            self.assertTrue(rollback["managed"]["ccstatusline"])

            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("compatible: Claude ccstatusline", checked.stdout)

            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            self.assertEqual(claude_path.read_bytes(), claude_bytes)
            self.assertEqual(codex_path.read_text("utf-8"), codex_original)
            self.assertEqual(json.loads(cc_path.read_text("utf-8")), cc_original)

    def test_check_and_sync_ignored_host_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = self.make_env(root)
            repo = root / "profile"
            subprocess.run(["git", "init", "-q", repo], check=True)
            rules = repo / ".gitignore"
            rules.write_text("/settings.json\n/config.toml\n")
            env.update(STATUSLINE_CLAUDE_SETTINGS=str(repo / "settings.json"),
                       STATUSLINE_CODEX_CONFIG=str(repo / "config.toml"))
            refused = self.run_ctl("apply", env)
            self.assertEqual(2, refused.returncode, refused.stderr)
            self.assertEqual({".git", ".gitignore"}, {path.name for path in repo.iterdir()})
            self.assertFalse(Path(env["STATUSLINE_STATE_DIR"]).exists())
            rules.write_text("/settings.json\n/config.toml\n.*.tmp\n")
            for command in ("apply", "check", "sync", "restore"):
                result = self.run_ctl(command, env)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_profile_sync_upgrades_only_the_recorded_v1_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = self.make_env(root)
            repo = root / "profile"
            subprocess.run(["git", "init", "-q", repo], check=True)
            (repo / ".gitignore").write_text("/*\n")
            for name in ("STATUSLINE_CLAUDE_SETTINGS", "STATUSLINE_CODEX_CONFIG", "STATUSLINE_CCSTATUSLINE_CONFIG"):
                env[name] = str(repo / Path(env[name]).name)
            with mock.patch.dict(os.environ, env):
                target = self.ctl.paths()
                desired = self.ctl.desired_profile_widget(target)
                old_python = str(root / "old install" / "python3.12")
                target["claude"].write_text(json.dumps({"statusLine": {
                    "type": "command", "command": "ccstatusline"}}), encoding="utf-8")
                original = {"lines": [[dict(desired, color="cyan")]]}
                cc = target["ccstatusline"]
                cc.write_text(json.dumps(original), encoding="utf-8")
                with mock.patch.object(sys, "executable", old_python):
                    self.assertEqual(self.ctl.apply_config(), 0)
                rollback = target["rollback"]
                record = json.loads(rollback.read_bytes())
                record["schema"] = 1
                settings = json.loads(cc.read_bytes())
                widget = settings["lines"][0][0]
                old_command = widget["commandPath"]
                unrelated = self.ctl.profile_command(root / "unrelated.py", old_python)
                for command, recorded, bound in (
                    (unrelated, unrelated, cc),
                    (old_command, unrelated, cc),
                    (old_command, old_command, root / "other.json"),
                ):
                    widget["commandPath"] = command
                    record["applied"]["cc_widget"]["commandPath"] = recorded
                    record["targets"]["ccstatusline"] = str(bound)
                    rollback.write_text(json.dumps(record), encoding="utf-8")
                    cc.write_text(json.dumps(settings), encoding="utf-8")
                    before = cc.read_bytes(), rollback.read_bytes()
                    result = self.run_ctl("profile-sync", env)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual((cc.read_bytes(), rollback.read_bytes()), before)
                record["targets"]["ccstatusline"] = str(cc)
                rollback.write_text(json.dumps(record), encoding="utf-8")
                sibling = {"id": "other", "type": "command", "commandPath": old_command}
                settings["lines"].append([sibling])
                for formatted in (False, True):
                    with self.subTest(formatted=formatted):
                        rollback.write_text(json.dumps(record), encoding="utf-8")
                        widget["commandPath"] = old_command
                        def host_bytes():
                            if formatted:
                                return json.dumps(settings, indent="\t").replace(
                                    "\n", "\r\n").encode("utf-8-sig")
                            return json.dumps(settings, separators=(",", ":")).encode()
                        cc.write_bytes(host_bytes())
                        widget["commandPath"] = desired["commandPath"]
                        result = self.run_ctl("profile-sync", env)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(cc.read_bytes(), host_bytes())
                updated = json.loads(rollback.read_bytes())
                self.assertEqual(updated["previous"], record["previous"])
                self.assertEqual(updated["applied"]["cc_widget"], desired)
                restored = self.run_ctl("restore", env)
                self.assertEqual(restored.returncode, 0, restored.stderr)
                self.assertEqual(json.loads(cc.read_bytes()), {"lines": original["lines"] + [[sibling]]})

    def test_profile_sync_defers_owned_v2_widget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = self.make_env(root)
            with mock.patch.dict(os.environ, env):
                from setup_state import save, setup_root
                target = self.ctl.paths()
                widget = self.ctl.desired_profile_widget({"profile_label": root / "bundle" / "label"})
                cc = target["ccstatusline"]
                cc.write_text(json.dumps({"lines": [[widget]]}), encoding="utf-8")
                target["claude"].write_text(json.dumps({"statusLine": {
                    "type": "command", "command": "ccstatusline"}}), encoding="utf-8")
                record = {"harness": "claude", "config_root": str(target["claude"].parent),
                          "items": {"cc-widget": {"target": str(cc), "desired": widget}}}
                save(setup_root(), None, {"version": 1, "installations": {"fixture": record}})
                before = cc.read_bytes()
                result = self.run_ctl("profile-sync", env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(cc.read_bytes(), before)

    def test_profile_sync_leaves_unowned_widget_layout_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            codex_path = Path(env["STATUSLINE_CODEX_CONFIG"])
            cc_path = Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"])
            claude_path.write_text(
                json.dumps({"statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"}}, indent=2) + "\n",
                "utf-8",
            )
            codex_path.write_text('[tui]\nstatus_line = ["model"]\n', "utf-8")
            cc_path.write_text(
                json.dumps({"version": 3, "lines": [[{"id": "model", "type": "model"}], [], []]}, indent=2) + "\n",
                "utf-8",
            )
            before = (claude_path.read_bytes(), codex_path.read_bytes())
            first_cc = cc_path.read_bytes()
            first = self.run_ctl("profile-sync", env)
            self.assertEqual(first.returncode, 1, first.stderr)
            second = self.run_ctl("profile-sync", env)
            self.assertEqual(second.returncode, 1, second.stderr)
            self.assertEqual(cc_path.read_bytes(), first_cc)
            self.assertEqual(before, (claude_path.read_bytes(), codex_path.read_bytes()))

    def test_profile_sync_refuses_invalid_ccstatusline_without_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            cc_path = Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"])
            claude_path.write_text(
                json.dumps({"statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"}}),
                "utf-8",
            )
            cc_path.write_text("{broken", "utf-8")
            before = (claude_path.read_bytes(), cc_path.read_bytes())
            result = self.run_ctl("profile-sync", env)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(before, (claude_path.read_bytes(), cc_path.read_bytes()))
            self.assertFalse(Path(env["STATUSLINE_INSTALL_DIR"]).exists())
            applied = self.run_ctl("apply", env)
            self.assertEqual(applied.returncode, 2)
            self.assertEqual(before, (claude_path.read_bytes(), cc_path.read_bytes()))
            self.assertFalse(Path(env["STATUSLINE_CODEX_CONFIG"]).exists())
            self.assertFalse((root / "state").exists())

    def test_home_work_toggle_refreshes_status_bundle_and_label_in_same_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            env.update(
                {
                    "CODEX_THREAD_ID": "test-session",
                    "P_SKILL_CONFIG_FILE": str(root / "skill-global.json"),
                    "P_SKILL_STATE_DIR": str(root / "skill-sessions"),
                    "P_CODEX_CONFIG_FILE": str(root / "skill-codex.toml"),
                }
            )
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text(
                json.dumps({"statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"}}),
                "utf-8",
            )
            Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"]).write_text(
                json.dumps({"version": 3, "lines": [[{"id": "model", "type": "model"}], [], []]}),
                "utf-8",
            )

            def toggle(profile):
                return subprocess.run(
                    [sys.executable, str(PROFILE_CTL_PATH), profile],
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    env=env,
                )

            def installed_label():
                return subprocess.run(
                    [sys.executable, str(Path(env["STATUSLINE_INSTALL_DIR"]) / "skill-profile-label.py")],
                    input=json.dumps({"session_id": "test-session"}),
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    env=env,
                )

            opted_in = self.run_ctl("apply", env)
            self.assertEqual(opted_in.returncode, 0, opted_in.stderr)
            work = toggle("work")
            self.assertEqual(work.returncode, 0, work.stderr)
            self.assertEqual(installed_label().stdout.strip(), "p:w")
            state_files = list((root / "skill-sessions").glob("*.json"))
            self.assertEqual(len(state_files), 1)
            state_files[0].write_text("{broken", encoding="utf-8")
            self.assertEqual(installed_label().stdout.strip(), "p:?")
            home = toggle("home")
            self.assertEqual(home.returncode, 0, home.stderr)
            self.assertEqual(installed_label().stdout.strip(), "p:h")

    def test_apply_refuses_unknown_external_claude_renderer_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            codex_path = Path(env["STATUSLINE_CODEX_CONFIG"])
            claude_path.write_text(
                json.dumps({"statusLine": {"type": "command", "command": "custom-renderer"}}),
                "utf-8",
            )
            codex_path.write_text('[tui]\nstatus_line = ["model"]\n', "utf-8")
            before = (claude_path.read_bytes(), codex_path.read_bytes())

            applied = self.run_ctl("apply", env)
            self.assertEqual(applied.returncode, 1)
            self.assertIn("externally managed", applied.stdout)
            self.assertEqual(before, (claude_path.read_bytes(), codex_path.read_bytes()))
            self.assertFalse((root / "state").exists())

            synced = self.run_ctl("sync", env)
            self.assertEqual(synced.returncode, 1)
            self.assertIn("externally managed", synced.stdout)
            self.assertEqual(before, (claude_path.read_bytes(), codex_path.read_bytes()))
            self.assertFalse((root / "state").exists())

    def test_apply_and_restore_write_through_a_symlinked_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            dotfiles = root / "dot"
            subprocess.run(["git", "init", "-q", dotfiles], check=True)
            (dotfiles / ".gitignore").write_text("/*\n")
            links = {}
            for key, name, body in (
                ("STATUSLINE_CLAUDE_SETTINGS", "claude.json", '{"theme": "dark"}\n'),
                ("STATUSLINE_CODEX_CONFIG", "codex.toml", "[tui]\n"),
            ):
                target = dotfiles / name
                target.write_text(body, "utf-8")
                link = Path(env[key])
                try:
                    link.symlink_to(target)
                except OSError as error:
                    if getattr(error, "winerror", None) == 1314:
                        self.skipTest("file symlink privilege unavailable")
                    raise
                links[key] = (link, target)
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            claude_target = links["STATUSLINE_CLAUDE_SETTINGS"][1]
            codex_target = links["STATUSLINE_CODEX_CONFIG"][1]
            for link, target in links.values():
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.read_text("utf-8"), target.read_text("utf-8"))
            applied = json.loads(claude_target.read_text("utf-8"))
            self.assertIn("statusLine", applied)
            self.assertEqual(applied["theme"], "dark")
            self.assertIn("status_line", codex_target.read_text("utf-8"))
            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            for key, (link, target) in links.items():
                self.assertTrue(link.is_symlink(), key)
            self.assertEqual(json.loads(claude_target.read_text("utf-8")), {"theme": "dark"})
            self.assertNotIn("status_line", codex_target.read_text("utf-8"))
            (dotfiles / ".gitignore").write_text("/codex.toml\n")
            self.assertEqual(2, self.run_ctl("apply", env).returncode)
            subprocess.run(["git", "-C", dotfiles, "add", "claude.json"], check=True)
            (dotfiles / ".gitignore").write_text("/*\n")
            self.assertEqual(2, self.run_ctl("apply", env).returncode)

    def test_a_link_planted_at_a_rollback_or_bundle_path_is_refused(self):
        if os.name == "nt":
            self.skipTest("symbolic links need privileges on Windows")
        for planted in (
            Path("state") / "rollback-v1.json",
            Path("install") / "claude-statusline.py",
        ):
            with self.subTest(planted=str(planted)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.make_env(root)
                victim = root / "victim.txt"
                victim.write_text("untouched\n", "utf-8")
                link = root / planted
                link.parent.mkdir(parents=True)
                link.symlink_to(victim)
                result = self.run_ctl("apply", env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(victim.read_text("utf-8"), "untouched\n")
                self.assertTrue(link.is_symlink())
                self.assertFalse(Path(env["STATUSLINE_CLAUDE_SETTINGS"]).exists())
                self.assertFalse(Path(env["STATUSLINE_CODEX_CONFIG"]).exists())

    def test_a_dangling_settings_link_is_refused_and_creates_nothing(self):
        if os.name == "nt":
            self.skipTest("symbolic links need privileges on Windows")
        for key in ("STATUSLINE_CLAUDE_SETTINGS", "STATUSLINE_CODEX_CONFIG"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = self.make_env(root)
                missing = root / "dot" / "missing"
                missing.parent.mkdir()
                Path(env[key]).symlink_to(missing)
                result = self.run_ctl("apply", env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(missing.exists())
                self.assertFalse((root / "state").exists())
                self.assertFalse((root / "install").exists())

    def test_a_malformed_rollback_file_exits_two_without_a_traceback(self):
        for body in (
            {"schema": 2, "applied": "x"},
            {"schema": 2},
            {"schema": 2, "applied": {}, "previous": [], "managed": {}},
            {"schema": 2, "applied": {}, "previous": {}, "managed": []},
        ):
            for command in ("apply", "sync", "restore"):
                with self.subTest(body=body, command=command), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    env = self.make_env(root)
                    Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text("{}\n", "utf-8")
                    Path(env["STATUSLINE_CODEX_CONFIG"]).write_text("[tui]\n", "utf-8")
                    (root / "state").mkdir()
                    (root / "state" / "rollback-v1.json").write_text(json.dumps(body), "utf-8")
                    result = self.run_ctl(command, env)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_a_full_restore_retires_the_managed_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text("{}\n", "utf-8")
            Path(env["STATUSLINE_CODEX_CONFIG"]).write_text("[tui]\n", "utf-8")
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            self.assertEqual(self.run_ctl("restore", env).returncode, 0)
            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertIn("not managed", checked.stdout)
            self.assertFalse((root / "install").exists())
            self.assertEqual(list((root / "state").glob("rollback*")), [])
            self.assertEqual(self.run_ctl("restore", env).returncode, 2)

    def test_restore_does_not_overwrite_later_owned_setting_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            codex_path = Path(env["STATUSLINE_CODEX_CONFIG"])
            claude_path.write_text("{}\n", encoding="utf-8")
            codex_path.write_text("[tui]\n", encoding="utf-8")
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)

            claude = json.loads(claude_path.read_text("utf-8"))
            claude["statusLine"] = {"type": "command", "command": "later-edit"}
            claude_path.write_text(json.dumps(claude, indent=2) + "\n", "utf-8")
            codex_path.write_text('[tui]\nstatus_line = ["model"]\n', "utf-8")

            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 1)
            self.assertEqual(
                json.loads(claude_path.read_text("utf-8"))["statusLine"]["command"],
                "later-edit",
            )
            self.assertEqual(
                self.ctl.read_codex_status(codex_path.read_text("utf-8")),
                ("model",),
            )

    def test_status_parser_accepts_toml_string_array_syntax(self):
        value = self.ctl.read_codex_status(
            "[tui]\n"
            "status_line = [\n"
            "  'model', # literal string\n"
            '  "context\\u002dremaining",\n'
            "]\n"
        )
        self.assertEqual(value, ("model", "context-remaining"))

    def test_status_parser_rejects_unsafe_target_shapes(self):
        samples = (
            '[tui]\nstatus_line = ["model", 1]\n',
            '[tui]\nstatus_line = ["model"]\nstatus_line = ["branch"]\n',
            '[tui]\nstatus_line = ["model"]\n[tui]\n',
        )
        for sample in samples:
            with self.subTest(sample=sample):
                with self.assertRaises(ValueError):
                    self.ctl.read_codex_status(sample)

    def test_preview_is_representative_and_privacy_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            result = self.run_ctl("preview", env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Claude (two lines)", result.stdout)
            self.assertIn("Codex (native footer)", result.stdout)
            self.assertIn("% left", result.stdout)
            self.assertNotIn("profile-marker", result.stdout)

    def write_legacy_install(self, root, env):
        """The state an earlier release left: a PowerShell command and its rollback."""
        legacy = {
            "type": "command",
            "command": 'pwsh -NoProfile -File "'
            + (Path(env["STATUSLINE_INSTALL_DIR"]) / "claude-statusline.ps1").resolve().as_posix()
            + '"',
        }
        claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
        claude_path.write_text(json.dumps({"theme": "dark", "statusLine": legacy}, indent=2) + "\n", "utf-8")
        Path(env["STATUSLINE_CODEX_CONFIG"]).write_text(
            "[tui]\nstatus_line = " + json.dumps(list(self.ctl.CODEX_STATUS_LINE)) + "\n", "utf-8"
        )
        state = Path(env["STATUSLINE_STATE_DIR"])
        state.mkdir(parents=True)
        (state / "rollback-v1.json").write_text(
            json.dumps(
                {
                    "schema": 2,
                    "managed": {"claude": True, "codex": True, "ccstatusline": False},
                    "applied": {"claude": legacy, "codex": list(self.ctl.CODEX_STATUS_LINE), "cc_widget": None},
                    "previous": {
                        "claude": {"present": False, "value": None},
                        "codex": {"present": False, "raw": None, "sectionPresent": True},
                        "cc_widgets": None,
                    },
                }
            ),
            "utf-8",
        )
        return claude_path, legacy

    def test_unbound_rollback_requires_original_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude, _ = self.write_legacy_install(root, env)
            rollback = root / "state" / self.ctl.ROLLBACK_NAME
            record = json.loads(rollback.read_bytes())
            record["schema"] = 1
            rollback.write_text(json.dumps(record), encoding="utf-8")
            original = Path(env["STATUSLINE_CODEX_CONFIG"])
            other = root / "other.toml"
            other.write_bytes(original.read_bytes())
            bindings = ("--legacy-target", f"claude={claude}", "--legacy-target", f"codex={original}")
            before = {p: p.read_bytes() for p in (claude, original, other, rollback)}
            for command in ("restore", "apply"):
                for options in ((), bindings):
                    result = self.run_ctl(command, dict(env, STATUSLINE_CODEX_CONFIG=str(other)), *options)
                    self.assertIn("rollback target", result.stderr)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(before, {p: p.read_bytes() for p in before})
            result = self.run_ctl("restore", env, *bindings)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(rollback.exists())
            self.assertNotIn("status_line", original.read_text("utf-8"))
            self.assertEqual(before[other], other.read_bytes())

    def test_earlier_p_renderer_command_is_reported_refreshed_and_upgraded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path, legacy = self.write_legacy_install(root, env)

            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertIn("earlier p release", checked.stdout)
            self.assertIn("repair with: statusline-ctl sync", checked.stdout)

            before = claude_path.read_bytes()
            refreshed = self.run_ctl("profile-sync", env)
            self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
            self.assertEqual(claude_path.read_bytes(), before)
            installed = Path(env["STATUSLINE_INSTALL_DIR"])
            self.assertTrue((installed / "claude-statusline.ps1").is_file())
            self.assertTrue((installed / "claude-statusline.py").is_file())

            synced = self.run_ctl("sync", env, "--legacy-target", f"claude={claude_path}",
                                  "--legacy-target", "codex=" + env["STATUSLINE_CODEX_CONFIG"])
            self.assertEqual(synced.returncode, 0, synced.stdout + synced.stderr)
            self.assertIn("aligned:", synced.stdout)
            now = json.loads(claude_path.read_text("utf-8"))
            self.assertEqual(
                now["statusLine"], self.ctl.desired_claude(installed / self.ctl.renderer_source().name))
            self.assertEqual(now["theme"], "dark")

            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            self.assertNotIn("statusLine", json.loads(claude_path.read_text("utf-8")))

    def test_apply_after_a_ccstatusline_rollback_records_the_missing_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            claude_path.write_text(
                json.dumps({"statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"}}), "utf-8"
            )
            Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"]).write_text(
                json.dumps({"version": 3, "lines": [[{"id": "model", "type": "model"}]]}), "utf-8"
            )
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            claude_path.write_text("{}\n", "utf-8")
            applied = self.run_ctl("apply", env)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            restored = self.run_ctl("restore", env)
            self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
            self.assertNotIn("statusLine", json.loads(claude_path.read_text("utf-8")))

    def test_check_names_stale_bundle_files_and_sync_repairs_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text(
                json.dumps({"statusLine": {"type": "command", "command": "/usr/local/bin/ccstatusline"}}), "utf-8"
            )
            Path(env["STATUSLINE_CCSTATUSLINE_CONFIG"]).write_text(
                json.dumps({"version": 3, "lines": [[{"id": "model", "type": "model"}], []]}), "utf-8"
            )
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            installed = Path(env["STATUSLINE_INSTALL_DIR"])
            (installed / "skill_activation.py").write_text("# an older copy\n", "utf-8")
            (installed / "skill-activation-v1.json").unlink()

            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertIn("stale: skill_activation.py, skill-activation-v1.json", checked.stdout)
            self.assertNotIn("skill-profile-label.py", checked.stdout)
            self.assertIn("repair with: statusline-ctl sync", checked.stdout)

            self.assertEqual(self.run_ctl("sync", env).returncode, 0)
            self.assertEqual(self.run_ctl("check", env).returncode, 0)

    def test_check_exits_zero_until_p_has_managed_a_statusline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            for settings in ({}, {"statusLine": {"type": "command", "command": "custom-renderer"}}):
                with self.subTest(settings=settings):
                    claude_path.write_text(json.dumps(settings), "utf-8")
                    checked = self.run_ctl("check", env)
                    self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
                    self.assertIn("not managed", checked.stdout)
            self.assertFalse((root / "state").exists())
            self.assertFalse((root / "install").exists())

            claude_path.write_text("{}\n", "utf-8")
            synced = self.run_ctl("sync", env)
            self.assertEqual(synced.returncode, 0, synced.stdout + synced.stderr)
            self.assertIn("applied:", synced.stdout)
            self.assertEqual(self.run_ctl("check", env).returncode, 0)
            (Path(env["STATUSLINE_INSTALL_DIR"]) / "skill_activation.py").write_text("# older\n", "utf-8")
            drifted = self.run_ctl("check", env)
            self.assertEqual(drifted.returncode, 1, drifted.stderr)
            self.assertIn("stale: skill_activation.py", drifted.stdout)

    def test_profile_sync_exit_codes_and_library_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            for settings in ({}, {"statusLine": {"type": "command", "command": "custom-renderer"}}):
                with self.subTest(settings=settings):
                    claude_path.write_text(json.dumps(settings), "utf-8")
                    before = claude_path.read_bytes()
                    result = self.run_ctl("profile-sync", env)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("no supported active renderer", result.stdout)
                    self.assertEqual(claude_path.read_bytes(), before)
                    self.assertFalse((root / "install").exists())

            claude_path.write_text("{}\n", "utf-8")
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            installed = Path(env["STATUSLINE_INSTALL_DIR"]) / "skill_activation.py"
            installed.write_text("# an older activation library\n", "utf-8")
            synced = self.run_ctl("profile-sync", env)
            self.assertEqual(synced.returncode, 0, synced.stdout + synced.stderr)
            self.assertEqual(installed.read_bytes(), (PLUGIN_ROOT / "lib" / "skill_activation.py").read_bytes())

    def test_check_offers_no_repair_for_an_external_renderer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text("{}\n", "utf-8")
            self.assertEqual(self.run_ctl("apply", env).returncode, 0)
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text(
                json.dumps({"statusLine": {"type": "command", "command": "custom-renderer"}}), "utf-8"
            )
            checked = self.run_ctl("check", env)
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertIn("external renderer, left unmanaged", checked.stdout)
            self.assertNotIn("repair with", checked.stdout)

    def copy_plugin(self, root):
        copy = root / "plugin"
        for part in ("bin", "lib", "profiles", "renderer"):
            shutil.copytree(PLUGIN_ROOT / part, copy / part)
        return copy

    def preview_env(self, root):
        env = self.make_env(root)
        stub = root / "stub"
        stub.mkdir()
        (root / "profile-marker").mkdir()
        security = stub / "security"
        security.write_text(
            "#!/bin/sh\necho called >> \"" + (root / "keychain.log").as_posix() + "\"\nexit 44\n",
            encoding="utf-8",
        )
        security.chmod(0o755)
        env["PATH"] = str(stub) + os.pathsep + env.get("PATH", "")
        env["TMPDIR"] = str(root / "tmp")
        (root / "tmp").mkdir()
        env["XDG_CACHE_HOME"] = str(root / "cache")
        env["LOCALAPPDATA"] = str(root / "cache")
        env["P_STATUSLINE_NOW_MS"] = "1800000000000"
        env.pop("P_STATUSLINE_NO_REFRESH", None)
        return env

    def test_preview_renders_through_the_shipped_renderer_and_profile_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.preview_env(root)
            copy = self.copy_plugin(root)
            renderer = copy / "renderer" / "claude-statusline.py"
            renderer.write_text(
                renderer.read_text("utf-8").replace('+ "% left"', '+ "% spare"'), "utf-8"
            )
            profile_path = copy / "profiles" / "aligned-v1.json"
            profile = json.loads(profile_path.read_text("utf-8"))
            profile["codexStatusLine"] = ["git-branch", "model-with-reasoning"]
            profile_path.write_text(json.dumps(profile), "utf-8")
            result = subprocess.run(
                [sys.executable, str(copy / "bin" / "statusline-ctl"), "preview"],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            claude = lines[1:lines.index("Codex (native footer)")]
            self.assertEqual(len(claude), 2)
            self.assertIn("~/project", claude[0])
            self.assertIn("56k/200k", claude[0])
            self.assertIn("72% spare", claude[0])
            self.assertIn("model-week", claude[1])
            codex = lines[lines.index("Codex (native footer)") + 1]
            self.assertEqual(codex, "main | model high")

    def test_preview_starts_no_usage_refresh_and_never_reaches_the_keychain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.preview_env(root)
            before = {p for p in root.rglob("*") if p.name != "stub" and p.parent.name != "stub"}
            result = subprocess.run(
                [sys.executable, str(CTL_PATH), "preview"],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "keychain.log").exists())
            after = {p for p in root.rglob("*") if p.name != "stub" and p.parent.name != "stub"}
            self.assertEqual(after, before)
            for name in ("usage-cache.json", "usage-attempt.txt", "usage-refresh.lock"):
                self.assertEqual(list(root.rglob(name)), [])

    def test_apply_installs_the_renderer_the_profile_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            copy = self.copy_plugin(root)
            (copy / "renderer" / "claude-statusline.py").rename(copy / "renderer" / "status-v2.py")
            profile_path = copy / "profiles" / "aligned-v1.json"
            profile = json.loads(profile_path.read_text("utf-8"))
            profile["claudeRenderer"] = "renderer/status-v2.py"
            profile_path.write_text(json.dumps(profile), "utf-8")
            Path(env["STATUSLINE_CLAUDE_SETTINGS"]).write_text("{}\n", "utf-8")
            result = subprocess.run(
                [sys.executable, str(copy / "bin" / "statusline-ctl"), "apply"],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            installed = Path(env["STATUSLINE_INSTALL_DIR"])
            self.assertTrue((installed / "status-v2.py").is_file())
            command = json.loads(Path(env["STATUSLINE_CLAUDE_SETTINGS"]).read_text("utf-8"))["statusLine"]["command"]
            if os.name != "nt":
                self.assertIn((installed / "status-v2.py").resolve().as_posix(), command)

    def test_windows_target_installs_powershell_command_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self.make_env(root)
            claude_path = Path(env["STATUSLINE_CLAUDE_SETTINGS"])
            # Bytes, not text mode, so Windows does not turn the fixture's
            # newlines into CRLF: the file is what the harness itself writes.
            claude_path.write_bytes((json.dumps({"theme": "dark"}, indent=2) + "\n").encode())
            original = claude_path.read_bytes()
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(
                self.ctl, "IS_WINDOWS", True
            ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(self.ctl.main(["apply"]), 0)
                command = json.loads(claude_path.read_text("utf-8"))["statusLine"]["command"]
                installed = Path(env["STATUSLINE_INSTALL_DIR"])
                self.assertEqual(
                    command,
                    'powershell -NoProfile -ExecutionPolicy Bypass -File "'
                    + (installed / "claude-statusline.ps1").resolve().as_posix() + '"',
                )
                self.assertTrue((installed / "claude-statusline.py").is_file())
                self.assertEqual(self.ctl.main(["check"]), 0)
                self.assertEqual(self.ctl.main(["restore"]), 0)
            self.assertEqual(claude_path.read_bytes(), original)

    def test_codex_status_escapes_del_and_preserves_mixed_eol_multiline_array(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "codex_status_mod", PLUGIN_ROOT / "lib" / "codex_status.py"
        )
        codex_status = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(codex_status)

        updated, _ = codex_status.set_codex_status("[tui]\n", ["a\x7fb"])
        self.assertEqual(codex_status.read_codex_status(updated), ("a\x7fb",))
        self.assertIn("\\u007f", updated)

        original = '[other]\r\nk = 1\r\n[tui]\nstatus_line = [\n  "a",\n  "b",\n]\n'
        edited, previous = codex_status.set_codex_status(original, ["x"])
        restored = codex_status.restore_codex_status(edited, previous)
        self.assertEqual(restored, original)


class PackagingTests(unittest.TestCase):
    def test_consolidated_marketplace_and_manifest_publish_statusline(self):
        claude_market = json.loads(
            (REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text("utf-8")
        )
        entry = claude_market["plugins"][0]
        manifest = json.loads(
            (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text("utf-8")
        )
        self.assertEqual("p", entry["name"])
        self.assertEqual("p", manifest["name"])
        self.assertEqual(entry["version"], manifest["version"])
        self.assertEqual(entry["description"], manifest["description"])
        for keyword in ("profiles", "statusline", "claude-code", "codex"):
            self.assertIn(keyword, entry["keywords"])
            self.assertIn(keyword, manifest["keywords"])

    def test_statusline_plugin_contains_no_machine_specific_home_path(self):
        pattern = re.compile(r"[A-Za-z]:[\\/](?:Users|home)[\\/][A-Za-z0-9_.-]+")
        for path in PLUGIN_ROOT.rglob("*"):
            is_text = path.suffix in {".json", ".md", ".ps1", ".py"} or path.name in {
                "skill-profile-ctl",
                "statusline-ctl",
            }
            if path.is_file() and "tests" not in path.parts and is_text:
                self.assertIsNone(pattern.search(path.read_text("utf-8")), str(path))


if __name__ == "__main__":
    unittest.main()
