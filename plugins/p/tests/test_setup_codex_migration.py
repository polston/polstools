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
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            name: str(root / name) for name in ("LOCALAPPDATA", "APPDATA", "XDG_STATE_HOME")
        }))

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

    def test_dotted_and_inline_status_round_trip(self):
        ctl = load_ctl()
        originals = [
            'tui.status_line = VALUE # keep\nother = true\n',
            '"tui" . "status_line" = VALUE # keep\n[tasks]\nx = 1\n',
            'tui = { status_line = VALUE, notifications = true } # keep\n',
            '''"tui" = { nested = { "a,b" = ["}", "#"] }, 'status_line' = VALUE }\n''',
            r'"tu\u0069"."status\u005fline" = VALUE',
        ]
        for template in originals:
            with self.subTest(template=template):
                original = template.replace("VALUE", "['old']")
                updated, prior = ctl.set_codex_status(original, ["new"])
                self.assertEqual(updated, template.replace("VALUE", '["new"]'))
                self.assertEqual(ctl.read_codex_status(updated), ("new",))
                self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_add_to_existing_dotted_and_inline_tables(self):
        ctl = load_ctl()
        for original in (
            'tui.notifications = true\n[other]\nkey = 1\n',
            "'tui'.notifications = true # keep",
            'tui = { notifications = true } # keep\n',
            '"tui" = { nested = { status_line = ["unrelated"] } }\n',
            'tui = {} # user table\n',
            'tui = {  }\n',
        ):
            with self.subTest(original=original):
                updated, prior = ctl.set_codex_status(original, ["new"])
                expected = tomllib.loads(original)
                expected["tui"]["status_line"] = ["new"]
                self.assertEqual(tomllib.loads(updated), expected)
                self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_multiline_examples_are_opaque(self):
        ctl = load_ctl()
        for quote in ('"""', "'''"):
            for extra_quotes in ("", quote[0], quote[:2]):
                for real_section in (True, False):
                    with self.subTest(quote=quote, ending=extra_quotes, section=real_section):
                        escaped = r'\"""' if quote == '"""' else "literal backslash \\"
                        example = (f'developer_instructions = {quote}\n{escaped}\n[tui]\n'
                                   'status_line = ["fake"]\ntui = { status_line = [] }\n'
                                   f'{extra_quotes}{quote}\n')
                        original = example + ('[tui]\nstatus_line = ["old"]\n' if real_section else '')
                        updated, prior = ctl.set_codex_status(original, ["new"])
                        self.assertTrue(updated.startswith(example))
                        self.assertEqual(ctl.read_codex_status(updated), ("new",))
                        self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_dotted_and_inline_array_comments_conflict_only_when_lost(self):
        ctl = load_ctl()
        for template in ('tui.status_line = VALUE\n',
                         'tui = { status_line = VALUE, notifications = true }\n'):
            with self.subTest(template=template):
                original = template.replace("VALUE", '[\n "old", # keep\n]')
                self.assertEqual(ctl.set_codex_status(original, ["old"])[0], original)
                with self.assertRaisesRegex(ValueError, "array comments"):
                    ctl.set_codex_status(original, ["new"])
                updated, prior = ctl.set_codex_status(template.replace("VALUE", "[]"), ["new"])
                with self.assertRaisesRegex(ValueError, "array comments"):
                    ctl.restore_codex_status(updated.replace('["new"]', '[\n "new", # keep\n]'), prior)

    def test_inline_restore_preserves_later_edits(self):
        ctl = load_ctl()
        _, prior = ctl.set_codex_status("tui = {}", ["new"])
        for fields in ('status_line = ["new"], x = true', 'x = true, status_line = ["new"]'):
            with self.subTest(fields=fields):
                edited = 'tui = { ' + fields + ' } # later\n'
                restored = ctl.restore_codex_status(edited, prior)
                self.assertEqual(tomllib.loads(restored), {"tui": {"x": True}})
                self.assertIn("# later", restored)

    def test_header_like_array_element_is_opaque(self):
        ctl = load_ctl()
        original = 'rows = [\n["tui"], # [tui]\n]\r\n[tui]\r\nstatus_line = ["old"]\r\n'
        updated, prior = ctl.set_codex_status(original, ["new"])
        self.assertEqual(updated, original.replace('["old"]', '["new"]'))
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)

    def test_new_header_after_unterminated_line(self):
        ctl = load_ctl()
        original = 'model = "old"'
        updated, prior = ctl.set_codex_status(original, ["new"])
        self.assertEqual(ctl.restore_codex_status(updated, prior), original)
        self.assertEqual(ctl.restore_codex_status(updated + "[other]\n", prior),
                         original + "\n[other]\n")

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
            raw = '  status_line = ["model-name"] # keep model visible'
            original = "[tui]\r\n" + raw + "\r\n"
            text = '[tui]\r\nstatus_line = ["new"]\r\n'
            previous = {"present": True, "sectionPresent": True, "raw": raw + "\n"}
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
