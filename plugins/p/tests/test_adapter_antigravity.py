import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))

from fake_harness import FakeHarness, garbled_cli, patched_env, write_plugin  # noqa: E402
from p_harness import base, common, registry  # noqa: E402
from p_harness.adapters import antigravity  # noqa: E402


def snapshot_of(root):
    """Every path under root with its bytes, for a before/after comparison."""
    root = Path(root)
    return {
        path.relative_to(root).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


class AntigravityAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake = FakeHarness(self.root / "fake")
        self.env = self.fake.env("P_UPDATE_", names=("agy",))
        patcher = patched_env(self.env)
        patcher.__enter__()
        self.addCleanup(patcher.__exit__)
        self.out = io.StringIO()
        self.ctx = base.Context(self.fake, env=self.env, out=self.out)
        self.adapter = antigravity.ADAPTER
        self.exe = self.fake.cli("agy")
        self.config = self.fake.home / ".gemini" / "config"
        self.source = self._source("1.5.0")

    def _source(self, version):
        plugin = write_plugin(self.root / "snap" / "plugins" / "p", version)
        return base.Source(
            repo_root=self.root / "snap", plugin_dir=plugin,
            marketplace_root=self.root / "market", version=version, commit="a" * 40,
        )

    def _held(self, version, name="p"):
        return write_plugin(self.config / "plugins" / name, version)

    def _array(self, held, version="1.5.0", name="p"):
        return [{"name": name, "enabled": True, "version": version,
                 "source": "antigravity", "path": str(held), "skills": ["x"]}]

    # identity and registry

    def test_identity_and_discovery(self):
        self.assertEqual("agy", self.adapter.name)
        self.assertEqual("Antigravity", self.adapter.label)
        self.assertIsInstance(self.adapter, base.HarnessAdapter)
        self.assertIn("agy", [a.name for a in registry.discover()])

    # locate

    def test_locate_finds_the_override_executable(self):
        self.assertEqual(self.exe, self.adapter.locate(self.ctx))

    def test_locate_is_none_when_the_override_names_nothing(self):
        env = self.fake.env("P_UPDATE_", names=())
        with patched_env(env):
            self.assertIsNone(self.adapter.locate(self.ctx))

    def test_locate_uses_the_context_prefix(self):
        doctor_env = self.fake.env("P_DOCTOR_", names=("agy",))
        doctor_env["P_UPDATE_AGY"] = str(self.root / "absent" / "agy")
        ctx = base.Context(self.fake, prefix="P_DOCTOR_", out=self.out)
        with patched_env(doctor_env):
            self.assertEqual(self.exe, self.adapter.locate(ctx))

    # copies: both payload shapes

    def test_current_array_shape_reads_one_copy_with_its_directory(self):
        held = self._held("1.5.0")
        self.fake.on("agy", ["plugin", "list", "--json"], (0, self._array(held)))
        copies = self.adapter.copies(self.ctx, self.exe)
        self.assertEqual([base.Copy("1.5.0", str(held), None)], copies)
        self.assertEqual([("agy", "plugin", "list", "--json")], self.fake.calls)

    def test_legacy_imports_shape_reads_one_copy_from_the_default_directory(self):
        held = self._held("1.4.0")
        self.fake.on("agy", ["plugin", "list"], (0, {"imports": [
            {"name": "p", "source": "antigravity", "components": ["skills"]}]}))
        copies = self.adapter.copies(self.ctx, self.exe)
        self.assertEqual([base.Copy("1.4.0", str(held), None)], copies)

    def test_the_version_comes_from_the_held_manifest(self):
        held = self._held("1.2.3")
        self.fake.on("agy", ["plugin", "list", "--json"], (0, self._array(held, version="9.9.9")))
        self.assertEqual("1.2.3", self.adapter.copies(self.ctx, self.exe)[0].version)

    def test_no_p_gives_an_empty_list(self):
        for text in ("No imported plugins.", "No installed plugins."):
            self.fake.on("agy", ["plugin", "list", "--json"], (0, text))
            self.assertEqual([], self.adapter.copies(self.ctx, self.exe))
        held = self._held("1.0.0", name="someone-else")
        self.fake.on("agy", ["plugin", "list", "--json"],
                     (0, self._array(held, name="someone-else")))
        self.assertEqual([], self.adapter.copies(self.ctx, self.exe))

    def test_a_copy_whose_directory_is_gone_still_reports_where_it_should_be(self):
        gone = self.config / "plugins" / "p"
        self.fake.on("agy", ["plugin", "list", "--json"], (0, self._array(gone)))
        copy = self.adapter.copies(self.ctx, self.exe)[0]
        self.assertEqual("", copy.version)
        self.assertEqual(str(gone), str(copy.root))

    # copies: unreadable

    def test_nonzero_exit_is_an_adapter_error(self):
        self.fake.on("agy", ["plugin", "list", "--json"], (1, ""))
        self.fake.on("agy", ["plugin", "list"], (1, ""))
        with self.assertRaisesRegex(base.AdapterError, "exited 1") as raised:
            self.adapter.copies(self.ctx, self.exe)
        self.assertNotIn(self.tmp.name, str(raised.exception))

    def test_invalid_json_is_an_adapter_error(self):
        self.fake.on("agy", ["plugin", "list", "--json"], (0, "{not json"))
        with self.assertRaisesRegex(base.AdapterError, "not valid JSON"):
            self.adapter.copies(self.ctx, self.exe)

    def test_a_leading_non_json_line_is_unreadable(self):
        self.fake.on("agy", ["plugin", "list", "--json"], (0, "warning: something\n[]"))
        with self.assertRaises(base.AdapterError):
            self.adapter.copies(self.ctx, self.exe)

    def test_non_utf8_output_is_an_adapter_error(self):
        cli = garbled_cli(self.tmp.name)
        ctx = base.Context(common.run_utf8, env=self.env, out=self.out)
        with self.assertRaisesRegex(base.AdapterError, "UTF-8"):
            self.adapter.copies(ctx, cli)

    def test_a_hung_query_is_an_adapter_error(self):
        def hangs(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        ctx = base.Context(hangs, env=self.env, out=self.out)
        with self.assertRaisesRegex(base.AdapterError, "did not finish"):
            self.adapter.copies(ctx, self.exe)

    def test_a_missing_executable_is_an_adapter_error(self):
        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        ctx = base.Context(missing, env=self.env, out=self.out)
        with self.assertRaises(base.AdapterError):
            self.adapter.copies(ctx, self.exe)

    def test_an_unexpected_shape_is_an_adapter_error(self):
        for payload in ({"plugins": []}, 3, "text", {"imports": "x"}):
            self.fake.on("agy", ["plugin", "list", "--json"], (0, json.dumps(payload)))
            with self.assertRaises(base.AdapterError, msg=repr(payload)):
                self.adapter.copies(self.ctx, self.exe)

    def test_more_than_one_p_is_an_adapter_error(self):
        held = self._held("1.0.0")
        both = self._array(held) + self._array(held)
        self.fake.on("agy", ["plugin", "list", "--json"], (0, both))
        with self.assertRaisesRegex(base.AdapterError, "more than one"):
            self.adapter.copies(self.ctx, self.exe)

    # install

    def test_install_passes_the_obtained_plugin_directory(self):
        self.adapter.install(self.ctx, self.exe, self.source, [])
        self.assertEqual(
            [("agy", "plugin", "install", str(self.source.plugin_dir))], self.fake.calls)

    def test_install_never_uses_another_harness_copy(self):
        other = write_plugin(self.root / "other-harness" / "p", "1.5.0")
        copies = [base.Copy("1.5.0", str(other), "user")]
        self.adapter.install(self.ctx, self.exe, self.source, copies)
        self.assertEqual(1, len(self.fake.calls))
        self.assertEqual(str(self.source.plugin_dir), self.fake.calls[0][-1])
        self.assertNotIn(str(other), " ".join(self.fake.calls[0]))

    def test_install_is_a_mutating_command(self):
        seen = []
        real = self.ctx.run

        def spy(argv, mutates=False, **kwargs):
            seen.append(mutates)
            return real(argv, mutates=mutates, **kwargs)

        self.ctx.run = spy
        self.adapter.install(self.ctx, self.exe, self.source, [])
        self.assertEqual([True], seen)

    def test_same_version_with_different_files_is_still_reinstalled(self):
        held = self._held("1.5.0")
        (held / "extra.txt").write_text("differs", encoding="utf-8")
        copies = [base.Copy("1.5.0", str(held), None)]
        self.adapter.install(self.ctx, self.exe, self.source, copies)
        self.assertEqual(
            [("agy", "plugin", "install", str(self.source.plugin_dir))], self.fake.calls)

    def test_a_failed_install_is_an_adapter_error_without_a_local_path(self):
        self.fake.on("agy", ["plugin", "install", str(self.source.plugin_dir)], (3, "boom"))
        with self.assertRaisesRegex(base.AdapterError, "exited 3") as raised:
            self.adapter.install(self.ctx, self.exe, self.source, [])
        self.assertNotIn(self.tmp.name, str(raised.exception))
        self.assertNotIn(str(self.source.plugin_dir), str(raised.exception))

    def test_a_hung_install_is_an_adapter_error(self):
        def hangs(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        ctx = base.Context(hangs, env=self.env, out=self.out)
        with self.assertRaises(base.AdapterError) as raised:
            self.adapter.install(ctx, self.exe, self.source, [])
        self.assertNotIn(self.tmp.name, str(raised.exception))

    def test_dry_run_issues_no_mutating_command_and_writes_no_file(self):
        held = self._held("1.4.0")
        self.fake.on("agy", ["plugin", "list", "--json"], (0, self._array(held, "1.4.0")))
        ctx = base.Context(self.fake, dry_run=True, env=self.env, out=self.out)
        before = snapshot_of(self.root)
        copies = self.adapter.copies(ctx, self.exe)
        self.adapter.install(ctx, self.exe, self.source, copies)
        self.assertEqual(before, snapshot_of(self.root))
        self.assertEqual([("agy", "plugin", "list", "--json")], self.fake.calls)
        self.assertEqual(1, len(ctx.plan))
        self.assertIn("PLAN agy plugin install", self.out.getvalue())
        self.assertNotIn(self.tmp.name, self.out.getvalue())

    def test_plugins_lists_every_plugin_and_agrees_with_copies_for_p(self):
        held = self._held("1.5.0")
        other = self._held("0.1.0", name="statusline")
        rows = self._array(held) + self._array(other, "0.1.0", "statusline")
        self.fake.on("agy", ["plugin", "list", "--json"], (0, rows))
        listed = self.adapter.plugins(self.ctx, self.exe)
        self.assertEqual(["p@polstools", "statusline@polstools"], [i["id"] for i in listed])
        (copy,) = self.adapter.copies(self.ctx, self.exe)
        self.assertEqual((copy.version, str(copy.root)), (listed[0]["version"], listed[0]["root"]))

    def test_plugins_is_an_adapter_error_when_unreadable(self):
        self.fake.on("agy", ["plugin", "list", "--json"], (1, ""))
        self.fake.on("agy", ["plugin", "list"], (1, ""))
        with self.assertRaises(base.AdapterError):
            self.adapter.plugins(self.ctx, self.exe)
        self.fake.on("agy", ["plugin", "list", "--json"], (0, '"a string"'))
        with self.assertRaises(base.AdapterError):
            self.adapter.plugins(self.ctx, self.exe)

    def test_the_query_hint_names_the_command_without_json(self):
        self.assertEqual("plugin list", self.adapter.list_command)

    # finish and doctor checks

    def test_finish_does_nothing(self):
        self.assertEqual([], self.adapter.finish(self.ctx, self.exe, self.source, []))
        self.assertEqual([], self.fake.calls)

    def _plugins(self, *entries):
        return antigravity.normalize_agy_plugins({"imports": list(entries)})

    def test_no_obsolete_ids_passes(self):
        plugins = self._plugins(
            {"name": "p", "source": "https://github.com/polston/polstools/tree/main/plugins/p"},
            {"name": "someone-elses-plugin", "source": "https://example.invalid/other/repo"},
        )
        checks = self.adapter.doctor_checks(self.ctx, self.exe, plugins)
        self.assertEqual([("agy.obsolete", "PASS")], [(c.key, c.status) for c in checks])
        self.assertEqual("Antigravity has no obsolete polstools plugin IDs", checks[0].summary)
        self.assertNotIn("someone-elses-plugin", "".join(c.summary + c.fix for c in checks))

    def test_former_and_polstools_sourced_imports_are_obsolete_with_bare_names(self):
        plugins = self._plugins(
            {"name": "statusline", "source": "x"},
            {"name": "extra", "source": "https://github.com/polston/polstools/tree/main/plugins/extra"},
        )
        (check,) = self.adapter.doctor_checks(self.ctx, self.exe, plugins)
        self.assertEqual(("agy.obsolete", "FAIL"), (check.key, check.status))
        self.assertEqual(
            "Antigravity still registers obsolete IDs: extra@polstools, statusline@polstools",
            check.summary)
        self.assertEqual(
            "Run `agy plugin uninstall extra`, then `agy plugin uninstall statusline`.",
            check.fix)

    def test_normalizer_keeps_the_doctor_output_shape(self):
        held = self._held("1.21.3")
        (plugin,) = antigravity.normalize_agy_plugins(self._array(held, "1.21.3"))
        self.assertEqual("p@polstools", plugin["id"])
        self.assertEqual(str(held), plugin["root"])
        self.assertEqual(["skills"], plugin["components"])
        self.assertTrue(plugin["enabled"])


if __name__ == "__main__":
    unittest.main()
