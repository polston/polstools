import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from p_harness import base, common, registry  # noqa: E402
from p_harness.adapters import claude  # noqa: E402
from fake_harness import FakeHarness, garbled_cli, patched_env  # noqa: E402

ID = "p@polstools"


class StderrFake(FakeHarness):
    """FakeHarness whose handlers may answer (code, stdout, stderr)."""

    def __call__(self, argv, **kwargs):
        name = Path(str(argv[0])).name
        args = tuple(str(item) for item in argv[1:])
        handler = self._handlers.get((name, args))
        if callable(handler):
            handler = handler()
        if handler is not None and len(handler) == 3:
            self.calls.append((name,) + args)
            code, stdout, stderr = handler
            if not isinstance(stdout, str):
                stdout = json.dumps(stdout)
            return subprocess.CompletedProcess(list(argv), code, stdout, stderr)
        return super().__call__(argv, **kwargs)


def is_mutating(call):
    """A recorded call that changes harness state."""
    return call[1:3] == ("plugin", "update") or call[1:4] in (
        ("plugin", "marketplace", "add"), ("plugin", "marketplace", "update"),
        ("plugin", "marketplace", "remove"), ("plugin", "install", ""),
    )


class AdapterCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fake = StderrFake(self.root / "fake")
        self.exe = self.fake.cli("claude")
        self.out = io.StringIO()
        self.store = self.root / "store"
        self.snapshot = self.store / "marketplace" / "snapshots" / ("c" * 40)
        self.plugin_dir = self.snapshot / "plugins" / "p"
        self.plugin_dir.mkdir(parents=True)
        (self.plugin_dir / "marker.txt").write_text("x", encoding="utf-8")
        self.market = self.store / "marketplace"
        self.source = base.Source(
            repo_root=self.snapshot, plugin_dir=self.plugin_dir,
            marketplace_root=self.market, version="2.0.0", commit="c" * 40)

    def ctx(self, dry_run=False, runner=None):
        return base.Context(runner or self.fake, dry_run=dry_run, env={}, out=self.out)

    def entry(self, scope="user", version="1.0.0", **extra):
        row = {"id": ID, "version": version, "scope": scope, "enabled": True,
               "installPath": str(self.root / "cache" / scope)}
        row.update(extra)
        return row

    def listing(self, *rows):
        self.fake.on("claude", ["plugin", "list", "--json"], (0, list(rows)))

    def marketplaces(self, *rows):
        self.fake.on("claude", ["plugin", "marketplace", "list", "--json"], (0, list(rows)))

    def registered(self, path):
        self.marketplaces({"name": "polstools", "source": "directory", "path": str(path)})

    def mutating(self):
        return [c for c in self.fake.calls if is_mutating(c)]

    def removes(self):
        return [c for c in self.fake.calls if "remove" in c or "uninstall" in c]


class LocateTests(AdapterCase):
    def test_present_through_the_override_variable(self):
        with patched_env(self.fake.env("P_UPDATE_", ["claude"])):
            self.assertEqual(self.exe, claude.ADAPTER.locate(self.ctx()))

    def test_absent_when_override_names_no_file(self):
        with patched_env(self.fake.env("P_UPDATE_", [])):
            self.assertIsNone(claude.ADAPTER.locate(self.ctx()))

    def test_override_prefix_follows_the_context(self):
        values = self.fake.env("P_DOCTOR_", ["claude"])
        ctx = base.Context(self.fake, prefix="P_DOCTOR_", out=self.out)
        with patched_env(values):
            self.assertEqual(self.exe, claude.ADAPTER.locate(ctx))

    def test_windows_fallback_candidate_under_home(self):
        home = self.root / "fallback-home"
        target = home / ".local" / "bin" / "claude.exe"
        target.parent.mkdir(parents=True)
        target.touch()
        with patched_env({"P_UPDATE_CLAUDE": ""}), \
                mock.patch.object(common.shutil, "which", return_value=None), \
                mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(str(target), claude.ADAPTER.locate(self.ctx()))

    def test_identity(self):
        self.assertEqual("claude", claude.ADAPTER.name)
        self.assertEqual("Claude Code", claude.ADAPTER.label)

    def test_registry_discovers_it(self):
        self.assertIn("claude", [a.name for a in registry.discover()])


