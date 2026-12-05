import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from test_statusline import PLUGIN_ROOT, load_ctl


class CodexMigrationTests(unittest.TestCase):
    def test_posix_renderer_preserves_dollar_in_path(self):
        ctl = load_ctl()
        path = Path(tempfile.gettempdir()) / "$archive" / "renderer.py"
        with patch.object(ctl, "IS_WINDOWS", False):
            command = ctl.renderer_command(path)
        shell = shutil.which("sh") or shutil.which("sh", path=r"C:\Program Files\Git\bin")
        result = subprocess.check_output([shell, "-c", "python3() { printf '%s' \"$1\"; }; " + command],
                                         env={**os.environ, "archive": "expanded"}, text=True)
        self.assertEqual(path.resolve().as_posix(), result)

    def test_status_line_before_array_tables_round_trips(self):
        ctl = load_ctl()
        original = '[tui]\ntheme = "dark"\n[[skills.config]]\nname = "one"\n[[skills.config]]\nname = "two"\n'
        updated, prior = ctl.set_codex_status(original, ["model"])
        expected = tomllib.loads(original)
        expected["tui"]["status_line"] = ["model"]
        self.assertEqual(tomllib.loads(updated), expected)
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_inline_comment_round_trips(self):
        ctl = load_ctl()
        original = '[tui]\nstatus_line = ["model-name"] # keep model visible\n'
        updated, prior = ctl.set_codex_status(original, ["new"])
        self.assertIn('["new"] # keep model visible', updated)
        self.assertEqual(tomllib.loads(updated)["tui"]["status_line"], ["new"])
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_internal_array_comments_survive_or_block_replacement(self):
        ctl = load_ctl()
        original = "[tui]\nstatus_line = [\n  'a', # first\n  # between\n  'b',\n]\n"
        updated, prior = ctl.set_codex_status(original, ["a", "b"])
        self.assertEqual(updated, original)
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)
        with self.assertRaisesRegex(ValueError, "array comments"):
            ctl.set_codex_status(original, ["new"])

    def test_restore_conflicts_with_new_interior_comments(self):
        ctl = load_ctl()
        for original in ("", "[tui]\nstatus_line = ['old']\n"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp) / "config.toml"
                updated, prior = ctl.set_codex_status(original, ["new"])
                edited = updated.replace('["new"]', "[\n  'new', # keep\n]")
                config.write_text(edited)
                before = config.read_bytes()
                with self.assertRaisesRegex(ValueError, "array comments"):
                    config.write_text(ctl.restore_codex_status(config.read_text(), prior))
                self.assertEqual(config.read_bytes(), before)

    def test_quoted_status_keys_round_trip(self):
        ctl = load_ctl()
        for header in ('["tui"]', "[ 'tui' ]", "[tui]"):
            for key in ('"status_line"', "'status_line'", "status_line"):
                with self.subTest(header=header, key=key):
                    original = f"{header} # section\n  {key}  = ['old'] # setting\n"
                    updated, prior = ctl.set_codex_status(original, ["new"])
                    self.assertEqual(updated, original.replace("['old']", '["new"]'))
                    self.assertEqual(tomllib.loads(updated)["tui"]["status_line"], ["new"])
                    self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_comment_on_created_header_survives_restore(self):
        ctl = load_ctl()
        updated, prior = ctl.set_codex_status("", ["new"])
        edited = updated.replace("[tui]", "[tui] # user note")
        self.assertEqual(ctl.restore_codex_status(edited, prior), "[tui] # user note\n")

    def test_comment_added_after_setup_survives(self):
        ctl = load_ctl()
        updated, prior = ctl.set_codex_status("", ["new"])
        edited = updated.rstrip() + "  # added later\n"
        self.assertEqual(ctl.restore_codex_status(edited, prior), "[tui]\n# added later\n")

    def test_profile_sync_reads_custom_widget_journal(self):
        from test_statusline import StatuslineCliTests
        ctl = load_ctl()
        import setup_edits
        import setup_state
        cli = StatuslineCliTests()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state = root / "custom"
            env = cli.make_env(root)
            env["POLSTOOLS_STATE_DIR"] = str(state)
            with patch.dict(os.environ, env):
                target = ctl.paths()
                widget = ctl.desired_profile_widget({"profile_label": state / "label"})
                cc = target["ccstatusline"]
                applied, item = setup_edits.apply_edit("cc-widget", b'{"lines":[[]]}', widget)
                cc.write_bytes(applied)
                target["claude"].write_text(json.dumps({"statusLine": {
                    "type": "command", "command": "ccstatusline"}}), encoding="utf-8")
                record = {"harness": "claude", "config_root": str(target["claude"].parent),
                          "items": {"cc-widget": dict(item, target=str(cc))}}
                setup_state.save(state, None, {"version": 1, "installations": {"fixture": record}})
                result = cli.run_ctl("profile-sync", env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(cc.read_bytes(), applied)

    def test_schema_one_import_restores_both_originals(self):
        ctl = load_ctl()
        import setup_cli  # Load inventory bindings before patching discovery.
        import setup_migration
        import setup_journal
        import setup_state
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            claude = root / "settings.json"
            codex = root / "config.toml"
            applied = {"type": "command", "command": "renderer"}
            prior = {"type": "command", "command": "original"}
            original = '[tui]\nstatus_line = ["old"]\n'
            text, previous = ctl.set_codex_status(original, ["new"])
            codex.write_bytes(text.encode())
            claude.write_text(json.dumps({"statusLine": applied}), encoding="utf-8")
            rollback = {"schema": 1, "applied": {"claude": applied, "codex": ["new"]},
                        "previous": {"claude": {"present": True, "value": prior}, "codex": previous}}
            (root / "rollback-v1.json").write_text(json.dumps(rollback), encoding="utf-8")
            state = root / "setup"
            with patch.dict(os.environ, {"STATUSLINE_STATE_DIR": str(root), "RETRO_HOME": str(root / "retro")}), patch(
                "setup_inventory.enabled_install", return_value={"root": str(PLUGIN_ROOT), "version": "1"}
            ), patch("setup_bundle.install"), patch("setup_bundle.pin_python"):
                self.assertEqual(setup_migration.import_owned(state, ctl, {
                    "claude": str(claude), "codex": str(codex)}), 0)
            self.assertEqual(setup_journal.restore_all(state, *setup_state.load(state)), [])
            self.assertEqual(json.loads(claude.read_bytes())["statusLine"], prior)
            self.assertEqual(codex.read_bytes(), original.encode())
