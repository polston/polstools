"""Byte preservation and bounded standalone dispatch regressions."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from home_env import home_vars

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_setup

import setup_edits
import setup_journal
import setup_state


class SettingsTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, home_vars(home), RETRO_HOME=str(Path(home) / "retro")))

    def test_widget_target_change_conflicts_without_editing_either_file(self):
        from test_setup_registry_ownership import RegistryOwnershipTests

        fixture = RegistryOwnershipTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        first = fixture.base / "first.json"
        second = fixture.base / "second.json"
        empty = b'{"lines":[[]]}'
        first.write_bytes(empty)
        second.write_bytes(empty)
        settings = json.loads(fixture.settings.read_bytes())

        def select(path):
            settings["statusLine"] = {"type": "command",
                                      "command": f'ccstatusline --config "{path.as_posix()}"'}
            fixture.settings.write_text(json.dumps(settings))

        select(first)
        fixture.apply(fixture.custom, "--statusline")
        applied = first.read_bytes()
        self.assertNotEqual(empty, applied)
        select(second)
        with self.assertRaisesRegex(ValueError, "cc-widget.*different target file"):
            fixture.apply(fixture.custom, "--statusline")
        self.assertEqual(applied, first.read_bytes())
        self.assertEqual(empty, second.read_bytes())

    def test_crlf_hook_round_trip_after_unrelated_edit(self):
        hook = {"hooks": [{"command": "fixture --installation-key selected"}]}
        for group in (b'', b'    "hooks": {},\r\n',
                      b'    "hooks": {"SessionStart" : [  ]},\r\n',
                      b'    "hooks": {"SessionStart" : [ {"other" : true} ]},\r\n'):
            with self.subTest(group=group):
                original = (b'\xef\xbb\xbf{\r\n' + group + b'    "theme"  :  "dark",\r\n'
                            b'    "nested": { "order" : [3,  2,1] }\r\n}\r\n')
                applied, item = setup_edits.apply_edit("session-hook", original, hook)
                self.assertIn(b'    "theme"  :  "dark",\r\n', applied)
                self.assertIn(b'    "nested": { "order" : [3,  2,1] }', applied)
                self.assertIn(hook, json.loads(applied)["hooks"]["SessionStart"])
                self.assertEqual(original.replace(b'dark', b'light'), setup_edits.restore_edit(
                    applied.replace(b'dark', b'light'), item))

    def test_standalone_teardown_with_sibling_commands(self):
        for harness, filename in (("claude", "settings.json"), ("codex", "hooks.json")):
            with self.subTest(harness=harness):
                fixture = test_setup.LauncherTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                raw, journal = setup_state.load(fixture.root)
                record = journal["installations"][fixture.key]
                record["harness"] = harness
                record["items"].clear()
                target = fixture.config / filename
                owned = {"type": "command", "command": "fixture --installation-key " + fixture.key}
                setup_journal.apply(fixture.root, raw, journal, record, "session-hook",
                                    "session-hook", target, {"hooks": [owned]})
                doc = json.loads(target.read_bytes())
                group = doc["hooks"]["SessionStart"][0]
                sibling = {"type": "command", "command": "user-command"}
                group.update(matcher="startup", hooks=[owned, sibling])
                target.write_text(json.dumps(doc))
                result = subprocess.run([fixture.pin, "-I", "-S", "-B", fixture.root / "setup.pyz",
                                         "teardown", fixture.key], capture_output=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)
                group["hooks"] = [sibling]
                self.assertEqual(doc, json.loads(target.read_bytes()))

    def test_standalone_teardown_after_manual_removal(self):
        for harness, removed in (("claude", "hook"), ("codex", "hook"),
                                 ("claude", "profile"), ("claude", "file"),
                                 ("claude", "file-scoped")):
            with self.subTest(harness=harness, removed=removed):
                fixture = test_setup.LauncherTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                raw, journal = setup_state.load(fixture.root)
                record = journal["installations"][fixture.key]
                record.update(harness=harness, items={})
                filename = "settings.json" if harness == "claude" else "hooks.json"
                target = fixture.config / filename
                target.write_bytes(b'{"theme": "dark"}')
                sibling = fixture.base / "sibling" / filename
                sibling.parent.mkdir()
                sibling.write_bytes(b'{"sibling": true}')
                command = "fixture --installation-key " + fixture.key
                setup_journal.apply(fixture.root, raw, journal, record, "session-hook",
                                    "session-hook", target, {"hooks": [{"command": command}]})
                edited = b'{ "theme" : "light", "hooks": {} }'
                if removed == "profile":
                    shutil.rmtree(fixture.config)
                elif removed.startswith("file"):
                    target.unlink()
                    import setup_cli
                    output = StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(1, setup_cli.main(["check", "--setup-root", str(fixture.root)]))
                    self.assertIn("enabled installation could not be verified", output.getvalue())
                    self.assertIn(target.name, output.getvalue())
                else:
                    target.write_bytes(edited)
                args = [fixture.pin, "-I", "-S", "-B", fixture.root / "setup.pyz", "teardown"]
                if removed == "file-scoped":
                    args.append(fixture.key)
                result = subprocess.run(args, capture_output=True, timeout=10)
                installations = setup_state.load(fixture.root)[1]["installations"]
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertNotIn(fixture.key, installations)
                if removed == "profile":
                    self.assertFalse(fixture.config.exists())
                elif removed.startswith("file"):
                    self.assertTrue(fixture.config.is_dir())
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(edited, target.read_bytes())
                self.assertEqual(b'{"sibling": true}', sibling.read_bytes())

    def test_modified_owned_command_in_another_event_conflicts(self):
        owned = {"command": "fixture --installation-key selected"}
        applied, item = setup_edits.apply_edit("session-hook", b"{}", {"hooks": [owned]})
        edited = applied.replace(b"SessionStart", b"Stop").replace(b"fixture", b"changed")
        with self.assertRaisesRegex(ValueError, "owned SessionStart registration changed"):
            setup_edits.restore_edit(edited, item)

    def test_duplicate_owned_command_conflicts(self):
        owned = {"command": "fixture --installation-key selected"}
        applied, item = setup_edits.apply_edit("session-hook", b"{}", {"hooks": [owned]})
        doc = json.loads(applied)
        doc["hooks"]["SessionStart"].append({"hooks": [owned, {"command": "user-command"}]})
        with self.assertRaisesRegex(ValueError, "owned SessionStart registration changed"):
            setup_edits.restore_edit(json.dumps(doc).encode(), item)

    def test_hook_removal_preserves_user_spacing_next_to_separator(self):
        hook = {"hooks": [{"command": "fixture"}]}
        applied, item = setup_edits.apply_edit("session-hook", b'{"keep" : 1}', hook)
        edited = applied.replace(b'1,', b'1  ,')
        self.assertEqual(b'{"keep" : 1  }', setup_edits.restore_edit(edited, item))

    def test_widget_and_legacy_value_preserve_siblings(self):
        widget = {"metadata": {"p.owner": "skill-activation-v1"}}
        raw = b'{ "lines" : [[ { "a" : 1 }, { "b":2 } ]], "x" : 3 }'
        applied, item = setup_edits.apply_edit("cc-widget", raw, widget)
        self.assertEqual(raw.replace(b': 3', b': 4'), setup_edits.restore_edit(
            applied.replace(b': 3', b': 4'), item))
        raw = b'{ "statusLine" : { "new": true },  "theme" : 1 }'
        item = dict(original=None, applied=None, kind="claude-status", legacy=True,
                    prior={"present": True, "value": "old"}, desired={"new": True})
        self.assertEqual(raw.replace(b'{ "new": true }', b'"old"'), setup_edits.restore_edit(raw, item))

    def test_hook_exceeding_settings_limit_leaves_no_ownership(self):
        import setup_cli
        fixture = test_setup.LauncherTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        target = fixture.config / "settings.json"
        original = target.read_bytes().ljust(setup_state.LIMIT - 1)
        target.write_bytes(original)
        root = fixture.base / "applied"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(fixture.config)}):
            with self.assertRaisesRegex(ValueError, "size limit"):
                setup_cli.main(["apply", "--hook", "--store", str(fixture.base / "store"),
                                "--setup-root", str(root)])
        self.assertEqual(original, target.read_bytes())
        self.assertEqual({}, setup_state.load(root)[1]["installations"])

    def test_damaged_dispatch_during_teardown_and_reconcile(self):
        import setup_cli
        for reconcile in (False, True):
            with self.subTest(reconcile=reconcile):
                fixture = test_setup.LauncherTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                target = fixture.config / "settings.json"
                original = target.read_bytes()
                root = fixture.base / "applied"
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(fixture.config)}):
                    self.assertEqual(0, setup_cli.main(["apply", "--hook", "--store", str(fixture.base / "store"),
                                                       "--setup-root", str(root)]))
                raw, journal = setup_state.load(root)
                key, = journal["installations"]
                if reconcile:
                    journal["installations"][key]["teardown_requested"] = True
                    setup_state.save(root, raw, journal)
                mirror = root / "dispatch.json"
                mirror.write_bytes(b'{"version":')
                if reconcile:
                    with patch.object(setup_cli, "import_legacy", return_value=0):
                        self.assertEqual(0, setup_cli.reconcile(root, None))
                else:
                    result = subprocess.run([fixture.pin, "-I", "-S", "-B", root / "setup.pyz",
                                             "teardown", key], capture_output=True, timeout=15)
                    self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(original, target.read_bytes())
                self.assertEqual({"installations": {}}, json.loads(mirror.read_bytes()))

    def test_oversized_dispatch_rejected_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = {"version": 1, "installations": {}}
            raw = setup_state.save(root, None, state)
            prior = (root / "dispatch.json").read_bytes()
            state["installations"]["key"] = {"items": {}, "pending_selection": [["session-hook", {}]],
                                             "pointer": "x" * setup_state.LIMIT}
            with self.assertRaisesRegex(ValueError, "size limit"):
                setup_state.save(root, raw, state)
            self.assertEqual(raw, (root / "ownership.json").read_bytes())
            self.assertEqual(prior, (root / "dispatch.json").read_bytes())

    def test_relocated_store_stops_before_handler_reads_mirror(self):
        import setup_cli
        import setup_runtime
        from workflow_badge import mirror_bytes

        fixture = test_setup.LauncherTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.handler.write_text("def handle(event, store, harness):\n"
                                   "    from workflow_badge import read_nudge\n"
                                   "    return read_nudge(store)\n")
        store = fixture.base / "external"
        store.mkdir()
        root = fixture.base / "applied"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(fixture.config)}):
            self.assertEqual(0, setup_cli.main(["apply", "--hook", "--store", str(store),
                                               "--setup-root", str(root)]))
        key, = json.loads((root / "dispatch.json").read_bytes())["installations"]
        checkout = fixture.base / "checkout"
        store.rename(checkout)
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        (checkout / "nudge-state-v2.json").write_text(json.dumps({
            "schema_version": 2, "due_timestamps": [], "pilot_timestamps": [],
            "last_retro_at": None, "generation": "sample"}))
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(store), str(checkout)], check=True)
        else:
            store.symlink_to(checkout, target_is_directory=True)
        with patch("workflow_badge.mirror_bytes", wraps=mirror_bytes) as read:
            result = setup_runtime.dispatch(root, "claude", key, b'{"hook_event_name":"SessionStart"}')
            self.assertEqual(b"", result)
            read.assert_not_called()

    def test_large_journal_dispatch_and_keyed_teardown_from_archive(self):
        launcher = test_setup.LauncherTests()
        self.addCleanup(launcher.doCleanups)
        launcher.setUp()
        root = launcher.root
        raw, journal = setup_state.load(root)
        record = journal["installations"][launcher.key]
        record["items"].clear()
        sibling = "b" * 32
        journal["installations"][sibling] = dict(record, items={"session-hook": {}})
        target = launcher.config / "settings.json"
        data = json.loads(target.read_bytes())
        data["padding"] = "x" * (800 * 1024)
        original = json.dumps(data, separators=(",", ":")).encode()
        target.write_bytes(original)
        hook = {"hooks": [{"command": "fixture --installation-key " + launcher.key}]}
        setup_journal.apply(root, raw, journal, record, "session-hook", "session-hook", target, hook)
        self.assertGreater((root / "ownership.json").stat().st_size, 1024 * 1024)
        self.assertLess((root / "dispatch.json").stat().st_size, 8192)
        event = b'{"hook_event_name":"SessionStart"}'
        for key in (launcher.key, sibling):
            with patch.object(launcher, "key", key):
                launcher.invoke(event, b'{"value":"ok"}')

        def teardown(key):
            return subprocess.run([launcher.pin, "-I", "-S", "-B", root / "setup.pyz", "teardown", key],
                                  capture_output=True, timeout=10)

        applied = target.read_bytes()
        wrong = teardown(launcher.key + "_bad")
        self.assertEqual(1, wrong.returncode)
        self.assertIn(b"unknown installation key", wrong.stderr)
        self.assertEqual(applied, target.read_bytes())
        launcher.invoke(event, b'{"value":"ok"}')
        for _ in range(2):
            result = teardown(launcher.key)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(original, target.read_bytes())
        launcher.invoke(event, b'')
        with patch.object(launcher, "key", sibling):
            launcher.invoke(event, b'{"value":"ok"}')
