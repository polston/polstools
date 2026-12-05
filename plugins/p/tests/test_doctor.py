import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))

from fake_harness import FakeHarness, patched_env, write_plugin  # noqa: E402
from home_env import home_vars  # noqa: E402
from p_harness import base, registry  # noqa: E402
from p_harness.adapters import claude, codex  # noqa: E402

REPO_ROOT = PLUGIN_ROOT.parents[1]
DOCTOR_PATH = PLUGIN_ROOT / "bin" / "p-doctor"
SKILL_PATH = PLUGIN_ROOT / "skills" / "doctor" / "SKILL.md"


def load_doctor():
    loader = importlib.machinery.SourceFileLoader("p_doctor", str(DOCTOR_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SetupDiagnosticTests(unittest.TestCase):
    def test_custom_hook_dispatch(self):
        from test_setup_registry_ownership import RegistryOwnershipTests
        fixture = RegistryOwnershipTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.apply(fixture.custom)
        dispatch = fixture.custom / "dispatch.json"
        original = dispatch.read_bytes()
        dispatch.unlink()
        doctor = load_doctor()
        checks = doctor.setup_checks()
        self.assertTrue(any(row.status == "FAIL" and str(fixture.custom) in row.summary
                            and "dispatch file missing" in row.summary for row in checks))
        dispatch.write_bytes(original)
        self.assertEqual(["PASS"], [row.status for row in doctor.setup_checks()
                                    if row.key == "setup.ownership"])

    def test_orphan_registration_is_reported_without_its_private_path_or_key(self):
        from unittest.mock import patch
        import setup_bundle
        import setup_cli
        import setup_state
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {"LOCALAPPDATA": str(root / "local"), "XDG_STATE_HOME": str(root / "state"),
                   "CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex"),
                   **home_vars(root / "home")}
            with patch.dict(os.environ, env), patch.object(setup_cli, "agy_status", return_value=1):
                state = setup_state.setup_root()
                target = root / "claude/settings.json"
                target.parent.mkdir()
                key = "a" * 32
                launcher = state / ("session-start.ps1" if os.name == "nt" else "session-start.sh")
                cmd = setup_bundle.command(launcher, "claude", key)
                target.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"command": cmd}]}]}}))
                checks = load_doctor().setup_checks()
                report = json.dumps([check._asdict() for check in checks])
                self.assertIn("unowned SessionStart registration", report)
                self.assertNotIn(key, report)
                self.assertNotIn(target.name, report)
                self.assertFalse(state.exists())


class HarnessEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doctor = load_doctor()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ctx = base.Context(None, env={"CODEX_HOME": self._tmp.name}, prefix="P_DOCTOR_")

    def _evaluate(self, name, plugins, expected):
        adapter = next(a for a in registry.discover() if a.name == name)
        return self.doctor.evaluate_harness(adapter, self.ctx, "exe", plugins, expected)

    @staticmethod
    def _by_key(checks):
        return {check.key: check for check in checks}

    def test_healthy_install_matches_expected_version(self):
        checks = self._evaluate(
            "claude",
            [{
                "id": "p@polstools",
                "version": "1.5.14",
                "enabled": True,
                "root": "fixture-plugin-root",
                "scope": "user",
            }],
            "1.5.14",
        )
        found = self._by_key(checks)
        self.assertEqual("PASS", found["claude.install"].status)
        self.assertEqual("PASS", found["claude.version"].status)
        self.assertEqual("PASS", found["claude.obsolete"].status)
        self.assertEqual(0, self.doctor.exit_code(checks))

    def test_stale_install_is_flagged_with_guarded_cross_harness_repair(self):
        checks = self._evaluate(
            "codex",
            [{
                "id": "p@polstools",
                "version": "1.5.13",
                "enabled": True,
                "root": "fixture-plugin-root",
                "scope": "user",
            }],
            "1.5.14",
        )
        version = self._by_key(checks)["codex.version"]
        self.assertEqual("FAIL", version.status)
        self.assertIn("1.5.13", version.summary)
        self.assertIn("p-update", version.fix)
        self.assertEqual(1, self.doctor.exit_code(checks))

    def test_obsolete_polstools_ids_are_flagged(self):
        checks = self._evaluate(
            "claude",
            [
                {
                    "id": "p@polstools",
                    "version": "1.5.14",
                    "enabled": True,
                    "root": "fixture-plugin-root",
                    "scope": "user",
                },
                {
                    "id": "statusline@polstools",
                    "version": "0.1.0",
                    "enabled": True,
                    "root": "old-plugin-root",
                    "scope": "user",
                },
            ],
            "1.5.14",
        )
        obsolete = self._by_key(checks)["claude.obsolete"]
        self.assertEqual("FAIL", obsolete.status)
        self.assertIn("statusline@polstools", obsolete.summary)
        self.assertIn("claude plugin uninstall statusline@polstools", obsolete.fix)

    def test_missing_install_is_skipped_not_failed(self):
        checks = self._evaluate("codex", [], "1.5.14")
        found = self._by_key(checks)
        self.assertEqual("SKIP", found["codex.install"].status)
        self.assertEqual(0, self.doctor.exit_code(checks))


class SchemaAndPackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doctor = load_doctor()

    def test_normalizes_current_claude_and_codex_json_shapes(self):
        claude_plugins = claude.normalize_plugins([{
            "id": "p@polstools",
            "version": "1.5.14",
            "scope": "user",
            "enabled": True,
            "installPath": "fixture-claude-root",
        }])
        codex_plugins = codex.normalize_plugins({"installed": [{
            "pluginId": "p@polstools",
            "version": "1.5.14",
            "enabled": True,
            "source": {"source": "local", "path": "fixture-codex-root"},
        }]})
        self.assertEqual("fixture-claude-root", claude_plugins[0]["root"])
        self.assertNotIn("fixture-codex-root", codex_plugins[0]["root"])
        self.assertTrue(codex_plugins[0]["root"].endswith("1.5.14"))
        explicit = codex.normalize_plugins({"installed": [{
            "pluginId": "p@polstools", "version": "1.5.14", "installedPath": "fixture-explicit",
        }]})
        self.assertEqual("fixture-explicit", explicit[0]["root"])

    def test_local_marketplace_version_is_read_without_exposing_its_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".claude-plugin").mkdir()
            (root / ".claude-plugin" / "marketplace.json").write_text(
                json.dumps({"plugins": [{"name": "p", "version": "1.5.14"}]}),
                encoding="utf-8",
            )
            self.assertEqual("1.5.14", self.doctor.marketplace_version(root))

    def test_package_metadata_check_requires_synchronized_universal_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "p"
            (plugin / ".claude-plugin").mkdir(parents=True)
            (plugin / ".codex-plugin").mkdir()
            base = {"name": "p", "version": "1.8.0", "description": "fixture"}
            (plugin / ".claude-plugin" / "plugin.json").write_text(
                json.dumps(base), encoding="utf-8"
            )
            (plugin / ".codex-plugin" / "plugin.json").write_text(
                json.dumps(base), encoding="utf-8"
            )
            checks = self.doctor.package_metadata_checks(plugin)
            self.assertEqual(["PASS", "PASS"], [check.status for check in checks])
            drifted = dict(base, version="1.7.0")
            (plugin / ".codex-plugin" / "plugin.json").write_text(
                json.dumps(drifted), encoding="utf-8"
            )
            checks = self.doctor.package_metadata_checks(plugin)
            self.assertEqual("FAIL", checks[1].status)

    def test_error_dominates_fail_and_fail_dominates_skip(self):
        Check = self.doctor.Check
        self.assertEqual(2, self.doctor.exit_code([Check("a", "ERROR", "x")]))
        self.assertEqual(
            1,
            self.doctor.exit_code([
                Check("a", "SKIP", "x"), Check("b", "FAIL", "x")
            ]),
        )

    def test_native_skill_runs_doctor_through_python_launcher(self):
        skill = SKILL_PATH.read_text(encoding="utf-8")
        self.assertIn("name: doctor", skill)
        self.assertIn("<python> <plugin-root>/bin/p-doctor", skill)
        self.assertIn("exit code", skill)


