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

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))

from fake_harness import FakeHarness, garbled_cli, patched_env  # noqa: E402
from p_harness import base, common, registry  # noqa: E402
from p_harness.adapters import codex  # noqa: E402

ADAPTER = codex.ADAPTER
PLUGIN_ID = "p@polstools"
SCOPED_LIST = ["plugin", "list", "--marketplace", "polstools", "--json"]


def load_doctor():
    loader = importlib.machinery.SourceFileLoader("p_doctor_for_codex_adapter", str(PLUGIN_ROOT / "bin" / "p-doctor"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake = FakeHarness(self.root)
        self.addCleanup(self._tmp.cleanup)
        self.env = self.fake.env("P_UPDATE_", ["codex"])
        self.exe = self.fake.cli("codex")
        self.market = self.root / "owned" / "marketplace"
        self.plugin_dir = self.root / "owned" / "snapshot" / "plugins" / "p"
        self.source = base.Source(
            self.plugin_dir.parents[1], self.plugin_dir, self.market, "2.0.0", "a" * 40
        )
        self.codex_home = Path(self.env["CODEX_HOME"])
        self.cache = self.codex_home / "plugins" / "cache" / "polstools" / "p"
        self.backup = self.codex_home / "p-update" / "cache-snapshots"
        self.marker = self.codex_home / "p-update" / "codex-readd-pending"

    def ctx(self, dry_run=False, runner=None):
        self.out = io.StringIO()
        return base.Context(runner or self.fake, dry_run=dry_run, env=self.env, out=self.out)

    def make_cache(self, *versions):
        for version in versions:
            package = self.cache / version
            package.mkdir(parents=True, exist_ok=True)
            (package / "marker.txt").write_text(version, encoding="utf-8")

    def installed(self, version="1.8.0"):
        self.fake.codex_installs_p(version, self.root / "origin")

    def marketplace(self, rows):
        self.fake.on("codex", ["plugin", "marketplace", "list", "--json"], (0, {"marketplaces": rows}))

    def codex_calls(self):
        return [call[1:] for call in self.fake.calls]

    def reinstall_effects(self, new_version="2.0.0"):
        def removed():
            shutil.rmtree(self.cache, ignore_errors=True)
            return 0, ""

        def added():
            current = self.cache / new_version
            current.mkdir(parents=True)
            (current / "marker.txt").write_text("new", encoding="utf-8")
            return 0, ""

        self.fake.on("codex", ["plugin", "remove", PLUGIN_ID], removed)
        self.fake.on("codex", ["plugin", "add", PLUGIN_ID], added)


class ContractTests(Base):
    def test_names_and_discovery(self):
        self.assertEqual("codex", ADAPTER.name)
        self.assertEqual("Codex", ADAPTER.label)
        self.assertIsInstance(ADAPTER, base.HarnessAdapter)
        self.assertIn(ADAPTER, registry.discover())

    def test_no_shebang_and_stdlib_syntax_only(self):
        text = (PLUGIN_ROOT / "lib" / "p_harness" / "adapters" / "codex.py").read_text(encoding="utf-8")
        self.assertFalse(text.startswith("#!"))


class LocateTests(Base):
    def test_present_through_the_override(self):
        with patched_env(self.env):
            self.assertEqual(self.exe, ADAPTER.locate(self.ctx()))

    def test_absent_when_the_override_names_nothing(self):
        env = self.fake.env("P_UPDATE_", [])
        with patched_env(env):
            self.assertIsNone(ADAPTER.locate(self.ctx()))

    def test_windows_fallback_candidate_is_the_doctors(self):
        local = self.root / "local"
        expected = local / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
        self.assertEqual([expected], [Path(p) for p in codex.windows_candidates({"LOCALAPPDATA": str(local)})])

    @unittest.skipUnless(os.name == "nt", "the fallback applies on Windows")
    def test_standalone_junction_on_path_and_as_fallback(self):
        import ctypes
        from external_state import fixed_external

        local = self.root / "local-application-data"
        candidate, = codex.windows_candidates({"LOCALAPPDATA": str(local)})
        candidate.parent.parent.mkdir(parents=True)
        release = self.root / ".codex/packages/standalone/releases/0.1.0-win"
        binary = release / "bin/codex.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"MZ")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", candidate.parent, binary.parent],
                       check=True, capture_output=True)
        short = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(local), short, len(short))
        self.assertTrue(0 < size < len(short))
        short_bin = Path(short.value) / candidate.parent.relative_to(local)
        for repository in (False, True):
            if repository:
                subprocess.run(["git", "init", "-q", str(release)], check=True)
            for appdata, path in ((local, self.root), (local, candidate.parent),
                                  (local, short_bin), (short.value, candidate.parent)):
                values = {"LOCALAPPDATA": str(appdata), "PATH": str(path), "P_UPDATE_CODEX": ""}
                with self.subTest(repository=repository, appdata=appdata, path=path), patched_env(values):
                    ctx = self.ctx()
                    ctx.env = dict(values, CODEX_HOME=str(self.root / ".codex"))
                    found = ADAPTER.locate(ctx)
                    if repository:
                        self.assertIsNone(found)
                    else:
                        self.assertEqual(str(binary.resolve()), found)
                        self.assertEqual(binary.resolve(), fixed_external(found))

    @unittest.skipUnless(os.name == "nt", "Windows standalone installer junction")
    def test_fallback_rejects_untrusted_target_and_repository_prefix(self):
        local = self.root / "local"
        values = {"LOCALAPPDATA": str(local), "CODEX_HOME": str(self.codex_home),
                  "PATH": str(self.root), "P_UPDATE_CODEX": ""}
        candidate, = codex.windows_candidates(values)
        candidate.parent.parent.mkdir(parents=True)
        release = self.codex_home / "packages/standalone/releases/test/bin"
        for target in (self.root / "downloads", release):
            with self.subTest(target=target):
                target.mkdir(parents=True)
                (target / "codex.exe").write_bytes(b"MZ")
                if target == release:
                    subprocess.run(["git", "init", "-q", str(candidate.parent.parent)], check=True)
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", candidate.parent, target],
                               check=True, capture_output=True)
                try:
                    with patched_env(values):
                        ctx = self.ctx()
                        ctx.env = values
                        self.assertIsNone(ADAPTER.locate(ctx))
                finally:
                    candidate.parent.rmdir()

    @unittest.skipUnless(os.name == "nt", "the fallback applies on Windows")
    def test_windows_fallback_candidate_is_found(self):
        local = self.root / "local"
        found = local / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
        found.parent.mkdir(parents=True)
        found.touch()
        empty = self.root / "emptypath"
        empty.mkdir()
        values = {"LOCALAPPDATA": str(local), "PATH": str(empty)}
        saved = os.environ.pop("P_UPDATE_CODEX", None)
        try:
            with patched_env(values):
                ctx = self.ctx()
                ctx.env = values
                self.assertEqual(str(found.resolve()), ADAPTER.locate(ctx))
        finally:
            if saved is not None:
                os.environ["P_UPDATE_CODEX"] = saved


