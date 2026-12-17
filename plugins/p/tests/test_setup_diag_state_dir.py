"""Exercise setup consumers against the same external state directory."""
from contextlib import redirect_stdout
import io
import json
import os
from home_env import home_vars
import shutil
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_setup
from test_doctor import load_doctor
from test_update import load_update
import setup_cli
import setup_state
from p_harness import source


class SetupConsumersTests(unittest.TestCase):
    def setUp(self):
        fixture = test_setup.LauncherTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.base = fixture.base
        self.config = fixture.config
        self.root = self.base / "custom"
        env = patch.dict(os.environ, {"POLSTOOLS_STATE_DIR": str(self.root),
                                      "CLAUDE_CONFIG_DIR": str(self.config),
                                      "RETRO_HOME": str(self.base / "retro"),
                                      "CODEX_HOME": str(self.base / "codex"),
                                      "XDG_STATE_HOME": str(self.base / "state"),
                                      "LOCALAPPDATA": str(self.base / "local"),
                                      "STATUSLINE_STATE_DIR": str(self.base / "statusline"),
                                      **home_vars(self.base)})
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(0, setup_cli.main(["apply", "--hook", "--setup-root", str(self.root)]))

    def apply_hook(self):
        self.assertEqual(0, setup_cli.main(["apply", "--harness", "claude", "--hook"]))

    def test_default_check_reports_git_local_codex_hooks(self):
        checkout = self.base / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        hooks = checkout / "hooks.json"
        hooks.write_text("{}")
        output = io.StringIO()
        with patch.dict(os.environ, CODEX_HOME=str(checkout)), redirect_stdout(output):
            result = setup_cli.main(["check", "--setup-root", str(self.base / "empty")])
        self.assertEqual(1, result)
        self.assertIn("unsafe codex hook configuration", output.getvalue())
        self.assertIn(str(hooks), output.getvalue())
        self.assertNotIn(f"codex: {checkout} (SessionStart available)", output.getvalue())

    def test_ignored_settings_survive_setup_and_standalone_recovery(self):
        self.assertEqual(0, setup_cli.main(["teardown"]))
        subprocess.run(["git", "init", "-q", self.config], check=True)
        (self.config / ".gitignore").write_text("/*\n!CLAUDE.md\n")
        settings = self.config / "settings.json"
        original = settings.read_bytes()
        for standalone in (False, True):
            for options in (["apply", "--hook"], ["apply", "--statusline"], ["check"], ["reconcile"]):
                self.assertEqual(0, setup_cli.main(options), options)
            self.assertEqual("PASS", load_doctor().setup_checks()[0].status)
            if standalone:
                result = subprocess.run([sys.executable, "-I", "-S", "-B",
                                         self.root / "setup.pyz", "teardown"], capture_output=True)
                self.assertEqual(0, result.returncode, result.stderr)
            else:
                self.assertEqual(0, setup_cli.main(["teardown"]))
            self.assertEqual(original, settings.read_bytes())

    def test_interactive_hook_forwards_setup_root(self):
        root = self.base / "interactive"
        self.assertEqual(0, setup_cli.main(["teardown"]))
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="hook"):
            self.assertEqual(0, setup_cli.main(["--setup-root", str(root)]))
        records = json.loads((root / "dispatch.json").read_bytes())["installations"]
        self.assertTrue(records)

    def test_stale_dispatch_is_reported_and_repaired(self):
        path = self.root / "dispatch.json"
        expected = path.read_bytes()
        doctor = load_doctor()
        for data in (None, b"invalid", b'{"installations":{}}'):
            with self.subTest(data=data):
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)
                self.assertEqual(1, setup_cli.main(["check"]))
                check = doctor.setup_checks()[0]
                self.assertEqual("FAIL", check.status)
                self.assertIn("dispatch", check.summary)
        self.assertEqual(0, setup_cli.main(["reconcile"]))
        self.assertEqual(expected, path.read_bytes())
        self.assertEqual(0, setup_cli.main(["check"]))
        self.assertEqual("PASS", doctor.setup_checks()[0].status)

    def test_prune_keeps_sibling_snapshot_after_retention(self):
        sibling = self.base / "sibling"
        shutil.copytree(self.config, sibling)
        settings = sibling / "settings.json"
        settings.write_text('{"enabledPlugins":{"p@polstools":true}}')
        inventory = sibling / "plugins/installed_plugins.json"
        doc = json.loads(inventory.read_bytes())
        installed = sibling / "plugins/cache/polstools/p/2"
        doc["plugins"]["p@polstools"][0]["installPath"] = str(installed)
        inventory.write_text(json.dumps(doc))
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sibling)}):
            self.apply_hook()
        store = self.base / "store"
        snapshots = store / "marketplace/snapshots"
        snapshot = snapshots / ("a" * 40)
        pointer = snapshot / "plugins/p"
        shutil.copytree(installed, pointer)
        obsolete = snapshots / ("b" * 40)
        obsolete.mkdir()
        raw, journal = setup_state.load(self.root)
        for record in journal["installations"].values():
            if record["config_root"] == str(sibling):
                record["pointer"] = str(pointer)
        setup_state.save(self.root, raw, journal)
        source.prune(store, [], now=1)
        del os.environ["POLSTOOLS_STATE_DIR"]
        update = load_update()
        identity = setup_cli.enabled_install("claude", self.config)
        copy = SimpleNamespace(root=identity["root"], version=identity["version"])
        passed = [(SimpleNamespace(setup_harness="claude"), None, None, [copy])]
        obtained = self.base / "obtained"
        active_install = self.config / "plugins/cache/polstools/p/2"
        shutil.copytree(setup_cli.PLUGIN, active_install, dirs_exist_ok=True)
        for manifest in ("plugin.json", ".claude-plugin/plugin.json"):
            shutil.copy2(installed / manifest, active_install / manifest)
        shutil.copytree(active_install, obtained)
        self.assertFalse(update.scoped_reconcile(SimpleNamespace(plugin_dir=obtained), passed))
        records = setup_state.load(self.root)[1]["installations"].values()
        active = next(record for record in records if record["config_root"] == str(self.config))
        self.assertEqual(str(obtained), active["pointer"])
        self.assertFalse(update.locked_prune(store, SimpleNamespace(repo_root=self.base / "current"), set(), []))
        self.assertTrue(pointer.exists())
        self.assertFalse(obsolete.exists())
