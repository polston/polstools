"""Setup and workflow state must never be created in a Git tree or its metadata."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN / "lib"))
from external_state import UnsafePath, external_path, fixed_host_config, fixed_host_root_dir, windows_git
from p_harness import source
import workflow_badge


class ExternalStateTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows known folders")
    def test_per_user_git_is_discovered_when_machine_git_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            candidate = root / "local/Programs/Git/cmd/git.exe"
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b"MZ")

            def known_folder(window, identifier, token, flags, buffer):
                buffer.value = str(root / ("local" if identifier == 28 else "machine"))
                return 0

            with patch("ctypes.windll.shell32.SHGetFolderPathW", side_effect=known_folder):
                self.assertEqual(candidate, windows_git())

    def test_git_discovery_uses_only_external_trusted_installations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            user_git = root / "Local" / "Programs" / "Git"
            project = root / "project"
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            for install in (project, user_git):
                (install / "cmd").mkdir(parents=True)
                (install / "cmd/git.exe").write_bytes(b"MZ")
            with patch.dict(os.environ, {"PATH": str(project / "cmd")}), patch(
                "external_state.windows_git_roots",
                return_value=[Path("relative"), project, root / "absent", user_git]
            ):
                self.assertEqual(user_git / "cmd/git.exe", windows_git())
                (user_git / "cmd/git.exe").unlink()
                with self.assertRaises(UnsafePath):
                    windows_git()

    def test_repository_layouts_reject_missing_leaves_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout, linked, bare, separate, metadata = (
                root / name for name in ("checkout", "linked", "bare", "separate", "metadata")
            )
            def git(*args):
                subprocess.run(["git", *map(str, args)], check=True, capture_output=True)
            git("init", checkout)
            git("-C", checkout, "-c", "user.name=fixture", "-c",
                "user.email=fixture", "commit", "--allow-empty", "-m", "fixture")
            git("-C", checkout, "worktree", "add", "--detach", linked)
            git("init", "--bare", bare)
            git("init", "--separate-git-dir", metadata, separate)
            from setup_state import setup_lock, setup_root
            layouts = (checkout, linked, bare, bare / "objects", separate,
                       metadata, metadata / "refs", checkout / ".git" / "objects")
            for number, parent in enumerate(layouts):
                alias = root / f"alias-{number}"
                if os.name == "nt":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(parent)],
                                   capture_output=True, check=True)
                else:
                    alias.symlink_to(parent, target_is_directory=True)
                for candidate in (parent, alias):
                    missing = candidate / "new" / "state"
                    with self.subTest(candidate=candidate), patch.dict(os.environ, {
                        "GIT_DIR": str(root / "unused"), "P_UPDATE_STATE_DIR": str(missing),
                        "LOCALAPPDATA": str(missing), "XDG_STATE_HOME": str(missing),
                    }):
                        before = set(parent.rglob("*"))
                        if candidate in (checkout, linked, separate):
                            self.assertEqual(candidate.resolve(), fixed_host_root_dir(candidate))
                        else:
                            with self.assertRaises(UnsafePath):
                                fixed_host_root_dir(candidate)
                        with self.assertRaises(UnsafePath):
                            external_path(missing)
                        with self.assertRaises(UnsafePath):
                            fixed_host_config(missing)
                        with self.assertRaises(UnsafePath), setup_lock(setup_root()):
                            self.fail("unsafe setup lock acquired")
                        with self.assertRaises(source.SourceError), source.lock(source.state_root()):
                            self.fail("unsafe source lock acquired")
                        self.assertEqual(before, set(parent.rglob("*")))
            self.assertEqual(root.resolve() / "outside", external_path(root / "outside"))

    def test_only_ignored_untracked_host_files_can_share_a_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            def git(*args):
                subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)
            git("init")
            (repo / ".gitignore").write_text("*\n!visible.json\n")
            target = repo / "settings.json"
            for path in (target, repo / "missing" / "config.toml"):
                self.assertEqual(path, fixed_host_config(path))
                with self.assertRaises(UnsafePath):
                    external_path(path)
            target.touch()
            self.assertEqual(target, fixed_host_config(target))
            with self.assertRaises(UnsafePath):
                fixed_host_config(repo / "visible.json")
            git("add", "-f", "settings.json")
            with self.assertRaises(UnsafePath):
                fixed_host_config(target)
            git("-c", "user.name=fixture", "-c", "user.email=fixture", "commit", "-m", "fixture")
            with self.assertRaises(UnsafePath):
                fixed_host_config(target)

    def test_nested_worktrees_must_ignore_host_and_stage_in_each_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp).resolve()
            inner = outer / "profile"
            subprocess.run(["git", "init", "-q", outer], check=True)
            inner.mkdir()
            target = inner / "settings.json"
            target.touch()
            subprocess.run(["git", "-C", outer, "add", "profile/settings.json"], check=True)
            subprocess.run(["git", "init", "-q", inner], check=True)
            # Use a private ignore rule so the outer worktree cannot inherit it.
            (inner / ".git/info/exclude").write_text("/*\n")
            rules = outer / ".gitignore"
            rules.write_text("/profile/*\n")
            with self.assertRaises(UnsafePath):
                fixed_host_config(target)
            subprocess.run(["git", "-C", outer, "rm", "--cached", "profile/settings.json"], check=True)
            rules.write_text("/profile/settings.json\n")
            with self.assertRaises(UnsafePath):
                fixed_host_config(target)
            rules.write_text("/profile/settings.json\n.*.tmp\n")
            self.assertEqual(target, fixed_host_config(target))

    def test_setup_stages_only_checked_names_and_cleans_up_before_writing(self):
        from setup_state import replace
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", repo], check=True)
            target = repo / "settings.json"
            rules = repo / ".gitignore"
            rules.write_text("/settings.json\n")
            with patch("setup_state.open_host_stage") as create, self.assertRaises(UnsafePath):
                replace(target, None, b"{}", host_config=True)
            create.assert_not_called()
            token = "deadbeef"
            stage = repo / f".settings.json.{token}.tmp"
            rules.write_text("/settings.json\n.*.tmp\n!" + stage.name + "\n")
            with patch("external_state.secrets.token_hex", return_value=token), self.assertRaises(UnsafePath):
                replace(target, None, b"{}", host_config=True)
            self.assertFalse(stage.exists())
            rules.write_text("/settings.json\n.*.tmp\n")
            real_open = os.open
            def change_rules_after_create(path, flags, mode=0o777):
                fd = real_open(path, flags, mode)
                if flags & os.O_EXCL:
                    rules.write_text("/settings.json\n")
                return fd
            with patch("external_state.os.open", side_effect=change_rules_after_create), self.assertRaises(UnsafePath):
                replace(target, None, b"{}", host_config=True)
            self.assertEqual({".git", ".gitignore"}, {p.name for p in repo.iterdir()})
            rules.write_text("/settings.json\n.*.tmp\n")
            replace(target, None, b"{}", host_config=True)
            self.assertEqual(b"{}", target.read_bytes())
            self.assertEqual([], list(repo.glob(".*.tmp")))

    def run_retro(self, home, state, *args):
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home),
                   CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"),
                   PYTHONUTF8="1")
        if state is None:
            env.pop("RETRO_HOME", None)
        else:
            env["RETRO_HOME"] = str(state)
        return subprocess.run([sys.executable, "-B", str(PLUGIN / "bin/retro.py"), *args],
                              env=env, capture_output=True, text=True)

    def test_ledger_and_workflow_defaults_are_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / ".retro"
            current = home / ".local/share/retro"
            legacy.mkdir()
            for name in ("metrics.jsonl", "state.json", "labels.jsonl"):
                (legacy / name).touch()
            (legacy / "workflow").mkdir()
            (current / "workflow").mkdir(parents=True)
            database = current / "workflow/workflow.sqlite"
            database.touch()
            self.assertEqual(current, workflow_badge.workflow_root({}, home))
            for command in ("--help", "rules"):
                result = self.run_retro(home, None, command)
                self.assertEqual(0, result.returncode, result.stderr)
            result = self.run_retro(home, None, "label", "--report")
            self.assertEqual(2, result.returncode)
            self.assertIn("nothing marked yet", result.stderr)

            (legacy / "workflow/nudge-state-v2.json").touch()
            with self.assertRaisesRegex(ValueError, "both workflow histories"):
                workflow_badge.workflow_root({}, home)
            for command in ("--help", "rules"):
                result = self.run_retro(home, None, command)
                self.assertEqual(0, result.returncode, result.stderr)
                result = self.run_retro(home, database / "invalid", command)
                self.assertEqual(0, result.returncode, result.stderr)
            database.unlink()
            self.assertEqual(legacy, workflow_badge.workflow_root({}, home))

    def test_installed_badge_uses_bound_external_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            binding = root / "workflow-store.txt"
            store = root / "store"
            explicit = root / "explicit"
            with patch.object(workflow_badge, "__file__", str(root / "workflow_badge.py")):
                binding.write_text(str(store) + "\n", encoding="utf-8")
                self.assertEqual(store / "nudge-state.json", workflow_badge.retro_nudge_path({}))
                self.assertEqual(explicit / "workflow/nudge-state.json",
                                 workflow_badge.retro_nudge_path({"RETRO_HOME": str(explicit)}))
                checkout = root / "checkout"
                subprocess.run(["git", "init", "-q", str(checkout)], check=True)
                for invalid in ("relative", str(checkout / "store")):
                    binding.write_text(invalid, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        workflow_badge.retro_nudge_path({})
                    self.assertEqual("", workflow_badge.legacy_badge(env={}))

    def test_extract_refuses_checkout_state_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            target = checkout / "target"
            target.write_bytes(b"unchanged")
            state = root / "state"
            state.mkdir()
            try:
                (state / "state.json").symlink_to(target)
            except OSError as error:
                self.skipTest(str(error))
            result = self.run_retro(root, state, "extract")
            self.assertNotEqual(0, result.returncode)
            self.assertIn("refusing", result.stderr)
            self.assertEqual(b"unchanged", target.read_bytes())
            self.assertFalse((state / "metrics.jsonl").exists())

    def test_badge_rejects_checkout_in_retro_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            store = checkout / "workflow"
            store.mkdir()
            (store / "nudge-state.json").write_bytes(
                b'{"schema_version": 1, "noisy_categories": ["fixture"]}'
            )
            env = {"RETRO_HOME": str(checkout)}
            with self.assertRaises(ValueError):
                workflow_badge.retro_nudge_path(env)
            self.assertEqual("", workflow_badge.legacy_badge(env=env))

    def test_badge_rejects_mirror_linked_into_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            mirror = checkout / "mirror.json"
            mirror.write_bytes(b'{"schema_version": 1, "noisy_categories": ["fixture"]}')
            store = root / "workflow"
            store.mkdir()
            try:
                (store / "nudge-state.json").symlink_to(mirror)
            except OSError as exc:
                self.skipTest(str(exc))
            env = {"RETRO_HOME": str(root)}
            with self.assertRaises(ValueError):
                workflow_badge.retro_nudge_path(env)
            self.assertEqual("", workflow_badge.legacy_badge(env=env))

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_extract_preserves_private_output_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".claude/projects").mkdir(parents=True)
            state = root / "ledger"
            previous = os.umask(0o022)
            try:
                metrics, index = state / "metrics.jsonl", state / "state.json"
                for expected in ((0o600, 0o600), (0o600, 0o400)):
                    if index.exists():
                        index.chmod(0o400)
                    result = self.run_retro(root, state, "extract")
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(expected, tuple(p.stat().st_mode & 0o777 for p in (metrics, index)))
            finally:
                os.umask(previous)

    def test_extract_applies_posix_mode_before_replace(self):
        import runpy
        from unittest.mock import Mock
        publish = runpy.run_path(str(PLUGIN / "bin/retro.py"))["publish_extract_output"]
        for original, expected in ((None, 0o600), (0o644, 0o600), (0o400, 0o400), (0, 0)):
            with self.subTest(original=original):
                staged, destination, system = Mock(), Mock(), Mock()
                system.name = "posix"
                if original is None:
                    destination.lstat.side_effect = FileNotFoundError
                else:
                    destination.lstat.return_value.st_mode = original
                def check_before_replace(src, dst):
                    self.assertIs(src, staged)
                    self.assertIs(dst, destination)
                    staged.chmod.assert_called_once_with(expected)
                system.replace.side_effect = check_before_replace
                with patch.dict(publish.__globals__, os=system):
                    publish(staged, destination)
                system.replace.assert_called_once()

    def test_extract_checks_state_symlink_before_discovery(self):
        import runpy
        namespace = runpy.run_path(str(PLUGIN / "bin/retro.py"))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with patch.dict(os.environ, {"RETRO_HOME": tmp}), patch.object(
                Path, "is_symlink", lambda path: path == state
            ):
                with self.assertRaises(SystemExit) as refusal:
                    namespace["cmd_extract"](None)
                self.assertEqual(namespace["EXIT_CANNOT_RUN"], refusal.exception.code)

    def test_label_refuses_missing_checkout_directory_before_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            state = checkout / "missing"
            for args in (("label", "--report"), ("label",)):
                with self.subTest(args=args):
                    result = self.run_retro(root, state, *args)
                    self.assertNotEqual(0, result.returncode)
                    self.assertIn("refusing", result.stderr)
                    self.assertFalse(state.exists())
