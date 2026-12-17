"""Native uninstall, reinstall and sibling isolation in disposable harness profiles."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from setup_cli import HOOKS
from setup_bundle import windows_shell

FIXTURES = json.loads((Path(__file__).parent / "fixtures/setup.json").read_bytes())


@unittest.skipUnless(os.environ.get("POLSTOOLS_TEST_NATIVE") == "1", "native CLI drills are opt-in")
class NativeRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="p-native-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "SYSTEMDRIVE", "LANG", "LC_ALL",
        }}
        for name in ("HOME", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                     "XDG_STATE_HOME", "XDG_DATA_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                     "TMPDIR", "RETRO_HOME", "P_UPDATE_STATE_DIR"):
            folder = self.base / name
            folder.mkdir()
            self.env[name] = str(folder)
        self.env.update(USERPROFILE=self.env["HOME"], TEMP=self.env["TMPDIR"], TMP=self.env["TMPDIR"],
                        POLSTOOLS_PYTHON=sys.executable, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_TERMINAL_PROMPT="0", DISABLE_TELEMETRY="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                        HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", NO_PROXY="")
        self.market = self.base / "market"
        for name in (".claude-plugin", ".agents", "plugins/p"):
            shutil.copytree(REPO / name, self.market / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.marker = self.base / "hook-receipt"
        (self.market / "plugins/p/lib/session_start.py").write_text(
            "from pathlib import Path\n"
            "def handle(event, store, harness):\n"
            f"    Path({str(self.marker)!r}).write_text(harness)\n"
            "    return None\n", encoding="utf-8")
        self.setup = [sys.executable, "-I", "-S", "-B", self.market / "plugins/p/bin/p-setup"]
        self.state = Path(self.env["LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"]) / "polstools/setup"
        self.shell = [windows_shell(), "-NoProfile", "-NonInteractive", "-File"] if os.name == "nt" else ["/bin/sh"]

    def invoke(self, args, env=None, data=b""):
        result = subprocess.run(list(map(str, args)), input=data, cwd=self.base, env=env or self.env,
                                capture_output=True, timeout=45)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout

    def installations(self):
        return json.loads((self.state / "ownership.json").read_bytes())["installations"]

    def install(self, harness, env):
        exe = shutil.which("agy" if harness == "antigravity" else harness)
        if not exe:
            self.skipTest(harness + " CLI unavailable")
        if harness == "antigravity":
            if (sys.platform, harness) not in HOOKS:
                self.skipTest("native Antigravity hook unavailable on this platform")
            config = Path(env["HOME"]) / ".gemini/config"
            config.mkdir(parents=True, exist_ok=True)
            target = config / "hooks.json"
            target.write_bytes(b'{"other":{"SessionStart":[]}}\n')
            install = [exe, "plugin", "install", self.market / "plugins/p"]
            uninstall = [exe, "plugin", "uninstall", "p"]
        else:
            config = Path(env["CLAUDE_CONFIG_DIR" if harness == "claude" else "CODEX_HOME"])
            config.mkdir(parents=True, exist_ok=True)
            target = config / ("settings.json" if harness == "claude" else "config.toml")
            target.write_bytes(FIXTURES[harness].encode())
            self.invoke([exe, "plugin", "marketplace", "add", self.market], env)
            install = [exe, "plugin", "install" if harness == "claude" else "add", "p@polstools"]
            uninstall = [exe, "plugin", "uninstall" if harness == "claude" else "remove", "p@polstools"]
        self.invoke(install, env)
        return target, install, uninstall

    def check_hook(self, harness, key, active, env=None):
        self.marker.unlink(missing_ok=True)
        path = self.state / ("session-start.ps1" if os.name == "nt" else "session-start.sh")
        payload = json.dumps({"hookEventName" if harness == "antigravity" else "hook_event_name":
                              "SessionStart"}).encode()
        out = self.invoke([*self.shell, path, "--harness", harness, "--installation-key", key], env, payload)
        self.assertEqual(b"{}" if harness == "antigravity" else b"", out)
        self.assertEqual(active, self.marker.exists())
        if active:
            self.assertEqual(harness, self.marker.read_text())

    def exercise(self, harness, reinstall):
        target, install, uninstall = self.install(harness, self.env)
        self.invoke([*self.setup, "check"])
        self.assertFalse(self.state.exists())
        hook = (sys.platform, harness) in HOOKS
        selections = (["--statusline"] if harness != "antigravity" else []) + (["--hook"] if hook else [])
        self.invoke([*self.setup, "apply", "--harness", harness, *selections])
        key, record = next(iter(self.installations().items()))
        self.invoke([*self.setup, "reconcile"])
        self.assertEqual(record["items"], self.installations()[key]["items"])
        if hook:
            self.check_hook(harness, key, True)
        if harness == "codex":
            with target.open("ab") as stream:
                stream.write(b"\n# retained operator setting\n")
        else:
            data = json.loads(target.read_bytes())
            data["fixturePreference"] = True
            target.write_text(json.dumps(data), encoding="utf-8")
        self.invoke(uninstall)
        if hook:
            self.check_hook(harness, key, False)
        if reinstall:
            self.invoke(install)
            self.assertEqual(record["items"], self.installations()[key]["items"])
            self.invoke([*self.setup, "teardown"])
        else:
            for path in (self.market, target.parent / "plugins/cache", target.parent / "plugins/p"):
                if path.exists():
                    resolved = path.resolve(strict=True)
                    self.assertTrue(resolved.is_relative_to(self.base) and resolved != self.base)
                    shutil.rmtree(resolved)
            standalone = "p-setup-teardown.ps1" if os.name == "nt" else "p-setup-teardown"
            self.invoke([*self.shell, self.state / standalone, key])
        self.assertFalse(self.installations())
        if harness == "codex":
            if hook:
                self.assertFalse((target.parent / "hooks.json").exists())
            import tomllib
            self.assertEqual(["model-name"], tomllib.loads(target.read_text())["tui"]["status_line"])
            self.assertIn("# retained operator setting", target.read_text())
        else:
            data = json.loads(target.read_bytes())
            self.assertTrue(data["fixturePreference"])
            if harness == "claude":
                self.assertEqual({"Stop": []}, data["hooks"])
                self.assertNotIn("statusLine", data)
            else:
                self.assertEqual({"SessionStart": []}, data["other"])
                self.assertNotIn("polstools-session-start", data)

    def siblings(self, harness):
        if (sys.platform, harness) not in HOOKS:
            self.skipTest("no native hook registration for this platform")
        variable = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "antigravity": "HOME"}[harness]
        profiles = [dict(self.env), dict(self.env)]
        profiles[1][variable] = str(self.base / "sibling")
        if harness == "antigravity":
            profiles[1]["USERPROFILE"] = profiles[1]["HOME"]
        keys, copies = [], []
        for env in profiles:
            target, _, uninstall = self.install(harness, env)
            self.invoke([*self.setup, "apply", "--harness", harness, "--hook"], env)
            records = self.installations()
            added = records.keys() - set(keys)
            self.assertEqual(1, len(added))
            key = added.pop()
            keys.append(key)
            identity = records[key]["identity"]
            copy = (target.parent / "plugins/cache/polstools/p" / identity["version"]
                    if harness == "claude" else Path(identity["root"]))
            copies.append(copy)
        self.assertNotEqual(*copies)
        backup = self.base / "retained"
        shutil.copytree(copies[0], backup)
        self.invoke(uninstall, profiles[0])
        shutil.copytree(backup, copies[0], dirs_exist_ok=True)
        unknown = dict(self.env)
        if harness == "antigravity":
            unknown.update(HOME=str(self.base / "unused-home"), USERPROFILE=str(self.base / "unused-home"))
        else:
            unknown.pop(variable, None)
        for hints in [unknown, *profiles]:
            self.check_hook(harness, keys[0], False, hints)
            self.check_hook(harness, keys[1], True, hints)
        self.assertTrue(all(copy.is_dir() for copy in copies))

    def test_claude_standalone(self):
        self.exercise("claude", False)

    def test_claude_reinstall(self):
        self.exercise("claude", True)

    def test_codex_standalone(self):
        self.exercise("codex", False)

    def test_codex_reinstall(self):
        self.exercise("codex", True)

    def test_antigravity_standalone(self):
        self.exercise("antigravity", False)

    def test_antigravity_reinstall(self):
        self.exercise("antigravity", True)

    def test_claude_siblings(self):
        self.siblings("claude")

    def test_codex_siblings(self):
        self.siblings("codex")

    def test_antigravity_siblings(self):
        self.siblings("antigravity")
