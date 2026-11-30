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

from p_harness import base, common, registry  # noqa: E402


class FixturePackage:
    """A throwaway adapter package in a temp directory on sys.path."""

    counter = 0

    def __init__(self, test):
        FixturePackage.counter += 1
        self.name = "fixture_adapters_%d" % FixturePackage.counter
        self.tmp = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = Path(self.tmp) / self.name
        self.dir.mkdir()
        (self.dir / "__init__.py").write_text("", encoding="utf-8")
        sys.path.insert(0, self.tmp)
        test.addCleanup(sys.path.remove, self.tmp)
        test.addCleanup(self._forget)

    def _forget(self):
        for key in [k for k in sys.modules if k == self.name or k.startswith(self.name + ".")]:
            del sys.modules[key]

    def add(self, module, body):
        (self.dir / (module + ".py")).write_text(body, encoding="utf-8")


ADAPTER_BODY = """
from p_harness.base import HarnessAdapter

class A(HarnessAdapter):
    name = %r
    label = %r

ADAPTER = A()
"""


class RegistryTests(unittest.TestCase):
    def test_discovers_fixture_adapters_sorted_by_name(self):
        pkg = FixturePackage(self)
        pkg.add("zeta", ADAPTER_BODY % ("zeta", "Zeta"))
        pkg.add("alpha", ADAPTER_BODY % ("alpha", "Alpha"))
        pkg.add("mid", ADAPTER_BODY % ("mid", "Mid"))
        found = registry.discover(pkg.name)
        self.assertEqual(["alpha", "mid", "zeta"], [a.name for a in found])

    def test_module_without_adapter_is_rejected(self):
        pkg = FixturePackage(self)
        pkg.add("good", ADAPTER_BODY % ("good", "Good"))
        pkg.add("bad", "X = 1\n")
        with self.assertRaises(registry.RegistryError) as caught:
            registry.discover(pkg.name)
        self.assertIn("bad", str(caught.exception))

    def test_shipped_package_discovers_without_error(self):
        self.assertIsInstance(registry.discover(), list)

    def test_base_defaults_do_nothing(self):
        adapter = base.HarnessAdapter()
        self.assertEqual([], adapter.finish(None, "exe", None, []))
        self.assertEqual([], adapter.doctor_checks(None, "exe", []))
        for method, args in (("locate", (None,)), ("copies", (None, "exe")),
                             ("install", (None, "exe", None, []))):
            with self.assertRaises(NotImplementedError):
                getattr(adapter, method)(*args)


class ContextTests(unittest.TestCase):
    def make(self, dry_run):
        calls = []

        def runner(argv, **kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="out", stderr="")

        out = io.StringIO()
        return base.Context(runner, dry_run, {}, out), calls, out

    def test_dry_run_records_mutating_command_and_still_runs_read(self):
        ctx, calls, out = self.make(True)
        ctx.run(["tool", "list"], False)
        done = ctx.run(["tool", "install", "p"], True)
        self.assertEqual([["tool", "list"]], calls)
        self.assertEqual(0, done.returncode)
        self.assertEqual([["tool", "install", "p"]], ctx.plan)
        self.assertIn("PLAN", out.getvalue())
        self.assertIn("install", out.getvalue())

    def test_plan_line_never_prints_a_local_directory(self):
        ctx, calls, out = self.make(True)
        target = Path.home() / "store" / "snapshots" / "abc" / "plugins" / "p"
        ctx.run([str(Path.home() / "bin" / "tool"), "install", str(target)], True)
        line = out.getvalue()
        self.assertNotIn(str(Path.home()), line)
        self.assertNotIn(Path.home().name, line)
        self.assertIn("PLAN tool install .../plugins/p", line)
        self.assertEqual(str(target), ctx.plan[0][2])

    def test_real_run_executes_mutating_command(self):
        ctx, calls, out = self.make(False)
        ctx.run(["tool", "install", "p"], True)
        self.assertEqual([["tool", "install", "p"]], calls)
        self.assertEqual([], ctx.plan)
        self.assertEqual("", out.getvalue())