class CopiesTests(Base):
    def test_one_copy_with_version_and_cache_root(self):
        self.installed("1.8.0")
        copies = ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual([base.Copy("1.8.0", str(self.cache / "1.8.0"), None)],
                         [base.Copy(c.version, str(c.root), c.scope) for c in copies])

    def test_explicit_installed_path_wins(self):
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": [{
            "pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0",
            "installedPath": str(self.root / "elsewhere")}]}))
        self.assertEqual(str(self.root / "elsewhere"), str(ADAPTER.copies(self.ctx(), self.exe)[0].root))

    def test_no_p_is_an_empty_list(self):
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": [
            {"pluginId": "other@polstools", "version": "1.0.0"}]}))
        self.assertEqual([], ADAPTER.copies(self.ctx(), self.exe))

    def test_nonzero_exit_is_an_adapter_error(self):
        self.fake.on("codex", SCOPED_LIST, (1, ""))
        with self.assertRaises(base.AdapterError):
            ADAPTER.copies(self.ctx(), self.exe)

    def test_invalid_json_is_an_adapter_error(self):
        self.fake.on("codex", SCOPED_LIST, (0, "not json"))
        with self.assertRaisesRegex(base.AdapterError, "JSON"):
            ADAPTER.copies(self.ctx(), self.exe)

    def test_a_leading_non_json_line_is_an_adapter_error(self):
        self.fake.on("codex", SCOPED_LIST,
                     (0, "warning: something\n" + json.dumps({"installed": []})))
        with self.assertRaises(base.AdapterError):
            ADAPTER.copies(self.ctx(), self.exe)

    def test_non_utf8_output_is_an_adapter_error(self):
        runner = common.run_utf8
        ctx = base.Context(runner, env=self.env, out=io.StringIO())
        with self.assertRaisesRegex(base.AdapterError, "UTF-8"):
            ADAPTER.copies(ctx, garbled_cli(self.root))

    def test_unexpected_shapes_are_adapter_errors(self):
        for payload in ([], {"installed": "x"}, {"other": []}):
            self.fake.on("codex", SCOPED_LIST, (0, payload))
            with self.assertRaisesRegex(base.AdapterError, "unsupported shape"):
                ADAPTER.copies(self.ctx(), self.exe)

    def test_two_installations_are_an_adapter_error(self):
        item = {"pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0"}
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": [item, dict(item)]}))
        with self.assertRaisesRegex(base.AdapterError, "2 p installations"):
            ADAPTER.copies(self.ctx(), self.exe)

    def test_cache_root_equals_the_listing_rule(self):
        item = codex.normalize_plugins({"installed": [{
            "pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0",
            "marketplaceName": "polstools", "enabled": True,
            "source": {"path": str(self.root / "origin"), "source": "local"},
        }]}, self.env)[0]
        self.assertEqual(Path(item["root"]), codex.cache_root(self.env) / "1.8.0")
        self.assertEqual(self.cache, codex.cache_root(self.env))

    def test_plugins_lists_every_plugin_in_the_doctors_shape(self):
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": [
            {"pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0", "enabled": True},
            {"id": "old@polstools", "version": "0.1", "enabled": False, "installedPath": "x"},
            "not an entry",
        ]}))
        found = ADAPTER.plugins(self.ctx(), self.exe)
        self.assertEqual(
            [("p@polstools", "1.8.0", True, str(self.cache / "1.8.0"), "user"),
             ("old@polstools", "0.1", False, "x", "user")],
            [(i["id"], i["version"], i["enabled"], i["root"], i["scope"]) for i in found])

    def test_plugins_and_copies_agree_for_p(self):
        self.installed("1.8.0")
        (listed,) = [i for i in ADAPTER.plugins(self.ctx(), self.exe) if i["id"] == PLUGIN_ID]
        (copy,) = ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual((copy.version, str(copy.root)), (listed["version"], listed["root"]))

    def test_plugins_failures_are_adapter_errors(self):
        for result in ((1, ""), (0, "not json"), (0, {"installed": "x"}), (0, [])):
            self.fake.on("codex", SCOPED_LIST, result)
            with self.assertRaises(base.AdapterError):
                ADAPTER.plugins(self.ctx(), self.exe)

    def test_list_command_and_queries_scope_to_polstools_marketplace(self):
        self.assertEqual("plugin list --marketplace polstools --json", ADAPTER.list_command)
        # An unscoped-only handler must NOT satisfy copies() or plugins().
        self.fake.on("codex", ["plugin", "list", "--json"], (0, {"installed": [{
            "pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0", "enabled": True,
        }]}))
        with self.assertRaises(base.AdapterError):
            ADAPTER.copies(self.ctx(), self.exe)
        with self.assertRaises(base.AdapterError):
            ADAPTER.plugins(self.ctx(), self.exe)
        self.assertNotIn(("plugin", "list", "--json"), self.codex_calls())

        self.fake.calls.clear()
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": [{
            "pluginId": PLUGIN_ID, "name": "p", "version": "1.8.0", "enabled": True,
        }]}))
        self.assertEqual("1.8.0", ADAPTER.copies(self.ctx(), self.exe)[0].version)
        self.assertEqual(PLUGIN_ID, ADAPTER.plugins(self.ctx(), self.exe)[0]["id"])
        self.assertEqual([tuple(SCOPED_LIST), tuple(SCOPED_LIST)], self.codex_calls())
        self.assertNotIn(("plugin", "list", "--json"), self.codex_calls())

    def test_timeout_and_failure_errors_name_the_scoped_list_command(self):
        def timeout_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", codex.QUERY_TIMEOUT))

        expected = "codex plugin list --marketplace polstools --json"
        for call in (ADAPTER.copies, ADAPTER.plugins):
            with self.assertRaisesRegex(base.AdapterError, expected + " did not finish within"):
                call(self.ctx(runner=timeout_runner), self.exe)
        self.fake.on("codex", SCOPED_LIST, (1, ""))
        for call in (ADAPTER.copies, ADAPTER.plugins):
            with self.assertRaisesRegex(base.AdapterError, expected + " exited 1"):
                call(self.ctx(), self.exe)

    def test_expected_version_reads_a_local_marketplace_only(self):
        market = self.root / "market"
        (market / ".claude-plugin").mkdir(parents=True)
        (market / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "p", "version": "3.1.4"}]}), encoding="utf-8")
        local = {"name": "polstools", "root": str(market),
                 "marketplaceSource": {"sourceType": "local"}}
        self.marketplace([local])
        self.assertEqual("3.1.4", ADAPTER.expected_version(self.ctx(), self.exe))
        self.marketplace([{"name": "polstools", "root": str(market)}])
        self.assertIsNone(ADAPTER.expected_version(self.ctx(), self.exe))
        self.fake.on("codex", ["plugin", "marketplace", "list", "--json"], (0, []))
        with self.assertRaises(base.AdapterError):
            ADAPTER.expected_version(self.ctx(), self.exe)

    def test_codex_home_falls_back_to_the_process_environment(self):
        with patched_env({"CODEX_HOME": str(self.root / "from-process")}):
            self.assertEqual(self.root / "from-process" / "plugins" / "cache" / "polstools" / "p",
                             codex.cache_root({}))
            self.assertEqual(self.cache, codex.cache_root(self.env))