class FakeHarnessDoctorTests(unittest.TestCase):
    """Run collect() against fake harness CLIs and a fake home."""

    def setUp(self):
        self.doctor = load_doctor()
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHarness(self._tmp.name)
        self.doctor.RUN = self.fake
        self.doctor.statusline_checks = lambda *a, **k: []
        self.doctor.activation_checks = lambda *a, **k: []
        self.doctor.python_checks = lambda *a, **k: []

    def tearDown(self):
        self._tmp.cleanup()

    def _collect(self, names, repo_root=None):
        with patched_env(self.fake.env("P_DOCTOR_", names)):
            _, checks = self.doctor.collect(repo_root)
        return {check.key: check for check in checks}, self.doctor.exit_code(checks)

    def _agy_imports_p(self, version):
        write_plugin(self.fake.home / ".gemini" / "config" / "plugins" / "p", version)
        self.fake.on("agy", ["plugin", "list"], (0, {"imports": [{
            "name": "p", "source": "antigravity",
            "importedAt": "2026-01-01T00:00:00Z", "components": ["skills"],
        }]}))

    def test_failing_agy_list_is_unavailable_not_uninstalled(self):
        self.fake.on("agy", ["plugin", "list"], (1, ""))
        found, code = self._collect(["agy"])
        self.assertEqual("ERROR", found["agy.query"].status)
        self.assertNotIn("agy.install", found)
        self.assertEqual(2, code)

    def test_no_harness_with_p_is_flagged_not_healthy(self):
        self.fake.on("agy", ["plugin", "list"], (0, "No imported plugins."))
        found, code = self._collect(["agy"])
        self.assertEqual("FAIL", found["install.any"].status)
        self.assertEqual(1, code)

    def test_no_harness_cli_at_all_is_flagged(self):
        found, code = self._collect([])
        self.assertEqual("FAIL", found["install.any"].status)
        self.assertEqual(1, code)

    def test_antigravity_install_is_healthy_without_hooks(self):
        version = self.doctor._manifest_version()
        self._agy_imports_p(version)
        found, code = self._collect(["agy"])
        self.assertEqual("PASS", found["agy.version"].status)
        self.assertFalse(any(".hook" in key for key in found))
        self.assertEqual(0, code)

    def test_antigravity_copy_without_a_manifest_is_not_a_version_match(self):
        self._agy_imports_p(self.doctor._manifest_version())
        (self.fake.home / ".gemini" / "config" / "plugins" / "p" / "plugin.json").unlink()
        found, code = self._collect(["agy"])
        self.assertEqual("FAIL", found["agy.version"].status)
        self.assertEqual(1, code)

    def test_same_version_with_different_files_is_flagged_against_a_checkout(self):
        version = self.doctor._manifest_version()
        self._agy_imports_p(version)
        repo = Path(self._tmp.name) / "checkout"
        (repo / ".claude-plugin").mkdir(parents=True)
        (repo / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "p", "version": version}]}), encoding="utf-8"
        )
        installed = self.fake.home / ".gemini" / "config" / "plugins" / "p"
        shutil.copytree(installed, repo / "plugins" / "p")
        found, code = self._collect(["agy"], repo_root=repo)
        self.assertEqual("PASS", found["agy.content"].status)
        (repo / "plugins" / "p" / "bin").mkdir(exist_ok=True)
        (repo / "plugins" / "p" / "bin" / "tool").write_text("changed", encoding="utf-8")
        found, code = self._collect(["agy"], repo_root=repo)
        self.assertEqual("PASS", found["agy.version"].status)
        self.assertEqual("FAIL", found["agy.content"].status)
        self.assertEqual(1, code)


