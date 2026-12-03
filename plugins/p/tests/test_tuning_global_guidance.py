"""Contract tests for the tuning-global-guidance skill."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import tempfile
import unittest


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = PLUGIN_ROOT / "skills" / "tuning-global-guidance" / "SKILL.md"
MANIFEST_PATH = PLUGIN_ROOT / "profiles" / "skill-activation-v1.json"
LIB_PATH = PLUGIN_ROOT / "lib" / "skill_activation.py"


def _load_activation():
    spec = importlib.util.spec_from_file_location("skill_activation_tgg", LIB_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TuningGlobalGuidanceSkillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL_PATH.read_text(encoding="utf-8")

    def test_skill_frontmatter_and_activation_check(self):
        self.assertTrue(self.text.startswith("---\nname: tuning-global-guidance\n"))
        self.assertIn("skill-profile-ctl check tuning-global-guidance", self.text)
        self.assertIn(
            "skill-profile-ctl check-capability local-session-history --component tuning-global-guidance",
            self.text,
        )
        self.assertIn("<plugin-root>/skills/tuning-global-guidance", self.text)
        self.assertIn("<plugin-root>/skills/building-evals/scripts/eval_bench.py sanity-gate --suite", self.text)
        self.assertIn("<plugin-root>/skills/building-evals/scripts/eval_bench.py score-ab --results", self.text)
        self.assertIn("--min-replicates", self.text)
        self.assertIn("<plugin-root>/bin/retro.py", self.text)

    def test_activation_profile_enabled_at_home_and_work_and_honors_restrictions(self):
        activation = _load_activation()
        manifest = activation.load_manifest(MANIFEST_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "P_SKILL_CONFIG_FILE": str(root / "global.json"),
                "P_SKILL_STATE_DIR": str(root / "sessions"),
                "P_CODEX_CONFIG_FILE": str(root / "config.toml"),
                "CODEX_THREAD_ID": "session-tgg",
            }
            home = activation.resolve(manifest, env=env)
            self.assertEqual(activation.component_state(home, "tuning-global-guidance"), "enabled")
            env["P_SKILL_PROFILE"] = "work"
            work = activation.resolve(manifest, env=env)
            self.assertEqual(activation.component_state(work, "tuning-global-guidance"), "enabled")
            self.assertTrue(
                activation.capability_enabled(work, "local-session-history", "tuning-global-guidance")
            )
            restricted = {
                **manifest,
                "profiles": {
                    **manifest["profiles"],
                    "work": {"capabilities": ["control-plane", "core"]},
                },
            }
            work_restricted = activation.resolve(restricted, env=env)
            self.assertEqual(
                activation.component_state(work_restricted, "tuning-global-guidance"),
                "limited",
            )

    def test_core_obligations_are_present(self):
        low = re.sub(r"\s+", " ", self.text.lower())
        for obligation in (
            "outside every git",
            "zero live mutations before approval",
            "adapt strictly to the operator's stated preferences",
            "side-channel",
            "clean negative",
            "position flips",
            "2,000 b",
            "1,000 b",
            "3,000 b",
            "0 b",
            "isolation canary",
            "content-hashed",
            "unanimous 2-judge",
            "restore.py",
            "smoke tests",
        ):
            with self.subTest(obligation=obligation):
                self.assertIn(obligation, low)

    def test_skill_does_not_hardcode_single_operator_style_rules(self):
        low = self.text.lower()
        for hardcoded in ("yes/no question", "passive stall", "robotic headers"):
            with self.subTest(hardcoded=hardcoded):
                self.assertNotIn(hardcoded, low)

    def test_skill_contains_no_personal_home_paths(self):
        self.assertIsNone(
            re.search(
                r"(?:[A-Za-z]:[\\/](?:Users|home)[\\/]|(?<![A-Za-z0-9_.-])/(?:Users|home)/)[A-Za-z0-9_.-]+",
                self.text,
            )
        )


if __name__ == "__main__":
    unittest.main()