class InstallSequenceTests(Base):
    def setUp(self):
        super().setUp()
        self.installed("1.8.0")
        self.make_cache("1.7.0", "1.8.0")
        self.reinstall_effects()

    def run_install(self, **kwargs):
        ctx = self.ctx(**kwargs)
        copies = ADAPTER.copies(ctx, self.exe)
        self.fake.calls.clear()
        ADAPTER.install(ctx, self.exe, self.source, copies)

    def test_marketplace_already_at_the_owned_root_is_not_repointed(self):
        self.marketplace([{"name": "polstools", "root": str(self.market)}])
        self.run_install()
        self.assertEqual(
            [("plugin", "marketplace", "list", "--json"),
             ("plugin", "remove", PLUGIN_ID),
             ("plugin", "add", PLUGIN_ID)],
            self.codex_calls())
        self.assertFalse(self.marker.exists())

    def test_marketplace_registered_elsewhere_is_removed_and_added_at_the_owned_root(self):
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        self.run_install()
        self.assertEqual(
            [("plugin", "marketplace", "list", "--json"),
             ("plugin", "remove", PLUGIN_ID),
             ("plugin", "marketplace", "remove", "polstools"),
             ("plugin", "marketplace", "add", str(self.market)),
             ("plugin", "add", PLUGIN_ID)],
            self.codex_calls())

    def test_marketplace_not_registered_is_only_added(self):
        self.marketplace([{"name": "other", "root": str(self.root / "x")}])
        self.run_install()
        self.assertEqual(
            [("plugin", "marketplace", "list", "--json"),
             ("plugin", "remove", PLUGIN_ID),
             ("plugin", "marketplace", "add", str(self.market)),
             ("plugin", "add", PLUGIN_ID)],
            self.codex_calls())

    def test_there_is_no_marketplace_upgrade_call(self):
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        self.run_install()
        self.assertFalse(any("upgrade" in call for call in self.codex_calls()))

    def test_unexpected_marketplace_list_shape_fails_before_anything_is_removed(self):
        self.fake.on("codex", ["plugin", "marketplace", "list", "--json"], (0, {"x": 1}))
        with self.assertRaises(base.AdapterError):
            self.run_install()
        self.assertNotIn(("plugin", "remove", PLUGIN_ID), self.codex_calls())
        self.assertFalse(self.marker.exists())

    def test_prior_snapshots_survive_and_the_new_version_is_not_overwritten(self):
        self.marketplace([{"name": "polstools", "root": str(self.market)}])
        self.run_install()
        self.assertTrue((self.cache / "1.7.0" / "marker.txt").is_file())
        self.assertEqual("1.8.0", (self.cache / "1.8.0" / "marker.txt").read_text("utf-8"))
        self.assertEqual("new", (self.cache / "2.0.0" / "marker.txt").read_text("utf-8"))

    def test_dry_run_runs_no_changing_command_and_writes_nothing(self):
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        before = sorted(str(p) for p in self.codex_home.rglob("*"))
        self.run_install(dry_run=True)
        self.assertEqual([("plugin", "marketplace", "list", "--json")], self.codex_calls())
        lines = self.out.getvalue().splitlines()
        self.assertEqual(4, len(lines), lines)
        self.assertTrue(all(line.startswith("PLAN codex ") for line in lines))
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.backup.exists())
        self.assertEqual(before, sorted(str(p) for p in self.codex_home.rglob("*")))

    def test_dry_run_printed_plan_names_no_local_directory(self):
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        self.run_install(dry_run=True)
        self.assertNotIn(str(self.root), self.out.getvalue())

    def test_changing_commands_are_all_marked_as_mutating(self):
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        ctx = self.ctx(dry_run=True)
        copies = ADAPTER.copies(ctx, self.exe)
        ADAPTER.install(ctx, self.exe, self.source, copies)
        self.assertEqual(
            [["plugin", "remove", PLUGIN_ID],
             ["plugin", "marketplace", "remove", "polstools"],
             ["plugin", "marketplace", "add", str(self.market)],
             ["plugin", "add", PLUGIN_ID]],
            [argv[1:] for argv in ctx.plan])


