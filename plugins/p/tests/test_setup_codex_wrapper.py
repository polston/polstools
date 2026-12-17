"""Linux wrapper discovery pins an external executable without running a launcher."""

import contextlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import setup_inventory


class WrapperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / ".npm-global"
        self.package = self.root / "node_modules/@openai/codex"
        self.wrapper = self.package / "bin/codex"
        self.wrapper.parent.mkdir(parents=True)
        for setting in (patch.dict(os.environ, HOME=temp.name, USERPROFILE=temp.name, PATH=str(self.wrapper.parent), P_UPDATE_CODEX=""),
                        patch.object(setup_inventory, "sys", platform="linux"),
                        patch.object(setup_inventory.platform, "machine", return_value="x86_64")):
            setting.start()
            self.addCleanup(setting.stop)

    def test_recorded_profile_becomes_checkout(self):
        record = {"config_root": str(self.root), "harness": "codex",
                  "identity": {"inventory_reader": str(self.wrapper)}}
        git = setup_inventory.subprocess
        from external_state import windows_git, system_utility
        git.run([windows_git() if os.name == "nt" else system_utility("git"),
                 "init", "-q", str(self.root)], check=True)
        with patch.object(git, "run") as reader:
            self.assertIsNone(setup_inventory.recorded_install(record))
            reader.assert_not_called()

    def test_recorded_reader_becomes_checkout(self):
        from external_state import system_utility, windows_git

        trusted = self.native(self.root / "bin/codex")
        with patch.dict(os.environ, P_UPDATE_CODEX=str(trusted)):
            reader = setup_inventory.codex_inventory_reader()
        self.assertEqual(reader, str(trusted))
        (self.root / "config.toml").write_text('[plugins."p@polstools"]\nenabled = true\n')
        record = {"config_root": str(self.root), "harness": "codex",
                  "identity": {"inventory_reader": reader}}
        git = windows_git() if os.name == "nt" else system_utility("git")
        setup_inventory.subprocess.run([git, "init", "-q", str(trusted.parent)], check=True)
        with patch.object(setup_inventory.subprocess, "run") as launch:
            self.assertIsNone(setup_inventory.recorded_install(record))
            launch.assert_not_called()

    def write_wrapper(self, contents):
        self.wrapper.write_text(contents)
        self.wrapper.chmod(0o755)

    def native(self, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x7fELF")
        target.chmod(0o755)
        return target

    def test_project_binary_and_wrapper_target_are_skipped(self):
        project = self.root / "project"
        local = self.native(project / "tools/codex")
        trusted = self.native(self.root / "bin/codex")
        self.write_wrapper(f'#!/bin/sh\nexec "{local.as_posix()}" "$@"\n')
        unrelated = self.native(self.root.parent / "unpacked/tools/codex")
        search = os.pathsep.join(map(str, (local.parent, unrelated.parent,
                                           self.wrapper.parent, trusted.parent)))
        with contextlib.chdir(project), patch.dict(os.environ, PATH=search):
            self.assertEqual(setup_inventory.codex_inventory_reader(), str(trusted))

    def test_home_accepts_trusted_native_reader(self):
        trusted = self.native(self.root / "bin/codex")
        local = self.native(self.root.parent / "tools/codex")
        with contextlib.chdir(self.root.parent):
            search = os.pathsep.join(map(str, (local.parent, trusted.parent)))
            with patch.dict(os.environ, PATH=search):
                self.assertEqual(setup_inventory.codex_inventory_reader(), str(trusted))
            with patch.dict(os.environ, PATH="", P_UPDATE_CODEX=str(trusted)):
                self.assertEqual(setup_inventory.codex_inventory_reader(), str(trusted))
                (trusted.parent / ".git").mkdir()
                with self.assertRaises(ValueError):
                    setup_inventory.codex_inventory_reader()

    def test_unpacked_project_reader_is_rejected(self):
        project = self.root.parent / "unpacked"
        local = self.native(project / "tools/codex")
        with contextlib.chdir(project), patch.dict(os.environ, PATH=str(local.parent)):
            with self.assertRaises(ValueError):
                setup_inventory.codex_inventory_reader()
        with contextlib.chdir(self.root.parent), patch.dict(os.environ, P_UPDATE_CODEX=str(local)):
            with self.assertRaises(ValueError):
                setup_inventory.codex_inventory_reader()

    def test_node_layouts(self):
        self.write_wrapper("#!/usr/bin/env node\nthrow Error('wrapper executed');\n")
        for target in (self.package / "vendor/x86_64-unknown-linux-musl/codex/codex",
                       self.package.parent / "codex-linux-x64/bin/codex"):
            with self.subTest(target=target.name):
                self.native(target)
                self.assertEqual(setup_inventory.codex_inventory_reader(), str(target))
                target.unlink()

    def test_literal_shell_exec(self):
        target = self.native(self.root / "tools with spaces/codex-elf")
        self.write_wrapper(f'#!/bin/sh\nexec "{target.as_posix()}" "$@"\n')
        self.assertEqual(setup_inventory.codex_inventory_reader(), str(target))
        (target.parent / ".git").mkdir()
        with self.assertRaises(ValueError):
            setup_inventory.codex_inventory_reader()
