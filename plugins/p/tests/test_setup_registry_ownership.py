"""Registry ownership across setup, update, and archived recovery entry points."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from home_env import home_vars
import test_setup
from test_update import load_update
import setup_cli
import setup_state
from p_harness.adapters.claude import ClaudeAdapter


class RegistryOwnershipTests(unittest.TestCase):
    def setUp(self):
        fixture = test_setup.LauncherTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.base = fixture.base
        self.profile = fixture.config
        self.custom = self.base / "custom"
        self.settings = self.profile / "settings.json"
        env = patch.dict(os.environ, {
            **home_vars(self.base), "LOCALAPPDATA": str(self.base / "local"),
            "RETRO_HOME": str(self.base / "retro"), "XDG_STATE_HOME": str(self.base / "state"),
            "CLAUDE_CONFIG_DIR": str(self.profile), "CODEX_HOME": str(self.base / "codex"),
            "STATUSLINE_CLAUDE_SETTINGS": str(self.settings),
            "STATUSLINE_CCSTATUSLINE_CONFIG": str(self.base / "widgets.json"),
            "STATUSLINE_STATE_DIR": str(self.base / "status"),
            "STATUSLINE_INSTALL_DIR": str(self.base / "renderer"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("POLSTOOLS_STATE_DIR", None)
        self.default = setup_cli.setup_root()
        self.plugin = fixture.plugin
        shutil.copytree(setup_cli.PLUGIN, self.plugin, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for manifest in ("plugin.json", ".claude-plugin/plugin.json"):
            (self.plugin / manifest).write_text('{"name":"p","version":"2"}')

    def apply(self, root, feature="--hook"):
        self.assertEqual(0, setup_cli.main(["apply", feature, "--setup-root", str(root)]))

    def sibling(self):
        sibling = self.base / "sibling"
        shutil.copytree(self.profile, sibling)
        plugin = sibling / self.plugin.relative_to(self.profile)
        inventory = sibling / "plugins/installed_plugins.json"
        data = json.loads(inventory.read_bytes())
        data["plugins"]["p@polstools"][0]["installPath"] = str(plugin)
        inventory.write_text(json.dumps(data))
        return {"CLAUDE_CONFIG_DIR": str(sibling),
                "STATUSLINE_CLAUDE_SETTINGS": str(sibling / "settings.json")}

    def update(self):
        # Substitute the external marketplace and harness CLI, keeping the Claude
        # finish step, obtained reconciliation process and prune gate intact.
        update = load_update()
        adapter = ClaudeAdapter()
        identity = setup_cli.enabled_install("claude", setup_cli.config_root("claude"))
        plugin = Path(identity["root"])
        source = update.base.Source(str(plugin.parent), str(plugin), str(plugin.parent), "2", "a" * 40)
        copies = [update.base.Copy("2", str(plugin), "user")]
        store = self.base / "source"
        expired = store / "marketplace/snapshots" / ("b" * 40)
        expired.mkdir(parents=True, exist_ok=True)
        update.SOURCE.prune(store, [], now=1)
        with patch.object(update.SOURCE, "obtain", return_value=source), patch.object(
            update, "DISCOVER", return_value=[adapter]
        ), patch.object(adapter, "locate", return_value="claude"), patch.object(
            adapter, "copies", return_value=copies
        ), patch.object(adapter, "install"), patch.object(update, "run_doctor", return_value=0):
            self.assertEqual(0, update.run_update(update.parse_args([]), store, "fixture", "main"))
        self.assertFalse(expired.exists())

    def rollback(self):
        ctl = setup_cli.statusline()
        target = ctl.paths()
        desired = ctl.desired_claude(target["renderer"])
        settings = json.loads(self.settings.read_bytes())
        settings["statusLine"] = desired
        self.settings.write_text(json.dumps(settings))
        rollback = {"schema": 2, "managed": {"claude": True}, "targets": {"claude": str(self.settings)},
                    "previous": {"claude": {"present": False}}, "applied": {"claude": desired}}
        target["rollback"].parent.mkdir(parents=True)
        target["rollback"].write_text(json.dumps(rollback))

    def test_reconcile_imports_identified_codex_target(self):
        ctl = setup_cli.statusline()
        target = self.base / "original" / "config.toml"
        target.parent.mkdir()
        applied, prior = ctl.set_codex_status("", ["new"])
        target.write_text(applied)
        rollback = ctl.paths()["rollback"]
        rollback.parent.mkdir(parents=True)
        rollback.write_text(json.dumps({"schema": 1, "managed": {"claude": False},
                                       "applied": {"codex": ["new"]}, "previous": {"codex": prior}}))
        identity = {"root": str(self.plugin), "version": "2"}
        with patch("setup_inventory.enabled_install", return_value=identity), patch.object(
            setup_cli, "enabled_install", return_value=identity
        ):
            self.assertEqual(0, setup_cli.main(["reconcile", "--legacy-target", f"codex={target}"]))
        record, = setup_state.load(self.default)[1]["installations"].values()
        item = record["items"]["codex-status"]
        self.assertTrue(item["legacy"])
        self.assertEqual(str(target), item["target"])

    def test_empty_custom_apply_does_not_block_another_profile(self):
        self.assertEqual(0, setup_cli.main(["apply", "--setup-root", str(self.custom)]))
        self.assertFalse(setup_cli.registry_path().exists())
        with setup_cli.registry_lock():
            setup_cli.update_registry(self.custom, True)
        self.assertEqual(0, setup_cli.main(["apply", "--setup-root", str(self.custom)]))
        self.assertFalse(setup_cli.registry_path().exists())
        subprocess.run(["git", "init", "--quiet", str(self.custom)], check=True)
        with patch.dict(os.environ, self.sibling()):
            self.apply(self.default, "--statusline")
            self.update()

    def test_update_imports_into_existing_profile_owner(self):
        self.apply(self.custom)
        self.rollback()
        self.update()
        self.assertFalse(setup_state.load(self.default)[1]["installations"])
        records = setup_state.load(self.custom)[1]["installations"]
        self.assertEqual(1, len(records))
        self.assertTrue(next(iter(records.values()))["items"]["claude-status"]["legacy"])

    def test_update_assigns_unowned_legacy_target_to_default(self):
        with patch.dict(os.environ, self.sibling()):
            self.apply(self.custom)
        self.rollback()
        self.update()
        records = setup_state.load(self.default)[1]["installations"]
        self.assertEqual(1, len(records))
        self.assertTrue(next(iter(records.values()))["items"]["claude-status"]["legacy"])
        self.assertFalse(any(self.default.glob("session-start.*")))
        other = setup_state.load(self.custom)[1]["installations"]
        self.assertEqual(1, len(other))
        self.assertNotIn("claude-status", next(iter(other.values()))["items"])

    def test_duplicate_profile_rejected_before_changes(self):
        self.apply(self.custom)
        before = self.settings.read_bytes()
        registry = setup_cli.registry_path().read_bytes()
        journal = setup_state.load(self.custom)[0]
        other = self.base / "other"
        for root in (other, self.default):
            with self.assertRaises(ValueError) as error:
                self.apply(root)
            self.assertIn(str(self.custom), str(error.exception))
            self.assertFalse(root.exists())
        self.assertEqual(before, self.settings.read_bytes())
        self.assertEqual(1, len(json.loads(before)["hooks"]["SessionStart"]))
        self.assertEqual(registry, setup_cli.registry_path().read_bytes())
        self.assertEqual(journal, setup_state.load(self.custom)[0])

    def test_update_recognizes_custom_widget(self):
        settings = json.loads(self.settings.read_bytes())
        settings["statusLine"] = {"type": "command", "command": "ccstatusline"}
        self.settings.write_text(json.dumps(settings))
        widget = setup_cli.statusline().paths()["ccstatusline"]
        widget.write_text('{"lines":[[]]}')
        self.apply(self.custom, "--statusline")
        before = widget.read_bytes()
        self.assertEqual(0, setup_cli.statusline().profile_sync())
        self.update()
        self.assertEqual(before, widget.read_bytes())

    def test_profile_sync_recognizes_custom_renderer(self):
        self.apply(self.custom, "--statusline")
        self.assertEqual(0, setup_cli.statusline().profile_sync())

    def test_archived_teardown_unregisters_before_root_is_repurposed(self):
        remaining = self.sibling()
        with patch.dict(os.environ, remaining):
            self.apply(self.default)
        self.apply(self.custom)
        shutil.rmtree(self.plugin)
        result = subprocess.run([sys.executable, "-I", "-S", "-B", self.custom / "setup.pyz", "teardown"],
                                cwd=self.base, capture_output=True, check=False)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn(self.custom, setup_cli.registered_roots()[1])
        subprocess.run(["git", "init", "--quiet", str(self.custom)], check=True)
        with patch.dict(os.environ, remaining):
            self.update()

    def test_regular_file_rejected_before_registration(self):
        self.apply(self.default)
        self.custom.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError, "must be a directory"):
            self.apply(self.custom)
        with setup_cli.registry_lock(), self.assertRaisesRegex(ValueError, "must be a directory"):
            setup_cli.update_registry(self.custom, True)
        self.assertFalse(setup_cli.registry_path().exists())
        self.assertEqual(b"keep", self.custom.read_bytes())
        self.update()

    def test_registry_reader_rejects_existing_file(self):
        self.custom.touch()
        registry = setup_cli.registry_path()
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps([str(self.custom)]))
        with self.assertRaisesRegex(ValueError, "must be a directory"):
            setup_cli.registered_roots()