class CachePreservationTests(Base):
    def _cache(self, root):
        cache = root / "cache" / "polstools" / "p"
        for version in ("1.7.0", "1.8.0"):
            package = cache / version
            package.mkdir(parents=True)
            (package / "marker.txt").write_text(version, encoding="utf-8")
        return cache

    def test_preservation_restores_removed_versions_without_overwriting_new_version(self):
        cache = self._cache(self.root)
        backup = self.root / "durable-backup"
        with codex.preserve_cache_versions(cache, backup):
            shutil.rmtree(cache)
            current = cache / "1.9.0"
            current.mkdir(parents=True)
            (current / "marker.txt").write_text("new", encoding="utf-8")
        self.assertEqual("1.7.0", (cache / "1.7.0" / "marker.txt").read_text("utf-8"))
        self.assertEqual("1.8.0", (cache / "1.8.0" / "marker.txt").read_text("utf-8"))
        self.assertEqual("new", (cache / "1.9.0" / "marker.txt").read_text("utf-8"))

    def test_preservation_restores_versions_when_reinstall_fails(self):
        cache = self._cache(self.root)
        with self.assertRaisesRegex(RuntimeError, "add failed"):
            with codex.preserve_cache_versions(cache, self.root / "durable-backup"):
                shutil.rmtree(cache)
                raise RuntimeError("add failed")
        self.assertTrue((cache / "1.7.0" / "marker.txt").is_file())
        self.assertTrue((cache / "1.8.0" / "marker.txt").is_file())

    def test_reconcile_restores_snapshot_left_by_an_interrupted_run(self):
        cache = self.root / "cache" / "polstools" / "p"
        backup = self.root / "durable-backup"
        snapshot = backup / "1.8.0"
        snapshot.mkdir(parents=True)
        (snapshot / "marker.txt").write_text("preserved", encoding="utf-8")
        restored = codex.reconcile_cache_versions(cache, backup)
        self.assertEqual(["1.8.0"], restored)
        self.assertEqual("preserved", (cache / "1.8.0" / "marker.txt").read_text("utf-8"))

    def test_reinstall_refuses_to_remove_without_installed_snapshot(self):
        self.installed("1.8.0")
        ctx = self.ctx()
        copies = ADAPTER.copies(ctx, self.exe)
        self.fake.calls.clear()
        with self.assertRaisesRegex(base.AdapterError, "snapshot"):
            ADAPTER.install(ctx, self.exe, self.source, copies)
        self.assertEqual([], self.fake.calls)
        self.assertFalse(self.marker.exists())

    def test_reinstall_refuses_when_the_installed_version_is_unknown(self):
        self.make_cache("1.8.0")
        ctx = self.ctx()
        with self.assertRaisesRegex(base.AdapterError, "version"):
            ADAPTER.install(ctx, self.exe, self.source, [base.Copy("", "", None)])
        self.assertEqual([], self.fake.calls)

    def test_native_region_is_read_from_the_config_under_codex_home(self):
        self.codex_home.mkdir(parents=True, exist_ok=True)
        env = {"CODEX_HOME": str(self.codex_home)}
        (self.codex_home / "config.toml").write_text(codex.NATIVE_REGION_BEGIN + "\n", encoding="utf-8")
        self.assertTrue(codex.native_region_present(env))
        self.assertFalse(codex.native_region_present({"CODEX_HOME": str(self.root / "other")}))

    def test_reinstall_restores_active_snapshot_and_uses_supported_order(self):
        self.installed("1.8.0")
        self.make_cache("1.7.0", "1.8.0")
        self.reinstall_effects("1.9.0")
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        ctx = self.ctx()
        copies = ADAPTER.copies(ctx, self.exe)
        self.fake.calls.clear()
        ADAPTER.install(ctx, self.exe, self.source, copies)
        mutating = [c for c in self.codex_calls() if c != ("plugin", "marketplace", "list", "--json")]
        self.assertEqual(
            [("plugin", "remove", PLUGIN_ID),
             ("plugin", "marketplace", "remove", "polstools"),
             ("plugin", "marketplace", "add", str(self.market)),
             ("plugin", "add", PLUGIN_ID)],
            mutating)
        self.assertTrue((self.cache / "1.8.0" / "marker.txt").is_file())
        self.assertEqual("new", (self.cache / "1.9.0" / "marker.txt").read_text("utf-8"))