class ProcessTests(unittest.TestCase):
    def test_run_utf8_decodes_text(self):
        done = common.run_utf8(
            [sys.executable, "-c",
             "import sys; sys.stdout.buffer.write(b'h\\xc3\\xa9\\r\\n')"],
            capture_output=True, text=True)
        self.assertEqual("hé\n", done.stdout)

    def test_run_utf8_raises_on_invalid_bytes(self):
        with self.assertRaises(UnicodeDecodeError):
            common.run_utf8(
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"],
                capture_output=True, text=True)

    def test_find_executable_override_and_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "tool-x"
            exe.write_text("", encoding="utf-8")
            extra = Path(tmp) / "extra-tool"
            extra.write_text("", encoding="utf-8")
            old = dict(os.environ)
            try:
                os.environ["P_TESTFIND_NOSUCH_TOOL"] = str(exe)
                self.assertEqual(
                    str(exe), common.find_executable("nosuch_tool", "P_TESTFIND_"))
                os.environ["P_TESTFIND_NOSUCH_TOOL"] = str(Path(tmp) / "missing")
                self.assertIsNone(common.find_executable("nosuch_tool", "P_TESTFIND_"))
                del os.environ["P_TESTFIND_NOSUCH_TOOL"]
                self.assertEqual(
                    str(extra),
                    common.find_executable("nosuch_tool", "P_TESTFIND_", [extra]))
                self.assertIsNone(
                    common.find_executable("nosuch_tool", "P_TESTFIND_", [Path(tmp) / "no"]))
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_find_executable_skips_unreadable_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "blocked-tool"
            readable = Path(tmp) / "readable-tool"
            readable.write_text("", encoding="utf-8")
            real_is_file = Path.is_file

            def guarded_is_file(self_path):
                if self_path == blocked:
                    raise PermissionError("access denied")
                return real_is_file(self_path)

            old = dict(os.environ)
            try:
                os.environ.pop("P_TESTFIND_NOSUCH_TOOL", None)
                with mock.patch.object(Path, "is_file", guarded_is_file):
                    self.assertEqual(
                        str(readable),
                        common.find_executable("nosuch_tool", "P_TESTFIND_", [blocked, readable]),
                    )
                    self.assertIsNone(
                        common.find_executable("nosuch_tool", "P_TESTFIND_", [blocked]),
                    )
            finally:
                os.environ.clear()
                os.environ.update(old)


class TreeTests(unittest.TestCase):
    def build(self, root, content=b"abc"):
        (root / "sub").mkdir(parents=True)
        (root / "a.txt").write_bytes(content)
        (root / "sub" / "b.txt").write_bytes(b"bee")

    def test_same_tree_same_digest_and_one_byte_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            one, two, three = (Path(tmp) / n for n in ("one", "two", "three"))
            self.build(one)
            self.build(two)
            self.build(three, b"abd")
            self.assertEqual(common.tree_digest(one), common.tree_digest(two))
            self.assertNotEqual(common.tree_digest(one), common.tree_digest(three))

    def test_bookkeeping_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "r"
            self.build(root)
            before = common.tree_digest(root)
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "x.pyc").write_bytes(b"1")
            (root / ".in_use").write_bytes(b"1")
            self.assertEqual(before, common.tree_digest(root))
            self.assertEqual({"a.txt", "sub/b.txt"}, set(before))

    def test_atomic_copytree_copies_and_leaves_no_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "src", Path(tmp) / "dst"
            self.build(src)
            stale = Path(tmp) / ("dst" + common.PARTIAL_SUFFIX)
            stale.mkdir()
            (stale / "junk").write_bytes(b"x")
            common.atomic_copytree(src, dst)
            self.assertEqual(common.tree_digest(src), common.tree_digest(dst))
            self.assertFalse(stale.exists())
            self.assertEqual(["dst", "src"], sorted(p.name for p in Path(tmp).iterdir()))


class PruneTests(unittest.TestCase):
    def test_keeps_keep_set_and_anything_younger_than_thirty_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache, backup = Path(tmp) / "cache", Path(tmp) / "backup"
            for root in (cache, backup):
                for version in ("1.7.0", "1.8.0", "1.9.0"):
                    (root / version).mkdir(parents=True)
            ledger = backup / "superseded.json"
            window = common.SNAPSHOT_RETENTION_SECONDS
            self.assertEqual(30 * 24 * 3600, window)
            keep = {"1.9.0"}
            roots = [cache, backup]
            self.assertEqual([], common.prune_superseded(roots, keep, ledger, now=0))
            self.assertEqual([], common.prune_superseded(roots, keep, ledger, now=window - 1))
            self.assertEqual(
                ["1.7.0", "1.8.0"], common.prune_superseded(roots, keep, ledger, now=window))
            for root in roots:
                self.assertEqual(["1.9.0"], sorted(p.name for p in root.iterdir() if p.is_dir()))
            self.assertEqual({}, json.loads(ledger.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