class CopiesTests(AdapterCase):
    def test_one_copy_per_p_entry_with_version_and_scope(self):
        self.listing(self.entry("user", "1.0.0"), self.entry("project", "1.1.0"),
                     {"id": "other@polstools", "version": "9", "installPath": "x"})
        found = claude.ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual([("1.0.0", "user"), ("1.1.0", "project")],
                         [(c.version, c.scope) for c in found])
        self.assertEqual(str(self.root / "cache" / "user"), str(found[0].root))

    def test_root_is_read_from_folder_when_reported(self):
        folder = self.plugin_dir
        self.listing(self.entry("user", readFromFolder=str(folder)))
        found = claude.ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual(str(folder), str(found[0].root))

    def test_empty_list_and_other_plugins_mean_no_p(self):
        self.listing()
        self.assertEqual([], claude.ADAPTER.copies(self.ctx(), self.exe))
        self.listing({"id": "other@polstools", "version": "1", "installPath": "x"})
        self.assertEqual([], claude.ADAPTER.copies(self.ctx(), self.exe))

    def test_reads_the_documented_command(self):
        self.listing()
        claude.ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual([("claude", "plugin", "list", "--json")], self.fake.calls)

    def test_non_zero_exit_is_an_adapter_error(self):
        self.fake.on("claude", ["plugin", "list", "--json"], (1, ""))
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.copies(self.ctx(), self.exe)

    def test_invalid_json_is_an_adapter_error(self):
        self.fake.on("claude", ["plugin", "list", "--json"], (0, "not json"))
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.copies(self.ctx(), self.exe)

    def test_a_leading_non_json_line_is_unreadable(self):
        self.fake.on("claude", ["plugin", "list", "--json"], (0, "warning: x\n[]"))
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.copies(self.ctx(), self.exe)

    def test_unexpected_shape_is_an_adapter_error(self):
        self.fake.on("claude", ["plugin", "list", "--json"], (0, {"installed": []}))
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.copies(self.ctx(), self.exe)

    def test_non_utf8_output_is_an_adapter_error(self):
        ctx = base.Context(common.run_utf8, out=self.out)
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.copies(ctx, garbled_cli(self.root))


class PluginsTests(AdapterCase):
    def test_every_plugin_is_listed_in_the_doctors_shape(self):
        self.listing(self.entry("user", "1.0.0"),
                     {"pluginId": "old@polstools", "version": "0.1", "enabled": False,
                      "installPath": "old-root"},
                     "not an entry")
        found = claude.ADAPTER.plugins(self.ctx(), self.exe)
        self.assertEqual(
            [(ID, "1.0.0", True, str(self.root / "cache" / "user"), "user"),
             ("old@polstools", "0.1", False, "old-root", "user")],
            [(i["id"], i["version"], i["enabled"], i["root"], i["scope"]) for i in found])

    def test_plugins_and_copies_agree_for_p(self):
        self.listing(self.entry("user", "1.0.0", readFromFolder=str(self.plugin_dir)),
                     self.entry("project", "1.1.0"))
        listed = [i for i in claude.ADAPTER.plugins(self.ctx(), self.exe) if i["id"] == ID]
        copies = claude.ADAPTER.copies(self.ctx(), self.exe)
        self.assertEqual([(c.version, str(c.root), c.scope) for c in copies],
                         [(i["version"], i["root"], i["scope"]) for i in listed])

    def test_unreadable_listings_are_adapter_errors(self):
        for result in ((1, ""), (0, "not json"), (0, {"installed": []})):
            self.fake.on("claude", ["plugin", "list", "--json"], result)
            with self.assertRaises(base.AdapterError):
                claude.ADAPTER.plugins(self.ctx(), self.exe)

    def test_a_hung_listing_is_an_adapter_error(self):
        def hangs(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        with self.assertRaisesRegex(base.AdapterError, "did not finish"):
            claude.ADAPTER.plugins(self.ctx(runner=hangs), self.exe)

    def test_expected_version_is_read_from_a_directory_marketplace(self):
        market = self.root / "market"
        (market / ".claude-plugin").mkdir(parents=True)
        (market / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "p", "version": "3.1.4"}]}), encoding="utf-8")
        self.registered(market)
        self.assertEqual("3.1.4", claude.ADAPTER.expected_version(self.ctx(), self.exe))
        self.marketplaces({"name": "polstools", "source": "github"})
        self.assertIsNone(claude.ADAPTER.expected_version(self.ctx(), self.exe))
        self.fake.on("claude", ["plugin", "marketplace", "list", "--json"], (0, {}))
        with self.assertRaises(base.AdapterError):
            claude.ADAPTER.expected_version(self.ctx(), self.exe)

    def test_doctor_label_keeps_the_short_name_doctor_messages_use(self):
        self.assertEqual("Claude", claude.ADAPTER.doctor_label)


