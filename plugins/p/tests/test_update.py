import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from fake_harness import FakeHarness, patched_env, write_plugin
from home_env import home_vars

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_ROOT.parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))

from p_harness import base, common, registry  # noqa: E402
from p_harness import source as real_source  # noqa: E402

UPDATE_PATH = PLUGIN_ROOT / "bin" / "p-update"
LAUNCHER = PLUGIN_ROOT / "bin" / "python-launcher"
SKILL_PATH = PLUGIN_ROOT / "skills" / "update" / "SKILL.md"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
VERSION = "2.0.0"


def load_update():
    loader = importlib.machinery.SourceFileLoader("p_update", str(UPDATE_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class SnapshotRetentionTests(unittest.TestCase):
    def test_locked_snapshot_keeps_original_expiry(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp) / name for name in ("cache", "backup")]
            for root in roots:
                (root / VERSION).mkdir(parents=True)
            ledger = Path(tmp) / "ledger"
            ledger.write_text(json.dumps({VERSION: 1}))
            remove = shutil.rmtree

            def locked(path, **kwargs):
                if Path(path).resolve() == (roots[0] / VERSION).resolve():
                    raise PermissionError("locked")
                remove(path, **kwargs)

            with patch.object(shutil, "rmtree", side_effect=locked):
                with self.assertRaisesRegex(OSError, "could not remove expired snapshots"):
                    common.prune_superseded(roots, [], ledger, now=common.SNAPSHOT_RETENTION_SECONDS + 1)
            self.assertTrue((roots[0] / VERSION).exists())
            self.assertFalse((roots[1] / VERSION).exists())
            self.assertEqual({VERSION: 1}, json.loads(ledger.read_text()))


class FixtureSource:
    """Stands in for p_harness.source and records what the core asks of it."""

    class SourceError(RuntimeError):
        pass

    class LockHeld(SourceError):
        pass

    def __init__(self, tmp):
        self.state = Path(tmp) / "state"
        self.events = []
        self.held = False
        self.fail_with = None
        self.prune_fail = None
        self.remote_ref = []
        repo = self.state / "marketplace" / "snapshots" / COMMIT
        self.plugin_dir = write_plugin(
            repo / "plugins" / "p", VERSION, {"bin/p-doctor": "# fixture\n", "skills/a.md": "a\n"}
        )
        self.obtained = base.Source(
            str(repo), str(self.plugin_dir), str(self.state / "marketplace"), VERSION, COMMIT
        )
        self.pruned_keep = None

    def state_root(self, env=None):
        return self.state

    def shown_remote(self, remote):
        return real_source.shown_remote(remote)

    def read_defaults(self, plugin_root):
        return "https://example.invalid/p.git", "main"

    def resolve_commit(self, remote, ref, run=None):
        self.events.append("resolve")
        if self.fail_with:
            raise self.SourceError(self.fail_with)
        return COMMIT

    def obtain(self, root, remote, ref, run=None):
        self.events.append("obtain")
        self.remote_ref.append((remote, ref))
        if self.fail_with:
            raise self.SourceError(self.fail_with)
        return self.obtained

    @contextlib.contextmanager
    def lock(self, root):
        if self.held:
            raise self.LockHeld("held")
        self.events.append("lock")
        try:
            yield
        finally:
            self.events.append("unlock")

    def prune(self, root, keep, now=None):
        self.events.append("prune")
        self.pruned_keep = {str(item) for item in keep}
        if self.prune_fail:
            raise self.SourceError(self.prune_fail)
        return []


class FixtureAdapter(base.HarnessAdapter):
    def __init__(self, name, label, tmp, source, present=True, listings=None,
                 install_error=None, finish_lines=(), recovery=None, after="match"):
        self.name = name
        self.label = label
        self.tmp = Path(tmp)
        self.source = source
        self.present = present
        self.listings = listings
        self.install_error = install_error
        self.finish_lines = list(finish_lines)
        self.after = after
        self.installs = []
        self.finishes = []
        self.contexts = []
        self.reads = 0
        if recovery is not None:
            self.needs_recovery = lambda ctx, exe: recovery

    def make_copy(self, version=VERSION, change=None, remove=False):
        root = self.tmp / "copies" / self.name / version
        if root.exists():
            shutil.rmtree(root)
        shutil.copytree(self.source.plugin_dir, root)
        if change:
            (root / "skills" / "a.md").write_text(change, encoding="utf-8")
        if remove:
            (root / "skills" / "a.md").unlink()
        return base.Copy(version, str(root), None)

    def locate(self, ctx):
        self.contexts.append(ctx)
        return "exe-" + self.name if self.present else None

    def copies(self, ctx, exe):
        self.reads += 1
        listings = self.listings if self.listings is not None else [[self.make_copy("1.0.0")]]
        item = listings[min(self.reads - 1, len(listings) - 1)]
        if item == "after":
            item = self.after_copies()
        if isinstance(item, Exception):
            raise item
        return item

    def after_copies(self):
        if self.after == "match":
            return [self.make_copy()]
        if self.after == "changed":
            return [self.make_copy(change="different\n")]
        if self.after == "extra-missing":
            return [self.make_copy(remove=True)]
        if self.after == "none":
            return []
        raise AssertionError(self.after)

    def install(self, ctx, exe, source, copies):
        self.installs.append((exe, source, list(copies)))
        ctx.run(["tool", "install", str(source.plugin_dir)], mutates=True)
        if self.install_error:
            raise base.AdapterError(self.install_error)

    def finish(self, ctx, exe, source, copies):
        self.finishes.append(list(copies))
        return list(self.finish_lines)


class CoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.enterContext(patched_env(home_vars(self.tmp)))
        self.update = load_update()
        self.update.setup_root = lambda: (self.tmp / "setup").resolve()
        self.source = FixtureSource(self.tmp)
        self.update.SOURCE = self.source
        self.runs = []

        def run(argv, **kwargs):
            self.runs.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

        self.update.RUN = run
        self.doctor_calls = []
        self.doctor_code = 0

        def doctor(source, **kwargs):
            self.doctor_calls.append(source)
            self.source.events.append("doctor")
            return self.doctor_code

        self.update.run_doctor = doctor
        self.adapters = []
        self.update.DISCOVER = lambda: list(self.adapters)

    def adapter(self, name, label, **kwargs):
        adapter = FixtureAdapter(name, label, self.tmp, self.source, **kwargs)
        self.adapters.append(adapter)
        return adapter

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.update.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class NoHarnessNamesTests(unittest.TestCase):
    def test_the_core_file_names_no_harness(self):
        text = UPDATE_PATH.read_text(encoding="utf-8").lower()
        words = {"claude", "codex", "agy", "antigravity", "claude code"}
        for adapter in registry.discover():
            words.add(adapter.name.lower())
            words.add(adapter.label.lower())
        for word in sorted(words):
            self.assertNotIn(word, text, word)

    def test_the_file_is_executable_and_has_a_shebang(self):
        self.assertTrue(UPDATE_PATH.read_text(encoding="utf-8").startswith("#!"))
        listing = subprocess.run(
            ["git", "ls-files", "-s", "--", "bin/p-update"],
            cwd=str(PLUGIN_ROOT), capture_output=True, text=True, check=False,
        ).stdout
        if listing:
            self.assertTrue(listing.startswith("100755"))


class UpdateFlowTests(CoreTestCase):
    def test_every_state_is_reported_and_the_rest_update(self):
        self.adapter("a", "Alpha", present=False)
        self.adapter("b", "Beta", listings=[[]])
        self.adapter("c", "Gamma", listings=[base.AdapterError("list exited 1")])
        good = self.adapter("e", "Epsilon")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        code, out, err = self.main()
        lines = out.splitlines()
        self.assertEqual(1, code, out + err)
        self.assertIn("SKIP Alpha is not installed", lines)
        self.assertIn("SKIP Beta does not have p", lines)
        self.assertIn("FAIL Gamma could not be read: list exited 1", lines)
        self.assertIn("PASS Epsilon on p %s (%s)" % (VERSION, COMMIT[:7]), lines)

    def test_source_line_and_final_line(self):
        good = self.adapter("e", "Epsilon")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        code, out, err = self.main("--source", "https://example.invalid/r.git", "--ref", "dev")
        self.assertEqual(0, code, out + err)
        lines = out.splitlines()
        self.assertEqual(
            "SOURCE p %s at %s from https://example.invalid/r.git dev" % (VERSION, COMMIT[:7]),
            lines[0],
        )
        self.assertEqual(
            "PASS p update verified at %s (%s); start new sessions to load it"
            % (VERSION, COMMIT[:7]),
            lines[-1],
        )
        self.assertEqual([("https://example.invalid/r.git", "dev")], self.source.remote_ref)

    def test_defaults_come_from_the_source_store(self):
        good = self.adapter("e", "Epsilon")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        code, out, _ = self.main()
        self.assertEqual(0, code)
        self.assertEqual([("https://example.invalid/p.git", "main")], self.source.remote_ref)
        self.assertIn("from https://example.invalid/p.git main", out.splitlines()[0])

    def test_a_local_path_source_prints_only_its_final_name(self):
        good = self.adapter("e", "Epsilon")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        remote = self.tmp / "work" / "checkout"
        code, out, err = self.main("--source", str(remote))
        self.assertEqual(0, code, err)
        self.assertEqual(
            "SOURCE p %s at %s from checkout main" % (VERSION, COMMIT[:7]), out.splitlines()[0]
        )
        self.assertEqual([(str(remote), "main")], self.source.remote_ref)

    def test_failed_read_and_failed_install_fail_while_others_pass(self):
        unreadable = self.adapter("a", "Alpha", listings=[base.AdapterError("bad json")])
        broken = self.adapter("b", "Beta", install_error="plugin add exited 1")
        good = self.adapter("c", "Gamma")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        code, out, err = self.main()
        lines = out.splitlines()
        self.assertEqual(1, code, out + err)
        self.assertIn("FAIL Alpha could not be read: bad json", lines)
        self.assertIn("FAIL Beta: plugin add exited 1", lines)
        self.assertIn("PASS Gamma on p %s (%s)" % (VERSION, COMMIT[:7]), lines)
        self.assertEqual([], unreadable.installs)
        self.assertEqual(1, len(good.installs))
        self.assertEqual([], broken.finishes)
        self.assertNotIn("PASS p update verified", out)

    def test_same_version_with_a_changed_file_fails(self):
        changed = self.adapter("a", "Alpha", after="changed")
        changed.listings = [[changed.make_copy("1.0.0")], "after"]
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn(
            "FAIL Alpha ended on %s, 1 files differ from the obtained copy" % VERSION,
            out.splitlines(),
        )
        self.assertEqual([], changed.finishes)

    def test_a_file_missing_from_the_copy_counts_as_a_difference(self):
        gone = self.adapter("a", "Alpha", after="extra-missing")
        gone.listings = [[gone.make_copy("1.0.0")], "after"]
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn("1 files differ from the obtained copy", out)

    def test_a_copy_that_vanished_after_install_fails(self):
        gone = self.adapter("a", "Alpha", after="none")
        gone.listings = [[gone.make_copy("1.0.0")], "after"]
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn("FAIL Alpha: p is no longer installed", out.splitlines())

    def test_wrong_version_with_identical_files_fails(self):
        odd = self.adapter("a", "Alpha")
        stale = odd.make_copy("1.5.0")
        shutil.copytree(self.source.plugin_dir, Path(stale.root), dirs_exist_ok=True)
        odd.listings = [[odd.make_copy("1.0.0")], [stale]]
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn("FAIL Alpha ended on 1.5.0, 0 files differ", out)

    def test_install_receives_the_obtained_source_and_prior_copies(self):
        good = self.adapter("a", "Alpha")
        before = [good.make_copy("1.0.0")]
        good.listings = [before, "after"]
        self.main()
        exe, source, copies = good.installs[0]
        self.assertEqual("exe-a", exe)
        self.assertEqual(self.source.obtained, source)
        self.assertEqual(before, copies)

    def test_context_carries_runner_environment_stream_and_prefix(self):
        good = self.adapter("a", "Alpha")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        self.main()
        ctx = good.contexts[0]
        self.assertEqual("P_UPDATE_", ctx.prefix)
        self.assertFalse(ctx.dry_run)
        self.assertIs(os.environ, ctx.env)
        self.update.RUN = None
        ctx.run(["tool", "x"])
        self.assertEqual(["tool", "x"], self.runs[-1])

    def test_a_harness_that_needs_recovery_is_updated_though_it_lists_no_p(self):
        recover = self.adapter("a", "Alpha", recovery=True, listings=[[], "after"])
        code, out, err = self.main()
        self.assertEqual(0, code, out + err)
        self.assertEqual(1, len(recover.installs))
        self.assertEqual([], recover.installs[0][2])
        self.assertEqual(1, len(recover.finishes))
        self.assertIn("PASS Alpha on p", out)
        self.assertNotIn("does not have p", out)

    def test_recovery_that_is_not_needed_leaves_the_skip(self):
        idle = self.adapter("a", "Alpha", recovery=False, listings=[[]])
        other = self.adapter("b", "Beta", listings=[[]])
        code, out, err = self.main()
        self.assertEqual(2, code)
        self.assertEqual([], idle.installs + other.installs)

    def test_no_harness_with_p_exits_two_and_changes_nothing(self):
        self.adapter("a", "Alpha", present=False)
        self.adapter("b", "Beta", listings=[[]])
        code, out, err = self.main()
        self.assertEqual(2, code)
        self.assertIn("p update: no available harness has p installed", err)
        self.assertIn("SKIP Beta does not have p", out)
        self.assertNotIn("prune", self.source.events)
        self.assertEqual([], self.doctor_calls)

    def test_nothing_with_p_and_an_unreadable_harness_exits_one(self):
        self.adapter("a", "Alpha", listings=[base.AdapterError("bad")])
        self.adapter("b", "Beta", listings=[[]])
        code, out, err = self.main()
        self.assertEqual(1, code)
        self.assertNotIn("no available harness", err)

    def test_held_lock_exits_two_and_obtains_nothing(self):
        good = self.adapter("a", "Alpha")
        self.source.held = True
        code, out, err = self.main()
        self.assertEqual(2, code)
        self.assertIn("p update: another p update is running", err)
        self.assertNotIn("obtain", self.source.events)
        self.assertEqual([], good.installs)

    def test_source_failure_exits_two_with_nothing_changed(self):
        good = self.adapter("a", "Alpha")
        self.source.fail_with = "remote not reachable"
        code, out, err = self.main()
        self.assertEqual(2, code)
        self.assertIn("p update: remote not reachable", err)
        self.assertIn("p update: nothing was changed", err)
        self.assertEqual([], good.installs)
        self.assertEqual([], good.contexts)

    def test_update_without_hard_links(self):
        from unittest.mock import patch
        self.source.lock = real_source.lock
        path = self.source.state / real_source.LOCK_NAME
        open_file = os.open

        def checked_open(name, flags, *args, **kwargs):
            if Path(name) == path and flags & os.O_CREAT:
                self.fail("fallback exposed an empty sentinel before writing its marker")
            return open_file(name, flags, *args, **kwargs)

        publish = real_source._publish_lock

        def interrupted_publish(*args):
            with patch.object(os, "open", side_effect=checked_open):
                publish(*args)
            raise SystemExit

        windows_error = OSError(errno.EINVAL, "unsupported")
        windows_error.winerror = 50
        for error in (OSError(errno.EOPNOTSUPP, "operation not supported"), windows_error):
            with self.subTest(error=error), patch.object(os, "link", side_effect=error):
                with self.source.lock(self.source.state):
                    self.assertEqual(b"polstools source update lock v2\n", path.read_bytes())
                # Leave the state an interrupted publisher would leave after
                # the exclusive rename, then recover through the update command.
                with self.assertRaises(SystemExit):
                    with patch.object(real_source, "_publish_lock", side_effect=interrupted_publish):
                        with self.source.lock(self.source.state):
                            self.fail("entered interrupted publication")
                self.assertEqual(b"polstools source update lock v2\n", path.read_bytes())
                adapter = self.adapter("a", "Alpha")
                adapter.listings = [[adapter.make_copy("1.0.0")], "after"]
                code, _, err = self.main()
                self.assertEqual(0, code, err)
                self.adapters.clear()
                self.assertFalse(path.exists())
                self.assertEqual([], list(path.parent.glob(".update-intent-*")))

        def competing_writer(name, destination):
            Path(destination).touch(exist_ok=False)
            raise OSError(errno.EOPNOTSUPP, "operation not supported")

        with patch.object(os, "link", side_effect=competing_writer):
            with self.assertRaises(real_source.LockHeld), self.source.lock(self.source.state):
                self.fail("entered a contended lock")
        self.assertEqual(b"", path.read_bytes())
        self.assertEqual([], list(path.parent.glob(".update-intent-*")))

    def test_the_lock_covers_the_whole_run(self):
        good = self.adapter("a", "Alpha")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        self.main()
        events = self.source.events
        self.assertEqual(["lock", "obtain"], events[:2])
        self.assertEqual("unlock", events[-1])
        self.assertLess(events.index("prune"), events.index("doctor"))


class FinishAndDoctorTests(CoreTestCase):
    def passing(self, **kwargs):
        adapter = self.adapter("a", "Alpha", **kwargs)
        adapter.listings = [[adapter.make_copy("1.0.0")], "after"]
        return adapter

    def test_scoped_child_failure_reports_setup_directory_and_diagnostics(self):
        self.passing()
        (Path(self.source.plugin_dir) / "bin/p-setup").touch()
        ordinary = self.update.RUN
        def fail_setup(argv, **kwargs):
            if "reconcile" in argv:
                return subprocess.CompletedProcess(argv, 1, "unresolved target", "owned entry changed")
            return ordinary(argv, **kwargs)
        self.update.RUN = fail_setup
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn(str(self.update.setup_root()), out)
        self.assertIn("owned entry changed", out)
        self.assertIn("unresolved target", out)

    def test_scoped_child_timeout_leaves_all_snapshots_and_runs_doctor(self):
        self.passing()
        (Path(self.source.plugin_dir) / "bin/p-setup").write_text("# fixture\n", encoding="utf-8")
        ordinary = self.update.RUN
        seen = []
        def timeout(argv, **kwargs):
            if "reconcile" in argv:
                self.assertIn("lock", self.source.events)
                self.assertNotIn("unlock", self.source.events)
                self.assertGreater(kwargs["timeout"], 0)
                seen.append(json.loads(argv[-1]))
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return ordinary(argv, **kwargs)
        self.update.RUN = timeout
        code, out, _ = self.main()
        self.assertEqual((1, [[]]), (code, seen))
        self.assertNotIn("prune", self.source.events)
        self.assertEqual(self.doctor_calls, [self.source.obtained])
        self.assertIn("scoped setup reconciliation", out)

    def test_unreadable_setup_record_prevents_pruning(self):
        self.passing()
        root = self.update.setup_root()
        root.mkdir()
        journal = root / "ownership.json"
        journal.write_bytes(b"unfinished")
        code, _, _ = self.main()
        self.assertEqual(1, code)
        self.assertNotIn("prune", self.source.events)
        self.assertEqual(b"unfinished", journal.read_bytes())

    def test_doctor_runs_from_the_obtained_copy_after_prune(self):
        self.passing()
        code, out, err = self.main()
        self.assertEqual(0, code, out + err)
        self.assertEqual([self.source.obtained], self.doctor_calls)
        self.assertEqual(["lock", "obtain", "prune", "doctor", "unlock"], self.source.events)

    def test_doctor_flag_gives_exit_one(self):
        self.passing()
        self.doctor_code = 1
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertNotIn("PASS p update verified", out)

    def test_doctor_that_could_not_run_gives_exit_one(self):
        self.passing()
        self.doctor_code = 2
        code, _, _ = self.main()
        self.assertEqual(1, code)

    def test_finish_lines_print_and_a_flag_gives_exit_one(self):
        adapter = self.passing(finish_lines=["PASS status synced", "FLAG sync wanted"])
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertIn("PASS status synced", out.splitlines())
        self.assertIn("FLAG sync wanted", out.splitlines())
        self.assertEqual(1, len(adapter.finishes))

    def test_finish_fail_line_gives_exit_one(self):
        self.passing(finish_lines=["FAIL could not sync"])
        code, _, _ = self.main()
        self.assertEqual(1, code)

    def test_clean_finish_lines_keep_exit_zero(self):
        self.passing(finish_lines=["PASS status synced", "SKIP nothing to sync"])
        code, _, _ = self.main()
        self.assertEqual(0, code)

    def test_finish_only_runs_for_adapters_that_passed(self):
        bad = self.adapter("b", "Beta", after="changed")
        bad.listings = [[bad.make_copy("1.0.0")], "after"]
        good = self.passing()
        self.main()
        self.assertEqual([], bad.finishes)
        self.assertEqual(1, len(good.finishes))

    def test_prune_keeps_the_snapshot_and_every_copy_root(self):
        adapter = self.passing()
        self.main()
        copy_root = adapter.make_copy().root
        self.assertIn(str(self.source.obtained.repo_root), self.source.pruned_keep)
        self.assertIn(str(copy_root), self.source.pruned_keep)

    def test_prune_is_told_every_root_read_before_and_after_install(self):
        adapter = self.adapter("a", "Alpha")
        before = adapter.make_copy("1.0.0")
        after = adapter.make_copy("2.0.0")
        adapter.listings = [[before], [after]]
        self.main()
        self.assertEqual(
            {str(self.source.obtained.repo_root), before.root, after.root},
            self.source.pruned_keep,
        )

    def test_a_failed_install_still_protects_what_the_harness_may_load(self):
        broken = self.adapter("a", "Alpha", install_error="plugin add exited 1")
        before = broken.make_copy("1.0.0")
        left = broken.make_copy("1.5.0")
        broken.listings = [[before], [left]]
        good = self.passing_beta()
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertNotIn("prune", self.source.events)
        self.assertIsNone(self.source.pruned_keep)

    def passing_beta(self):
        good = self.adapter("b", "Beta")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        return good

    def test_an_unreadable_harness_means_nothing_is_pruned(self):
        self.adapter("a", "Alpha", listings=[base.AdapterError("bad json")])
        self.passing_beta()
        code, out, _ = self.main()
        self.assertEqual(1, code)
        self.assertNotIn("prune", self.source.events)
        self.assertIsNone(self.source.pruned_keep)

    def test_a_harness_unreadable_after_install_means_nothing_is_pruned(self):
        self.adapter("a", "Alpha", listings=[[self.make_alpha_copy()], base.AdapterError("gone")])
        self.main()
        self.assertNotIn("prune", self.source.events)

    def make_alpha_copy(self):
        return FixtureAdapter("tmp", "Tmp", self.tmp, self.source).make_copy("1.0.0")

    def test_finish_receives_the_copies_read_after_install(self):
        adapter = self.passing()
        self.main()
        self.assertEqual([[adapter.make_copy()]], adapter.finishes)
        self.assertNotEqual(adapter.make_copy("1.0.0"), adapter.finishes[0][0])

    def test_a_prune_failure_is_flagged_without_a_path(self):
        self.passing()
        self.source.prune_fail = "could not prune"
        code, out, err = self.main()
        self.assertEqual(1, code)
        self.assertIn("could not prune", out + err)

    def test_run_doctor_streams_output_and_returns_its_code(self):
        update = load_update()
        seen = []

        class Result:
            returncode = 1
            stdout = "[FAIL] version\nRESULT: flagged\n"
            stderr = "private diagnostic"

        def runner(argv, **kwargs):
            seen.append(list(argv))
            return Result()

        stream = io.StringIO()
        source = base.Source("repo-dir", str(Path("repo-dir") / "plugins" / "p"), "m", "1", COMMIT)
        code = update.run_doctor(source, runner=runner, stream=stream)
        self.assertEqual(1, code)
        self.assertEqual(Result.stdout, stream.getvalue())
        self.assertEqual(
            [sys.executable, "-B", str(Path("repo-dir") / "plugins" / "p" / "bin" / "p-doctor"),
             "--repo-root", "repo-dir"],
            seen[0],
        )

    def test_run_doctor_clean_exit_is_zero(self):
        update = load_update()

        class Result:
            returncode = 0
            stdout = "RESULT: clean\n"

        source = base.Source("r", "r/plugins/p", "m", "1", COMMIT)
        stream = io.StringIO()
        self.assertEqual(0, update.run_doctor(source, runner=lambda *a, **k: Result(), stream=stream))


class DryRunTests(CoreTestCase):
    def test_dry_run_plans_without_obtaining_locking_or_installing(self):
        adapter = self.adapter("a", "Alpha")
        adapter.listings = [[adapter.make_copy("1.0.0")]]
        shutil.rmtree(self.source.state)
        code, out, err = self.main("--dry-run")
        self.assertEqual(0, code, out + err)
        self.assertEqual(["resolve"], self.source.events)
        self.assertFalse(self.source.state.exists())
        self.assertEqual([], self.doctor_calls)
        self.assertEqual([], adapter.finishes)
        self.assertTrue(adapter.contexts[0].dry_run)
        self.assertEqual(1, len(adapter.installs))
        self.assertEqual([], self.runs)
        lines = out.splitlines()
        self.assertEqual(
            "SOURCE p (not obtained) at %s from https://example.invalid/p.git main" % COMMIT[:7],
            lines[0],
        )
        self.assertTrue(any(line.startswith("PLAN tool install") for line in lines))
        installed_source = adapter.installs[0][1]
        self.assertEqual(COMMIT, installed_source.commit)
        self.assertEqual(
            str(self.source.state / "marketplace" / "snapshots" / COMMIT / "plugins" / "p"),
            str(installed_source.plugin_dir),
        )

    def test_dry_run_still_reports_a_harness_that_fails(self):
        self.adapter("a", "Alpha", install_error="would not install")
        code, out, _ = self.main("--dry-run")
        self.assertEqual(1, code)
        self.assertIn("FAIL Alpha: would not install", out)

    def test_dry_run_needs_no_lock(self):
        self.adapter("a", "Alpha")
        self.source.held = True
        code, _, err = self.main("--dry-run")
        self.assertEqual(0, code, err)


class OutputTests(CoreTestCase):
    def test_no_output_names_a_local_directory(self):
        good = self.adapter("a", "Alpha")
        good.listings = [[good.make_copy("1.0.0")], "after"]
        changed = self.adapter("b", "Beta", after="changed")
        changed.listings = [[changed.make_copy("1.0.0")], "after"]
        self.adapter("c", "Gamma", listings=[base.AdapterError("unreadable")])
        self.adapter("d", "Delta", present=False)
        runs = [("",), ("--dry-run",), ("--source", str(self.tmp / "checkout"))]
        for argv in runs:
            code, out, err = self.main(*[a for a in argv if a])
            for text in (out, err):
                self.assertNotIn(str(self.tmp), text)
                self.assertNotIn(str(self.tmp).replace("\\", "/"), text)


FAKE_CLI_SOURCE = r'''
import json
import os
import shutil
import stat
import sys


def _force_rmtree(path):
    def writable(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    shutil.rmtree(path, onerror=writable)


def _version(folder):
    with open(os.path.join(folder, "plugin.json"), encoding="utf-8") as handle:
        return json.load(handle)["version"]


def _catalog_folder(market, relative):
    with open(os.path.join(market, relative), encoding="utf-8") as handle:
        catalog = json.load(handle)
    entry = next(item for item in catalog["plugins"] if item["name"] == "p")
    source = entry["source"]
    if isinstance(source, dict):
        source = source["path"]
    return os.path.normpath(os.path.join(market, source))


def _replace_tree(source, target):
    if os.path.exists(target):
        _force_rmtree(target)
    shutil.copytree(source, target)


def handle(kind, args, state_path):
    """Answer one harness command from the state file; return (code, stdout)."""
    with open(state_path, encoding="utf-8") as handle_:
        state = json.load(handle_)
    mine = state[kind]
    args = list(args)
    out, code, changed = "", 0, True
    if kind == "claude":
        if args == ["plugin", "list", "--json"]:
            changed = False
            out = json.dumps([{
                "id": "p@polstools", "version": mine["version"], "scope": "user",
                "readFromFolder": mine["folder"], "installPath": mine["folder"],
            }] if mine["installed"] else [])
        elif args == ["plugin", "marketplace", "list", "--json"]:
            changed = False
            out = json.dumps([{"name": "polstools", "source": "directory", "path": mine["market"]}]
                             if mine["market"] else [])
        elif args[:3] == ["plugin", "marketplace", "add"]:
            mine["market"] = args[3]
        elif args == ["plugin", "marketplace", "update", "polstools"]:
            changed = False
        elif args[:3] == ["plugin", "update", "p@polstools"]:
            mine["folder"] = _catalog_folder(mine["market"], os.path.join(".claude-plugin", "marketplace.json"))
            mine["version"] = _version(mine["folder"])
        else:
            code, changed = 2, False
    elif kind == "codex":
        cache = os.path.join(os.environ["CODEX_HOME"], "plugins", "cache", "polstools", "p")
        if args == ["plugin", "list", "--marketplace", "polstools", "--json"]:
            changed = False
            out = json.dumps({"installed": [{
                "pluginId": "p@polstools", "name": "p", "version": mine["version"],
                "marketplaceName": "polstools",
            }] if mine["installed"] else []})
        elif args == ["plugin", "marketplace", "list", "--json"]:
            changed = False
            out = json.dumps({"marketplaces": [{"name": "polstools", "root": mine["market"]}]
                              if mine["market"] else []})
        elif args == ["plugin", "marketplace", "remove", "polstools"]:
            mine["market"] = None
        elif args[:3] == ["plugin", "marketplace", "add"]:
            mine["market"] = args[3]
        elif args == ["plugin", "remove", "p@polstools"]:
            mine["installed"] = False
        elif args == ["plugin", "add", "p@polstools"]:
            if mine.get("fail_add"):
                code, changed = 1, False
            else:
                folder = _catalog_folder(mine["market"], os.path.join(".agents", "plugins", "marketplace.json"))
                mine["version"] = _version(folder)
                _replace_tree(folder, os.path.join(cache, mine["version"]))
                mine["installed"] = True
        else:
            code, changed = 2, False
    elif kind == "agy":
        if args == ["plugin", "list", "--json"]:
            changed = False
            out = json.dumps([{"name": "p", "enabled": True, "path": mine["path"]}]
                             if mine["installed"] else [])
        elif args[:2] == ["plugin", "install"]:
            target = os.path.join(os.path.dirname(state_path), "agy-installed", "p")
            _replace_tree(args[2], target)
            mine["path"], mine["installed"] = target, True
        else:
            code, changed = 2, False
    else:
        code, changed = 2, False
    if changed:
        with open(state_path, "w", encoding="utf-8") as handle_:
            json.dump(state, handle_)
    return code, out
'''

FAKE_CLI_MAIN = '''
if __name__ == "__main__":
    status, text = handle(sys.argv[1], sys.argv[3:], sys.argv[2])
    sys.stdout.write(text)
    sys.exit(status)
'''

FIXTURE_FILES = {
    "bin/p-doctor": "#!/usr/bin/env python3\nprint('RESULT: clean')\n",
    "bin/statusline-ctl": "#!/usr/bin/env python3\nraise SystemExit(0)\n",
    "skills/a/SKILL.md": "fixture skill\n",
}


def force_rmtree(path):
    def writable(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(str(path), onerror=writable)


def git(repo, *args):
    done = subprocess.run(
        ["git", "-c", "user.name=fixture", "-c", "user.email=fixture" + "@" + "example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=str(repo), check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return done.stdout.strip()


def build_fixture_repo(repo):
    """A real local git repository holding a valid minimal p and both catalogs."""
    repo = Path(repo)
    write_plugin(repo / "plugins" / "p", VERSION, FIXTURE_FILES)
    for relative, source in (
        (".claude-plugin/marketplace.json", "./plugins/p"),
        (".agents/plugins/marketplace.json", {"source": "local", "path": "./plugins/p"}),
    ):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "polstools", "plugins": [
            {"name": "p", "source": source}]}), encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    return git(repo, "rev-parse", "HEAD")


def seed_machine(root, state_path, codex_home):
    """Every fake harness starts on an older p, installed from elsewhere."""
    root = Path(root)
    old = {}
    for kind in ("claude", "codex", "agy"):
        old[kind] = write_plugin(root / "old" / kind, "1.0.0", {"skills/a/SKILL.md": "old\n"})
    foreign = root / "foreign-market"
    foreign.mkdir(parents=True, exist_ok=True)
    cache = Path(codex_home) / "plugins" / "cache" / "polstools" / "p" / "1.0.0"
    cache.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(old["codex"]), str(cache))
    Path(state_path).parent.mkdir(parents=True, exist_ok=True)
    Path(state_path).write_text(json.dumps({
        "claude": {"installed": True, "version": "1.0.0", "folder": str(old["claude"]),
                   "market": str(foreign)},
        "codex": {"installed": True, "version": "1.0.0", "market": str(foreign)},
        "agy": {"installed": True, "path": str(old["agy"])},
    }), encoding="utf-8")


def edit_state(state_path, change):
    path = Path(state_path)
    state = json.loads(path.read_text(encoding="utf-8"))
    change(state)
    path.write_text(json.dumps(state), encoding="utf-8")


class Machine(FakeHarness):
    """FakeHarness whose three CLIs keep state, and whose git is real."""

    KINDS = ("claude", "codex", "agy")

    def __init__(self, root):
        super().__init__(root)
        self.state_path = self.root / "fake-state.json"
        self.namespace = {}
        exec(compile(FAKE_CLI_SOURCE, "fake_cli", "exec"), self.namespace)
        self.git_calls = []

    def __call__(self, argv, **kwargs):
        name = Path(str(argv[0])).name
        if name == "git":
            self.git_calls.append([str(item) for item in argv[1:]])
            return common.run_utf8(argv, **kwargs)
        if name in self.KINDS:
            args = [str(item) for item in argv[1:]]
            self.calls.append((name,) + tuple(args))
            code, out = self.namespace["handle"](name, args, str(self.state_path))
            return subprocess.CompletedProcess(list(argv), code, out, "")
        return super().__call__(argv, **kwargs)

    def clones(self):
        return [call for call in self.git_calls if "clone" in call]


class IntegrationTests(unittest.TestCase):
    """The core and the three real adapters together, with fake harness CLIs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(force_rmtree, self.tmp)
        self.machine = Machine(self.tmp / "machine")
        self.codex_home = self.machine.home / ".codex"
        self.state = self.tmp / "state"
        env = self.machine.env("P_UPDATE_")
        env.update(LOCALAPPDATA=str(self.tmp / "local"), XDG_STATE_HOME=str(self.tmp / "setup-state"))
        env["P_UPDATE_STATE_DIR"] = str(self.state)
        patch = patched_env(env)
        patch.__enter__()
        self.addCleanup(patch.__exit__)
        seed_machine(self.tmp / "machine", self.machine.state_path, self.codex_home)
        self.repo = self.tmp / "remote-checkout"
        self.repo.mkdir()
        self.commit = build_fixture_repo(self.repo)
        self.update = load_update()
        self.update.RUN = self.machine
        self.doctor_calls = []

        def doctor(source, **kwargs):
            self.doctor_calls.append(source)
            return 0

        self.update.run_doctor = doctor

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.update.main(["--source", str(self.repo)] + list(argv))
        return code, out.getvalue(), err.getvalue()

    def passes(self):
        return ["PASS %s on p %s (%s)" % (label, VERSION, self.commit[:7])
                for label in ("Antigravity", "Claude Code", "Codex")]

    def fake_state(self):
        return json.loads(self.machine.state_path.read_text(encoding="utf-8"))

    def test_all_three_harnesses_end_on_the_fixture_commit(self):
        code, out, err = self.main()
        lines = out.splitlines()
        self.assertEqual(0, code, out + err)
        self.assertEqual("SOURCE p %s at %s from remote-checkout main" % (VERSION, self.commit[:7]),
                         lines[0])
        self.assertEqual(self.passes(), [line for line in lines if line.startswith("PASS ")
                                         and " on p " in line])
        state = self.fake_state()
        self.assertEqual(VERSION, state["claude"]["version"])
        self.assertEqual(VERSION, state["codex"]["version"])
        self.assertTrue(Path(state["agy"]["path"]).is_dir())
        self.assertEqual(1, len(self.doctor_calls))
        self.assertEqual(self.commit, self.doctor_calls[0].commit)
        self.assertNotIn(str(self.tmp), out + err)

    def test_the_old_codex_cache_copy_is_still_there_afterwards(self):
        self.main()
        cache = self.codex_home / "plugins" / "cache" / "polstools" / "p"
        self.assertTrue((cache / "1.0.0").is_dir())
        self.assertTrue((cache / VERSION).is_dir())

    def test_a_rerun_at_the_same_commit_clones_nothing_and_passes_again(self):
        first = self.main()
        clones = len(self.machine.clones())
        self.assertEqual(1, clones)
        code, out, err = self.main()
        self.assertEqual(0, code, out + err)
        self.assertEqual(clones, len(self.machine.clones()))
        self.assertEqual(first[1].splitlines()[0], out.splitlines()[0])
        for line in self.passes():
            self.assertIn(line, out.splitlines())

    def test_codex_add_failing_after_remove_fails_only_codex_and_the_next_run_recovers(self):
        edit_state(self.machine.state_path, lambda s: s["codex"].update(fail_add=True))
        code, out, err = self.main()
        lines = out.splitlines()
        self.assertEqual(1, code, out + err)
        self.assertTrue(any(line.startswith("FAIL Codex: ") for line in lines), out)
        self.assertIn(self.passes()[0], lines)
        self.assertIn(self.passes()[1], lines)
        self.assertNotIn(self.passes()[2], lines)
        marker = self.codex_home / "p-update" / "codex-readd-pending"
        self.assertTrue(marker.is_file())
        self.assertFalse(self.fake_state()["codex"]["installed"])

        edit_state(self.machine.state_path, lambda s: s["codex"].update(fail_add=False))
        mark = len(self.machine.calls)
        code, out, err = self.main()
        self.assertEqual(0, code, out + err)
        for line in self.passes():
            self.assertIn(line, out.splitlines())
        self.assertFalse(marker.exists())
        codex_calls = [call for call in self.machine.calls[mark:] if call[0] == "codex"]
        self.assertIn(("codex", "plugin", "add", "p@polstools"), codex_calls)
        self.assertNotIn(("codex", "plugin", "remove", "p@polstools"), codex_calls)

    def test_a_failed_codex_install_keeps_its_old_cache_copy(self):
        edit_state(self.machine.state_path, lambda s: s["codex"].update(fail_add=True))
        self.main()
        cache = self.codex_home / "plugins" / "cache" / "polstools" / "p"
        self.assertTrue((cache / "1.0.0").is_dir())

    @unittest.skipUnless(os.name == "nt", "requires Windows short names and junctions")
    def test_update_with_short_profile_path(self):
        import ctypes
        import venv
        from unittest.mock import patch
        from external_state import UnsafePath, fixed_external
        from setup_bundle import pin_python
        from setup_inventory import codex_inventory_reader

        profile = self.tmp.resolve() / "long profile directory"
        profile.mkdir()
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(profile), buffer, len(buffer))
        self.assertTrue(0 < size < len(buffer))
        short = Path(buffer.value)
        if short.name == profile.name:
            self.skipTest("volume has no short alias for the test directory")

        self.assertEqual(profile / "new/state", fixed_external(short / "new/state"))
        runtime = short / "roaming/uv/python/test-runtime"
        venv.EnvBuilder(symlinks=False).create(runtime)
        python = runtime / "Scripts/python.exe"
        reader = short / "local/Programs/tools/codex.exe"
        reader.parent.mkdir(parents=True)
        reader.write_bytes(b"MZ")
        with patch.dict(os.environ, home_vars(short), POLSTOOLS_PYTHON=str(python),
                        P_UPDATE_CODEX=str(reader)), contextlib.chdir(short):
            with patch.object(sys, "executable", ""):
                self.assertEqual(python.resolve(), pin_python())
            self.assertEqual(str(reader.resolve()), codex_inventory_reader())

        with patch.dict(os.environ, LOCALAPPDATA=str(short / "local"),
                        P_UPDATE_STATE_DIR=str(short / "update")):
            code, out, err = self.main()
            self.assertEqual(0, code, out + err)
            self.assertTrue((profile / "update/marketplace").is_dir())

        for destination in (profile / "local", self.repo):
            junction = short / "link"
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", junction, destination],
                           check=True, capture_output=True)
            try:
                with self.assertRaises(UnsafePath):
                    fixed_external(junction / "missing")
            finally:
                junction.rmdir()

    def test_the_updater_hands_every_adapter_the_obtained_copy_as_the_source(self):
        seen = []
        for adapter in self.update.DISCOVER():
            original = adapter.install

            def spy(ctx, exe, source, copies, _orig=original):
                seen.append(source)
                return _orig(ctx, exe, source, copies)

            adapter.install = spy
            self.addCleanup(delattr, adapter, "install")
        self.main()
        self.assertEqual(3, len(seen))
        for source in seen:
            self.assertEqual(self.commit, source.commit)
            self.assertEqual(VERSION, source.version)
            self.assertTrue((Path(source.plugin_dir) / "plugin.json").is_file())
            self.assertEqual((self.state / "marketplace").resolve(), Path(source.marketplace_root))


class JoinedProcessTests(unittest.TestCase):
    """The shipped entry point, run for real against the real source store and adapters."""

    def _fake_cli(self, directory, kind, state_path):
        script = directory / "fake_cli.py"
        if not script.exists():
            script.write_text(FAKE_CLI_SOURCE + FAKE_CLI_MAIN, encoding="utf-8")
        if os.name == "nt":
            path = directory / (kind + ".cmd")
            path.write_text('@"%s" "%s" %s "%s" %%*\r\n' % (sys.executable, script, kind, state_path),
                            encoding="utf-8")
        else:
            path = directory / kind
            path.write_text('#!/bin/sh\nexec "%s" "%s" %s "%s" "$@"\n'
                            % (sys.executable, script, kind, state_path), encoding="utf-8")
            path.chmod(0o755)
        return path

    def _responder(self, directory, kind):
        script = directory / (kind + "-responder.py")
        script.write_text(
            "import sys\n"
            "args = sys.argv[2:]\n"
            "if args[:2] == ['plugin', 'marketplace']:\n"
            "    print('{\"marketplaces\": []}')\n"
            "elif sys.argv[1] == 'claude':\n"
            "    print('[]')\n"
            "else:\n"
            "    print('{\"installed\": [], \"imports\": []}')\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            path = directory / (kind + ".cmd")
            path.write_text('@"%s" "%s" %s %%*\r\n' % (sys.executable, script, kind), encoding="utf-8")
        else:
            path = directory / kind
            path.write_text('#!/bin/sh\nexec "%s" "%s" %s "$@"\n' % (sys.executable, script, kind),
                            encoding="utf-8")
            path.chmod(0o755)
        return path

    def _env(self, tmp, executables):
        env = dict(os.environ)
        home = tmp / "home"
        home.mkdir(exist_ok=True)
        env.update(home_vars(str(home)), LOCALAPPDATA=str(home / "local"), XDG_STATE_HOME=str(home / "state"))
        env["P_UPDATE_STATE_DIR"] = str(tmp / "state")
        env["CODEX_HOME"] = str(home / ".codex")
        env["P_CODEX_CONFIG_FILE"] = str(home / ".codex" / "config.toml")
        for name, path in executables.items():
            env["P_UPDATE_" + name.upper()] = str(path)
        return env

    def _launch(self, env, *argv):
        sh = shutil.which("sh")
        if sh is None or shutil.which("git") is None:
            self.skipTest("needs sh and git")
        return subprocess.run(
            [sh, str(LAUNCHER), str(UPDATE_PATH), *argv],
            env=env, capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def test_dry_run_through_the_launcher_with_a_local_remote(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(force_rmtree, tmp)
        repo = tmp / "remote-checkout"
        repo.mkdir()
        commit = build_fixture_repo(repo)
        bins = tmp / "bins"
        bins.mkdir()
        env = self._env(tmp, {n: self._responder(bins, n) for n in ("claude", "codex", "agy")})
        completed = self._launch(env, "--dry-run", "--source", str(repo))
        output = completed.stdout + completed.stderr
        self.assertEqual(2, completed.returncode, output)
        self.assertIn("SOURCE p (not obtained) at %s from %s main" % (commit[:7], repo.name),
                      completed.stdout.splitlines())
        for adapter in registry.discover():
            if adapter.name in ("claude", "codex", "agy"):
                self.assertIn("SKIP %s does not have p" % adapter.label,
                              completed.stdout.splitlines())
        self.assertNotIn(str(tmp), output)
        self.assertNotIn(str(tmp).replace("\\", "/"), output)
        self.assertFalse((tmp / "state").exists())

    def test_git_local_setup_root_fails_before_update(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(force_rmtree, tmp)
        repo = tmp / "checkout"
        repo.mkdir()
        build_fixture_repo(repo)
        bins = tmp / "bins"
        bins.mkdir()
        state = tmp / "fake" / "state.json"
        seed_machine(state.parent, state, tmp / "home" / ".codex")
        env = self._env(tmp, {n: self._fake_cli(bins, n, state)
                              for n in ("claude", "codex", "agy")})
        env["POLSTOOLS_STATE_DIR"] = str(repo / "setup")

        def installed_files():
            return {p: p.read_bytes() for root in (state.parent, tmp / "home")
                    for p in root.rglob("*") if p.is_file()}

        before = installed_files()
        result = self._launch(env, "--source", str(repo))
        self.assertNotEqual(0, result.returncode)
        self.assertIn("invalid setup directory or registry", result.stderr)
        self.assertEqual(before, installed_files())
        for key in ("P_UPDATE_STATE_DIR", "LOCALAPPDATA", "XDG_STATE_HOME"):
            self.assertFalse(Path(env[key]).exists(), key)

    def test_a_real_update_through_the_launcher(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(force_rmtree, tmp)
        repo = tmp / "remote-checkout"
        repo.mkdir()
        commit = build_fixture_repo(repo)
        bins = tmp / "bins"
        bins.mkdir()
        state_path = tmp / "fake" / "state.json"
        seed_machine(tmp / "fake", state_path, tmp / "home" / ".codex")
        env = self._env(tmp, {n: self._fake_cli(bins, n, state_path)
                              for n in ("claude", "codex", "agy")})
        completed = self._launch(env, "--source", str(repo))
        output = completed.stdout + completed.stderr
        lines = completed.stdout.splitlines()
        self.assertEqual(0, completed.returncode, output)
        self.assertEqual("SOURCE p %s at %s from %s main" % (VERSION, commit[:7], repo.name), lines[0])
        for adapter in registry.discover():
            if adapter.name in ("claude", "codex", "agy"):
                self.assertIn("PASS %s on p %s (%s)" % (adapter.label, VERSION, commit[:7]), lines)
        self.assertIn("RESULT: clean", lines)
        self.assertNotIn(str(tmp), output)
        self.assertNotIn(str(tmp).replace("\\", "/"), output)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(VERSION, state["claude"]["version"])
        self.assertEqual(VERSION, state["codex"]["version"])


class PackagingTests(unittest.TestCase):
    def test_update_skill_and_activation_are_packaged(self):
        skill = SKILL_PATH.read_text(encoding="utf-8")
        self.assertIn("name: update", skill)
        self.assertIn("skill-profile-ctl check update", skill)
        self.assertIn("<plugin-root>/bin/p-update", skill)
        activation = json.loads(
            (PLUGIN_ROOT / "profiles" / "skill-activation-v1.json").read_text("utf-8")
        )
        self.assertEqual(
            {"source": "skill", "requires": ["control-plane"]},
            activation["components"]["update"],
        )

    def test_doctor_and_readme_route_updates_through_the_guard(self):
        doctor = (PLUGIN_ROOT / "bin" / "p-doctor").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("p-update", doctor)
        self.assertIn("sh plugins/p/bin/python-launcher plugins/p/bin/p-update", readme)
        self.assertIn("preserves prior Codex cache snapshots", readme)


if __name__ == "__main__":
    unittest.main()
