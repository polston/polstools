"""Cross-platform setup ownership, recovery, and standalone hook contracts."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
import setup_bundle
import setup_edits
import setup_journal
import setup_state
import terminal_settings

FIXTURES = json.loads((Path(__file__).parent / "fixtures/setup.json").read_bytes())


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "owned"
        self.target = self.root.parent / "config.toml"
        self.before = FIXTURES["codex"].encode()
        self.target.write_bytes(self.before)
        self.record = {"items": {}}
        self.journal = {"version": 1, "installations": {"fixture": self.record}}
        self.raw = setup_state.save(self.root, None, self.journal)

    def apply(self):
        return setup_journal.apply(self.root, self.raw, self.journal, self.record, "status",
                                   "codex-status", self.target, ["context-used"])

    def test_every_publication_boundary_recovers_from_disk(self):
        operations = ("apply", "teardown")
        for operation in operations:
            for call in (1, 2, 3):
                for after in (False, True):
                    with self.subTest(operation=operation, publication=call, after=after):
                        with tempfile.TemporaryDirectory() as case:
                            root = Path(case).resolve()
                            target = root / "config.toml"
                            target.write_bytes(self.before)
                            record = {"items": {}}
                            doc = {"version": 1, "installations": {"key": record}}
                            raw = setup_state.save(root, None, doc)
                            def apply_item(raw, journal):
                                return setup_journal.apply(root, raw, journal,
                                    journal["installations"]["key"], "status",
                                    "codex-status", target, ["context-used"])
                            if operation == "teardown":
                                raw = apply_item(raw, doc)
                            count = 0
                            replace = setup_state.replace
                            def interrupt(*args, **kwargs):
                                nonlocal count
                                count += 1
                                if count == call and not after:
                                    raise OSError("injected interruption")
                                replace(*args, **kwargs)
                                if count == call and after:
                                    raise OSError("injected interruption")
                            with patch.object(setup_state, "replace", interrupt), patch.object(
                                setup_journal, "replace", interrupt
                            ), self.assertRaises(OSError):
                                if operation == "apply":
                                    apply_item(raw, doc)
                                else:
                                    setup_journal.teardown(root, raw, doc, record, "status")
                            raw, doc = setup_state.load(root)
                            if operation == "apply":
                                apply_item(raw, doc)
                                self.assertIn(b"context-used", target.read_bytes())
                                raw, doc = setup_state.load(root)
                            self.assertFalse(setup_journal.restore_all(root, raw, doc))
                            self.assertEqual(self.before, target.read_bytes())

    def test_interpreter_probe_skips_relative_and_repository_candidates(self):
        checkout = self.root.parent / "checkout"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        candidate = checkout / ("python.exe" if os.name == "nt" else "python3")
        candidate.write_bytes(b"fixture")
        calls = []
        def probe(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=b"1\n")
        with patch.dict(os.environ, {"POLSTOOLS_PYTHON": str(candidate),
                                     "PATH": os.pathsep.join(("", "relative", str(checkout)))}):
            with patch.object(setup_bundle.subprocess, "run", probe):
                self.assertEqual(Path(sys.executable).resolve(), setup_bundle.pin_python())
        self.assertEqual(1, len(calls))
        self.assertEqual([Path(sys.executable).resolve(), "-I", "-S", "-B"], calls[0][:4])

    def test_asset_publication_recovers_original_or_applied_bytes(self):
        files = {"one": b"first", "two": b"second"}
        for boundary in range(1, len(files) + 3):
            for after in (False, True):
                root = self.root / f"assets-{boundary}-{after}"
                calls = 0
                def interrupt(path, before, wanted):
                    nonlocal calls
                    calls += 1
                    if calls == boundary and not after:
                        raise OSError("interrupted before publication")
                    setup_state.replace(path, before, wanted)
                    if calls == boundary:
                        raise OSError("interrupted after publication")
                with self.subTest(boundary=boundary, after=after):
                    with patch.object(setup_bundle, "replace", interrupt), self.assertRaises(OSError):
                        setup_bundle.publish_assets(root, files)
                    setup_bundle.publish_assets(root, files)
                    setup_bundle.verify_files(root, files)
                    (root / "one").write_bytes(b"user change")
                    with self.assertRaises(ValueError):
                        setup_bundle.publish_assets(root, files)
                    self.assertEqual(b"user change", (root / "one").read_bytes())

    def test_conflicting_user_edit_retains_immutable_record(self):
        self.apply()
        self.target.write_text('[tui]\nstatus_line=["other"]\n')
        raw, journal = setup_state.load(self.root)
        self.assertTrue(setup_journal.restore_all(self.root, raw, journal))
        after = setup_state.load(self.root)[1]["installations"]["fixture"]
        self.assertTrue(after["teardown_requested"])
        self.assertEqual(journal["installations"]["fixture"]["items"], after["items"])
        self.assertIn(b'other', self.target.read_bytes())

    def test_relocated_widgets_show_due_work_without_activation_files(self):
        import setup_cli
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ctl = setup_cli.statusline()
            target = setup_cli.status_bundle(base, "fixture", ctl)
            installed = target["renderer"].parent
            relocated = base / "relocated" / "statusline"
            shutil.copytree(installed, relocated)
            for name in (target["profile_policy"].name, target["profile_lib"].name):
                (relocated / name).unlink()
            store = base / "retro" / "workflow"
            store.mkdir(parents=True)
            (store / "nudge-state.json").write_text(json.dumps({
                "schema_version": 1, "due_timestamps": ["2000-01-01T00:00:00Z"], "noisy_categories": []}))
            env = dict(os.environ, RETRO_HOME=str(store.parent), POLSTOOLS_PYTHON=sys.executable,
                       P_STATUSLINE_NO_REFRESH="1")
            env.pop("P_STATUSLINE_NUDGE", None)
            commands = [[sys.executable, "-I", "-S", "-B", relocated / target[name].name]
                        for name in ("renderer_py", "profile_label")]
            shell = setup_bundle.windows_shell() if os.name == "nt" else shutil.which("pwsh")
            if shell:
                commands.append([shell, "-NoProfile", "-NonInteractive", "-File", relocated / target["renderer_ps1"].name])
            for cmd in commands:
                result = subprocess.run(cmd, input=b'{"model":{"display_name":"fixture"}}',
                                        cwd=base, capture_output=True, env=env, timeout=12)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn(b"p:? [1 due]", result.stdout)

    def test_kernel_locks_release_after_process_exit_and_preserve_a_v1_sentinel(self):
        from p_harness import source
        script = (
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\nfrom p_harness import source\n"
            "from setup_state import setup_lock\n"
            "lock = source.lock if sys.argv[3] == 'source' else setup_lock\n"
            "with lock(Path(sys.argv[2])):\n"
            "    print('ready', flush=True)\n    sys.stdin.buffer.read(1)\n"
        )
        for kind in ("source", "setup"):
            with self.subTest(lock=kind):
                proc = subprocess.Popen([sys.executable, "-I", "-S", "-B", "-c", script,
                                         str(PLUGIN / "lib"), str(self.root), kind],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    self.assertEqual(b"ready", proc.stdout.readline().strip())
                    if kind == "source":
                        with self.assertRaises(source.LockHeld), source.lock(self.root):
                            self.fail("second updater entered")
                        with setup_state.setup_lock(self.root, timeout=0):
                            pass
                    else:
                        with self.assertRaises(setup_state.LockBusy), setup_state.setup_lock(self.root, timeout=0):
                            self.fail("second setup writer entered")
                finally:
                    proc.kill()
                    proc.communicate(timeout=4)
                with source.lock(self.root), setup_state.setup_lock(self.root, timeout=0):
                    pass
        sentinel = self.root / "update.lock"
        sentinel.write_bytes(b"")
        with self.assertRaises(source.LockHeld), source.lock(self.root):
            self.fail("legacy sentinel must be retained")
        self.assertEqual(b"", sentinel.read_bytes())

    def test_owned_sequence_round_trips_with_unrelated_host_change(self):
        target = self.root.parent / "settings.json"
        target.write_bytes(b'{"theme":"dark"}\n')
        surfaces = [
            ("session-hook", "session-hook", target, {"hooks": [{"command": "fixture"}]}),
            ("claude-status", "claude-status", target, {"command": "fixture-status"}),
        ]
        self.record["desired"] = []
        real = setup_journal.settle
        def interrupt(*args):
            raise OSError("interrupted after selection intent")
        with patch.object(setup_journal, "settle", interrupt), self.assertRaises(OSError):
            setup_journal.prepare(self.root, self.raw, self.journal, self.record, surfaces)
        raw, journal = setup_state.load(self.root)
        record = journal["installations"]["fixture"]
        self.assertEqual(1, len(record["pending_selection"]))
        raw = real(self.root, raw, journal, record, "session-hook")
        setup_journal.finish_selection(self.root, raw, journal, record)
        data = json.loads(target.read_bytes())
        data["newPreference"] = True
        target.write_text(json.dumps(data))
        raw, journal = setup_state.load(self.root)
        self.assertEqual([], setup_journal.restore_all(self.root, raw, journal))
        self.assertEqual({"theme": "dark", "newPreference": True}, json.loads(target.read_bytes()))

    def test_named_hook_group_restores_only_the_owned_entry(self):
        other = {"command": "fixture --installation-key other", "type": "command"}
        desired = {"command": "fixture --installation-key selected", "type": "command"}
        original = {"polstools-session-start": {"SessionStart": [other]}, "another-group": {}}
        after, item = setup_edits.apply_edit("antigravity-hook", json.dumps(original).encode(), desired)
        changed = json.loads(after)
        changed["another-group"]["SessionStart"] = [other]
        restored = json.loads(setup_edits.restore_edit(json.dumps(changed).encode(), item))
        self.assertEqual(original["polstools-session-start"], restored["polstools-session-start"])
        self.assertEqual([other], restored["another-group"]["SessionStart"])

    def test_terminal_rejects_invalid_constants_and_preserves_added_comments(self):
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                terminal_settings.apply('{"unrelated":' + value + '}')
        text, prior = terminal_settings.apply(FIXTURES["terminal"])
        commented = text.replace('"keys":', '/* user note */ "keys":', 1)
        self.assertNotEqual(text, commented)
        with self.assertRaises(ValueError):
            terminal_settings.restore(commented, prior)

    def test_terminal_normalized_key_and_created_empty_fields(self):
        edited, prior = terminal_settings.apply('{"theme":"system"}')
        edited = edited.replace('"shift+enter"', '["Enter+Shift"]').replace('"system"', '"dark"')
        restored = terminal_settings.restore(edited, prior)
        self.assertEqual({"theme": "dark"}, terminal_settings.document(restored).value)

    def test_terminal_preserves_tokens_and_shared_action_references(self):
        original = FIXTURES["terminal"]
        edited, prior = terminal_settings.apply(original)
        self.assertIn("// Keep this comment and trailing comma", edited)
        self.assertEqual((edited, {}), terminal_settings.apply(edited))
        shared = terminal_settings.add(edited, "keybindings", {
            "keys": "ctrl+shift+e", "id": terminal_settings.ACTION_ID})
        restored = terminal_settings.restore(shared, prior)
        doc = terminal_settings.document(restored).value
        self.assertIn(terminal_settings.ACTION, doc["actions"])
        self.assertEqual(["ctrl+shift+e"], [entry["keys"] for entry in doc["keybindings"]])
        for value in ('{"actions": [}', '{"actions":[], "actions":[]}',
                      '{"keybindings":[{"keys":"shift+enter","command":"paste"}]}'):
            with self.assertRaises(ValueError):
                terminal_settings.apply(value)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="setup & sample-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "setup"
        self.pin = Path(sys.executable).resolve()
        self.launcher = setup_bundle.install(self.root, PLUGIN, self.pin)
        self.key = "a" * 32
        self.config = self.base / "profile"
        self.plugin = self.config / "plugins/cache/polstools/p/2"
        (self.plugin / "lib").mkdir(parents=True)
        (self.plugin / "plugin.json").write_text('{"name":"p","version":"2"}')
        native_manifest = self.plugin / ".claude-plugin/plugin.json"
        native_manifest.parent.mkdir()
        native_manifest.write_bytes((self.plugin / "plugin.json").read_bytes())
        self.handler = self.plugin / "lib/session_start.py"
        self.handler.write_text('def handle(event, store, harness):\n    return {"value": "ok"}\n')
        self.inventory = self.config / "plugins/installed_plugins.json"
        self.inventory.write_text(json.dumps({"version": 2, "plugins": {"p@polstools": [
            {"scope": "user", "version": "2", "installPath": str(self.plugin)}]}}))
        (self.config / "plugins/known_marketplaces.json").write_text(
            '{"polstools":{"source":{"source":"github"}}}')
        (self.config / "settings.json").write_text('{"enabledPlugins":{"p@polstools":true}}')
        self.record = {"harness": "claude", "config_root": str(self.config),
                       "items": {"session-hook": {}}, "pointer": str(self.plugin),
                       "identity": {"id": "p@polstools", "root": str(self.plugin), "version": "2"},
                       "handler_digest": hashlib.sha256(self.handler.read_bytes()).hexdigest(),
                       "store": str(self.base / "workflow")}
        setup_state.save(self.root, None, {"version": 1, "installations": {self.key: self.record}})

    def start(self, harness="claude", env=None):
        if os.name == "nt":
            shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            argv = [shell, "-NoProfile", "-NonInteractive", "-File", self.launcher]
        else:
            argv = ["/bin/sh", self.launcher]
        return subprocess.Popen([*argv, "--harness", harness, "--installation-key", self.key],
            cwd=self.base, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def invoke(self, payload, expected, harness="claude", env=None):
        start = time.monotonic()
        proc = self.start(harness, env)
        stdout, stderr = proc.communicate(payload, timeout=4)
        self.assertEqual((0, expected), (proc.returncode, stdout), stderr)
        self.assertLess(time.monotonic() - start, 3.8)

    def test_pointer_publication_reclassifies_before_and_after_replacement(self):
        import setup_cli
        import shutil
        pointer = self.base / "obtained"
        (pointer / "lib").mkdir(parents=True)
        shutil.copyfile(self.handler, pointer / "lib/session_start.py")
        scope = [{"harness": "claude", "config_root": str(self.config),
                  "root": str(self.plugin), "version": "2"}]
        raw, journal = setup_state.load(self.root)
        record = journal["installations"][self.key]
        # Use a real applied entry during reconciliation, including disk readback.
        target = self.base / "owned-settings.json"
        desired = {"hooks": [{"type": "command", "command": "fixture"}]}
        content, item = setup_edits.apply_edit("session-hook", None, desired)
        target.write_bytes(content)
        item["target"] = str(target)
        record["items"]["session-hook"] = item
        record["desired"] = ["session-hook"]
        raw = setup_state.save(self.root, raw, journal)
        for after in (False, True):
            record["pointer"] = str(self.plugin)
            raw = setup_state.save(self.root, setup_state.load(self.root)[0], journal)
            original = setup_state.replace
            def interrupt(path, before, data):
                if path.name == "ownership.json":
                    if after:
                        original(path, before, data)
                    raise OSError("injected pointer publication interruption")
                original(path, before, data)
            with patch.object(setup_cli, "PLUGIN", pointer), patch.object(
                setup_cli, "import_legacy", return_value=0
            ), patch.object(setup_bundle, "install", return_value=self.launcher):
                with patch.object(setup_state, "replace", interrupt):
                    self.assertEqual(1, setup_cli.reconcile(self.root, scope))
                self.assertEqual(str(pointer if after else self.plugin),
                                 setup_state.load(self.root)[1]["installations"][self.key]["pointer"])
                self.invoke(b'{"hook_event_name":"SessionStart"}', b'{"value":"ok"}')
                self.assertEqual(0, setup_cli.reconcile(self.root, scope))
                self.assertEqual(str(pointer), setup_state.load(self.root)[1]["installations"][self.key]["pointer"])

    @unittest.skipUnless(os.name == "nt", "Windows Terminal configuration roots")
    def test_terminal_selection_changes_only_the_chosen_profile(self):
        import setup_cli
        local = self.base / "local"
        locations = {
            "store": "Packages/Microsoft.WindowsTerminal_8wekyb3d8bbwe/LocalState/settings.json",
            "preview": "Packages/Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe/LocalState/settings.json",
            "unpackaged": "Microsoft/Windows Terminal/settings.json",
        }
        original = FIXTURES["terminal"].encode()
        for relative in locations.values():
            path = local / relative
            path.parent.mkdir(parents=True)
            path.write_bytes(original)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(local), "CLAUDE_CONFIG_DIR": str(self.config),
                                     "RETRO_HOME": str(self.base / "retro")}):
            self.assertEqual(set(locations), set(setup_cli.terminal_targets()))
            with patch.object(setup_cli, "TERMINAL_VERIFIED", True):
                self.assertEqual(0, setup_cli.main(["apply", "--terminal", "preview"]))
                self.assertEqual(0, setup_cli.main(["reconcile"]))
            for name, relative in locations.items():
                self.assertEqual(name == "preview", (local / relative).read_bytes() != original)
            self.assertEqual(0, setup_cli.main(["teardown"]))
            for relative in locations.values():
                self.assertEqual(original, (local / relative).read_bytes())

    def test_input_bounds_and_missing_state(self):
        prefix = b'{"hook_event_name":"SessionStart","value":"'
        end = b'"}'
        exact = prefix + b"x" * (65536 - len(prefix + end)) + end
        good = b'{"value":"ok"}'
        for payload, result in ((exact, good), (exact + b" ", b""), (b"", b""),
                                (prefix + "é".encode() + end, good),
                                (prefix + bytes([255]) + end, b""), (b"[]", b""),
                                (b'{"hook_event_name":"SessionStart","value":NaN}', b""),
                                (b'{"hook_event_name":"Other","hook_event_name":"SessionStart"}', b"")):
            self.invoke(payload, result)
        clean = b'{"hook_event_name":"SessionStart"}'
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.base / "wrong"),
                                     "PYTHONPATH": str(self.base), "PATH": str(self.base)}):
            self.invoke(clean, good)
        self.inventory.unlink()
        self.invoke(clean, b"")
        self.handler.unlink()
        self.invoke(clean, b"")
        (self.root / "python.pin").unlink()
        self.invoke(clean, b"{}", "antigravity")

    def test_fixture_delivers_due_mirror_through_the_standalone_launcher(self):
        from workflow_badge import mirror_bytes
        store = self.base / "workflow"
        store.mkdir()
        v1 = store / "nudge-state.json"
        v1.write_bytes(b'{"schema_version":1}')
        mirror = {"schema_version": 2, "generation": mirror_bytes(v1)[1], "last_retro_at": None,
                  "due_timestamps": ["2000-01-01T00:00:00Z"], "pilot_timestamps": []}
        (store / "nudge-state-v2.json").write_text(json.dumps(mirror), encoding="utf-8")
        self.handler.write_text(
            "from workflow_badge import read_nudge\n"
            "def handle(event, store, harness):\n"
            "    state = read_nudge(store)\n"
            "    if state and state['due_count']:\n"
            "        return {'systemMessage': 'fixture due'}\n", encoding="utf-8")
        raw, state = setup_state.load(self.root)
        state["installations"][self.key]["handler_digest"] = hashlib.sha256(self.handler.read_bytes()).hexdigest()
        setup_state.save(self.root, raw, state)
        event = b'{"hook_event_name":"SessionStart"}'
        self.invoke(event, b'{"systemMessage":"fixture due"}')
        v1.write_bytes(b'{}')
        self.invoke(event, b"")
        (store / "nudge-state-v2.json").unlink()
        self.invoke(event, b"")

    def test_successful_hook_closes_background_children(self):
        marker = self.base / "late-receipt"
        task = f"import pathlib,time; time.sleep(2); pathlib.Path({str(marker)!r}).touch()"
        self.handler.write_text(
            "import subprocess,sys\n"
            "def handle(event, store, harness):\n"
            f"    subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', {task!r}],\n"
            "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "    return {'completed': True}\n", encoding="utf-8")
        raw, state = setup_state.load(self.root)
        state["installations"][self.key]["handler_digest"] = hashlib.sha256(self.handler.read_bytes()).hexdigest()
        setup_state.save(self.root, raw, state)
        self.invoke(b'{"hook_event_name":"SessionStart"}', b'{"completed":true}')
        time.sleep(2.1)
        self.assertFalse(marker.exists())

    def test_partial_output_and_never_closed_input(self):
        proc = self.start()
        try:
            proc.stdin.write(b"{")
            proc.stdin.flush()
            self.assertEqual(proc.wait(timeout=3.8), 0)
            self.assertEqual(proc.stdout.read(), b"")
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
        self.handler.write_text('import sys,time\ndef handle(event, store, harness):\n'
                               '    print("{",flush=True)\n    time.sleep(10)\n')
        raw, state = setup_state.load(self.root)
        state["installations"][self.key]["handler_digest"] = hashlib.sha256(self.handler.read_bytes()).hexdigest()
        setup_state.save(self.root, raw, state)
        self.invoke(b'{"hook_event_name":"SessionStart"}', b"")