class InstallTests(AdapterCase):
    def setUp(self):
        super().setUp()
        self.listing(self.entry("user"))

    def install(self, dry_run=False):
        ctx = self.ctx(dry_run)
        found = claude.ADAPTER.copies(ctx, self.exe)
        self.fake.calls.clear()
        claude.ADAPTER.install(ctx, self.exe, self.source, found)
        return ctx

    def test_repoint_when_registered_elsewhere_then_update(self):
        self.registered(self.root / "old-checkout")
        self.install()
        self.assertEqual([
            ("claude", "plugin", "marketplace", "list", "--json"),
            ("claude", "plugin", "marketplace", "add", str(self.market)),
            ("claude", "plugin", "marketplace", "update", "polstools"),
            ("claude", "plugin", "update", ID, "--scope", "user"),
            ("claude", "plugin", "list", "--json"),
        ], self.fake.calls)
        self.assertEqual([], self.removes())

    def test_repoint_when_not_registered_at_all(self):
        self.marketplaces()
        self.install()
        self.assertIn(("claude", "plugin", "marketplace", "add", str(self.market)),
                      self.fake.calls)

    def test_repoint_when_registered_as_a_non_directory_source(self):
        self.marketplaces({"name": "polstools", "source": "github", "repo": "x/y"})
        self.install()
        self.assertIn(("claude", "plugin", "marketplace", "add", str(self.market)),
                      self.fake.calls)

    def test_no_add_when_already_at_the_owned_root(self):
        self.registered(self.market)
        self.install()
        self.assertEqual([
            ("claude", "plugin", "marketplace", "list", "--json"),
            ("claude", "plugin", "marketplace", "update", "polstools"),
            ("claude", "plugin", "update", ID, "--scope", "user"),
            ("claude", "plugin", "list", "--json"),
        ], self.fake.calls)

    def test_same_root_spelled_through_dot_segments_is_not_repointed(self):
        self.registered(self.market / "sub" / "..")
        self.install()
        self.assertNotIn("add", [c[3] for c in self.fake.calls if len(c) > 3])

    @unittest.skipUnless(os.name == "nt", "case-insensitive paths are a Windows rule")
    def test_same_root_in_other_case_is_not_repointed_on_windows(self):
        self.registered(str(self.market).swapcase())
        self.install()
        self.assertNotIn("add", [c[3] for c in self.fake.calls if len(c) > 3])

    def test_never_removes_in_any_scenario(self):
        for registered in (self.root / "elsewhere", self.market):
            self.fake.calls.clear()
            self.registered(registered)
            self.install()
            self.assertEqual([], self.removes())

    def test_every_scope_that_had_p_is_updated(self):
        self.listing(self.entry("user"), self.entry("project"), self.entry("local"))
        self.registered(self.market)
        self.install()
        updated = [c[-1] for c in self.fake.calls if c[1:3] == ("plugin", "update")]
        self.assertEqual(["user", "project", "local"], updated)

    def test_unknown_scope_is_treated_as_user_and_scopes_are_not_repeated(self):
        self.listing(self.entry("enterprise"), self.entry("user"))
        self.registered(self.market)
        self.install()
        updated = [c for c in self.fake.calls if c[1:3] == ("plugin", "update")]
        self.assertEqual([("claude", "plugin", "update", ID, "--scope", "user")], updated)

    def test_managed_scope_is_kept(self):
        self.listing(self.entry("managed"))
        self.registered(self.market)
        self.install()
        self.assertIn(("claude", "plugin", "update", ID, "--scope", "managed"), self.fake.calls)

    def test_read_from_folder_outside_the_snapshot_raises(self):
        self.registered(self.market)
        outside = self.root / "old-checkout" / "plugins" / "p"
        self.listing(self.entry("user", readFromFolder=str(outside)))
        with self.assertRaises(base.AdapterError) as caught:
            self.install()
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_read_from_folder_inside_the_snapshot_passes(self):
        self.registered(self.market)
        self.listing(self.entry("user", readFromFolder=str(self.plugin_dir)))
        self.install()

    def test_no_read_from_folder_passes(self):
        self.registered(self.market)
        self.install()

    def test_every_install_command_is_marked_mutating(self):
        self.registered(self.root / "elsewhere")
        ctx = self.ctx(dry_run=True)
        found = claude.ADAPTER.copies(ctx, self.exe)
        claude.ADAPTER.install(ctx, self.exe, self.source, found)
        self.assertEqual([
            [self.exe, "plugin", "marketplace", "add", str(self.market)],
            [self.exe, "plugin", "marketplace", "update", "polstools"],
            [self.exe, "plugin", "update", ID, "--scope", "user"],
        ], ctx.plan)

    def test_dry_run_runs_no_mutating_command_and_writes_no_file(self):
        self.registered(self.root / "elsewhere")
        before = sorted(str(p) for p in self.root.rglob("*"))
        ctx = self.ctx(dry_run=True)
        found = claude.ADAPTER.copies(ctx, self.exe)
        self.fake.calls.clear()
        claude.ADAPTER.install(ctx, self.exe, self.source, found)
        self.assertEqual([], self.mutating())
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob("*")))
        self.assertEqual(3, self.out.getvalue().count("PLAN "))
        self.assertNotIn(str(self.root), self.out.getvalue())

    def test_dry_run_skips_the_post_install_check(self):
        self.registered(self.market)
        outside = self.root / "old-checkout"
        self.listing(self.entry("user", readFromFolder=str(outside)))
        self.install(dry_run=True)

    def test_failing_command_raises_with_label_and_exit_code_and_no_path(self):
        self.registered(self.root / "elsewhere")
        stderr = "cannot read %s: denied\nsecond line" % (self.market / "x")
        self.fake.on("claude", ["plugin", "marketplace", "add", str(self.market)],
                     (1, "", stderr))
        with self.assertRaises(base.AdapterError) as caught:
            self.install()
        message = str(caught.exception)
        self.assertIn("claude plugin marketplace add", message)
        self.assertIn("exited 1", message)
        self.assertNotIn("denied", message)
        self.assertNotIn(str(self.root), message)
        self.assertNotIn(self.root.name, message)

    def test_failing_update_stops_before_later_commands(self):
        self.registered(self.market)
        self.fake.on("claude", ["plugin", "marketplace", "update", "polstools"], (1, "boom", ""))
        with self.assertRaises(base.AdapterError) as caught:
            self.install()
        self.assertIn("exited 1", str(caught.exception))
        self.assertEqual([], [c for c in self.fake.calls if c[1:3] == ("plugin", "update")])

    def test_unreadable_marketplace_list_is_an_adapter_error(self):
        self.fake.on("claude", ["plugin", "marketplace", "list", "--json"], (0, {"a": 1}))
        with self.assertRaises(base.AdapterError):
            self.install()