class CodexInstalledRootTests(unittest.TestCase):
    """Codex's installed copy is its versioned cache directory, not the source."""

    CONTENT_CACHE = "cache content\n"
    CONTENT_SOURCE = "source content\n"

    def setUp(self):
        self.doctor = load_doctor()
        self._tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHarness(self._tmp.name)
        self.doctor.RUN = self.fake
        self.doctor.statusline_checks = lambda *a, **k: []
        self.doctor.activation_checks = lambda *a, **k: []
        self.doctor.python_checks = lambda *a, **k: []
        self.version = self.doctor._manifest_version()
        self.source = Path(self._tmp.name) / "source" / "p"
        self._tree(self.source, self.CONTENT_SOURCE)
        self.fake.codex_installs_p(self.version, self.source)
        self.cache = self.fake.codex_cache_dir(self.version)

    def tearDown(self):
        self._tmp.cleanup()

    def _tree(self, root, content):
        write_plugin(root, self.version, {"example.txt": content})

    def _collect(self, repo_root=None):
        with patched_env(self.fake.env("P_DOCTOR_", ["codex"])):
            _, checks = self.doctor.collect(repo_root)
        return {check.key: check for check in checks}

    def _repo(self):
        repo = Path(self._tmp.name) / "checkout"
        (repo / ".claude-plugin").mkdir(parents=True)
        (repo / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "p", "version": self.version}]}), encoding="utf-8"
        )
        shutil.copytree(self.source, repo / "plugins" / "p")
        return repo

    def test_cache_copy_that_differs_from_the_source_fails_the_content_check(self):
        self._tree(self.cache, self.CONTENT_CACHE)
        found = self._collect(self._repo())
        self.assertEqual("FAIL", found["codex.content"].status)
        self.assertIn("differ from the --repo-root checkout in 1 files", found["codex.content"].summary)

    def test_missing_cache_directory_is_an_explicit_non_pass(self):
        found = self._collect()
        self.assertEqual("FAIL", found["codex.content"].status)
        self.assertIn("missing or unreadable", found["codex.content"].summary)

    def test_identical_cache_copy_passes(self):
        self._tree(self.cache, self.CONTENT_SOURCE)
        found = self._collect(self._repo())
        self.assertEqual("PASS", found["codex.content"].status)

    def test_doctor_and_codex_adapter_resolve_the_same_root_for_a_listing_entry(self):
        with patched_env(self.fake.env("P_DOCTOR_", ["codex"])):
            adapter = codex.ADAPTER
            ctx = base.Context(self.fake, prefix="P_DOCTOR_")
            adapter_root = Path(adapter.copies(ctx, self.fake.cli("codex"))[0].root)
            listed_root = Path(adapter.plugins(ctx, self.fake.cli("codex"))[0]["root"])
        self.assertEqual(adapter_root, listed_root)
        self.assertEqual(self.cache, adapter_root)
        # The doctor reads exactly that directory: a copy there that matches the
        # checkout passes, and nothing else exists for it to have read.
        self._tree(self.cache, self.CONTENT_SOURCE)
        found = self._collect(self._repo())
        self.assertEqual("PASS", found["codex.content"].status)

    def test_codex_query_failure_scopes_command_and_fix_hint(self):
        scoped = ["plugin", "list", "--marketplace", "polstools", "--json"]
        self.fake.on("codex", ["plugin", "list", "--json"], (0, {"installed": []}))
        self.fake.on("codex", scoped, (1, ""))
        self.fake.calls.clear()
        found = self._collect()
        self.assertEqual("ERROR", found["codex.query"].status)
        self.assertIn("`codex plugin list --marketplace polstools --json`", found["codex.query"].fix)
        self.assertIn(("codex", *scoped), self.fake.calls)
        self.assertNotIn(("codex", "plugin", "list", "--json"), self.fake.calls)