class SnapshotSafetyTests(Base):
    def test_interrupted_backup_copy_is_never_taken_for_a_complete_snapshot(self):
        cache = self.root / "cache"
        backup = self.root / "backup"
        installed = cache / "1.8.0"
        installed.mkdir(parents=True)
        for name in ("a", "b", "c"):
            (installed / name).write_text(name, encoding="utf-8")
        real_copytree = shutil.copytree

        def interrupted(source, target, **kwargs):
            Path(target).mkdir(parents=True)
            shutil.copy2(Path(source) / "a", Path(target) / "a")
            raise OSError("interrupted")

        shutil.copytree = interrupted
        try:
            with self.assertRaises(OSError):
                with codex.preserve_cache_versions(cache, backup):
                    pass
        finally:
            shutil.copytree = real_copytree
        self.assertFalse((backup / "1.8.0").exists())
        with codex.preserve_cache_versions(cache, backup):
            shutil.rmtree(installed)
        self.assertEqual(["a", "b", "c"], sorted(p.name for p in installed.iterdir()))

    def test_a_leftover_partial_copy_is_discarded_not_restored_or_kept(self):
        cache = self.root / "cache"
        backup = self.root / "backup"
        (cache / "1.8.0").mkdir(parents=True)
        partial = backup / ("1.7.0" + codex.PARTIAL_SUFFIX)
        partial.mkdir(parents=True)
        self.assertEqual([], codex.reconcile_cache_versions(cache, backup))
        self.assertFalse(partial.exists())
        self.assertEqual([], codex.prune_superseded_snapshots(cache, backup, {"1.8.0"}, now=0))
        ledger = json.loads((backup / "superseded.json").read_text("utf-8"))
        self.assertEqual({}, ledger)

    def test_failed_add_after_remove_says_codex_has_no_p(self):
        self.installed("1.8.0")
        self.make_cache("1.8.0")
        self.fake.on("codex", ["plugin", "add", PLUGIN_ID], (1, ""))
        ctx = self.ctx()
        copies = ADAPTER.copies(ctx, self.exe)
        with self.assertRaisesRegex(base.AdapterError, "Codex has no p installed"):
            ADAPTER.install(ctx, self.exe, self.source, copies)

    def test_marker_is_left_by_a_failed_add_and_cleared_by_a_good_one(self):
        self.installed("1.8.0")
        self.make_cache("1.8.0")
        self.fake.on("codex", ["plugin", "add", PLUGIN_ID], (1, ""))
        ctx = self.ctx()
        copies = ADAPTER.copies(ctx, self.exe)
        with self.assertRaises(base.AdapterError):
            ADAPTER.install(ctx, self.exe, self.source, copies)
        self.assertTrue(self.marker.is_file())
        self.fake.on("codex", ["plugin", "add", PLUGIN_ID], (0, ""))
        ADAPTER.install(ctx, self.exe, self.source, copies)
        self.assertFalse(self.marker.exists())

    def test_superseded_snapshots_are_pruned_only_after_the_retention_window(self):
        cache = self.root / "cache"
        backup = self.root / "backup"
        for root in (cache, backup):
            for version in ("1.7.0", "1.8.0", "1.9.0"):
                (root / version).mkdir(parents=True)
        window = codex.SNAPSHOT_RETENTION_SECONDS
        self.assertEqual([], codex.prune_superseded_snapshots(cache, backup, {"1.9.0"}, now=0))
        self.assertEqual([], codex.prune_superseded_snapshots(cache, backup, {"1.9.0"}, now=window - 1))
        self.assertEqual(["1.7.0", "1.8.0"],
                         codex.prune_superseded_snapshots(cache, backup, {"1.9.0"}, now=window))
        for root in (cache, backup):
            self.assertEqual(["1.9.0"], sorted(p.name for p in root.iterdir() if p.is_dir()))