class FinishTests(AdapterCase):
    def finish(self, code, dry_run=False):
        calls = []

        def runner(argv, **kwargs):
            calls.append((list(argv), kwargs))
            if code == "oserror":
                raise OSError("no interpreter")
            return subprocess.CompletedProcess(argv, code, "", "")

        lines = claude.ADAPTER.finish(self.ctx(dry_run, runner), self.exe, self.source, [])
        return lines, calls

    def test_runs_profile_sync_from_the_source_plugin_dir(self):
        lines, calls = self.finish(0)
        argv = calls[0][0]
        self.assertEqual([sys.executable, "-B",
                          str(self.plugin_dir / "bin" / "statusline-ctl"), "profile-sync"], argv)
        self.assertEqual(["PASS status indicator synchronized from the updated copy"], lines)

    def test_exit_one_means_p_does_not_manage_the_statusline(self):
        lines, _ = self.finish(1)
        self.assertEqual(["SKIP status indicator: p does not manage the Claude statusline"], lines)

    def test_any_other_exit_or_a_failure_to_run_is_a_fail_line(self):
        message = "FAIL status indicator could not be synchronized; run the statusline-check skill"
        for code in (2, 3, "oserror"):
            lines, _ = self.finish(code)
            self.assertEqual([message], lines)

    def test_dry_run_plans_the_sync_without_running_it(self):
        lines, calls = self.finish(0, dry_run=True)
        self.assertEqual([], calls)
        self.assertEqual([], lines)
        self.assertIn("PLAN ", self.out.getvalue())
        self.assertNotIn(str(self.root), self.out.getvalue())


class DoctorChecksTests(AdapterCase):
    def plugins(self, *ids):
        return [{"id": i, "version": "1", "enabled": True, "root": "x", "scope": "project"}
                for i in ids]

    def test_obsolete_ids_fail_with_the_known_message_and_fix(self):
        checks = claude.ADAPTER.doctor_checks(
            self.ctx(), self.exe, self.plugins(ID, "q@polstools", "a@polstools"))
        self.assertEqual(1, len(checks))
        check = checks[0]
        self.assertEqual(("claude.obsolete", "FAIL"), (check.key, check.status))
        self.assertEqual(
            "Claude still registers obsolete IDs: a@polstools, q@polstools", check.summary)
        self.assertEqual(
            "Run `claude plugin uninstall a@polstools --scope project`, "
            "then `claude plugin uninstall q@polstools --scope project`.", check.fix)

    def test_no_obsolete_ids_pass(self):
        checks = claude.ADAPTER.doctor_checks(
            self.ctx(), self.exe, self.plugins(ID, "other@elsewhere"))
        self.assertEqual(1, len(checks))
        self.assertEqual(("claude.obsolete", "PASS"), (checks[0].key, checks[0].status))
        self.assertEqual("Claude has no obsolete polstools plugin IDs", checks[0].summary)

    def test_no_p_installed_defaults_the_fix_scope_to_user(self):
        checks = claude.ADAPTER.doctor_checks(
            self.ctx(), self.exe, [{"id": "q@polstools"}])
        self.assertIn("--scope user", checks[0].fix)


if __name__ == "__main__":
    unittest.main()
