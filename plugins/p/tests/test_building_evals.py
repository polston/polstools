"""Tests for the building-evals skill and its deterministic eval_bench.py helper."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PLUGIN_ROOT / "skills" / "building-evals"
SCRIPT_PATH = SKILL_ROOT / "scripts" / "eval_bench.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location("eval_bench", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class BuildingEvalsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bench = _load_bench()

    def test_skill_has_preflight_and_statistical_power_requirements(self):
        skill = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("skill-profile-ctl check building-evals", skill)
        self.assertIn("scripts/eval_bench.py", skill)
        self.assertIn("plan-replicates", skill)
        self.assertIn("sanity-gate", skill)
        self.assertIn("score-ab", skill)
        self.assertIn("mine-history", skill)
        self.assertIn("ceiling-saturated", skill)
        self.assertIn("--ensemble-draw", skill)
        self.assertNotIn("disjoint replicate stability", skill)

    def test_mine_history_traces_real_intro_to_fix_pairs_and_untouched_feats(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "app.py").write_text("def clean(x):\n    return x.lstrip('./')\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add path normalizer")

            (repo / "helper.py").write_text("def ok(v):\n    return v + 1\n", encoding="utf-8")
            (repo / "tests" / "test_helper.py").write_text("assert True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add helper")

            (repo / "app.py").write_text(
                "def clean(x):\n    while x.startswith('./'):\n        x = x[2:]\n    return x\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_app.py").write_text("assert clean('.env') == '.env'\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: preserve dotfiles in path normalizer")

            mined = self.bench.mine_history(repo)
            self.assertEqual(1, len(mined["pairs"]))
            pair = mined["pairs"][0]
            self.assertTrue(pair["has_regression_test"])
            self.assertIn("app.py", pair["code_files"])
            self.assertIn("feat: add path normalizer", pair["intro_subject"])
            self.assertEqual(1, len(mined["clean_candidates"]))
            self.assertIn("feat: add helper", mined["clean_candidates"][0]["subject"])

    def test_sanity_gate_enforces_clean_negatives_heldout_and_ceiling_check(self):
        valid_suite = {
            "cases": [
                {"id": "d1", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["b1"]},
                {"id": "d2", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                {"id": "h1", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["b2"]},
                {"id": "h2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
            ]
        }
        passed = self.bench.run_sanity_gate(valid_suite, weak_recall=0.25)
        self.assertTrue(passed["passed"])
        self.assertTrue(passed["checks"]["not_ceiling_saturated"])

        # Weak baseline >= 0.85 flags ceiling saturation
        saturated = self.bench.run_sanity_gate(valid_suite, weak_recall=0.90)
        self.assertFalse(saturated["passed"])
        self.assertFalse(saturated["checks"]["not_ceiling_saturated"])

        # Missing clean negatives fails gate
        no_clean = {"cases": [c for c in valid_suite["cases"] if c["expected_verdict"] == "has-issues"]}
        failed_clean = self.bench.run_sanity_gate(no_clean)
        self.assertFalse(failed_clean["passed"])
        self.assertFalse(failed_clean["checks"]["has_min_clean_negatives"])

    def test_plan_replicates_enforces_floor_and_scales_with_effect_size(self):
        small_lift = self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.10)
        big_lift = self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.35)
        self.assertGreaterEqual(big_lift["recommended_replicates_per_arm_per_case"], 6)
        self.assertGreater(
            small_lift["recommended_replicates_per_arm_per_case"],
            big_lift["recommended_replicates_per_arm_per_case"],
        )

    def test_score_ab_rejects_underpowered_runs_and_computes_exact_stats(self):
        underpowered = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 2, "arm_b_hits": 2, "arm_b_trials": 2},
                {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 2, "arm_b_hits": 2, "arm_b_trials": 2},
            ]
        }
        res_u = self.bench.score_ab(underpowered, min_replicates=6)
        self.assertEqual("underpowered", res_u["verdict"])

        powered = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                {"case": "c2", "defect": "d2", "split": "dev", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                {"case": "c3", "defect": "d3", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                {"case": "c4", "defect": "d4", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
            ],
            "guardrails": {
                "arm_a_false_positives": 0,
                "arm_b_false_positives": 0,
                "arm_a_harmful_fixes": 0,
                "arm_b_harmful_fixes": 0,
                "arm_a_clean_ok": 15,
                "arm_a_clean_trials": 16,
                "arm_b_clean_ok": 12,
                "arm_b_clean_trials": 12,
            },
        }
        res_p = self.bench.score_ab(powered, min_replicates=6, ensemble_draw=4)
        self.assertEqual("supported", res_p["verdict"])
        self.assertLess(res_p["splits"]["all"]["pooled_fisher_p"], 0.05)
        self.assertGreater(
            res_p["splits"]["heldout"]["expected_ensemble_b_2plus"],
            res_p["splits"]["heldout"]["expected_ensemble_a_2plus"],
        )

        # Guardrail regression overrides positive recall lift
        regressed = json.loads(json.dumps(powered))
        regressed["guardrails"]["arm_b_false_positives"] = 3
        res_r = self.bench.score_ab(regressed, min_replicates=6)
        self.assertEqual("regression", res_r["verdict"])

    def test_cli_exit_codes_follow_polstools_convention(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "results.json"
            p.write_text(
                json.dumps({
                    "defects": [
                        {"case": "c1", "defect": "d1", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 1, "arm_b_hits": 1, "arm_b_trials": 1}
                    ]
                }),
                encoding="utf-8",
            )
            r = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(p)],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r.returncode)
            self.assertEqual("underpowered", json.loads(r.stdout)["verdict"])

            # Non-object JSON root exits 2 (invalid input), not 1
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("[]", encoding="utf-8")
            r_bad = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(bad_json)],
                capture_output=True, text=True,
            )
            self.assertEqual(2, r_bad.returncode)

            # directional_positive (not yet significant) exits 1, reserving 0 for supported
            dir_pos = Path(tmp) / "dir_pos.json"
            dir_pos.write_text(
                json.dumps({
                    "defects": [
                        {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6},
                        {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6},
                    ]
                }),
                encoding="utf-8",
            )
            r_dir = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(dir_pos)],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_dir.returncode)
            self.assertEqual("directional_positive", json.loads(r_dir.stdout)["verdict"])

    def test_mine_history_handles_long_abbrev_subdir_deletes_renames_and_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "core.abbrev", "12")

            (repo / "app.py").write_text("def clean(x):\n    return x.lstrip('./')\n", encoding="utf-8")
            (repo / "legacy.py").write_text("def old():\n    return 1\n", encoding="utf-8")
            (repo / "old_name.py").write_text("def calc(x):\n    return x - 1\n", encoding="utf-8")
            (repo / "caf\u00e9.py").write_text("def brew():\n    return 'cold'\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add initial modules")

            (repo / "clean_mod.py").write_text("def ok():\n    return 42\n", encoding="utf-8")
            (repo / "tests" / "test_clean_mod.py").write_text("assert True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add untouched clean module")

            # Fix commit edits app.py, deletes legacy.py, renames+fixes old_name.py, edits UTF-8 file
            (repo / "app.py").write_text("def clean(x):\n    return x.removeprefix('./')\n", encoding="utf-8")
            (repo / "legacy.py").unlink()
            (repo / "old_name.py").unlink()
            (repo / "new_name.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
            (repo / "caf\u00e9.py").write_text("def brew():\n    return 'hot'\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text("assert clean('.env') == '.env'\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: repair path, rename, and utf8 handlers")

            # Passing a subdirectory inside the repo still resolves top-level and mines pairs
            mined = self.bench.mine_history(repo / "tests")
            self.assertEqual(1, len(mined["pairs"]))
            pair = mined["pairs"][0]
            self.assertEqual("feat: add initial modules", pair["intro_subject"])
            self.assertEqual(12, len(pair["intro_sha"]))
            self.assertIn("caf\u00e9.py", pair["code_files"])
            self.assertIn("new_name.py", pair["code_files"])
            # Buggy feat commit must NOT leak into clean_candidates when %h != 7
            clean_subjects = [c["subject"] for c in mined["clean_candidates"]]
            self.assertEqual(["feat: add untouched clean module"], clean_subjects)

    def test_sanity_gate_allows_high_defect_density_and_rejects_non_dict(self):
        high_density = {
            "cases": [
                {"id": f"d{i}", "split": "dev" if i < 2 else "heldout", "expected_verdict": "has-issues", "oracle_defects": [f"b{j}" for j in range(9)]}
                for i in range(4)
            ] + [
                {"id": "c1", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                {"id": "c2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
            ]
        }
        res = self.bench.run_sanity_gate(high_density)
        self.assertTrue(res["passed"])
        self.assertLess(res["baselines"]["always_complain"]["precision"], 0.75)

        with self.assertRaises(ValueError):
            self.bench.run_sanity_gate([])

    def test_plan_replicates_uses_exact_normal_quantiles_and_validates_bounds(self):
        base = self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, alpha=0.05, power=0.80)
        strict_alpha = self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, alpha=0.01, power=0.80)
        high_power = self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, alpha=0.05, power=0.95)
        self.assertGreater(
            strict_alpha["total_observations_per_arm_for_power"],
            base["total_observations_per_arm_for_power"],
        )
        self.assertGreater(
            high_power["total_observations_per_arm_for_power"],
            base["total_observations_per_arm_for_power"],
        )
        for bad_kwargs in (
            {"alpha": 0.0},
            {"alpha": 1.0},
            {"alpha": True},
            {"power": 0.0},
            {"power": 1.0},
            {"power": float("nan")},
        ):
            with self.assertRaises(ValueError):
                self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, **bad_kwargs)

    def test_fisher_exact_handles_large_tables_without_overflow(self):
        # Exact reference: [[1, 9], [11, 3]] -> p = 0.002759
        self.assertAlmostEqual(0.002759, self.bench.fisher_exact_two_sided(1, 9, 11, 3), places=6)
        # Pooled total = 2000 (> 1030 float64 math.comb overflow threshold)
        p_large = self.bench.fisher_exact_two_sided(600, 400, 500, 500)
        self.assertGreaterEqual(p_large, 0.0)
        self.assertLess(p_large, 1e-5)
        # Extreme table with p << 1e-12 is not inflated by additive tolerance
        self.assertEqual(0.0, self.bench.fisher_exact_two_sided(100, 0, 0, 100))

    def test_score_ab_rejects_zero_heldout_lift_and_validates_guardrails(self):
        dev_overfit = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 8, "arm_b_hits": 8, "arm_b_trials": 8},
                {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 8, "arm_b_hits": 4, "arm_b_trials": 8},
            ]
        }
        res_overfit = self.bench.score_ab(dev_overfit, min_replicates=6)
        self.assertEqual("inconclusive", res_overfit["verdict"])

        # Missing arm_a_clean_trials ('n/a') must not fabricate a 1.0 baseline regression
        na_clean = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 8, "arm_b_hits": 7, "arm_b_trials": 8},
                {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 8, "arm_b_hits": 7, "arm_b_trials": 8},
            ],
            "guardrails": {"arm_b_clean_ok": 5, "arm_b_clean_trials": 6},
        }
        res_na = self.bench.score_ab(na_clean, min_replicates=6)
        self.assertEqual("supported", res_na["verdict"])
        self.assertEqual("n/a", res_na["guardrails"]["arm_a_clean_specificity"])

        # Arm A ran clean trials while Arm B omitted them -> guardrail regression
        missing_b_clean = json.loads(json.dumps(na_clean))
        missing_b_clean["guardrails"] = {"arm_a_clean_ok": 8, "arm_a_clean_trials": 8}
        self.assertEqual("regression", self.bench.score_ab(missing_b_clean, min_replicates=6)["verdict"])

        # Unequal trials: same raw FP count (2 vs 2) is a higher FP rate when Arm B has fewer trials (12 vs 16)
        unequal_fp = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 8, "arm_b_hits": 6, "arm_b_trials": 6},
                {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 8, "arm_b_hits": 6, "arm_b_trials": 6},
            ],
            "guardrails": {"arm_a_false_positives": 2, "arm_b_false_positives": 2},
        }
        res_fp = self.bench.score_ab(unequal_fp, min_replicates=6)
        self.assertEqual("regression", res_fp["verdict"])

        # Malformed guardrails / non-dict roots raise ValueError
        for bad in (
            [],
            {"defects": dev_overfit["defects"], "guardrails": []},
            {"defects": dev_overfit["defects"], "guardrails": {"arm_a_false_positives": None}},
            {"defects": dev_overfit["defects"], "guardrails": {"arm_a_false_positives": -1}},
            {"defects": dev_overfit["defects"], "guardrails": {"arm_a_clean_ok": 5, "arm_a_clean_trials": 4}},
        ):
            with self.assertRaises(ValueError):
                self.bench.score_ab(bad, min_replicates=6)

    def test_exact_ensemble_probs_distinguishes_pure_and_hybrid_modes(self):
        pure = self.bench.exact_ensemble_probs(6, 6, 0, 6, draw=4, mode="pure")
        self.assertEqual(1.0, pure["arm_a_p_any"])
        self.assertEqual(0.0, pure["arm_b_p_any"])
        self.assertEqual(0.0, pure["arm_b_p_2plus"])

        hybrid = self.bench.exact_ensemble_probs(6, 6, 0, 6, draw=4, mode="hybrid")
        self.assertEqual(1.0, hybrid["arm_a_p_any"])
        self.assertEqual(1.0, hybrid["hybrid_ab_p_any"])
        self.assertEqual(1.0, hybrid["hybrid_ab_p_2plus"])
        self.assertNotIn("arm_b_p_any", hybrid)

        with self.assertRaises(ValueError):
            self.bench.exact_ensemble_probs(2, 3, 2, 3, draw=4, mode="pure")


if __name__ == "__main__":
    unittest.main()
