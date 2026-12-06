import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "lib"))

from p_harness import common, source  # noqa: E402

CLAUDE_CATALOG = {
    "name": "polstools",
    "description": "fixture catalog",
    "owner": {"name": "fixture-owner"},
    "plugins": [
        {
            "name": "p",
            "source": "./plugins/p",
            "description": "fixture plugin",
            "version": "1.0.0",
            "category": "productivity",
            "keywords": ["a", "b"],
        },
        {"name": "other", "source": "./plugins/other", "version": "9.9.9"},
    ],
}
AGENTS_CATALOG = {
    "name": "polstools",
    "interface": {"displayName": "polstools"},
    "plugins": [
        {
            "name": "p",
            "source": {"source": "local", "path": "./plugins/p"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
            "category": "Productivity",
        }
    ],
}


def _rmtree(path):
    def fix(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    shutil.rmtree(path, onerror=fix)


class FixtureRemote:
    """A real local git repository holding a fixture plugin and both catalogs."""

    def __init__(self, test):
        self.dir = Path(tempfile.mkdtemp())
        test.addCleanup(_rmtree, self.dir)
        self.git("-c", "init.defaultBranch=main", "init", "-q")
        self.version = "1.0.0"
        self.commit_all("first")

    def git(self, *args):
        argv = [
            "git",
            "-c", "user.name=Fixture Person",
            "-c", "user.email=fixture" + "@" + "example.invalid",
            "-c", "commit.gpgsign=false",
        ] + list(args)
        done = subprocess.run(argv, cwd=str(self.dir), capture_output=True, text=True, encoding="utf-8")
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        return done.stdout.strip()

    def write(self, relative, text):
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit_all(self, message, version=None, body="one"):
        self.version = version or self.version
        self.write("plugins/p/plugin.json", json.dumps({"name": "p", "version": self.version}))
        self.write("plugins/p/skills/a/SKILL.md", body)
        self.write(".claude-plugin/marketplace.json", json.dumps(CLAUDE_CATALOG, indent=2))
        self.write(".agents/plugins/marketplace.json", json.dumps(AGENTS_CATALOG, indent=2))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.head()

    def head(self):
        return self.git("rev-parse", "HEAD")


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return common.run_utf8(argv, **kwargs)

    def clones(self):
        return [c for c in self.calls if "clone" in c]


class SourceTestCase(unittest.TestCase):
    def setUp(self):
        self.remote = FixtureRemote(self)
        self.root = Path(tempfile.mkdtemp()) / "state"
        self.addCleanup(_rmtree, self.root.parent)
        self.rec = Recorder()

    def obtain(self, ref="main"):
        return source.obtain(self.root, str(self.remote.dir), ref, run=self.rec)

    def catalog(self, which):
        rel = {"claude": ".claude-plugin/marketplace.json", "agents": ".agents/plugins/marketplace.json"}[which]
        return json.loads((self.root / "marketplace" / rel).read_text(encoding="utf-8"))


class ObtainTests(SourceTestCase):
    def test_first_obtain_makes_snapshot_and_catalogs(self):
        commit = self.remote.head()
        got = self.obtain()
        marketplace = (self.root / "marketplace").resolve()
        snap = marketplace / "snapshots" / commit
        self.assertTrue((snap / ".p-complete").is_file())
        self.assertEqual(got.commit, commit)
        self.assertEqual(got.version, "1.0.0")
        self.assertEqual(Path(got.repo_root), snap)
        self.assertEqual(Path(got.plugin_dir), snap / "plugins" / "p")
        self.assertEqual(Path(got.marketplace_root), marketplace)
        claude = self.catalog("claude")
        want = json.loads(json.dumps(CLAUDE_CATALOG))
        want["plugins"][0]["source"] = "./snapshots/%s/plugins/p" % commit
        self.assertEqual(claude, want)
        agents = self.catalog("agents")
        want = json.loads(json.dumps(AGENTS_CATALOG))
        want["plugins"][0]["source"] = {"source": "local", "path": "./snapshots/%s/plugins/p" % commit}
        self.assertEqual(agents, want)

    def test_second_obtain_makes_no_clone(self):
        first = self.obtain()
        self.assertEqual(len(self.rec.clones()), 1)
        self.assertIn("core.autocrlf=false", self.rec.clones()[0])
        second = self.obtain()
        self.assertEqual(len(self.rec.clones()), 1)
        self.assertEqual(first, second)

    def test_new_commit_gets_second_snapshot_and_first_is_untouched(self):
        first = self.obtain()
        before = common.tree_digest(first.repo_root)
        newer = self.remote.commit_all("second", version="1.1.0", body="two")
        second = self.obtain()
        self.assertEqual(second.commit, newer)
        self.assertNotEqual(second.commit, first.commit)
        self.assertEqual(second.version, "1.1.0")
        self.assertEqual(common.tree_digest(first.repo_root), before)
        self.assertTrue((Path(first.repo_root) / ".p-complete").is_file())
        self.assertEqual(
            self.catalog("claude")["plugins"][0]["source"], "./snapshots/%s/plugins/p" % newer
        )

    def test_interrupted_clone_is_discarded_and_redone(self):
        commit = self.remote.head()
        snaps = self.root / "marketplace" / "snapshots"
        stale = snaps / (commit + common.PARTIAL_SUFFIX)
        (stale / "plugins" / "p").mkdir(parents=True)
        (stale / "junk.txt").write_text("partial", encoding="utf-8")
        got = self.obtain()
        self.assertEqual(len(self.rec.clones()), 1)
        self.assertFalse(stale.exists())
        self.assertFalse((Path(got.repo_root) / "junk.txt").exists())

    def test_snapshot_without_marker_is_redone(self):
        commit = self.remote.head()
        incomplete = self.root / "marketplace" / "snapshots" / commit
        incomplete.mkdir(parents=True)
        (incomplete / "junk.txt").write_text("partial", encoding="utf-8")
        got = self.obtain()
        self.assertEqual(len(self.rec.clones()), 1)
        self.assertFalse((incomplete / "junk.txt").exists())
        self.assertTrue((Path(got.repo_root) / ".p-complete").is_file())

    def test_unreachable_remote_raises_and_leaves_catalog(self):
        self.obtain()
        claude_before = (self.root / "marketplace" / ".claude-plugin" / "marketplace.json").read_bytes()
        agents_before = (self.root / "marketplace" / ".agents" / "plugins" / "marketplace.json").read_bytes()
        missing = Path(tempfile.mkdtemp()) / "no-such-repo"
        self.addCleanup(_rmtree, missing.parent)
        with self.assertRaises(source.SourceError) as caught:
            source.obtain(self.root, str(missing), "main", run=self.rec)
        self.assertNotIn(str(self.root), str(caught.exception))
        self.assertEqual(
            (self.root / "marketplace" / ".claude-plugin" / "marketplace.json").read_bytes(), claude_before
        )
        self.assertEqual(
            (self.root / "marketplace" / ".agents" / "plugins" / "marketplace.json").read_bytes(), agents_before
        )

    def test_unreachable_remote_on_empty_root_creates_no_catalog(self):
        missing = Path(tempfile.mkdtemp()) / "no-such-repo"
        self.addCleanup(_rmtree, missing.parent)
        with self.assertRaises(source.SourceError):
            source.obtain(self.root, str(missing), "main", run=self.rec)
        self.assertFalse((self.root / "marketplace" / ".claude-plugin").exists())

    def test_missing_git_raises_plain_error(self):
        def no_git(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        with self.assertRaises(source.SourceError) as caught:
            source.obtain(self.root, str(self.remote.dir), "main", run=no_git)
        self.assertIn("git is not available", str(caught.exception))
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_unknown_ref_raises(self):
        with self.assertRaises(source.SourceError):
            source.resolve_commit(str(self.remote.dir), "no-such-ref", run=self.rec)

    def test_tag_ref_is_accepted(self):
        commit = self.remote.head()
        self.remote.git("tag", "v1.0.0")
        self.remote.commit_all("later", version="1.2.0", body="later")
        self.assertEqual(source.resolve_commit(str(self.remote.dir), "v1.0.0", run=self.rec), commit)
        got = self.obtain(ref="v1.0.0")
        self.assertEqual(got.commit, commit)
        self.assertEqual(got.version, "1.0.0")

    def test_annotated_tag_resolves_to_commit(self):
        commit = self.remote.head()
        self.remote.git("tag", "-a", "-m", "release", "v2.0.0")
        self.assertEqual(source.resolve_commit(str(self.remote.dir), "v2.0.0", run=self.rec), commit)

    def test_resolve_commit_full_id(self):
        self.assertEqual(source.resolve_commit(str(self.remote.dir), "main", run=self.rec), self.remote.head())


class LockTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, self.root)

    def test_second_acquire_fails_while_held(self):
        with source.lock(self.root):
            with self.assertRaises(source.LockHeld):
                with source.lock(self.root):
                    pass
            self.assertTrue((self.root / "update.lock").exists())
        self.assertFalse((self.root / "update.lock").exists())

    def test_lock_held_is_a_source_error(self):
        self.assertTrue(issubclass(source.LockHeld, source.SourceError))

    def test_lock_released_after_exception(self):
        with self.assertRaises(ValueError):
            with source.lock(self.root):
                raise ValueError("boom")
        with source.lock(self.root):
            pass

    def test_lock_creates_missing_root(self):
        nested = self.root / "a" / "b"
        with source.lock(nested):
            self.assertTrue((nested / "update.lock").exists())


class PruneTests(SourceTestCase):
    def test_prune_removes_old_superseded_keeps_current_and_keep(self):
        first = self.obtain()
        self.remote.commit_all("second", version="1.1.0", body="two")
        second = self.obtain()
        third_commit = self.remote.commit_all("third", version="1.2.0", body="three")
        third = self.obtain()
        snaps = self.root / "marketplace" / "snapshots"
        self.assertEqual(
            sorted(p.name for p in snaps.iterdir()), sorted([first.commit, second.commit, third_commit])
        )
        self.assertEqual(source.prune(self.root, [second.commit], now=1000.0), [])
        later = 1000.0 + common.SNAPSHOT_RETENTION_SECONDS + 1
        pruned = source.prune(self.root, [second.commit], now=later)
        self.assertEqual(pruned, [first.commit])
        self.assertFalse((snaps / first.commit).exists())
        self.assertTrue((snaps / second.commit).exists())
        self.assertTrue((snaps / third.commit).exists())

    def test_prune_never_removes_catalog_target_even_when_not_kept(self):
        first = self.obtain()
        later = 1000.0 + common.SNAPSHOT_RETENTION_SECONDS + 1
        source.prune(self.root, [], now=1000.0)
        self.assertEqual(source.prune(self.root, [], now=later), [])
        self.assertTrue(Path(first.repo_root).exists())

    def test_prune_keeps_a_snapshot_that_a_kept_path_lies_inside(self):
        first = self.obtain()
        self.remote.commit_all("second", version="1.1.0", body="two")
        second = self.obtain()
        self.remote.commit_all("third", version="1.2.0", body="three")
        third = self.obtain()
        snaps = self.root / "marketplace" / "snapshots"
        keep = [str(Path(first.plugin_dir)), str(third.repo_root)]
        self.assertEqual(source.prune(self.root, keep, now=1000.0), [])
        later = 1000.0 + common.SNAPSHOT_RETENTION_SECONDS + 1
        self.assertEqual(source.prune(self.root, keep, now=later), [second.commit])
        self.assertTrue((snaps / first.commit).exists())
        self.assertFalse((snaps / second.commit).exists())
        self.assertTrue((snaps / third.commit).exists())

    def test_a_kept_path_is_matched_whatever_its_spelling(self):
        first = self.obtain()
        self.remote.commit_all("second", version="1.1.0", body="two")
        self.obtain()
        spelled = os.path.join(str(first.repo_root), "plugins", "..", "plugins", "p")
        if os.name == "nt":
            spelled = spelled.upper()
        later = 1000.0 + common.SNAPSHOT_RETENTION_SECONDS + 1
        source.prune(self.root, [spelled], now=1000.0)
        self.assertEqual(source.prune(self.root, [spelled], now=later), [])
        self.assertTrue(Path(first.repo_root).exists())

    def test_prune_on_empty_root(self):
        self.assertEqual(source.prune(self.root, []), [])


class StateTests(unittest.TestCase):
    def test_state_root_honours_override(self):
        base = Path(tempfile.gettempdir()) / "chosen-state"
        self.assertEqual(source.state_root({"P_UPDATE_STATE_DIR": str(base)}), base)

    def test_state_root_reads_process_environment_by_default(self):
        base = Path(tempfile.gettempdir()) / "chosen-state-2"
        old = os.environ.get("P_UPDATE_STATE_DIR")
        os.environ["P_UPDATE_STATE_DIR"] = str(base)
        try:
            self.assertEqual(source.state_root(), base)
        finally:
            if old is None:
                del os.environ["P_UPDATE_STATE_DIR"]
            else:
                os.environ["P_UPDATE_STATE_DIR"] = old

    def test_state_root_default_ends_in_p_update(self):
        got = source.state_root({"LOCALAPPDATA": str(Path(tempfile.gettempdir()) / "la"),
                                 "XDG_DATA_HOME": str(Path(tempfile.gettempdir()) / "xdg")})
        self.assertEqual(got.parts[-2:], ("p", "update"))

    def test_read_defaults_reads_shipped_profile(self):
        remote, ref = source.read_defaults(PLUGIN_ROOT)
        self.assertEqual(remote, "https://github.com/polston/polstools")
        self.assertEqual(ref, "main")

    def test_read_defaults_reads_given_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, tmp)
        (tmp / "profiles").mkdir()
        (tmp / "profiles" / "update-source.json").write_text(
            json.dumps({"remote": "x", "ref": "y"}), encoding="utf-8"
        )
        self.assertEqual(source.read_defaults(tmp), ("x", "y"))


class MessageSafetyTests(unittest.TestCase):
    def test_a_url_is_shown_without_its_login_part(self):
        shown = source.shown_remote("https://someone:hidden" + "@" + "example.invalid:8443/a/b.git?x=1")
        self.assertEqual("https://example.invalid:8443/a/b.git", shown)
        self.assertEqual("example.invalid:a/b.git",
                         source.shown_remote("someone" + "@" + "example.invalid:a/b.git"))

    def test_a_local_path_is_shown_by_its_final_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "fixture-remote"
            self.assertEqual("fixture-remote", source.shown_remote(remote))

    def test_an_answer_that_is_not_a_commit_id_is_refused(self):
        def run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "../../elsewhere" + chr(9) + "refs/heads/main" + chr(10), "")

        with self.assertRaises(source.SourceError) as caught:
            source.resolve_commit("https://someone:hidden" + "@" + "example.invalid/a.git", "main", run)
        self.assertIn("not a commit id", str(caught.exception))
        self.assertNotIn("hidden", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