class RecoveryTests(Base):
    def setUp(self):
        super().setUp()
        self.fake.on("codex", SCOPED_LIST, (0, {"installed": []}))
        self.marketplace([{"name": "polstools", "root": str(self.market)}])

    def write_marker(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text("pending\n", encoding="utf-8")

    def test_needs_recovery_only_with_the_marker_and_no_p(self):
        ctx = self.ctx()
        self.assertFalse(ADAPTER.needs_recovery(ctx, self.exe))
        self.write_marker()
        self.assertTrue(ADAPTER.needs_recovery(ctx, self.exe))
        self.installed("1.8.0")
        self.assertFalse(ADAPTER.needs_recovery(ctx, self.exe))

    def test_rerun_after_an_interrupted_reinstall_adds_p_back(self):
        self.write_marker()
        ctx = self.ctx()
        self.assertEqual([], ADAPTER.copies(ctx, self.exe))
        self.fake.calls.clear()
        ADAPTER.install(ctx, self.exe, self.source, [])
        self.assertEqual(
            [("plugin", "marketplace", "list", "--json"), ("plugin", "add", PLUGIN_ID)],
            self.codex_calls())
        self.assertFalse(self.marker.exists())

    def test_recovery_repoints_a_stale_marketplace_before_adding(self):
        self.write_marker()
        self.marketplace([{"name": "polstools", "root": str(self.root / "stale")}])
        ADAPTER.install(self.ctx(), self.exe, self.source, [])
        self.assertEqual(
            [("plugin", "marketplace", "list", "--json"),
             ("plugin", "marketplace", "remove", "polstools"),
             ("plugin", "marketplace", "add", str(self.market)),
             ("plugin", "add", PLUGIN_ID)],
            self.codex_calls())

    def test_failed_readd_keeps_the_marker_and_names_the_command(self):
        self.write_marker()
        self.fake.on("codex", ["plugin", "add", PLUGIN_ID], (1, ""))
        with self.assertRaisesRegex(base.AdapterError, "codex plugin add p@polstools"):
            ADAPTER.install(self.ctx(), self.exe, self.source, [])
        self.assertTrue(self.marker.exists())

    def test_recovery_restores_snapshots_left_in_the_backup(self):
        self.write_marker()
        snapshot = self.backup / "1.8.0"
        snapshot.mkdir(parents=True)
        (snapshot / "marker.txt").write_text("kept", encoding="utf-8")
        ADAPTER.install(self.ctx(), self.exe, self.source, [])
        self.assertEqual("kept", (self.cache / "1.8.0" / "marker.txt").read_text("utf-8"))

    def test_no_marker_and_no_copies_is_an_error(self):
        with self.assertRaises(base.AdapterError):
            ADAPTER.install(self.ctx(), self.exe, self.source, [])

    def test_recovery_under_dry_run_plans_the_add_and_keeps_the_marker(self):
        self.write_marker()
        ctx = self.ctx(dry_run=True)
        ADAPTER.install(ctx, self.exe, self.source, [])
        self.assertEqual([[self.exe, "plugin", "add", PLUGIN_ID]], ctx.plan)
        self.assertTrue(self.marker.exists())

    def test_a_stale_marker_is_cleared_when_p_is_installed(self):
        self.installed("1.8.0")
        self.make_cache("1.8.0")
        self.reinstall_effects()
        self.write_marker()
        ctx = self.ctx()
        ADAPTER.install(ctx, self.exe, self.source, ADAPTER.copies(ctx, self.exe))
        self.assertFalse(self.marker.exists())


class FinishTests(Base):
    def setUp(self):
        super().setUp()
        self.copy = base.Copy("2.0.0", str(self.cache / "2.0.0"), None)
        self.make_cache("1.7.0", "2.0.0")
        self.backup.mkdir(parents=True)
        (self.backup / "superseded.json").write_text(json.dumps({"1.7.0": 0}), encoding="utf-8")

    def region(self):
        (self.codex_home / "config.toml").write_text(
            'model = "x"\n' + codex.NATIVE_REGION_BEGIN + "\n[[skills.config]]\n# p-skill-activation end\n",
            encoding="utf-8")

    def test_old_superseded_snapshots_are_pruned(self):
        lines = ADAPTER.prune(self.ctx(), [self.copy], set())
        self.assertEqual(["PASS pruned Codex snapshots superseded over 30 days ago: 1.7.0"], lines)
        self.assertFalse((self.cache / "1.7.0").exists())
        self.assertTrue((self.cache / "2.0.0").exists())

    def test_held_pointer_inside_old_snapshot_prevents_pruning(self):
        self.assertEqual([], ADAPTER.prune(self.ctx(), [self.copy], {self.cache / "1.7.0" / "lib"}))
        self.assertTrue((self.cache / "1.7.0").is_dir())

    def test_sync_native_runs_from_the_codex_copy_when_a_region_exists(self):
        self.region()
        lines = ADAPTER.finish(self.ctx(), self.exe, self.source, [self.copy])
        self.assertIn("PASS Codex skill-activation entries regenerated from the updated copy", lines)
        call = self.fake.calls[-1]
        self.assertEqual("sync-native", call[-1])
        self.assertEqual(Path(self.copy.root) / "bin" / "skill-profile-ctl", Path(call[-2]))

    def test_failed_sync_native_is_a_fail_line(self):
        self.region()
        lines = ADAPTER.finish(
            self.ctx(runner=lambda argv, **kw: __import__("subprocess").CompletedProcess(argv, 2, "", "")),
            self.exe, self.source, [self.copy])
        self.assertTrue(any(line.startswith("FAIL Codex skill-activation entries") for line in lines))

    def test_no_region_leaves_the_entries_alone(self):
        (self.codex_home / "config.toml").write_text('model = "x"\n', encoding="utf-8")
        ADAPTER.finish(self.ctx(), self.exe, self.source, [self.copy])
        self.assertFalse(any("sync-native" in call for call in self.fake.calls))

    def test_dry_run_prunes_nothing_and_plans_the_sync(self):
        self.region()
        ctx = self.ctx(dry_run=True)
        ADAPTER.finish(ctx, self.exe, self.source, [self.copy])
        self.assertTrue((self.cache / "1.7.0").exists())
        self.assertEqual([], self.fake.calls)
        self.assertEqual(1, len(ctx.plan))
        self.assertEqual("sync-native", ctx.plan[0][-1])


class DoctorChecksTests(Base):
    def config(self, text):
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "config.toml").write_text(text, encoding="utf-8")

    def keyed(self, plugins=()):
        return {check.key: check for check in ADAPTER.doctor_checks(self.ctx(), self.exe, list(plugins))}

    def test_single_quoted_table_keys_are_read(self):
        self.config("[hooks.state.'statusline@polstools:hooks/hooks.json:stop:0:0']\nenabled = true\n")
        self.assertEqual({"statusline@polstools"}, codex.codex_config_ids(self.codex_home / "config.toml"))

    def test_obsolete_config_state_is_flagged_and_current_id_is_not(self):
        self.config('[plugins."p@polstools"]\nenabled = true\n\n'
                    '[hooks.state."p@polstools:hooks/hooks.json:session_start:0:0"]\nenabled = true\n')
        self.assertEqual("PASS", self.keyed()["codex.config_state"].status)
        with (self.codex_home / "config.toml").open("a", encoding="utf-8") as handle:
            handle.write('\n[hooks.state."statusline@polstools:hooks/hooks.json:session_start:0:0"]\n'
                         "enabled = true\n")
        check = self.keyed()["codex.config_state"]
        self.assertEqual("FAIL", check.status)
        self.assertIn("statusline@polstools", check.summary)

    def test_missing_config_passes(self):
        check = self.keyed()["codex.config_state"]
        self.assertEqual(("PASS", "Codex has no config file to hold stale p state"),
                         (check.status, check.summary))

    def test_obsolete_plugin_ids_in_the_listing(self):
        found = self.keyed([{"id": "statusline@polstools", "scope": "user"},
                            {"id": PLUGIN_ID, "scope": "user"}])
        check = found["codex.obsolete"]
        self.assertEqual("FAIL", check.status)
        self.assertEqual("Codex still registers obsolete IDs: statusline@polstools", check.summary)
        self.assertEqual("Run `codex plugin remove statusline@polstools`.", check.fix)
        clean = self.keyed([{"id": PLUGIN_ID}])["codex.obsolete"]
        self.assertEqual(("PASS", "Codex has no obsolete polstools plugin IDs"),
                         (clean.status, clean.summary))

    def test_the_doctor_reports_these_checks_for_the_same_inputs(self):
        doctor = load_doctor()
        self.config('[plugins."statusline@polstools"]\nenabled = true\n')
        plugins = [{"id": "statusline@polstools", "version": "1", "enabled": True, "root": "", "scope": "user"}]
        mine = ADAPTER.doctor_checks(self.ctx(), self.exe, plugins)
        theirs = [c for c in doctor.evaluate_harness(ADAPTER, self.ctx(), self.exe, plugins, "1")
                  if c.key in ("codex.obsolete", "codex.config_state")]
        self.assertEqual([tuple(c) for c in mine], [tuple(c) for c in theirs])


if __name__ == "__main__":
    unittest.main()
