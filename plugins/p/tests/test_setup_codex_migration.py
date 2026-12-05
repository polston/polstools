import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from test_statusline import PLUGIN_ROOT, load_ctl


class CodexMigrationTests(unittest.TestCase):
    def test_status_line_before_array_tables_round_trips(self):
        ctl = load_ctl()
        original = '[tui]\ntheme = "dark"\n[[skills.config]]\nname = "one"\n[[skills.config]]\nname = "two"\n'
        updated, prior = ctl.set_codex_status(original, ["model"])
        expected = tomllib.loads(original)
        expected["tui"]["status_line"] = ["model"]
        self.assertEqual(tomllib.loads(updated), expected)
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)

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