class FourthHarnessTests(unittest.TestCase):
    """A harness added as one adapter module shows up in the doctor unchanged."""

    ADAPTER_BODY = """
import json
from pathlib import Path

from p_harness import common
from p_harness.base import Check, HarnessAdapter


class Fourth(HarnessAdapter):
    name = "zed"
    label = "Zed Editor"
    list_command = "plugin list --everything"

    def locate(self, ctx):
        return common.find_executable(self.name, ctx.prefix, ())

    def plugins(self, ctx, exe):
        state = json.loads(Path(exe).read_text(encoding="utf-8"))
        return [{"id": "p@polstools", "version": state["version"], "enabled": True,
                 "root": state["root"], "scope": "user"}]

    def doctor_checks(self, ctx, exe, plugins):
        return [Check("zed.own", "PASS", "Zed has its own check")]


ADAPTER = Fourth()
"""

    def setUp(self):
        self.doctor = load_doctor()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fake = FakeHarness(self.root / "fake")
        self.doctor.RUN = self.fake
        self.doctor.statusline_checks = lambda *a, **k: []
        self.doctor.activation_checks = lambda *a, **k: []
        self.doctor.python_checks = lambda *a, **k: []
        self.version = self.doctor._manifest_version()
        package = "fourth_adapters_fixture"
        self.package_dir = self.root / "pkg" / package
        self.package_dir.mkdir(parents=True)
        (self.package_dir / "__init__.py").write_text("", encoding="utf-8")
        (self.package_dir / "zed.py").write_text(self.ADAPTER_BODY, encoding="utf-8")
        sys.path.insert(0, str(self.root / "pkg"))
        self.addCleanup(sys.path.remove, str(self.root / "pkg"))
        self.addCleanup(lambda: [sys.modules.pop(k) for k in list(sys.modules)
                                 if k == package or k.startswith(package + ".")])
        real = registry.discover
        self.doctor.DISCOVER = lambda: real() + real(package)
        self.plugin = write_plugin(self.root / "zed-copy", self.version, {"bin/tool": "a"})
        self.fake.on("agy", ["plugin", "list"], (0, "No imported plugins."))

    def _repo(self, content):
        repo = self.root / "checkout"
        (repo / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (repo / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "p", "version": self.version}]}), encoding="utf-8")
        write_plugin(repo / "plugins" / "p", self.version, {"bin/tool": content})
        return repo

    def _collect(self, version, repo_root=None, others=("agy",)):
        exe = self.root / "zed-cli"
        exe.write_text(json.dumps({"version": version, "root": str(self.plugin)}), encoding="utf-8")
        env = self.fake.env("P_DOCTOR_", list(others))
        env["P_DOCTOR_ZED"] = str(exe)
        with patched_env(env):
            _, checks = self.doctor.collect(repo_root)
        return {check.key: check for check in checks}, checks

    def test_fourth_adapter_appears_in_every_generic_check_and_after_the_others(self):
        found, checks = self._collect(self.version, self._repo("a"))
        self.assertEqual("PASS", found["zed.install"].status)
        self.assertEqual("PASS", found["zed.version"].status)
        self.assertIn("Zed Editor", found["zed.version"].summary)
        self.assertEqual("PASS", found["zed.content"].status)
        self.assertEqual("PASS", found["zed.own"].status)
        self.assertEqual("PASS", found["cross_harness.version"].status)
        keys = [c.key for c in checks]
        self.assertLess(keys.index("claude.cli"), keys.index("zed.install"))
        self.assertLess(keys.index("agy.install"), keys.index("zed.install"))

    def test_fourth_adapter_content_drift_and_version_disagreement_are_flagged(self):
        found, _ = self._collect(self.version, self._repo("changed"))
        self.assertEqual("FAIL", found["zed.content"].status)
        found, _ = self._collect("0.0.1")
        self.assertEqual("FAIL", found["zed.version"].status)

    def test_cross_harness_version_check_covers_the_fourth_adapter(self):
        write_plugin(
            self.fake.home / ".gemini" / "config" / "plugins" / "p", self.version)
        self.fake.on("agy", ["plugin", "list"], (0, {"imports": [{
            "name": "p", "source": "antigravity", "components": ["skills"]}]}))
        found, _ = self._collect("0.0.1")
        self.assertEqual("FAIL", found["cross_harness.version"].status)
        found, _ = self._collect(self.version)
        self.assertEqual("PASS", found["cross_harness.version"].status)

    def test_query_failure_names_the_adapters_list_command(self):
        exe = self.root / "zed-cli"
        exe.write_text("not json", encoding="utf-8")
        env = self.fake.env("P_DOCTOR_", [])
        env["P_DOCTOR_ZED"] = str(exe)
        with patched_env(env):
            _, checks = self.doctor.collect()
        found = {c.key: c for c in checks}
        self.assertEqual("ERROR", found["zed.query"].status)
        self.assertIn("`zed plugin list --everything`", found["zed.query"].fix)


class ContentAndConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doctor = load_doctor()

    def test_copies_claiming_one_version_must_have_identical_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_plugin(Path(tmp) / "first", "2.0.0", {"bin/tool": "a"})
            second = write_plugin(Path(tmp) / "second", "2.0.0", {"bin/tool": "a"})
            (second / ".in_use").mkdir()
            (second / ".in_use" / "4242").write_text("", encoding="utf-8")
            roots = {"claude": ("2.0.0", first), "codex": ("2.0.0", second)}
            checks = self.doctor.content_checks(roots)
            self.assertEqual(["PASS"], [check.status for check in checks])
            (second / "bin" / "tool").write_text("b", encoding="utf-8")
            checks = self.doctor.content_checks(roots)
            self.assertEqual(["FAIL"], [check.status for check in checks])
            self.assertIn("bin/tool", checks[0].summary)

    def test_a_single_copy_without_a_checkout_is_not_claimed_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            only = write_plugin(Path(tmp) / "only", "2.0.0")
            checks = self.doctor.content_checks({"claude": ("2.0.0", only)})
        self.assertEqual(["SKIP"], [check.status for check in checks])

    def test_codex_config_single_quoted_table_keys_are_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                "[hooks.state.'statusline@polstools:hooks/hooks.json:stop:0:0']\n"
                "enabled = true\n",
                encoding="utf-8",
            )
            self.assertEqual({"statusline@polstools"}, codex.codex_config_ids(config))

    def test_codex_config_state_for_an_obsolete_plugin_id_is_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                '[plugins."p@polstools"]\nenabled = true\n\n'
                '[hooks.state."p@polstools:hooks/hooks.json:session_start:0:0"]\n'
                'enabled = true\n',
                encoding="utf-8",
            )
            self.assertEqual(
                ["PASS"], [c.status for c in codex.codex_config_checks(config)]
            )
            with config.open("a", encoding="utf-8") as handle:
                handle.write(
                    '\n[hooks.state."statusline@polstools:hooks/hooks.json:session_start:0:0"]\n'
                    'enabled = true\n'
                )
            checks = codex.codex_config_checks(config)
        self.assertEqual(["FAIL"], [check.status for check in checks])
        self.assertIn("statusline@polstools", checks[0].summary)

    def test_activation_policy_runs_validate_from_the_plugin_root(self):
        seen = []

        class Result:
            def __init__(self, code):
                self.returncode = code

        for code, status in ((0, "PASS"), (2, "FAIL")):
            with self.subTest(code=code):
                checks = self.doctor.activation_checks(
                    Path("fixture-root"),
                    runner=lambda argv, **k: seen.append(argv) or Result(code),
                )
                self.assertEqual([status], [check.status for check in checks])
        self.assertEqual("validate", seen[0][-1])
        self.assertEqual(Path("fixture-root") / "bin" / "skill-profile-ctl", Path(seen[0][-2]))

    def test_statusline_check_exit_codes_map_to_check_status(self):
        class Result:
            def __init__(self, code):
                self.returncode = code

        for code, status in ((0, "PASS"), (1, "FAIL"), (2, "ERROR")):
            with self.subTest(code=code):
                checks = self.doctor.statusline_checks(runner=lambda *a, **k: Result(code))
                self.assertEqual([status], [check.status for check in checks])

    def test_statusline_check_passes_after_a_full_restore(self):
        ctl = str(PLUGIN_ROOT / "bin" / "statusline-ctl")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "userdir").mkdir()
            env = {
                **home_vars(str(root / "userdir")),
                "STATUSLINE_CLAUDE_SETTINGS": str(root / "claude-settings.json"),
                "STATUSLINE_CODEX_CONFIG": str(root / "codex-config.toml"),
                "STATUSLINE_STATE_DIR": str(root / "state"),
                "STATUSLINE_INSTALL_DIR": str(root / "install"),
                "STATUSLINE_CCSTATUSLINE_CONFIG": str(root / "ccstatusline.json"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            (root / "claude-settings.json").write_text("{}\n", "utf-8")
            (root / "codex-config.toml").write_text("[tui]\n", "utf-8")
            with patched_env(env):
                for command in ("apply", "restore"):
                    done = subprocess.run(
                        [sys.executable, "-B", ctl, command],
                        text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                checks = self.doctor.statusline_checks()
        self.assertEqual(["PASS"], [check.status for check in checks])

    def test_python_adequacy_follows_each_copys_launcher_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots = {}
            for harness, code in (("claude", 0), ("codex", 2)):
                root = write_plugin(Path(tmp) / harness, "2.0.0", {
                    "bin/python-launcher": "#!/bin/sh\nexit %d\n" % code,
                })
                roots[harness] = ("2.0.0", root)
            checks = self.doctor.python_checks(roots)
        found = {check.key: check.status for check in checks}
        self.assertEqual({"claude.python": "PASS", "codex.python": "FAIL"}, found)

    def test_content_drift_fix_hints_do_not_prescribe_manual_version_bumps(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_plugin(Path(tmp) / "first", "2.0.0", {"bin/tool": "a"})
            second = write_plugin(Path(tmp) / "second", "2.0.0", {"bin/tool": "b"})
            repo = Path(tmp) / "repo"
            write_plugin(repo / "plugins" / "p", "2.0.0", {"bin/tool": "c"})
            cross = self.doctor.content_checks({"claude": ("2.0.0", first), "codex": ("2.0.0", second)})
            checkout = self.doctor.content_checks({"claude": ("2.0.0", first)}, repo_root=repo)
            for check in cross + checkout:
                self.assertEqual("FAIL", check.status)
                self.assertNotIn("Bump the", check.fix)
                self.assertIn("p-update", check.fix)

    def test_gitattributes_enforces_lf_for_python_sources(self):
        attrs = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.py text eol=lf", attrs)
        self.assertIn("plugins/*/bin/* text eol=lf", attrs)


class DoctorErrorScopingTests(unittest.TestCase):
    def setUp(self):
        self.doctor = load_doctor()

    def test_locate_oserror_records_cli_error_without_aborting_other_harnesses(self):
        class BrokenLocate(base.HarnessAdapter):
            name = "broken"
            label = "Broken"
            doctor_order = 5

            def locate(self, ctx):
                raise PermissionError("access denied")

        class AbsentHarness(base.HarnessAdapter):
            name = "other"
            label = "Other"
            doctor_order = 10

            def locate(self, ctx):
                return None

        self.doctor.DISCOVER = lambda: [BrokenLocate(), AbsentHarness()]
        self.doctor.statusline_checks = lambda *a, **k: []
        self.doctor.activation_checks = lambda *a, **k: []
        _, checks = self.doctor.collect()
        found = {check.key: check for check in checks}
        self.assertEqual("ERROR", found["broken.cli"].status)
        self.assertEqual("SKIP", found["other.cli"].status)
        self.assertEqual(2, self.doctor.exit_code(checks))

    def test_unreadable_installed_root_is_reported_as_missing_or_unreadable(self):
        class LockedRootAdapter(base.HarnessAdapter):
            name = "locked"
            label = "Locked"
            doctor_order = 5

            def locate(self, ctx):
                return "locked-exe"

            def plugins(self, ctx, exe):
                return [{
                    "id": "p@polstools",
                    "version": self_version,
                    "enabled": True,
                    "root": "unreadable-root",
                    "scope": "user",
                }]

            def expected_version(self, ctx, exe):
                return self_version

        self_version = self.doctor._manifest_version()
        self.doctor.DISCOVER = lambda: [LockedRootAdapter()]
        self.doctor.statusline_checks = lambda *a, **k: []
        self.doctor.activation_checks = lambda *a, **k: []
        self.doctor.python_checks = lambda *a, **k: []
        real_is_dir = Path.is_dir

        def guarded_is_dir(self_path):
            if str(self_path) == "unreadable-root":
                raise PermissionError("access denied")
            return real_is_dir(self_path)

        with mock.patch.object(Path, "is_dir", guarded_is_dir):
            _, checks = self.doctor.collect()
        found = {check.key: check for check in checks}
        self.assertEqual("FAIL", found["locked.content"].status)
        self.assertIn("missing or unreadable", found["locked.content"].summary)

    def test_main_only_blames_manifest_when_manifest_read_fails(self):
        err = io.StringIO()
        with mock.patch.object(self.doctor, "_manifest_version", side_effect=OSError("bad")), \
                mock.patch.object(sys, "stderr", err):
            code = self.doctor.main([])
        self.assertEqual(2, code)
        self.assertIn("package manifest cannot be read", err.getvalue())

        err = io.StringIO()
        with mock.patch.object(self.doctor, "DISCOVER", side_effect=PermissionError("elsewhere")), \
                mock.patch.object(sys, "stderr", err):
            code = self.doctor.main([])
        self.assertEqual(2, code)
        self.assertNotIn("package manifest cannot be read", err.getvalue())
        self.assertIn("diagnostic failed unexpectedly", err.getvalue())


if __name__ == "__main__":
    unittest.main()
