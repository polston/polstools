"""Registry ownership across setup, update, and archived recovery entry points."""
import json
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from home_env import home_vars
import test_setup
from test_update import load_update
import setup_cli
import setup_state
import setup_inventory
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
            **home_vars(self.base), "RETRO_HOME": str(self.base / "retro"),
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

    def test_standalone_codex_status_teardown_preserves_tracked_hooks(self):
        profile = Path(os.environ["CODEX_HOME"])
        subprocess.run(["git", "init", "-q", profile], check=True)
        rules = profile / ".gitignore"
        rules.write_text("/*\n")
        config = profile / "config.toml"
        original = b'[tui]\nstatus_line = ["model"]\n'
        config.write_bytes(original)
        (self.plugin / ".codex-plugin/plugin.json").write_bytes((self.plugin / "plugin.json").read_bytes())
        with patch.object(setup_inventory, "codex_inventory_reader", return_value=sys.executable), patch.object(
            setup_inventory, "codex_install", return_value=(self.plugin, "2")
        ):
            self.assertEqual(0, setup_cli.main(["apply", "--harness", "codex", "--statusline",
                                                "--setup-root", str(self.custom)]))
            record, = setup_state.load(self.custom)[1]["installations"].values()
            self.assertEqual({"codex-status"}, set(record["items"]))
            self.assertNotEqual(original, config.read_bytes())
            hooks = profile / "hooks.json"
            hook_bytes = b'{"hooks": {}}\n'
            hooks.write_bytes(hook_bytes)
            subprocess.run(["git", "-C", profile, "add", "-f", "hooks.json"], check=True)
            subprocess.run(["git", "-C", profile, "-c", "user.name=fixture", "-c", "user.email=fixture",
                            "commit", "-qm", "fixture"], check=True)
            self.assertEqual(record["identity"], setup_inventory.recorded_install(record))
            self.assertIsNone(setup_inventory.recorded_install(dict(record, config_root=str(profile / ".git"))))
            rules.write_text("/hooks.json\n")
            self.assertIsNone(setup_inventory.recorded_install(record))
            rules.write_text("/*\n")
        result = self.standalone_teardown()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(original, config.read_bytes())
        self.assertEqual(hook_bytes, hooks.read_bytes())
        subprocess.run(["git", "-C", profile, "diff", "--exit-code", "HEAD", "--", "hooks.json"], check=True)
        self.assertEqual({}, setup_state.load(self.custom)[1]["installations"])

    def test_reapply_checks_recorded_store_before_locks_or_probe(self):
        store = self.base / "store"
        args = ["apply", "--hook", "--setup-root", str(self.custom)]
        self.assertEqual(0, setup_cli.main([*args, "--store", str(store)]))
        paths = [self.settings, self.custom / "ownership.json", self.custom / "setup.pyz"]
        before = [path.read_bytes() for path in paths]
        subprocess.run(["git", "init", "-q", str(store)], check=True)
        with patch.object(setup_cli, "registry_lock") as lock, patch.object(
            setup_cli.setup_bundle, "pin_python"
        ) as probe, self.assertRaisesRegex(ValueError, "outside repositories"):
            setup_cli.main(args)
        lock.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(before, [path.read_bytes() for path in paths])

    def test_keyed_teardown_rejects_empty_root(self):
        self.apply(self.custom)
        key, = setup_state.load(self.custom)[1]["installations"]
        registration = self.settings.read_bytes()
        command = [sys.executable, "-B", setup_cli.PLUGIN / "bin/p-setup", "teardown"]
        archive = self.default / "setup.pyz"
        for standalone in (False, True):
            if standalone:
                self.default.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.custom / "setup.pyz", archive)
                command = [sys.executable, "-I", "-S", "-B", archive, "teardown"]
            with self.subTest(standalone=standalone):
                result = subprocess.run([*command, "--installation-key", key],
                                        cwd=self.base, capture_output=True)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(("unknown installation key: " + key).encode(),
                              result.stdout + result.stderr)
                self.assertIn(key, setup_state.load(self.custom)[1]["installations"])
                self.assertEqual(registration, self.settings.read_bytes())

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

    def rollback(self, schema=2):
        ctl = setup_cli.statusline()
        target = ctl.paths()
        desired = ctl.desired_claude(target["renderer"])
        settings = json.loads(self.settings.read_bytes())
        settings["statusLine"] = desired
        self.settings.write_text(json.dumps(settings))
        rollback = {"schema": schema, "managed": {"claude": True, "codex": False},
                    "previous": {"claude": {"present": False}}, "applied": {"claude": desired}}
        if schema == 2:
            rollback["targets"] = {"claude": str(self.settings)}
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
        subprocess.run(["git", "init", "-q", self.profile], check=True)
        (self.profile / ".gitignore").write_text("/settings.json\n.*.tmp\n")
        self.apply(self.custom)
        self.rollback()
        self.update()
        self.assertFalse(setup_state.load(self.default)[1]["installations"])
        records = setup_state.load(self.custom)[1]["installations"]
        self.assertEqual(1, len(records))
        self.assertTrue(next(iter(records.values()))["items"]["claude-status"]["legacy"])

    def standalone_teardown(self):
        return subprocess.run([sys.executable, "-I", "-S", "-B", self.custom / "setup.pyz", "teardown"],
                              cwd=self.base, capture_output=True)

    def check_removed_import_root(self, standalone):
        self.rollback(schema=1)
        self.assertEqual(0, setup_cli.main(["apply", "--setup-root", str(self.custom),
                                            "--legacy-target", f"claude={self.settings}"]))
        journal = setup_state.load(self.custom)[1]
        self.assertTrue(journal["installations"])
        receipts = setup_cli.registry_path().with_name("legacy-imports.json")
        self.assertEqual(journal["legacy_imports"], json.loads(receipts.read_bytes()))
        if standalone:
            result = self.standalone_teardown()
            self.assertEqual(0, result.returncode, result.stderr)
        else:
            self.assertEqual(0, setup_cli.main(["teardown", "--setup-root", str(self.custom)]))
        self.assertNotIn(self.custom, setup_cli.registered_roots()[1])
        shutil.rmtree(self.custom)
        self.update()
        self.assertFalse(setup_state.load(self.default)[1]["installations"])
        self.assertNotIn("statusLine", json.loads(self.settings.read_bytes()))

    def test_import_receipt_survives_custom_root_removal(self):
        self.check_removed_import_root(False)

    def test_import_receipt_survives_standalone_teardown(self):
        self.check_removed_import_root(True)

    def test_reapply_without_journal_preserves_both_profile_hooks(self):
        sibling = self.sibling()
        self.apply(self.custom)
        with patch.dict(os.environ, sibling):
            self.apply(self.custom)
        files = [self.custom / "dispatch.json", self.settings,
                 Path(sibling["STATUSLINE_CLAUDE_SETTINGS"]), setup_cli.registry_path()]
        before = [path.read_bytes() for path in files]
        self.assertEqual(2, len(json.loads(before[0])["installations"]))
        journal = self.custom / "ownership.json"
        journal.unlink()
        result = subprocess.run(
            [sys.executable, str(setup_cli.PLUGIN / "bin/p-setup"), "apply", "--hook",
             "--setup-root", str(self.custom)], capture_output=True,
        )
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn(b"missing ownership.json", result.stderr)
        self.assertEqual(before, [path.read_bytes() for path in files])
        self.assertFalse(journal.exists())

    def test_missing_ownership_preserves_dispatch_and_registration(self):
        self.apply(self.custom)
        (self.custom / "ownership.json").unlink()
        dispatch = self.custom / "dispatch.json"
        host = self.settings.read_bytes()
        registry = setup_cli.registry_path().read_bytes()
        for data in (dispatch.read_bytes(), b"broken", b'{"installations":[]}'):
            dispatch.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "missing ownership.json"):
                setup_cli.main(["teardown", "--setup-root", str(self.custom)])
            result = self.standalone_teardown()
            self.assertNotEqual(0, result.returncode)
            self.assertIn(b"missing ownership.json", result.stderr)
            self.assertEqual(registry, setup_cli.registry_path().read_bytes())
            self.assertEqual(host, self.settings.read_bytes())
            self.assertEqual(data, dispatch.read_bytes())

    def test_recorded_store_becoming_checkout_blocks_check_and_publication(self):
        store = self.base / "workflow"
        self.assertEqual(0, setup_cli.main(["apply", "--hook", "--store", str(store)]))
        subprocess.run(["git", "init", "-q", str(store)], check=True)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(1, setup_cli.main(["check"]))
        self.assertIn("recorded workflow store is unsafe", output.getvalue())
        with patch.object(setup_cli.setup_bundle, "install") as install, patch.object(setup_cli, "save") as save:
            self.assertEqual(1, setup_cli.main(["reconcile"]))
            install.assert_not_called()
            save.assert_not_called()

    def test_reconcile_refuses_dispatch_without_journal(self):
        self.apply(self.default)
        (self.default / "ownership.json").unlink()
        dispatch = self.default / "dispatch.json"
        before = (dispatch.read_bytes(), self.settings.read_bytes())
        result = subprocess.run([sys.executable, "-B", setup_cli.PLUGIN / "bin/p-setup", "reconcile"],
                                cwd=self.base, capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn(b"missing ownership.json", result.stderr)
        self.assertEqual(before, (dispatch.read_bytes(), self.settings.read_bytes()))
        self.assertFalse((self.default / "ownership.json").exists())

    def test_reconcile_leaves_sibling_teardown_pending(self):
        self.apply(self.custom)
        codex = self.base / "codex"
        codex.mkdir()
        identity = {"root": str(self.plugin), "version": "2"}
        with patch.object(setup_cli, "enabled_install", return_value=identity):
            self.assertEqual(0, setup_cli.main(["apply", "--hook", "--harness", "codex",
                                               "--setup-root", str(self.custom)]))
        raw, journal = setup_state.load(self.custom)
        records = journal["installations"]
        codex_key = next(key for key in records if records[key]["harness"] == "codex")
        for record in records.values():
            record["teardown_requested"] = True
        raw = setup_state.save(self.custom, raw, journal)
        hook = codex / "hooks.json"
        before = hook.read_bytes()
        args = ["reconcile", "--setup-root", str(self.custom), "--harness", "claude"]
        scope = [{"harness": "codex", "config_root": str(codex), **identity}]
        with self.assertRaisesRegex(ValueError, "selected harness profile"):
            setup_cli.main([*args, "--scope", json.dumps(scope)])
        self.assertEqual(raw, setup_state.load(self.custom)[0])
        self.assertEqual(0, setup_cli.main(args))
        self.assertEqual({codex_key: records[codex_key]}, setup_state.load(self.custom)[1]["installations"])
        self.assertEqual(before, hook.read_bytes())

    def test_identical_legacy_rollbacks_at_distinct_paths_import_independently(self):
        self.rollback(schema=1)
        first = setup_cli.statusline().paths()["rollback"]
        sibling = self.sibling()
        sibling["STATUSLINE_STATE_DIR"] = str(self.base / "second-status")
        args = ["reconcile", "--harness", "claude", "--legacy-target"]
        self.assertEqual(0, setup_cli.main([*args, f"claude={self.settings}"]))
        other_settings = sibling["STATUSLINE_CLAUDE_SETTINGS"]
        with patch.dict(os.environ, sibling):
            second = setup_cli.statusline().paths()["rollback"]
            second.parent.mkdir()
            second.write_bytes(first.read_bytes())
            self.assertEqual(0, setup_cli.main([*args, f"claude={other_settings}"]))
        receipts = json.loads(setup_cli.registry_path().with_name("legacy-imports.json").read_bytes())
        self.assertEqual({str(self.settings), other_settings},
                         {receipt["claude"]["target"] for receipt in receipts.values()})

    def test_teardown_selects_only_matching_harness_profile(self):
        self.apply(self.custom)
        claude = setup_state.load(self.custom)[1]["installations"]
        claude_key, = claude
        registration = self.settings.read_bytes()
        codex = self.base / "codex"
        codex.mkdir()
        identity = {"root": str(self.plugin), "version": "2"}
        selection = ["--setup-root", str(self.custom), "--harness", "codex"]
        with patch.object(setup_cli, "enabled_install", return_value=identity):
            self.assertEqual(0, setup_cli.main(["apply", "--hook", *selection]))
        journal_path = self.custom / "ownership.json"
        before = journal_path.read_bytes()
        hook = codex / "hooks.json"
        registration_codex = hook.read_bytes()
        with self.assertRaisesRegex(ValueError, "does not match"):
            setup_cli.main(["teardown", *selection, "--installation-key", claude_key])
        with patch.dict(os.environ, CODEX_HOME=str(self.base / "other")), self.assertRaisesRegex(
            ValueError, "no setup installation"
        ):
            setup_cli.main(["teardown", *selection])
        self.assertEqual(before, journal_path.read_bytes())
        duplicate = json.loads(before)
        records = duplicate["installations"]
        records["f" * 32] = next(r for r in records.values() if r["harness"] == "codex")
        journal_path.write_text(json.dumps(duplicate))
        with self.assertRaisesRegex(ValueError, "multiple setup installations"):
            setup_cli.main(["teardown", *selection])
        self.assertEqual(duplicate, json.loads(journal_path.read_bytes()))
        self.assertEqual(registration_codex, hook.read_bytes())
        journal_path.write_bytes(before)
        self.assertEqual(0, setup_cli.main(["teardown", *selection]))
        self.assertFalse(hook.exists())
        self.assertEqual(claude, setup_state.load(self.custom)[1]["installations"])
        self.assertEqual(registration, self.settings.read_bytes())
        self.assertEqual({claude_key}, set(json.loads((self.custom / "dispatch.json").read_bytes())["installations"]))

    def test_codex_scoped_update_and_keyed_teardown_ignore_unowned_claude(self):
        codex = self.base / "codex"
        codex.mkdir()
        identity = {"root": str(self.plugin), "version": "2"}
        checkout = self.base / "dotfiles"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        linked = self.base / ".claude"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", linked, checkout], check=True, capture_output=True)
        else:
            linked.symlink_to(checkout, target_is_directory=True)
        (checkout / "settings.json").write_text("{}")
        update = load_update()
        def run_setup(argv, **kwargs):
            args = argv[argv.index("reconcile"):]
            return subprocess.CompletedProcess(argv, setup_cli.main(args))
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(linked)), patch.object(
            setup_cli, "enabled_install", return_value=identity
        ), patch.object(update, "RUN", side_effect=run_setup):
            self.assertEqual(0, setup_cli.main(["apply", "--hook", "--harness", "codex"]))
            key, = setup_state.load(self.default)[1]["installations"]
            passed = [(SimpleNamespace(setup_harness="codex"), None, None, [SimpleNamespace(**identity)])]
            self.assertFalse(update.scoped_reconcile(SimpleNamespace(plugin_dir=setup_cli.PLUGIN), passed))
            self.assertEqual(0, setup_cli.main(["teardown", "--installation-key", key]))
            self.assertFalse(setup_state.load(self.default)[1]["installations"])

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

    def check_bound_bundle(self, item):
        store = self.base / "alternate workflow"
        self.assertEqual(0, setup_cli.main(["apply", "--statusline", "--store", str(store),
                                            "--setup-root", str(self.custom)]))
        _, journal = setup_state.load(self.custom)
        (key, record), = journal["installations"].items()
        self.assertIn(item, record["items"])
        binding = self.custom / key / "statusline/workflow-store.txt"
        self.assertEqual(str(store), binding.read_text(encoding="utf-8"))
        self.assertFalse(setup_cli.diagnostics(self.custom, journal))
        binding.write_text(str(self.base / "unowned"), encoding="utf-8")
        self.assertTrue(any("bundle content changed" in detail
                            for _, detail in setup_cli.diagnostics(self.custom, journal)))

    def test_statusline_publishes_and_verifies_bound_store(self):
        self.check_bound_bundle("claude-status")

    def test_widget_publishes_and_verifies_bound_store(self):
        settings = json.loads(self.settings.read_bytes())
        settings["statusLine"] = {"type": "command", "command": "ccstatusline"}
        self.settings.write_text(json.dumps(settings))
        setup_cli.statusline().paths()["ccstatusline"].write_text('{"lines":[[]]}')
        self.check_bound_bundle("cc-widget")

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
