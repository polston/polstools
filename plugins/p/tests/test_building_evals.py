"""Tests for the building-evals skill and its deterministic eval_bench.py helper."""
from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PLUGIN_ROOT / "skills" / "building-evals"
SCRIPT_PATH = SKILL_ROOT / "scripts" / "eval_bench.py"
_MATCHED_MODELS = {
    "comparison_type": "skill_or_prompt",
    "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
    "arm_b_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
}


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

    def test_wilson_ci_validates_bounds_and_plan_replicates_models_icc_asymptote(self):
        self.assertEqual((0.0, 1.0), self.bench.wilson_ci(0, 0))
        for bad in ((-1, 10), (11, 10), (True, 10), (1, -5)):
            with self.assertRaises(ValueError):
                self.bench.wilson_ci(*bad)

        iid = self.bench.plan_replicates(cases=20, baseline_rate=0.35, target_lift=0.20, icc=0.0)
        corr = self.bench.plan_replicates(cases=20, baseline_rate=0.35, target_lift=0.20, icc=0.10)
        self.assertTrue(iid["replicates_reachable_at_icc"])
        self.assertTrue(corr["replicates_reachable_at_icc"])
        self.assertGreater(
            corr["replicates_per_case_for_power"],
            iid["replicates_per_case_for_power"],
        )

        # At high ICC on too few cases, no number of replicates can reach power
        unreach = self.bench.plan_replicates(cases=4, baseline_rate=0.35, target_lift=0.10, icc=0.50)
        self.assertFalse(unreach["replicates_reachable_at_icc"])
        self.assertIsNone(unreach["replicates_per_case_for_power"])
        self.assertIn("icc_warning", unreach)
        self.assertGreater(unreach["min_cases_required_at_icc"], 4)

        for bad_icc in (-0.05, 1.0, 1.2, True, float("nan")):
            with self.assertRaises(ValueError):
                self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, icc=bad_icc)

    def test_case_level_sign_flip_and_presumption_warnings_catch_single_case_concentration(self):
        # Exact 2^5 = 32 sign-flip check: 5 strictly positive diffs -> p_pos = 1/32, p_two = 2/32
        sf = self.bench.paired_sign_flip_p([0.2, 0.3, 0.1, 0.4, 0.25])
        self.assertEqual("exact", sf["method"])
        self.assertAlmostEqual(1 / 32, sf["p_positive"], places=6)
        self.assertAlmostEqual(2 / 32, sf["p_two_sided"], places=6)

        # Monte Carlo fallback for n > 16 is deterministic
        mc1 = self.bench.paired_sign_flip_p([0.2] * 20, max_exact_n=8, mc_resamples=2000, seed=7)
        mc2 = self.bench.paired_sign_flip_p([0.2] * 20, max_exact_n=8, mc_resamples=2000, seed=7)
        self.assertEqual("monte_carlo", mc1["method"])
        self.assertEqual(mc1, mc2)
        self.assertLess(mc1["p_two_sided"], 0.01)

        # One dev case drives huge pooled lift while 3 other cases have 0 lift -> pooled p < 0.05, case-level p >= 0.05!
        concentrated = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 12, "arm_b_hits": 12, "arm_b_trials": 12},
                {"case": "c2", "defect": "d2", "split": "dev", "arm_a_hits": 6, "arm_a_trials": 12, "arm_b_hits": 6, "arm_b_trials": 12},
                {"case": "c3", "defect": "d3", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 12, "arm_b_hits": 7, "arm_b_trials": 12},
                {"case": "c4", "defect": "d4", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 12, "arm_b_hits": 6, "arm_b_trials": 12},
            ]
        }
        scored = self.bench.score_ab(concentrated, min_replicates=6)
        self.assertLess(scored["splits"]["all"]["pooled_fisher_p"], 0.05)
        self.assertGreaterEqual(scored["splits"]["all"]["case_level_sign_flip"]["p_two_sided"], 0.05)
        joined = " ".join(scored["presumption_warnings"])
        self.assertIn("case-level paired sign-flip", joined)
        self.assertIn("Dev lift", joined)
        self.assertIn("No clean-negative trials", joined)

    def test_report_generates_self_contained_escaped_html_with_zero_external_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            results_path = tdir / "results.json"
            suite_path = tdir / "suite.json"
            out_html = tdir / "report.html"

            results_path.write_text(
                json.dumps({
                    "defects": [
                        {"case": "c1</script><b>x</b>", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 8, "arm_b_hits": 6, "arm_b_trials": 6},
                        {"case": "c2", "defect": "d2", "split": "dev", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                        {"case": "c3", "defect": "d3", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                        {"case": "c4", "defect": "d4", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6},
                    ],
                    "guardrails": {
                        "arm_a_false_positives": 0,
                        "arm_b_false_positives": 0,
                        "arm_a_clean_ok": 15,
                        "arm_a_clean_trials": 16,
                        "arm_b_clean_ok": 12,
                        "arm_b_clean_trials": 12,
                    },
                }),
                encoding="utf-8",
            )
            suite_path.write_text(
                json.dumps({
                    "cases": [
                        {"id": "c1", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["d1"]},
                        {"id": "c2", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                        {"id": "c3", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["d3"]},
                        {"id": "c4", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                    ]
                }),
                encoding="utf-8",
            )
            r = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT_PATH), "report",
                    "--results", str(results_path),
                    "--suite", str(suite_path),
                    "--weak-recall", "0.25",
                    "--ensemble-draw", "4",
                    "--ensemble-mode", "hybrid",
                    "--title", "Eval <script>alert(1)</script>",
                    "--out", str(out_html),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r.returncode, r.stderr)
            meta = json.loads(r.stdout)
            self.assertEqual("supported", meta["verdict"])
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("<!DOCTYPE html>", html_text)
            self.assertIn("Interactive Power &amp; Intra-Case Correlation (ICC) Simulator", html_text)
            self.assertIn("Case-Level Sign-Flip p", html_text)
            self.assertIn("Weak Baseline (25.0%)", html_text)
            self.assertIn("<strong>Could it just be luck?</strong>", html_text)
            self.assertIn("<strong>How to read this:</strong>", html_text)
            self.assertIn("The Repeat-Same-Case Trap", html_text)
            # Zero external CDN/network links
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            # Strict HTML + JSON script-tag escaping
            self.assertNotIn("<script>alert(1)</script>", html_text)
            self.assertNotIn("c1</script>", html_text)

    def test_adequacy_review_regressions_icc_asymptote_leakage_escaping_and_gates(self):
        # 1. Exact ICC float64 rounding asymptote: total_obs=100, icc=0.29 -> 100*0.29=29 exact
        at_asymp = self.bench.plan_replicates(cases=29, baseline_rate=0.5, target_lift=0.194, icc=0.29)
        self.assertEqual(100, at_asymp["total_observations_per_arm_for_power"])
        self.assertFalse(at_asymp["replicates_reachable_at_icc"])
        self.assertEqual(30, at_asymp["min_cases_required_at_icc"])
        with self.assertRaises(ValueError):
            self.bench.plan_replicates(cases=8, baseline_rate=0.35, target_lift=0.15, alpha=0.05, power=0.01)

        # 2. score_ab rejects missing case/defect, duplicates, and cross-split case leakage
        for bad_defects in (
            [{"defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6}],
            [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
            [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "c1", "defect": "d2", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
        ):
            with self.assertRaises(ValueError):
                self.bench.score_ab({"defects": bad_defects}, min_replicates=6)

        # 3. Guardrail FP rate weights by per-case agent runs + clean trials (not defect-row count)
        multi_def = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
                {"case": "c1", "defect": "d2", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
                {"case": "c2", "defect": "d3", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
            ],
            "guardrails": {
                "arm_a_false_positives": 1,
                "arm_b_false_positives": 1,
                "arm_a_clean_ok": 6,
                "arm_a_clean_trials": 6,
                "arm_b_clean_ok": 6,
                "arm_b_clean_trials": 6,
            },
        }
        sc = self.bench.score_ab(multi_def, min_replicates=6)
        # 2 unique cases * 6 + 6 clean = 18 agent runs per arm -> 1/18 = 0.0556
        self.assertAlmostEqual(round(1 / 18, 4), sc["guardrails"]["arm_a_fp_per_trial"], places=4)
        self.assertEqual("supported", sc["verdict"])

        # 4. run_sanity_gate rejects heldout with zero positive cases and invalid bounds
        no_ho_pos = {
            "cases": [
                {"id": "d1", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["b1"]},
                {"id": "h1", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                {"id": "h2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
            ]
        }
        gate_ho = self.bench.run_sanity_gate(no_ho_pos)
        self.assertFalse(gate_ho["passed"])
        self.assertFalse(gate_ho["checks"]["has_heldout_positives"])
        with self.assertRaises(ValueError):
            self.bench.run_sanity_gate(no_ho_pos, max_weak_recall=85.0)

        # 5. exact_ensemble_probs validates hits/n bounds; fisher_exact_distribution stays contiguous
        with self.assertRaises(ValueError):
            self.bench.exact_ensemble_probs(8, 6, 2, 6, draw=4, mode="pure")
        dist = self.bench.fisher_exact_distribution(5, 95, 95, 5, max_bins=41)
        xs = [b["x"] for b in dist["bins"]]
        self.assertEqual(xs, list(range(xs[0], xs[-1] + 1)))
        self.assertTrue(dist["window_clipped"])
        self.assertFalse(dist["observed_in_window"])

        # 6. Multi-language test file detection + mine_history ref/limit validation
        self.assertTrue(self.bench._is_test_file("pkg/foo_test.go"))
        self.assertTrue(self.bench._is_test_file("web/app.test.ts"))
        self.assertTrue(self.bench._is_test_file("web/app.spec.js"))
        with self.assertRaises(ValueError):
            self.bench.mine_history(Path("."), limit=0)
        with self.assertRaises(ValueError):
            self.bench.mine_history(Path("."), ref="--all")

        # 7. report validates --weak-recall without --suite, surfaces sanity_gate failures, and escapes <!--<script>
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "res.json"
            out_p = tdir / "out.html"
            res_p.write_text(
                json.dumps({
                    "defects": [
                        {"case": "c1<!--<script>", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
                        {"case": "c2", "defect": "d2", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
                    ]
                }),
                encoding="utf-8",
            )
            bad_wr = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--weak-recall", "999", "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(2, bad_wr.returncode)

            sat_wr = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--weak-recall", "0.92", "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, sat_wr.returncode, sat_wr.stderr)
            html_out = out_p.read_text(encoding="utf-8")
            self.assertIn("Weak Baseline (92.0%)", html_out)
            self.assertIn("Ceiling saturation:", html_out)
            self.assertNotIn("All automated guardrail and statistical presumption checks passed cleanly.", html_out)
            self.assertNotIn("c1<!--<script>", html_out)

    def test_precision_supported_observable_split_lang_breakdown_and_interactive_filters(self):
        # Recall tied on heldout, but huge statistically significant FP drop & clean specificity jump -> precision_supported!
        data = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "lang": ".py", "context_sufficient": True, "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "d2", "defect": "o", "split": "dev", "lang": ".go", "context_sufficient": False, "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h1", "defect": "o", "split": "heldout", "lang": ".py", "context_sufficient": True, "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 3, "arm_b_fp": 0},
                {"case": "h2", "defect": "o", "split": "heldout", "lang": ".rs", "context_sufficient": True, "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h3", "defect": "o", "split": "heldout", "lang": ".go", "context_sufficient": False, "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h4", "defect": "o", "split": "heldout", "lang": ".ts", "context_sufficient": False, "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "arm_a_fp": 3, "arm_b_fp": 0},
                {"case": "h5", "defect": "o", "split": "heldout", "lang": ".ps1", "context_sufficient": True, "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 2, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h6", "defect": "o", "split": "heldout", "lang": ".ts", "context_sufficient": True, "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 2, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
            ],
            "guardrails": {
                "arm_a_false_positives": 18,
                "arm_b_false_positives": 0,
                "arm_a_clean_ok": 4,
                "arm_a_clean_trials": 20,
                "arm_b_clean_ok": 16,
                "arm_b_clean_trials": 20,
            },
        }
        scored = self.bench.score_ab(data, min_replicates=6)
        self.assertEqual("precision_supported", scored["verdict"])
        self.assertIn("observable", scored["splits"])
        self.assertEqual(5, scored["splits"]["observable"]["n_defects"])
        self.assertIn(".py", scored["by_lang"])
        self.assertLess(scored["precision"]["clean_fisher_p"], 0.001)
        self.assertLess(scored["precision"]["fp_sign_flip_heldout"]["p_two_sided"], 0.05)
        self.assertTrue(any("context_sufficient=false" in w for w in scored["presumption_warnings"]))

        # Validation rejects non-bool context_sufficient, unpaired fp, or conflicting per-case fp
        for bad_row in (
            {"case": "x", "defect": "d1", "split": "dev", "context_sufficient": "yes", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6},
            {"case": "x", "defect": "d1", "split": "dev", "arm_a_fp": 1, "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6},
        ):
            with self.assertRaises(ValueError):
                self.bench.score_ab({"defects": [bad_row]}, min_replicates=6)
        with self.assertRaises(ValueError):
            self.bench.score_ab(
                {
                    "defects": [
                        {"case": "x", "defect": "d1", "split": "dev", "arm_a_fp": 1, "arm_b_fp": 0, "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6},
                        {"case": "x", "defect": "d2", "split": "dev", "arm_a_fp": 2, "arm_b_fp": 0, "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6},
                    ]
                },
                min_replicates=6,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "res.json"
            out_p = tdir / "report.html"
            res_p.write_text(json.dumps(data), encoding="utf-8")
            # CLI score-ab returns exit 0 on precision_supported
            r_sc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(res_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_sc.returncode, r_sc.stderr)
            r_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_out = out_p.read_text(encoding="utf-8")
            self.assertIn("Proven Precision Win", html_out)
            self.assertIn("Observable Bugs Only", html_out)
            self.assertIn("Did False Alarms Drop?", html_out)
            self.assertIn("How Did It Perform By Language?", html_out)
            self.assertIn("id=\"flt-lang\"", html_out)
            self.assertIn("id=\"flt-obs\"", html_out)
            self.assertIn("id=\"flt-search\"", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("https://", html_out)

    def test_newcombe_tango_noninferiority_and_efficiency_supported(self):
        # 1. Newcombe-Wilson score CI: exact symmetry & boundary behavior
        nc_eq = self.bench.newcombe_score_ci(40, 50, 40, 50, alpha=0.05)
        self.assertEqual(0.0, nc_eq["delta"])
        self.assertLess(nc_eq["ci_lower"], 0.0)
        self.assertGreater(nc_eq["ci_upper"], 0.0)
        self.assertAlmostEqual(-nc_eq["ci_lower"], nc_eq["ci_upper"], places=4)
        self.assertGreater(nc_eq["one_sided_lower"], nc_eq["ci_lower"])

        # 2. Tango (1998) exact paired score test:
        # Zero discordant pairs on N=60 with margin=0.05 -> Z = sqrt(60*0.05/0.95) = 1.7770, p < 0.05
        t60 = self.bench.tango_paired_noninferiority(40, 0, 0, 20, margin=0.05, alpha=0.05)
        self.assertTrue(t60["non_inferior"])
        self.assertAlmostEqual(1.7770, t60["z_stat"], places=3)
        self.assertGreater(t60["one_sided_lower"], -0.05)
        # Same zero discordant pairs on N=20 -> underpowered for 5% margin (p > 0.05)
        t20 = self.bench.tango_paired_noninferiority(14, 0, 0, 6, margin=0.05, alpha=0.05)
        self.assertFalse(t20["non_inferior"])
        self.assertLess(t20["one_sided_lower"], -0.05)
        # Clear regression (n10=12, n01=1) must fail non-inferiority
        t_bad = self.bench.tango_paired_noninferiority(20, 12, 1, 7, margin=0.05, alpha=0.05)
        self.assertFalse(t_bad["non_inferior"])
        self.assertGreater(t_bad["p_noninferiority"], 0.5)

        # 3. efficiency_supported verdict on parity at -40% cost with sufficient cases
        defects = []
        for i in range(1, 13):
            sp = "dev" if i <= 6 else "heldout"
            defects.append({
                "case": f"c{i}", "defect": "o", "split": sp,
                "arm_a_hits": 18, "arm_a_trials": 20,
                "arm_b_hits": 18, "arm_b_trials": 20,
            })
        eff_data = {
            "defects": defects,
            "guardrails": {
                "arm_a_false_positives": 0, "arm_b_false_positives": 0,
                "arm_a_clean_ok": 12, "arm_a_clean_trials": 12,
                "arm_b_clean_ok": 12, "arm_b_clean_trials": 12,
            },
            "cost": {"arm_a_cost": 5.0, "arm_b_cost": 3.0, "metric": "agents", "unit": "agents/case"},
            "paired_counts": {"n11": 50, "n10": 1, "n01": 1, "n00": 8},
        }
        # Without non-inferiority margin -> inconclusive (backward-compatible)
        sc_plain = self.bench.score_ab(eff_data, min_replicates=6)
        self.assertEqual("inconclusive", sc_plain["verdict"])
        # With non-inferiority margin 0.10 + 40% cost reduction -> efficiency_supported!
        sc_eff = self.bench.score_ab(eff_data, min_replicates=6, non_inferiority_margin=0.10)
        self.assertEqual("efficiency_supported", sc_eff["verdict"])
        self.assertAlmostEqual(0.4, sc_eff["efficiency"]["cost_reduction_pct"], places=4)
        self.assertTrue(sc_eff["efficiency"]["tango_paired"]["non_inferior"])

        # Guardrail FP increase MUST still trigger regression even with huge cost reduction!
        eff_bad_fp = json.loads(json.dumps(eff_data))
        eff_bad_fp["guardrails"]["arm_b_false_positives"] = 3
        self.assertEqual("regression", self.bench.score_ab(eff_bad_fp, min_replicates=6, non_inferiority_margin=0.10)["verdict"])

        # Small cost reduction (< 15% default) must NOT pass efficiency_supported
        eff_low_save = json.loads(json.dumps(eff_data))
        eff_low_save["cost"]["arm_b_cost"] = 4.6  # only 8% savings
        self.assertEqual("inconclusive", self.bench.score_ab(eff_low_save, min_replicates=6, non_inferiority_margin=0.10)["verdict"])

        # Validation rejects bool / out-of-range margin or negative cost
        with self.assertRaises(ValueError):
            self.bench.score_ab(eff_data, non_inferiority_margin=True)
        with self.assertRaises(ValueError):
            self.bench.score_ab(eff_data, non_inferiority_margin=0.0)
        with self.assertRaises(ValueError):
            self.bench.score_ab(eff_data, non_inferiority_margin=0.8)

        # CLI score-ab exit 0 and HTML report renders Section 4c & 4d with zero external URLs
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "eff.json"
            out_p = tdir / "eff_report.html"
            res_p.write_text(json.dumps(eff_data), encoding="utf-8")
            r_sc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(res_p), "--non-inferiority-margin", "0.10"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_sc.returncode, r_sc.stderr)
            self.assertEqual("efficiency_supported", json.loads(r_sc.stdout)["verdict"])
            r_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--non-inferiority-margin", "0.10", "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_out = out_p.read_text(encoding="utf-8")
            self.assertIn("Proven Efficiency Win", html_out)
            self.assertIn("Anytime-Valid Sequential Evidence", html_out)
            self.assertIn("Non-Inferiority &amp; Cost Efficiency", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("https://", html_out)

    def test_anytime_e_process_calibration_invariance_and_sequential_cli(self):
        # 1. Strong positive stream triggers stop_supported early
        pos_diffs = [0.5] * 25
        ep_pos = self.bench.anytime_e_process(pos_diffs, null_mean=0.0, alpha=0.05)
        self.assertEqual("stop_supported", ep_pos["stop_decision"])
        self.assertIsNotNone(ep_pos["first_stop_step"])
        self.assertLess(ep_pos["first_stop_step"], 25)
        self.assertLess(ep_pos["anytime_p_two_sided"], 0.05)

        # 2. Final e_pos is permutation-invariant (cannot p-hack final e-value by reordering rows)
        mixed = [0.4, -0.1, 0.3, 0.0, 0.5, -0.2, 0.2, 0.6, 0.1, -0.05]
        ep1 = self.bench.anytime_e_process(mixed, null_mean=0.0, alpha=0.05)
        ep2 = self.bench.anytime_e_process(list(reversed(mixed)), null_mean=0.0, alpha=0.05)
        self.assertAlmostEqual(ep1["e_pos"], ep2["e_pos"], places=4)
        self.assertAlmostEqual(ep1["e_neg"], ep2["e_neg"], places=4)

        # 3. Strong negative stream triggers stop_regression early
        neg_diffs = [-0.5] * 25
        ep_neg = self.bench.anytime_e_process(neg_diffs, null_mean=0.0, alpha=0.05)
        self.assertEqual("stop_regression", ep_neg["stop_decision"])
        self.assertIsNotNone(ep_neg["first_stop_step"])

        # 4. Ville's inequality empirical Type I calibration under continuous peeking (400 null streams of 40 cases)
        import random as _rnd
        rng = _rnd.Random(42)
        false_stops = 0
        trials = 400
        for _ in range(trials):
            stream = [1.0 if rng.getrandbits(1) else -1.0 for _ in range(40)]
            res = self.bench.anytime_e_process(stream, null_mean=0.0, alpha=0.05)
            if res["stop_decision"] != "continue":
                false_stops += 1
        # Must stay well below 0.05 (at alpha=0.05 two-sided, Ville guarantees <= 5%; allow tiny MC slack <= 7.5%)
        self.assertLessEqual(false_stops / trials, 0.075)

        # 5. CLI sequential-check subcommand (exit 0 on stop_supported, exit 1 on continue)
        with tempfile.TemporaryDirectory() as tmp:
            res_p = Path(tmp) / "seq.json"
            res_p.write_text(
                json.dumps({
                    "defects": [
                        {"case": f"s{i}", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 4, "arm_b_hits": 3, "arm_b_trials": 4}
                        for i in range(25)
                    ]
                }),
                encoding="utf-8",
            )
            r_seq = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(res_p), "--split", "heldout"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_seq.returncode, r_seq.stderr)
            seq_out = json.loads(r_seq.stdout)
            self.assertIn("stop_supported", seq_out["recommended_action"])
            self.assertIsNotNone(seq_out["e_process"]["first_stop_step"])

    def test_step1_adequacy_review_regressions(self):
        # 1. Failing tango_paired blocks efficiency_supported even when pooled Newcombe passes
        defects = [
            {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 10, "arm_a_trials": 20, "arm_b_hits": 10, "arm_b_trials": 20}
            for i in range(4)
        ] + [
            {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 10, "arm_a_trials": 20, "arm_b_hits": 10, "arm_b_trials": 20}
            for i in range(8)
        ]
        discordant_data = {
            "defects": defects,
            "cost": {"arm_a_cost": 5.0, "arm_b_cost": 3.0, "metric": "agents", "unit": "agents/case"},
            "paired_counts": {"n11": 10, "n10": 110, "n01": 110, "n00": 10},
        }
        sc_tango = self.bench.score_ab(discordant_data, min_replicates=6, non_inferiority_margin=0.095)
        self.assertFalse(sc_tango["efficiency"]["tango_paired"]["non_inferior"])
        self.assertFalse(sc_tango["efficiency"]["non_inferior_all"])
        self.assertNotEqual("efficiency_supported", sc_tango["verdict"])

        # 2. SVG contains <tspan> (never HTML <strong> inside <svg>) and renders Tango row
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "disc.json"
            out_p = tdir / "disc.html"
            res_p.write_text(json.dumps(discordant_data), encoding="utf-8")
            r_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--non-inferiority-margin", "0.095", "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_out = out_p.read_text(encoding="utf-8")
            self.assertIn("Tango Paired (p=", html_out)
            self.assertIn("<tspan font-weight=\"700\"", html_out)
            # Ensure no <strong> appears inside any <svg>...</svg> block
            import re as _re
            for svg_block in _re.findall(r"<svg\b.*?</svg>", html_out, flags=_re.S):
                self.assertNotIn("<strong", svg_block)

        # 3. sequential_check refuses stop_supported when guardrails regress (returns stop_regression, exit 1)
        bad_guard = {
            "defects": [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 4, "arm_b_hits": 3, "arm_b_trials": 4}
                for i in range(25)
            ],
            "guardrails": {"arm_a_false_positives": 0, "arm_b_false_positives": 20},
        }
        seq_gr = self.bench.sequential_check(bad_guard, split="heldout")
        self.assertEqual("stop_regression", seq_gr["recommended_action"])
        self.assertTrue(seq_gr["guardrail_issues"])

        # 4. sequential_check does NOT latch stop_supported when early dev cases reverse on heldout
        reversed_batch = {
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
                for i in range(9)
            ] + [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6}
                for i in range(9)
            ]
        }
        seq_rev = self.bench.sequential_check(reversed_batch, split="all")
        self.assertNotEqual("stop_supported", seq_rev["recommended_action"])
        self.assertEqual("continue", seq_rev["e_process"]["stop_decision"])

        # 5. Single-case presumption warning honors custom alpha (both alpha=0.01 and alpha=0.10)
        custom_alpha_data = {
            "defects": [
                {"case": "d1", "defect": "a", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h1", "defect": "b", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 6, "arm_b_trials": 10},
            ]
        }
        sc_a01 = self.bench.score_ab(custom_alpha_data, min_replicates=6, alpha=0.01)
        self.assertLess(sc_a01["splits"]["all"]["pooled_fisher_p"], 0.01)
        self.assertTrue(any("Pooled Fisher" in w for w in sc_a01["presumption_warnings"]))
        # At alpha=0.10 with p_all in (0.05, 0.10), warning must also fire
        alpha10_data = {
            "defects": [
                {"case": "d1", "defect": "a", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 7, "arm_b_trials": 10},
                {"case": "h1", "defect": "b", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 6, "arm_b_trials": 10},
            ]
        }
        sc_a10 = self.bench.score_ab(alpha10_data, min_replicates=6, alpha=0.10)
        self.assertGreater(sc_a10["splits"]["all"]["pooled_fisher_p"], 0.05)
        self.assertLess(sc_a10["splits"]["all"]["pooled_fisher_p"], 0.10)
        self.assertTrue(any("Pooled Fisher" in w for w in sc_a10["presumption_warnings"]))

    def test_per_case_cost_sign_flip_outlier_gate_warnings_and_section_4e_html(self):
        # 1. Consistent per-case cost drop across 12 cases (auto-deriving aggregate cost) -> efficiency_supported
        defects = []
        for i in range(12):
            sp = "dev" if i < 6 else "heldout"
            defects.append({
                "case": f"c{i + 1}",
                "defect": "d1",
                "split": sp,
                "arm_a_hits": 9,
                "arm_a_trials": 10,
                "arm_b_hits": 9,
                "arm_b_trials": 10,
                "arm_a_cost": 40000 + i * 500,
                "arm_b_cost": 16000 + i * 200,
            })
        data = {
            "cost": {"metric": "Context read", "unit": "bytes"},
            "defects": defects,
            "guardrails": {
                "arm_a_false_positives": 0,
                "arm_b_false_positives": 0,
                "arm_a_clean_ok": 12,
                "arm_a_clean_trials": 12,
                "arm_b_clean_ok": 12,
                "arm_b_clean_trials": 12,
            },
        }
        sc = self.bench.score_ab(data, min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15)
        self.assertEqual("efficiency_supported", sc["verdict"])
        pcc = sc["per_case_cost"]
        self.assertEqual("Context read", pcc["metric"])
        self.assertEqual("bytes", pcc["unit"])
        self.assertEqual(12, pcc["all"]["improved"])
        self.assertLess(pcc["all"]["sign_flip"]["p_positive"], 0.001)
        self.assertTrue(sc["efficiency"]["per_case_cost_significant"])
        self.assertTrue(sc["efficiency"]["cost_reduction_met"])

        # 2. Single-outlier cost drop (mean drops > 40% from 1 case while 11 cases regressed) must NOT pass efficiency_supported!
        outlier_data = json.loads(json.dumps(data))
        for i, row in enumerate(outlier_data["defects"]):
            if i == 0:
                row["arm_a_cost"] = 500000
                row["arm_b_cost"] = 1000
            else:
                row["arm_a_cost"] = 10000
                row["arm_b_cost"] = 12000
        sc_out = self.bench.score_ab(outlier_data, min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15)
        self.assertNotEqual("efficiency_supported", sc_out["verdict"])
        self.assertFalse(sc_out["efficiency"]["per_case_cost_significant"])
        self.assertFalse(sc_out["efficiency"]["cost_reduction_met"])
        self.assertTrue(any("outliers" in w for w in sc_out["presumption_warnings"]))

        # 3. Significant cost increase warns even when recall wins 'supported'
        cost_up = json.loads(json.dumps(data))
        for row in cost_up["defects"]:
            row["arm_a_hits"] = 2
            row["arm_b_hits"] = 9
            row["arm_a_cost"], row["arm_b_cost"] = row["arm_b_cost"], row["arm_a_cost"]
        sc_up = self.bench.score_ab(cost_up, min_replicates=6)
        self.assertEqual("supported", sc_up["verdict"])
        self.assertTrue(any("significantly increased Context read" in w for w in sc_up["presumption_warnings"]))

        # 4. Partial cost coverage & dev cost overfitting warnings
        overfit = json.loads(json.dumps(data))
        for row in overfit["defects"]:
            if row["split"] == "heldout":
                row["arm_a_cost"] = 20000
                row["arm_b_cost"] = 18000  # 10% vs ~60% on dev -> >= 15 pts gap
        del overfit["defects"][0]["arm_a_cost"]
        del overfit["defects"][0]["arm_b_cost"]
        sc_of = self.bench.score_ab(overfit, min_replicates=6)
        self.assertTrue(any("Partial Context read coverage" in w for w in sc_of["presumption_warnings"]))
        self.assertTrue(any("dev cost overfitting" in w for w in sc_of["presumption_warnings"]))

        # 5. Strict validation on per-case cost fields
        for bad_defects in (
            [{"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": 100}],
            [{"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": -5, "arm_b_cost": 10}],
            [{"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": True, "arm_b_cost": 10}],
            [{"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": float("nan"), "arm_b_cost": 10}],
            [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": 100, "arm_b_cost": 50},
                {"case": "c1", "defect": "d2", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "arm_a_cost": 200, "arm_b_cost": 50},
            ],
        ):
            with self.assertRaises(ValueError):
                self.bench.score_ab({"defects": bad_defects}, min_replicates=6)

        # 6. HTML report renders Section 4e, KPI, Cost column, and Cost Reduced filter with zero external URLs
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "res.json"
            out_p = tdir / "report.html"
            res_p.write_text(json.dumps(data), encoding="utf-8")
            r_sc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(res_p), "--non-inferiority-margin", "0.10"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_sc.returncode, r_sc.stderr)
            r_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--non-inferiority-margin", "0.10", "--out", str(out_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_out = out_p.read_text(encoding="utf-8")
            self.assertIn("Proven Efficiency Win", html_out)
            self.assertIn("4e. Did Context read Drop Across Cases, or Just One Outlier?", html_out)
            self.assertIn("two-sided p=", html_out)
            self.assertIn("one-sided p=", html_out)
            self.assertIn('value="costsaved"', html_out)
            self.assertIn("40,000 bytes", html_out)
            self.assertNotIn("http://", html_out)
            self.assertNotIn("https://", html_out)

    def test_per_case_cost_hardening_regressions(self):
        def _base_rows(n_dev=6, n_ho=6, a_cost=40000, b_cost=16000):
            rows = []
            for i in range(n_dev + n_ho):
                sp = "dev" if i < n_dev else "heldout"
                rows.append({
                    "case": f"c{i + 1}",
                    "defect": "d1",
                    "split": sp,
                    "arm_a_hits": 9,
                    "arm_a_trials": 10,
                    "arm_b_hits": 9,
                    "arm_b_trials": 10,
                    "arm_a_cost": a_cost,
                    "arm_b_cost": b_cost,
                })
            return rows

        guardrails = {
            "arm_a_false_positives": 0,
            "arm_b_false_positives": 0,
            "arm_a_clean_ok": 12,
            "arm_a_clean_trials": 12,
            "arm_b_clean_ok": 12,
            "arm_b_clean_trials": 12,
        }

        # 1a. Dev-only cost (held-out rows omit cost) must NOT pass efficiency_supported
        dev_only = _base_rows()
        for row in dev_only:
            if row["split"] == "heldout":
                del row["arm_a_cost"]
                del row["arm_b_cost"]
        sc_dev_only = self.bench.score_ab(
            {"cost": {"metric": "Context read", "unit": "bytes"}, "defects": dev_only, "guardrails": guardrails},
            min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_dev_only["verdict"])
        self.assertFalse(sc_dev_only["efficiency"]["heldout_cost_reduction_met"])
        self.assertFalse(sc_dev_only["efficiency"]["cost_reduction_met"])

        # 1b. Dev cost drops strongly while held-out regresses (+20%) must NOT pass efficiency_supported
        ho_reg = _base_rows(n_dev=8, n_ho=4, a_cost=50000, b_cost=10000)
        for row in ho_reg:
            if row["split"] == "heldout":
                row["arm_a_cost"] = 10000
                row["arm_b_cost"] = 12000
        sc_ho_reg = self.bench.score_ab(
            {"cost": {"metric": "Context read", "unit": "bytes"}, "defects": ho_reg, "guardrails": guardrails},
            min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_ho_reg["verdict"])
        self.assertFalse(sc_ho_reg["efficiency"]["heldout_cost_reduction_met"])
        self.assertFalse(sc_ho_reg["efficiency"]["cost_reduction_met"])

        # 2. Scale-invariant outlier bypass (5 large cases 300k->100k, 10 normal cases 15k->18k, median -20%)
        skew_rows = []
        for i in range(15):
            sp = "dev" if i < 9 else "heldout"
            is_whale = i in (0, 1, 2, 9, 10)
            skew_rows.append({
                "case": f"s{i + 1}",
                "defect": "d1",
                "split": sp,
                "arm_a_hits": 9,
                "arm_a_trials": 10,
                "arm_b_hits": 9,
                "arm_b_trials": 10,
                "arm_a_cost": 300000 if is_whale else 15000,
                "arm_b_cost": 100000 if is_whale else 18000,
            })
        sc_skew = self.bench.score_ab(
            {"cost": {"metric": "Tokens", "unit": "tok"}, "defects": skew_rows, "guardrails": guardrails},
            min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_skew["verdict"])
        self.assertFalse(sc_skew["efficiency"]["per_case_cost_significant"])
        self.assertFalse(sc_skew["efficiency"]["cost_reduction_met"])
        self.assertGreater(sc_skew["per_case_cost"]["all"]["sign_flip"]["p_positive"], 0.05)
        self.assertTrue(any("outliers" in w for w in sc_skew["presumption_warnings"]))

        # 3. Aggregate results.cost reconciliation: conflict raises ValueError, matching succeeds
        conflict_rows = _base_rows(a_cost=100, b_cost=99)
        with self.assertRaises(ValueError):
            self.bench.score_ab(
                {
                    "cost": {"metric": "USD", "unit": "USD", "arm_a_cost": 5.0, "arm_b_cost": 3.0},
                    "defects": conflict_rows,
                    "guardrails": guardrails,
                },
                min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
            )
        matching_rows = _base_rows(a_cost=40000, b_cost=16000)
        sc_match = self.bench.score_ab(
            {
                "cost": {"metric": "Context read", "unit": "bytes", "arm_a_cost": 40000, "arm_b_cost": 16000},
                "defects": matching_rows,
                "guardrails": guardrails,
            },
            min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
        )
        self.assertEqual("efficiency_supported", sc_match["verdict"])

        # 4. Small positive sub-cent USD costs do not truncate to 0.0 before gating/warnings or in HTML
        small_save_rows = _base_rows(a_cost=0.00008, b_cost=0.00004)
        sc_small_save = self.bench.score_ab(
            {"cost": {"metric": "API cost", "unit": "USD"}, "defects": small_save_rows, "guardrails": guardrails},
            min_replicates=6, non_inferiority_margin=0.10, min_cost_reduction=0.15,
        )
        self.assertEqual("efficiency_supported", sc_small_save["verdict"])
        self.assertGreater(sc_small_save["per_case_cost"]["all"]["mean_reduction"], 0.0)
        self.assertAlmostEqual(0.5, sc_small_save["efficiency"]["cost_reduction_pct"], places=4)

        small_inc_rows = _base_rows(a_cost=0.00002, b_cost=0.00006)
        for row in small_inc_rows:
            row["arm_a_hits"] = 2
            row["arm_b_hits"] = 9
        sc_small_inc = self.bench.score_ab(
            {"cost": {"metric": "API cost", "unit": "USD"}, "defects": small_inc_rows, "guardrails": guardrails},
            min_replicates=6,
        )
        self.assertEqual("supported", sc_small_inc["verdict"])
        self.assertTrue(any("significantly increased API cost" in w for w in sc_small_inc["presumption_warnings"]))

        # 5. Section 4e SVG negative-bar labels never collide with case names, and small costs render non-0.00
        import re as _re
        import importlib.util as _ilu
        rep_spec = _ilu.spec_from_file_location(
            "eval_report", SCRIPT_PATH.parent / "eval_report.py"
        )
        eval_report = _ilu.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)

        svg = eval_report._render_per_case_cost_svg(sc_small_inc["per_case_cost"])
        self.assertNotIn("0.00 USD", svg)
        # Extract x coordinate of case name labels (fill="#cbd5e1") and negative bar labels (fill="#f43f5e" with text-anchor="end")
        case_xs = [float(m) for m in _re.findall(r'<text x="([0-9.]+)"[^>]*fill="#cbd5e1"', svg)]
        neg_xs = [float(m) for m in _re.findall(r'<text x="([0-9.]+)"[^>]*text-anchor="end" fill="#f43f5e"', svg)]
        self.assertTrue(case_xs and neg_xs)
        self.assertGreater(min(neg_xs), max(case_xs) + 100.0)

    def test_multiprovider_cost_breakdown_pricing_unpriced_guard_and_html(self):
        # 1. Mixed-provider priced benchmark (Arm A = Claude direct USD; Arm B = Claude USD + priced Codex tokens)
        clean_cases = [
            {
                "case": f"cl{i + 1}",
                "split": "dev" if i < 2 else "heldout",
                "arm_a_ok": 6,
                "arm_a_trials": 6,
                "arm_b_ok": 6,
                "arm_b_trials": 6,
                "arm_a_fp": 0,
                "arm_b_fp": 0,
            }
            for i in range(4)
        ]
        # Arm A Claude = $0.40 -> total $0.40
        # Arm B Claude = $0.16 + Codex (50k uncached * $1/1M + 100k cached * $0.1/1M + 2k output * $5/1M) = $0.16 + $0.07 = $0.23 (-42.5%)
        priced_defects = []
        for i in range(12):
            sp = "dev" if i < 6 else "heldout"
            priced_defects.append({
                "case": f"mp{i + 1}",
                "defect": "d1",
                "split": sp,
                "arm_a_hits": 9,
                "arm_a_trials": 10,
                "arm_b_hits": 9,
                "arm_b_trials": 10,
                "arm_a_fp": 0,
                "arm_b_fp": 0,
                "arm_a_cost_breakdown": {"claude": {"usd": 0.40, "output_tokens": 1200}},
                "arm_b_cost_breakdown": {
                    "claude": {"usd": 0.16, "output_tokens": 600},
                    "codex": {
                        "input_tokens": 150000,
                        "cached_input_tokens": 100000,
                        "output_tokens": 2000,
                    },
                },
            })
        pricing_cfg = {
            "codex": {
                "input_per_1m": 1.0,
                "cached_input_per_1m": 0.1,
                "output_per_1m": 5.0,
            }
        }
        guardrails = {
            "arm_a_false_positives": 0,
            "arm_b_false_positives": 0,
            "arm_a_clean_ok": 24,
            "arm_a_clean_trials": 24,
            "arm_b_clean_ok": 24,
            "arm_b_clean_trials": 24,
        }
        priced_payload = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "cost": {"pricing": pricing_cfg},
            "defects": priced_defects,
            "clean_cases": clean_cases,
            "guardrails": guardrails,
        }
        sc_priced = self.bench.score_ab(
            priced_payload,
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertEqual("efficiency_supported", sc_priced["verdict"])
        cb = sc_priced["cost_breakdown"]
        self.assertTrue(cb["complete"])
        self.assertEqual({"arm_a": [], "arm_b": []}, cb["unpriced_providers"])
        self.assertAlmostEqual(0.40, cb["all"]["providers"]["claude"]["arm_a_usd_mean"], places=6)
        self.assertAlmostEqual(0.07, cb["all"]["providers"]["codex"]["arm_b_usd_mean"], places=6)
        self.assertAlmostEqual(0.23, cb["all"]["arm_b_priced_usd_mean"], places=6)
        self.assertEqual("combined_cost", sc_priced["per_case_cost"]["metric"])
        self.assertEqual("USD", sc_priced["per_case_cost"]["unit"])
        self.assertAlmostEqual(0.23, sc_priced["per_case_cost"]["all"]["arm_b_mean"], places=6)
        self.assertTrue(sc_priced["efficiency"]["cost_complete"])

        cost_up_mp = json.loads(json.dumps(priced_payload))
        cost_up_mp["cost"] = {"metric": "total_cost_usd", "pricing": pricing_cfg}
        for row in cost_up_mp["defects"]:
            row["arm_a_cost_breakdown"], row["arm_b_cost_breakdown"] = (
                row["arm_b_cost_breakdown"],
                row["arm_a_cost_breakdown"],
            )
        sc_up_mp = self.bench.score_ab(cost_up_mp, min_replicates=6)
        self.assertEqual("USD", sc_up_mp["per_case_cost"]["unit"])
        self.assertTrue(any("USD/case" in w and "USD/case/case" not in w for w in sc_up_mp["presumption_warnings"]))

        # 2. Unpriced Codex tokens fail-closed block efficiency_supported whether scalar costs are omitted or partial
        unpriced_no_scalar = json.loads(json.dumps(priced_payload))
        del unpriced_no_scalar["cost"]["pricing"]
        for role in ("dev_diagnostic", "release_gate"):
            unpriced_no_scalar["suite_role"] = role
            sc_unp = self.bench.score_ab(
                unpriced_no_scalar,
                min_replicates=6,
                non_inferiority_margin=0.10,
                min_cost_reduction=0.15,
            )
            self.assertNotEqual("efficiency_supported", sc_unp["verdict"])
            self.assertFalse(sc_unp["cost_breakdown"]["complete"])
            self.assertEqual(["codex"], sc_unp["cost_breakdown"]["unpriced_providers"]["arm_b"])
            self.assertFalse(sc_unp["efficiency"]["cost_complete"])
            self.assertFalse(sc_unp["efficiency"]["cost_reduction_met"])
            self.assertTrue(any("Incomplete multi-provider cost accounting" in w for w in sc_unp["presumption_warnings"]))

        unpriced_partial_scalar = json.loads(json.dumps(unpriced_no_scalar))
        for row in unpriced_partial_scalar["defects"]:
            row["arm_a_cost"] = 0.40
            row["arm_b_cost"] = 0.16  # Claude-only scalar claiming -60%
        sc_partial_rg = self.bench.score_ab(
            unpriced_partial_scalar,
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_partial_rg["verdict"])
        self.assertFalse(sc_partial_rg["cost_breakdown"]["complete"])
        self.assertTrue(sc_partial_rg.get("release_gate_failures"))
        self.assertTrue(any("unpriced provider spend" in f for f in sc_partial_rg["release_gate_failures"]))

        # 3. Scalar cost conflicting with priced combined breakdown sum raises ValueError
        mismatch_scalar = json.loads(json.dumps(priced_payload))
        mismatch_scalar["defects"][0]["arm_a_cost"] = 0.40
        mismatch_scalar["defects"][0]["arm_b_cost"] = 0.16  # conflicts with priced $0.23
        with self.assertRaises(ValueError):
            self.bench.score_ab(mismatch_scalar, min_replicates=6)

        # 4. Input-token contradictions, missing component rate, unknown keys, and unpriced clean-case guard
        bad_payloads = []
        p_cached_gt = json.loads(json.dumps(priced_payload))
        p_cached_gt["defects"][0]["arm_b_cost_breakdown"]["codex"]["cached_input_tokens"] = 200000
        bad_payloads.append(p_cached_gt)

        p_uncached_mismatch = json.loads(json.dumps(priced_payload))
        p_uncached_mismatch["defects"][0]["arm_b_cost_breakdown"]["codex"]["uncached_input_tokens"] = 10000
        bad_payloads.append(p_uncached_mismatch)

        p_missing_rate = json.loads(json.dumps(priced_payload))
        del p_missing_rate["cost"]["pricing"]["codex"]["cached_input_per_1m"]
        bad_payloads.append(p_missing_rate)

        p_unknown_rate = json.loads(json.dumps(priced_payload))
        p_unknown_rate["cost"]["pricing"]["codex"]["bogus_per_1m"] = 1.0
        bad_payloads.append(p_unknown_rate)

        p_unknown_comp = json.loads(json.dumps(priced_payload))
        p_unknown_comp["defects"][0]["arm_a_cost_breakdown"]["claude"]["bogus_field"] = 1
        bad_payloads.append(p_unknown_comp)

        for bad in bad_payloads:
            with self.assertRaises(ValueError):
                self.bench.score_ab(bad, min_replicates=6)

        clean_unpriced = json.loads(json.dumps(priced_payload))
        clean_unpriced["clean_cases"][0]["arm_a_cost_breakdown"] = {"claude": {"usd": 0.30}}
        clean_unpriced["clean_cases"][0]["arm_b_cost_breakdown"] = {
            "claude": {"usd": 0.15},
            "codex_extra": {"input_tokens": 50000, "output_tokens": 1000},
        }
        sc_cu = self.bench.score_ab(
            clean_unpriced,
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertFalse(sc_cu["cost_breakdown"]["complete"])
        self.assertEqual(["codex_extra"], sc_cu["cost_breakdown"]["unpriced_providers"]["arm_b"])
        self.assertNotEqual("efficiency_supported", sc_cu["verdict"])

        # 5. Aggregate cost.arm_a_providers / arm_b_providers (priced auto-derivation + unpriced blocking)
        bare_defects = [
            {
                "case": f"agg{i + 1}",
                "defect": "d1",
                "split": "dev" if i < 6 else "heldout",
                "arm_a_hits": 9,
                "arm_a_trials": 10,
                "arm_b_hits": 9,
                "arm_b_trials": 10,
            }
            for i in range(12)
        ]
        sc_agg_priced = self.bench.score_ab(
            {
                "suite_role": "dev_diagnostic",
                "cost": {
                    "pricing": pricing_cfg,
                    "arm_a_providers": {"claude": {"usd": 0.40}},
                    "arm_b_providers": {
                        "claude": {"usd": 0.16},
                        "codex": {"input_tokens": 150000, "cached_input_tokens": 100000, "output_tokens": 2000},
                    },
                },
                "defects": bare_defects,
                "guardrails": guardrails,
            },
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertEqual("efficiency_supported", sc_agg_priced["verdict"])
        self.assertAlmostEqual(0.23, sc_agg_priced["efficiency"]["arm_b_cost"], places=6)

        sc_agg_unpriced = self.bench.score_ab(
            {
                "suite_role": "dev_diagnostic",
                "cost": {
                    "arm_a_providers": {"claude": {"usd": 0.40}},
                    "arm_b_providers": {"claude": {"usd": 0.16}, "codex": {"input_tokens": 150000, "output_tokens": 2000}},
                },
                "defects": bare_defects,
                "guardrails": guardrails,
            },
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_agg_unpriced["verdict"])
        self.assertFalse(sc_agg_unpriced["cost_breakdown"]["complete"])

        # Probe 1: Unpriced aggregate cost.arm_b_providers alongside priced defect rows also blocks efficiency_supported
        agg_plus_defects = json.loads(json.dumps(priced_payload))
        agg_plus_defects["cost"]["arm_a_providers"] = {"claude": {"usd": 0.40}}
        agg_plus_defects["cost"]["arm_b_providers"] = {
            "claude": {"usd": 0.16},
            "unlisted_provider": {"input_tokens": 50000, "output_tokens": 1000},
        }
        sc_apd = self.bench.score_ab(
            agg_plus_defects,
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertFalse(sc_apd["cost_breakdown"]["complete"])
        self.assertEqual(["unlisted_provider"], sc_apd["cost_breakdown"]["unpriced_providers"]["arm_b"])
        self.assertNotEqual("efficiency_supported", sc_apd["verdict"])

        # Probe 2: Priced clean-case cost regressions offsetting defect savings block efficiency_supported
        clean_offset = json.loads(json.dumps(priced_payload))
        for crow in clean_offset["clean_cases"]:
            crow["arm_a_cost_breakdown"] = {"claude": {"usd": 0.10}}
            crow["arm_b_cost_breakdown"] = {"claude": {"usd": 2.00}}
        sc_co = self.bench.score_ab(
            clean_offset,
            min_replicates=6,
            non_inferiority_margin=0.10,
            min_cost_reduction=0.15,
        )
        self.assertNotEqual("efficiency_supported", sc_co["verdict"])
        self.assertTrue(any("Clean-case cost spend offset defect-case savings" in w for w in sc_co["presumption_warnings"]))

        # 6. HTML report renders provider breakdown and unpriced warning without external URLs
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            for tag, payload, expected_bits in (
                (
                    "priced",
                    priced_payload,
                    ("Per-Provider Breakdown", "codex", "Priced", "0.23 USD"),
                ),
                (
                    "unpriced",
                    unpriced_no_scalar,
                    ("4e. Multi-Provider Cost &amp; Token Breakdown", "Unpriced provider spend detected", "codex", "Unpriced"),
                ),
            ):
                res_p = tdir / f"{tag}.json"
                out_p = tdir / f"{tag}.html"
                res_p.write_text(json.dumps(payload), encoding="utf-8")
                r_rep = subprocess.run(
                    [
                        sys.executable, "-B", str(SCRIPT_PATH),
                        "report", "--results", str(res_p),
                        "--non-inferiority-margin", "0.10",
                        "--out", str(out_p),
                    ],
                    capture_output=True, text=True,
                )
                self.assertEqual(0, r_rep.returncode, r_rep.stderr)
                html_txt = out_p.read_text(encoding="utf-8")
                for bit in expected_bits:
                    self.assertIn(bit, html_txt)
                self.assertNotIn("http://", html_txt)
                self.assertNotIn("https://", html_txt)

    def test_e_process_svg_plots_first_stop_decision_after_reversal(self):
        import importlib.util as _ilu
        import re as _re

        rep_spec = _ilu.spec_from_file_location(
            "eval_report", SCRIPT_PATH.parent / "eval_report.py"
        )
        eval_report = _ilu.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)

        # Early strong positive lift crosses 40x threshold (E+), then late cases reverse -> stop_decision='continue'
        diffs = [1.0] * 12 + [-1.0] * 10
        e_proc = self.bench.anytime_e_process(diffs, alpha=0.05)
        self.assertIsNotNone(e_proc["first_stop_step"])
        self.assertEqual("stop_supported", e_proc["first_stop_decision"])
        self.assertEqual("continue", e_proc["stop_decision"])

        svg = eval_report._render_e_process_svg(e_proc)
        # Stop marker circle must be colored green (#34d399), never red (#f43f5e)
        stop_circles = _re.findall(r'<circle[^>]+r="5\.5"[^>]*>', svg)
        self.assertEqual(1, len(stop_circles))
        self.assertIn('fill="#34d399"', stop_circles[0])

    def test_compute_paired_delta_icc_abstains_under_small_n_and_models_heterogeneity(self):
        # 1. C < 2 abstains
        ab_1 = self.bench.compute_paired_delta_icc({
            "defects": [{"case": "c1", "defect": "d1", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6}]
        })
        self.assertEqual("abstained", ab_1["status"])
        self.assertIsNone(ab_1["icc"])

        # 2. ANY defect row with n=1 abstains even if the same case has multiple defect rows summing to >= 2!
        ab_n1 = self.bench.compute_paired_delta_icc({
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 1, "arm_b_hits": 1, "arm_b_trials": 1},
                {"case": "c1", "defect": "d2", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 1, "arm_b_hits": 1, "arm_b_trials": 1},
                {"case": "c2", "defect": "d3", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
            ]
        })
        self.assertEqual("abstained", ab_n1["status"])
        self.assertIsNone(ab_n1["icc"])

        # 3. Homogeneous identical cases -> tau_sq == 0 -> icc == 0.0
        hom = self.bench.compute_paired_delta_icc({
            "defects": [
                {"case": f"h{i}", "defect": "d1", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6}
                for i in range(4)
            ]
        })
        self.assertEqual("ok", hom["status"])
        self.assertEqual(0.0, hom["icc"])

        # 4. Deterministic 0/N vs N/N heterogeneity -> sigma_w_sq == 0, tau_sq > 0 -> icc == 1.0
        het = self.bench.compute_paired_delta_icc({
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
                {"case": "c2", "defect": "d1", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
            ]
        })
        self.assertEqual("ok", het["status"])
        self.assertEqual(1.0, het["icc"])

    def test_cluster_robust_paired_inference_uses_jeffreys_floor_t_df_and_bootstrap(self):
        # C < 2 abstains
        ab = self.bench.cluster_robust_paired_inference([0.5], pooled_hits_a=1, pooled_trials_a=6, pooled_hits_b=4, pooled_trials_b=6)
        self.assertEqual("abstained", ab["status"])
        self.assertEqual(0, ab["df"])
        self.assertIsNone(ab["p_two_sided"])

        # Zero cluster variance on C=2 small-trial cases uses Jeffreys SE floor and Student-t df=1 -> p >= 0.05
        floor_res = self.bench.cluster_robust_paired_inference(
            [0.5, 0.5], pooled_hits_a=2, pooled_trials_a=4, pooled_hits_b=4, pooled_trials_b=4, seed=42
        )
        self.assertEqual("ok", floor_res["status"])
        self.assertEqual(1, floor_res["df"])
        self.assertEqual(0.0, floor_res["se_cluster"])
        self.assertGreater(floor_res["se_jeffreys_floor"], 0.1)
        self.assertEqual(floor_res["se_jeffreys_floor"], floor_res["se_used"])
        self.assertGreater(floor_res["p_two_sided"], 0.05)

        # Deterministic bootstrap seed reproducibility
        res_a = self.bench.cluster_robust_paired_inference(
            [0.1, 0.3, 0.25, 0.4, 0.15, 0.35], pooled_hits_a=20, pooled_trials_a=60, pooled_hits_b=36, pooled_trials_b=60, seed=7
        )
        res_b = self.bench.cluster_robust_paired_inference(
            [0.1, 0.3, 0.25, 0.4, 0.15, 0.35], pooled_hits_a=20, pooled_trials_a=60, pooled_hits_b=36, pooled_trials_b=60, seed=7
        )
        self.assertEqual(res_a, res_b)
        self.assertLess(res_a["p_two_sided"], 0.05)
        self.assertGreater(res_a["t_ci_lower"], 0.0)
        self.assertGreater(res_a["bootstrap_ci_lower"], 0.0)

    def test_clean_cases_fp_completeness_and_heldout_precision_gating(self):
        # 1. Deduplicated multi-defect FP auto-derivation across case_fps + clean_cases
        multi_fp = {
            **_MATCHED_MODELS,
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "c1", "defect": "d2", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h1", "defect": "d3", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h2", "defect": "d4", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
            ],
            "clean_cases": [
                {"case": "cn1", "split": "dev", "arm_a_ok": 2, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 4, "arm_b_fp": 0},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 1, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 5, "arm_b_fp": 0},
                {"case": "cn3", "split": "heldout", "arm_a_ok": 1, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 5, "arm_b_fp": 0},
                {"case": "cn4", "split": "heldout", "arm_a_ok": 1, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 5, "arm_b_fp": 0},
            ],
        }
        sc_multi = self.bench.score_ab(multi_fp, min_replicates=6, suite_role="release_gate")
        self.assertEqual("precision_supported", sc_multi["verdict"])
        self.assertTrue(sc_multi["precision"]["fp_totals_known"])
        # 2 (c1 deduped!) + 2 (h1) + 2 (h2) + 4 + 5 + 5 + 5 = 25 total FPs for Arm A
        self.assertEqual(25, sc_multi["guardrails"]["arm_a_false_positives"])
        self.assertEqual(0, sc_multi["guardrails"]["arm_b_false_positives"])
        self.assertEqual(3, sc_multi["precision"]["heldout_clean_n_cases"])

        # 2. Partial defect FPs OR legacy guardrails with clean_ok < clean_trials suppress FP auto-derivation
        partial_fp = json.loads(json.dumps(multi_fp))
        del partial_fp["defects"][3]["arm_a_fp"]
        del partial_fp["defects"][3]["arm_b_fp"]
        sc_partial = self.bench.score_ab(partial_fp, min_replicates=6)
        self.assertFalse(sc_partial["precision"]["fp_totals_known"])
        self.assertEqual(0, sc_partial["guardrails"]["arm_a_false_positives"])
        self.assertTrue(any("Incomplete per-case false-positive" in w for w in sc_partial["presumption_warnings"]))

        legacy_partial_clean = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 1, "arm_b_fp": 0},
                {"case": "h1", "defect": "d2", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 1, "arm_b_fp": 0},
            ],
            "guardrails": {"arm_a_clean_ok": 4, "arm_a_clean_trials": 6, "arm_b_clean_ok": 6, "arm_b_clean_trials": 6},
        }
        sc_leg = self.bench.score_ab(legacy_partial_clean, min_replicates=6)
        self.assertFalse(sc_leg["precision"]["fp_totals_known"])

        # 3. Dev-only clean_cases specificity improvement cannot unlock precision_supported (even in dev_diagnostic)
        dev_only_clean = json.loads(json.dumps(multi_fp))
        for row in dev_only_clean["defects"]:
            row.pop("arm_a_fp", None)
            row.pop("arm_b_fp", None)
        dev_only_clean["clean_cases"] = [
            {"case": "cn1", "split": "dev", "arm_a_ok": 0, "arm_a_trials": 10, "arm_b_ok": 10, "arm_b_trials": 10, "arm_a_fp": 10, "arm_b_fp": 0},
            {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 0},
        ]
        sc_dev_clean = self.bench.score_ab(dev_only_clean, min_replicates=6)
        self.assertNotEqual("precision_supported", sc_dev_clean["verdict"])

        # 4. Unsplit legacy guardrails clean win cannot pass precision_supported in release_gate
        unsplit_clean = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
            "guardrails": {
                "arm_a_false_positives": 10, "arm_b_false_positives": 0,
                "arm_a_clean_ok": 2, "arm_a_clean_trials": 12,
                "arm_b_clean_ok": 12, "arm_b_clean_trials": 12,
            },
        }
        self.assertEqual("precision_supported", self.bench.score_ab(unsplit_clean, min_replicates=6, suite_role="dev_diagnostic")["verdict"])
        sc_rg_unsplit = self.bench.score_ab(unsplit_clean, min_replicates=6, suite_role="release_gate")
        self.assertNotEqual("precision_supported", sc_rg_unsplit["verdict"])
        self.assertIn("release_gate_failures", sc_rg_unsplit)

        # 5. Clean-case per-trial FP rate increase triggers regression even if clean_ok ties or aggregate FP is omitted
        cc_fp_reg = json.loads(json.dumps(dev_only_clean))
        cc_fp_reg["clean_cases"] = [
            {"case": "cn1", "split": "heldout", "arm_a_ok": 4, "arm_a_trials": 8, "arm_b_ok": 5, "arm_b_trials": 10, "arm_a_fp": 4, "arm_b_fp": 10},
        ]
        self.assertEqual("regression", self.bench.score_ab(cc_fp_reg, min_replicates=6)["verdict"])

        # 6. Validation rejects duplicate clean_cases, defect overlap, invalid fp/trials, and guardrails mismatch
        for bad in (
            {"defects": multi_fp["defects"], "clean_cases": "not-list"},
            {"defects": multi_fp["defects"], "clean_cases": [{"case": "c1", "split": "dev", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6}]},
            {"defects": multi_fp["defects"], "clean_cases": [
                {"case": "cn1", "split": "dev", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn1", "split": "dev", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ]},
            {"defects": multi_fp["defects"], "clean_cases": [{"case": "cn1", "split": "heldout", "arm_a_ok": 4, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 1, "arm_b_fp": 0}]},
            {"defects": multi_fp["defects"], "clean_cases": multi_fp["clean_cases"], "guardrails": {"arm_a_clean_ok": 99, "arm_a_clean_trials": 99, "arm_b_clean_ok": 1, "arm_b_clean_trials": 1}},
        ):
            with self.assertRaises(ValueError):
                self.bench.score_ab(bad, min_replicates=6)

    def test_suite_role_release_gate_and_single_case_supported_closure(self):
        # 1. Only 1 improved case out of 2 cases (with high per-case trials making pooled Fisher < 0.05) cannot pass supported
        single_imp = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10},
                {"case": "c2", "defect": "d2", "split": "dev", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 5, "arm_b_trials": 10},
            ]
        }
        sc_single = self.bench.score_ab(single_imp, min_replicates=6)
        self.assertLess(sc_single["splits"]["all"]["pooled_fisher_p"], 0.05)
        self.assertEqual(1, sc_single["splits"]["all"]["improved_cases"])
        self.assertEqual("directional_positive", sc_single["verdict"])

        # 2. 4 improved cases with clean heldout (>=3 for df>=2) and missing clean trials passes dev_diagnostic, fails release_gate
        no_clean_data = {
            "suite_role": "dev_diagnostic",
            **_MATCHED_MODELS,
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h3", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
            ],
        }
        self.assertEqual("supported", self.bench.score_ab(no_clean_data, min_replicates=6)["verdict"])
        sc_rg = self.bench.score_ab(no_clean_data, min_replicates=6, suite_role="release_gate")
        self.assertEqual("release_gate", sc_rg["suite_role"])
        self.assertEqual("directional_positive", sc_rg["verdict"])
        self.assertTrue(any("clean-negative" in f for f in sc_rg["release_gate_failures"]))

        # Adding clean trials passes release_gate
        no_clean_data["clean_cases"] = [
            {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
        ]
        sc_rg_ok = self.bench.score_ab(no_clean_data, min_replicates=6, suite_role="release_gate")
        self.assertEqual("supported", sc_rg_ok["verdict"])

        # 3. CLI --suite-role overrides results.suite_role; invalid suite_role raises ValueError
        with self.assertRaises(ValueError):
            self.bench.score_ab({"suite_role": "invalid", "defects": no_clean_data["defects"]})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "res.json"
            del no_clean_data["clean_cases"]
            p.write_text(json.dumps(no_clean_data), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(p), "--suite-role", "release_gate"],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r.returncode)
            self.assertEqual("release_gate", json.loads(r.stdout)["suite_role"])

    def test_plan_replicates_paired_corr_and_from_pilot_inference(self):
        # 1. paired_corr lowers required observations vs 0.0 and validates [0.0, 1.0)
        uncorr = self.bench.plan_replicates(cases=10, baseline_rate=0.4, target_lift=0.2, paired_corr=0.0)
        corr = self.bench.plan_replicates(cases=10, baseline_rate=0.4, target_lift=0.2, paired_corr=0.5)
        self.assertLess(corr["total_observations_per_arm_for_power"], uncorr["total_observations_per_arm_for_power"])
        for bad_pc in (-0.1, 1.0, True, float("nan")):
            with self.assertRaises(ValueError):
                self.bench.plan_replicates(cases=8, baseline_rate=0.4, target_lift=0.2, paired_corr=bad_pc)

        # 2. --from-pilot infers baseline (Jeffreys-smoothed on 0/N) and paired-delta ICC, and rejects double-counting paired_corr
        pilot_zero = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 4, "arm_b_hits": 4, "arm_b_trials": 4},
                {"case": "c2", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 4, "arm_b_hits": 2, "arm_b_trials": 4},
                {"case": "c3", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 4, "arm_b_hits": 0, "arm_b_trials": 4},
            ]
        }
        pl_zero = self.bench.plan_replicates_from_pilot(pilot_zero, target_lift=0.25)
        self.assertTrue(pl_zero["pilot"]["baseline_rate_jeffreys_smoothed"])
        self.assertAlmostEqual(0.5 / 13.0, pl_zero["baseline_rate"], places=6)
        self.assertEqual("pilot_paired_delta_icc", pl_zero["pilot"]["icc_source"])
        with self.assertRaises(ValueError):
            self.bench.plan_replicates_from_pilot(pilot_zero, target_lift=0.25, paired_corr=0.4)

        # 3. Fail-closed on n=1 pilot unless --icc is explicitly supplied (including explicit --icc 0.0 CLI override!)
        pilot_n1 = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 1, "arm_b_hits": 1, "arm_b_trials": 1},
                {"case": "c2", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 1, "arm_b_hits": 1, "arm_b_trials": 1},
            ]
        }
        with self.assertRaises(ValueError):
            self.bench.plan_replicates_from_pilot(pilot_n1, target_lift=0.2)
        pl_ov = self.bench.plan_replicates_from_pilot(pilot_n1, target_lift=0.2, icc=0.0)
        self.assertEqual("explicit_override", pl_ov["pilot"]["icc_source"])
        self.assertEqual(0.0, pl_ov["icc"])

        # 4. Deterministic icc == 1.0 pilot clamps cleanly without ValueError
        pilot_det = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 4, "arm_b_hits": 4, "arm_b_trials": 4},
                {"case": "c2", "defect": "d1", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 4, "arm_b_hits": 4, "arm_b_trials": 4},
            ]
        }
        pl_det = self.bench.plan_replicates_from_pilot(pilot_det, target_lift=0.2)
        self.assertTrue(pl_det["pilot"]["pilot_icc_clamped"])
        self.assertFalse(pl_det["replicates_reachable_at_icc"])

        # 5. CLI --from-pilot + --icc 0.0 works via _parser() default=None
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pilot.json"
            p.write_text(json.dumps(pilot_det), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "plan-replicates", "--from-pilot", str(p), "--target-lift", "0.2", "--icc", "0.0"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r.returncode, r.stderr)
            cli_pl = json.loads(r.stdout)
            self.assertEqual(0.0, cli_pl["icc"])
            self.assertEqual("explicit_override", cli_pl["pilot"]["icc_source"])

    def test_release_gate_direction_fp_normalization_and_pilot_validation(self):
        # 1. release_gate rejects significant negative cluster-robust Student-t even when multi-defect cases lift pooled recall
        neg_cluster_defects = []
        for idx in range(5):
            neg_cluster_defects.append(
                {"case": "mega_d", "defect": f"md{idx}", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
            )
            neg_cluster_defects.append(
                {"case": "mega_h", "defect": f"mh{idx}", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
            )
        for i in range(12):
            neg_cluster_defects.append(
                {"case": f"reg_d{i}", "defect": "d1", "split": "dev", "arm_a_hits": 5, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6}
            )
        neg_cluster_defects.append(
            {"case": "reg_h1", "defect": "d1", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6}
        )
        sc_neg_t = self.bench.score_ab(
            {
                "defects": neg_cluster_defects,
                "clean_cases": [
                    {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                    {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                ],
            },
            min_replicates=6,
            suite_role="release_gate",
        )
        cr_neg = sc_neg_t["splits"]["all"]["cluster_robust_paired_inference"]
        self.assertLess(cr_neg["t_stat"], 0.0)
        self.assertLess(cr_neg["p_two_sided"], 0.05)
        self.assertGreater(sc_neg_t["splits"]["all"]["delta"], 0.0)
        self.assertGreater(sc_neg_t["splits"]["heldout"]["delta"], 0.0)
        self.assertNotEqual("supported", sc_neg_t["verdict"])
        self.assertTrue(any("non-positive" in msg for msg in sc_neg_t["release_gate_failures"]))

        # 2. Partial FP coverage (unannotated clean failure -> fp_totals_known=False) still catches defect FP rate regression,
        #    and annotated defect-case FP regression is caught even when aggregate guardrails claim fewer total FPs
        partial_defect_fp_reg = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_fp": 0, "arm_b_fp": 5},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_fp": 0, "arm_b_fp": 5},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_fp": 0, "arm_b_fp": 5},
            ],
            "clean_cases": [
                {"case": "cn1", "split": "dev", "arm_a_ok": 5, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }
        sc_def_fp = self.bench.score_ab(partial_defect_fp_reg, min_replicates=6)
        self.assertFalse(sc_def_fp["precision"]["fp_totals_known"])
        self.assertEqual("regression", sc_def_fp["verdict"])
        self.assertTrue(any("defect-case false-positive" in msg for msg in sc_def_fp["guardrails"]["issues"]))

        masked_defect_fp_reg = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 2, "arm_a_trials": 10, "arm_b_hits": 8, "arm_b_trials": 10, "arm_a_fp": 0, "arm_b_fp": 5},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 10, "arm_b_hits": 8, "arm_b_trials": 10},
            ],
            "guardrails": {"arm_a_false_positives": 20, "arm_b_false_positives": 6},
        }
        sc_masked_fp = self.bench.score_ab(masked_defect_fp_reg, min_replicates=6)
        self.assertEqual("regression", sc_masked_fp["verdict"])
        self.assertTrue(any("defect-case false-positive" in msg for msg in sc_masked_fp["guardrails"]["issues"]))

        # Contradictory explicit guardrails FPs (below partial/implied totals or conflicting with complete per-case totals) raise ValueError
        with self.assertRaises(ValueError):
            self.bench.score_ab(
                {
                    "defects": masked_defect_fp_reg["defects"],
                    "guardrails": {"arm_a_false_positives": 5, "arm_b_false_positives": 1},
                },
                min_replicates=6,
            )
        with self.assertRaises(ValueError):
            self.bench.score_ab(
                {
                    "defects": [
                        {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                        {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                    ],
                    "clean_cases": [
                        {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 4, "arm_b_trials": 6},
                    ],
                    "guardrails": {"arm_a_false_positives": 0, "arm_b_false_positives": 0},
                },
                min_replicates=6,
            )
        with self.assertRaises(ValueError):
            self.bench.score_ab(
                {
                    "defects": [
                        {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 1},
                        {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 1},
                    ],
                    "guardrails": {"arm_a_false_positives": 10, "arm_b_false_positives": 2},
                },
                min_replicates=6,
            )

        # 3. Partial held-out FP annotations cannot cherry-pick precision_supported
        partial_ho_fp = {
            "defects": [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0}
                for i in range(6)
            ] + [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6}
                for i in range(6, 8)
            ],
            "guardrails": {"arm_a_false_positives": 12, "arm_b_false_positives": 0},
        }
        sc_partial_ho_diag = self.bench.score_ab(partial_ho_fp, min_replicates=6, suite_role="dev_diagnostic")
        self.assertFalse(sc_partial_ho_diag["precision"]["fp_heldout_complete"])
        self.assertLess(sc_partial_ho_diag["precision"]["fp_sign_flip_heldout"]["p_two_sided"], 0.05)
        self.assertNotEqual("precision_supported", sc_partial_ho_diag["verdict"])

        sc_partial_ho_rg = self.bench.score_ab(partial_ho_fp, min_replicates=6, suite_role="release_gate")
        self.assertNotEqual("precision_supported", sc_partial_ho_rg["verdict"])
        self.assertTrue(any("complete false-positive annotations" in m for m in sc_partial_ho_rg["release_gate_failures"]))

        # 4. Single improved clean case & clustered clean skew are blocked from precision_supported
        single_clean_win = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
            "clean_cases": [
                {"case": "cn_tied", "split": "dev", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn_ho", "split": "heldout", "arm_a_ok": 0, "arm_a_trials": 30, "arm_b_ok": 30, "arm_b_trials": 30},
            ],
        }
        sc_single_clean = self.bench.score_ab(single_clean_win, min_replicates=6, suite_role="dev_diagnostic")
        self.assertLess(sc_single_clean["precision"]["clean_fisher_p"], 0.001)
        self.assertEqual(1, sc_single_clean["precision"]["improved_clean_cases"])
        self.assertNotEqual("precision_supported", sc_single_clean["verdict"])

        skewed_clean_rg = {
            "defects": single_clean_win["defects"],
            "clean_cases": [
                {"case": "cn_h1", "split": "heldout", "arm_a_ok": 0, "arm_a_trials": 30, "arm_b_ok": 1, "arm_b_trials": 30},
                {"case": "cn_h2", "split": "heldout", "arm_a_ok": 0, "arm_a_trials": 30, "arm_b_ok": 29, "arm_b_trials": 30},
            ],
        }
        sc_skewed_clean = self.bench.score_ab(skewed_clean_rg, min_replicates=6, suite_role="release_gate")
        self.assertLess(sc_skewed_clean["precision"]["clean_fisher_p"], 0.001)
        self.assertGreater(sc_skewed_clean["precision"]["clean_cluster_robust"]["p_two_sided"], 0.05)
        self.assertNotEqual("precision_supported", sc_skewed_clean["verdict"])
        self.assertTrue(any("case-cluster t-test" in m for m in sc_skewed_clean["release_gate_failures"]))

        # 5. Identical per-trial FP rates across unequal trials (4/8 vs 3/6) cannot pass precision_supported
        asym_fp = {
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 8, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 0}
                for i in range(2)
            ] + [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 8, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 0}
                for i in range(2)
            ],
            "clean_cases": [
                {"case": f"cn{i}", "split": "heldout", "arm_a_ok": 4, "arm_a_trials": 8, "arm_b_ok": 3, "arm_b_trials": 6, "arm_a_fp": 4, "arm_b_fp": 3}
                for i in range(6)
            ],
        }
        sc_asym = self.bench.score_ab(asym_fp, min_replicates=6, suite_role="release_gate")
        self.assertEqual("inconclusive", sc_asym["verdict"])
        self.assertEqual(0.0, sc_asym["precision"]["fp_sign_flip_heldout"]["mean_diff"])
        self.assertEqual(1.0, sc_asym["precision"]["fp_sign_flip_heldout"]["p_two_sided"])

        # 6. Multi-defect Jeffreys SE floor is invariant to splitting one shared run into N identical defect rows
        one_def = self.bench.score_ab(
            {
                "defects": [
                    {"case": "c1", "defect": "d0", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
                    {"case": "c2", "defect": "d0", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
                ]
            },
            min_replicates=6,
        )
        ten_def = self.bench.score_ab(
            {
                "defects": [
                    {"case": cid, "defect": f"d{k}", "split": sp, "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
                    for cid, sp in (("c1", "dev"), ("c2", "heldout"))
                    for k in range(10)
                ]
            },
            min_replicates=6,
        )
        self.assertEqual(
            one_def["splits"]["all"]["cluster_robust_paired_inference"],
            ten_def["splits"]["all"]["cluster_robust_paired_inference"],
        )

        # 7. eval_report TL;DR Surfaces release_gate_failures on directional_positive & inconclusive instead of masking them
        rep_spec = importlib.util.spec_from_file_location("eval_report", SCRIPT_PATH.parent / "eval_report.py")
        eval_report = importlib.util.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)
        sc_dir_blocked = self.bench.score_ab(
            {
                "defects": [
                    {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 20, "arm_b_hits": 20, "arm_b_trials": 20},
                    {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 20, "arm_b_hits": 20, "arm_b_trials": 20},
                ],
                "guardrails": {"arm_a_clean_ok": 12, "arm_a_clean_trials": 12, "arm_b_clean_ok": 12, "arm_b_clean_trials": 12},
            },
            min_replicates=6,
            suite_role="release_gate",
        )
        self.assertEqual("directional_positive", sc_dir_blocked["verdict"])
        self.assertTrue(sc_dir_blocked["release_gate_failures"])
        _, _, next_dir = eval_report._build_plain_tldr(sc_dir_blocked, None, None)
        self.assertIn("Blocked by release_gate", next_dir)
        self.assertNotIn("luck chance is still above 5%", next_dir)

        _, _, next_inc = eval_report._build_plain_tldr(sc_partial_ho_rg, None, None)
        self.assertIn("Blocked by release_gate", next_inc)
        self.assertIn("complete false-positive annotations", next_inc)

        fdist_blocked = self.bench.fisher_exact_distribution(0, 40, 40, 0)
        html_blocked = eval_report.render_html_report(sc_dir_blocked, fisher_dist=fdist_blocked)
        self.assertIn("Blocked by Release Gate", html_blocked)
        self.assertIn("Release gate blocked:", html_blocked)
        self.assertNotIn("Promising — Needs More Data", html_blocked)

        # 8. plan_replicates_from_pilot rejects negative, NaN, and bool paired_corr even when icc is None
        pilot = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 4, "arm_b_hits": 3, "arm_b_trials": 4},
                {"case": "c2", "defect": "d1", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 4, "arm_b_hits": 4, "arm_b_trials": 4},
            ]
        }
        for bad_pc in (-0.1, float("nan"), False, 1.0):
            with self.subTest(bad_paired_corr=bad_pc):
                with self.assertRaises(ValueError):
                    self.bench.plan_replicates_from_pilot(pilot, target_lift=0.2, paired_corr=bad_pc)

        # 9. Unpaired guardrails FP keys raise ValueError
        for bad_gr in ({"arm_a_false_positives": 5}, {"arm_b_false_positives": 5}):
            with self.subTest(bad_guardrails=bad_gr):
                with self.assertRaises(ValueError):
                    self.bench.score_ab({"defects": asym_fp["defects"], "guardrails": bad_gr}, min_replicates=6)

        # 10. anytime_e_process([]) includes consistent 'first_stop_decision': None key
        empty_ep = self.bench.anytime_e_process([])
        self.assertIn("first_stop_decision", empty_ep)
        self.assertIsNone(empty_ep["first_stop_decision"])

    def test_adaptive_e_process_cs_calibration_and_cli_flags(self):
        import random as _rnd

        for strategy, method_name in (
            ("mixture", "mixture_betting_e_process"),
            ("agrapa", "agrapa_betting_e_process"),
            ("hedged_capital", "hedged_capital_e_process"),
        ):
            ep_pos = self.bench.anytime_e_process([0.5] * 25, betting=strategy)
            ep_neg = self.bench.anytime_e_process([-0.5] * 25, betting=strategy)
            self.assertEqual(method_name, ep_pos["method"])
            self.assertEqual(strategy, ep_pos["betting"])
            self.assertEqual("stop_supported", ep_pos["stop_decision"])
            self.assertEqual("stop_regression", ep_neg["stop_decision"])
            cs_pos = ep_pos["confidence_sequence"]
            cs_neg = ep_neg["confidence_sequence"]
            self.assertIsNotNone(cs_pos)
            self.assertGreater(cs_pos["lower"], 0.0)
            self.assertLessEqual(cs_pos["lower"], 0.5)
            self.assertGreaterEqual(cs_pos["upper"], 0.5)
            # Exact sign-flip symmetry around 0
            self.assertAlmostEqual(-cs_pos["upper"], cs_neg["lower"], places=4)
            self.assertAlmostEqual(-cs_pos["lower"], cs_neg["upper"], places=4)

            # Prefix monotonicity: CS_t is a subset of CS_s for t > s
            ep_10 = self.bench.anytime_e_process([0.5, 0.2, 0.6, 0.4, 0.5, 0.3, 0.7, 0.4, 0.5, 0.6], betting=strategy)
            ep_25 = self.bench.anytime_e_process([0.5, 0.2, 0.6, 0.4, 0.5, 0.3, 0.7, 0.4, 0.5, 0.6] + [0.5] * 15, betting=strategy)
            self.assertGreaterEqual(ep_25["confidence_sequence"]["lower"], ep_10["confidence_sequence"]["lower"] - 1e-4)
            self.assertLessEqual(ep_25["confidence_sequence"]["upper"], ep_10["confidence_sequence"]["upper"] + 1e-4)

            # Empty input CS spans [-1, 1]
            empty_cs = self.bench.anytime_e_process([], betting=strategy)["confidence_sequence"]
            self.assertEqual({"lower": -1.0, "upper": 1.0, "empty": False, "alpha": 0.05, "betting": strategy}, empty_cs)

            # Contradictory regime-shift sequence yielding empty CS intersection reports lower/upper=None, empty=True
            rep_spec = importlib.util.spec_from_file_location("eval_report", SCRIPT_PATH.parent / "eval_report.py")
            eval_report = importlib.util.module_from_spec(rep_spec)
            rep_spec.loader.exec_module(eval_report)
            regime_ep = self.bench.anytime_e_process([1.0] * 25 + [-1.0] * 80, betting=strategy)
            rcs = regime_ep["confidence_sequence"]
            self.assertTrue(rcs["empty"])
            self.assertIsNone(rcs["lower"])
            self.assertIsNone(rcs["upper"])
            self.assertIn("CS: empty (regime shift)", eval_report._render_e_process_svg(regime_ep))

            # Fractional alpha levels preserve precision (e.g., alpha=0.025 -> 97.5% CS, not 98%)
            frac_ep = self.bench.anytime_e_process([0.5] * 20, alpha=0.025, betting=strategy)
            self.assertIn("97.5% CS", eval_report._render_e_process_svg(frac_ep))

            # Finite-sample Ville calibration under null streams
            rng = _rnd.Random(101)
            false_stops = 0
            cs_misses = 0
            trials = 200
            for _ in range(trials):
                stream = [1.0 if rng.getrandbits(1) else -1.0 for _ in range(30)]
                res = self.bench.anytime_e_process(stream, betting=strategy)
                if res["stop_decision"] != "continue":
                    false_stops += 1
                cs = res["confidence_sequence"]
                if cs.get("empty") or not (cs["lower"] <= 0.0 <= cs["upper"]):
                    cs_misses += 1
            self.assertLessEqual(false_stops / trials, 0.075)
            self.assertLessEqual(cs_misses / trials, 0.075)

        with self.assertRaises(ValueError):
            self.bench.anytime_e_process([0.1, 0.2], betting="unknown")

        # Off-grid narrow CS (< 0.02 wide) rejected at every coarse grid point is still recovered by refinement
        lams_ref = [float(lam) for lam in self.bench.DEFAULT_E_LAMBDAS]
        log_thresh_05 = math.log(1.0 / 0.05)
        for strat, narrow_stream in (
            ("agrapa", [0.4] * 16 + [0.02] * 200),
            ("hedged_capital", [0.02] * 200 + [-0.7] * 16),
            ("mixture", [0.02] * 200 + [0.7] * 24),
        ):
            xs_n = [0.5 * (d + 1.0) for d in narrow_stream]
            x_bar_n = sum(xs_n) / len(xs_n)
            x_clamped_n = max(1e-4, min(1.0 - 1e-4, x_bar_n))
            coarse_grid = sorted({1e-4, 1.0 - 1e-4, x_clamped_n, *(i / 50.0 for i in range(1, 50))})
            mu_h, sig2_h = [], []
            sx = sx2 = 0.0
            for k, x in enumerate(xs_n):
                mh = (0.5 + sx) / (1.0 + k)
                ss = max(0.0, sx2 - 2.0 * mh * sx + k * mh * mh)
                mu_h.append(mh)
                sig2_h.append(max(1e-6, (0.25 + ss) / (1.0 + k)))
                sx += x
                sx2 += x * x
            self.assertTrue(
                all(
                    self.bench._cs_point_rejected(
                        xs_n,
                        mu_h,
                        sig2_h,
                        m,
                        betting=strat,
                        clean_lams=lams_ref,
                        alpha=0.05,
                        log_thresh=log_thresh_05,
                    )
                    for m in coarse_grid
                )
            )
            ep_ref = self.bench.anytime_e_process(narrow_stream, betting=strat, compute_cs=True)
            cs_ref = ep_ref["confidence_sequence"]
            self.assertFalse(cs_ref["empty"])
            self.assertLess(cs_ref["lower"], cs_ref["upper"])
            mid_m = 0.5 * (0.5 * (cs_ref["lower"] + 1.0) + 0.5 * (cs_ref["upper"] + 1.0))
            self.assertFalse(
                self.bench._cs_point_rejected(
                    xs_n,
                    mu_h,
                    sig2_h,
                    mid_m,
                    betting=strat,
                    clean_lams=lams_ref,
                    alpha=0.05,
                    log_thresh=log_thresh_05,
                )
            )

        # CLI --betting support across score-ab, sequential-check, and report
        payload = {
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6}
                for i in range(6)
            ] + [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6}
                for i in range(8)
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_p = tdir / "res.json"
            html_p = tdir / "rep.html"
            res_p.write_text(json.dumps(payload), encoding="utf-8")
            r_sc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(res_p), "--betting", "agrapa"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_sc.returncode, r_sc.stderr)
            sc_out = json.loads(r_sc.stdout)
            self.assertEqual("agrapa", sc_out["splits"]["all"]["e_process"]["betting"])

            r_seq = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(res_p), "--betting", "hedged_capital"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_seq.returncode, r_seq.stderr)
            self.assertEqual("hedged_capital", json.loads(r_seq.stdout)["e_process"]["betting"])

            r_rep = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(res_p), "--betting", "agrapa", "--out", str(html_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_txt = html_p.read_text(encoding="utf-8")
            self.assertIn("Betting: agrapa", html_txt)
            self.assertIn("CS [", html_txt)

    def test_multiple_testing_bh_ebh_and_sign_symmetric_e_value(self):
        # Empty and monotone step-up BH & Wang-Ramdas e-BH checks
        self.assertEqual(0, self.bench.benjamini_hochberg({})["m"])
        self.assertEqual(0, self.bench.e_benjamini_hochberg({})["m"])

        bh = self.bench.benjamini_hochberg({"m1": 0.004, "m2": 0.03, "m3": 0.04, "m4": 0.8}, alpha=0.05)
        # m1 adj = min(..., 0.004*4=0.016), m2 adj = min(..., 0.03*4/2=0.06, 0.04*4/3=0.053333) > 0.05 -> only m1 rejected
        self.assertEqual(["m1"], bh["rejected"])
        self.assertAlmostEqual(0.053333, bh["adjusted_p"]["m2"], places=5)

        ebh = self.bench.e_benjamini_hochberg({"m1": 90.0, "m2": 30.0, "m3": 1.0, "m4": 0.5}, alpha=0.05)
        # thresholds m/(alpha*k): k=1 -> 80 (90>=80 ok), k=2 -> 40 (30<40) -> only m1 rejected
        self.assertEqual(["m1"], ebh["rejected"])
        self.assertEqual(1, ebh["k_rejected"])

        # Exact positive unit-scale invariance of sign_symmetric_e_value
        base = [1200.0, -50.0, 900.0, 1500.0, 800.0, 1100.0, 600.0, 700.0, 400.0, 1000.0]
        e1 = self.bench.sign_symmetric_e_value(base)
        e2 = self.bench.sign_symmetric_e_value([x * 1e-5 for x in base])
        e3 = self.bench.sign_symmetric_e_value([x * 1000.0 for x in base])
        self.assertEqual(e1["e_pos"], e2["e_pos"])
        self.assertEqual(e1["e_two_sided"], e3["e_two_sided"])
        self.assertEqual(1.0, self.bench.sign_symmetric_e_value([])["e_two_sided"])

        # score_ab attaches multiple_testing and warns when BH suppresses a nominal p < 0.05
        # 5 cases positive (+0.2, 2/32 = 0.0625 >= 0.05) vs 6 cases -> let's give recall 6/6 (+0.3333 -> sf p=0.03125 < 0.05),
        # while fp and cost tie (p=1.0), so across m=3 families BH adjusts 0.03125 * 3 = 0.09375 > 0.05!
        bh_supp = {
            "defects": [
                {
                    "case": f"{sp}{i}",
                    "defect": "d1",
                    "split": sp,
                    "arm_a_hits": 2,
                    "arm_a_trials": 6,
                    "arm_b_hits": 4,
                    "arm_b_trials": 6,
                    "arm_a_fp": 0,
                    "arm_b_fp": 0,
                    "arm_a_cost": 100,
                    "arm_b_cost": 100,
                }
                for sp in ("dev", "heldout")
                for i in range(3)
            ]
        }
        sc_bh = self.bench.score_ab(bh_supp, min_replicates=6)
        mt = sc_bh["multiple_testing"]
        self.assertEqual(3, mt["bh"]["m"])
        self.assertLess(mt["p_values"]["recall"], 0.05)
        self.assertEqual([], mt["bh"]["rejected"])
        self.assertTrue(any("Benjamini-Hochberg FDR" in w for w in sc_bh["presumption_warnings"]))

        # Outlier-resistant scaled cost e-value stays strong even with one massive baseline cost case
        cost_outlier_res = {
            "defects": [
                {"case": "big", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_cost": 100000, "arm_b_cost": 90000},
            ] + [
                {"case": f"{sp}{i}", "defect": "o", "split": sp, "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_cost": 200, "arm_b_cost": 100}
                for sp, cnt in (("dev", 7), ("heldout", 8))
                for i in range(cnt)
            ],
            "cost": {"metric": "tokens", "unit": "tokens/case"},
        }
        sc_co = self.bench.score_ab(cost_outlier_res, min_replicates=6)
        self.assertGreater(sc_co["multiple_testing"]["e_values"]["cost"], 20.0)

    def test_reliability_pass_pow_k_weights_f_beta_and_item_diagnostics(self):
        self.assertAlmostEqual(4 / 6, self.bench.compute_pass_pow_k(4, 6, 1))
        self.assertAlmostEqual(4 / 20, self.bench.compute_pass_pow_k(4, 6, 3))
        self.assertAlmostEqual(14 / 15, self.bench.compute_pass_at_k(4, 6, 2))
        self.assertAlmostEqual(1.0, self.bench.compute_pass_at_k(4, 6, 3))
        self.assertIsNone(self.bench.compute_pass_pow_k(4, 6, 7))
        self.assertIsNone(self.bench.compute_pass_at_k(4, 6, 7))
        with self.assertRaises(ValueError):
            self.bench.compute_pass_pow_k(7, 6, 2)

        # Full-suite FP data unavailable -> precision & F_beta must be None
        no_fp_res = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "severity": "critical"},
                {"case": "c2", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "severity": "suggestion"},
                {"case": "h1", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "severity": "critical"},
                {"case": "h2", "defect": "d1", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6, "weight": 2.0},
                {"case": "h3", "defect": "d1", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6},
            ]
        }
        sc_nofp = self.bench.score_ab(no_fp_res, min_replicates=6)
        self.assertIsNone(sc_nofp["precision"]["arm_a_precision"])
        self.assertIsNone(sc_nofp["precision"]["arm_b_f_beta"])
        self.assertEqual([1, 2, 3, 4, 6], sc_nofp["splits"]["all"]["reliability"]["k_values"])
        diag_sum = sc_nofp["item_diagnostics"]["summary"]
        self.assertEqual(1, diag_sum["ceiling_item"])
        self.assertEqual(1, diag_sum["floor_item"])
        self.assertEqual(1, diag_sum["discriminating_improved"])
        self.assertEqual(1, diag_sum["discriminating_regressed"])
        self.assertEqual(1, diag_sum["noisy_tie"])

        # Complete FP data with critical weighting & F_2 vs F_0.5 behavior
        fp_res = json.loads(json.dumps(no_fp_res))
        for row in fp_res["defects"]:
            row["arm_a_fp"] = 3
            row["arm_b_fp"] = 0
        sc_f2 = self.bench.score_ab(fp_res, min_replicates=6, f_beta=2.0)
        sc_f05 = self.bench.score_ab(fp_res, min_replicates=6, f_beta=0.5)
        self.assertIsNotNone(sc_f2["precision"]["arm_a_precision"])
        self.assertEqual(1.0, sc_f2["precision"]["arm_b_precision"])
        # Because Arm B has higher precision (1.0) than recall (~0.55), F_0.5 > F_2
        self.assertGreater(sc_f05["precision"]["arm_b_f_beta"], sc_f2["precision"]["arm_b_f_beta"])

        # Zero recall -> P = 0.0 and F_beta = 0.0 cleanly (no zero division)
        zero_tp_fp = {
            "defects": [
                {"case": "c1", "defect": "d1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 2},
                {"case": "h1", "defect": "d1", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 2},
            ]
        }
        sc_z = self.bench.score_ab(zero_tp_fp, min_replicates=6)
        self.assertEqual(0.0, sc_z["precision"]["arm_a_precision"])
        self.assertEqual(0.0, sc_z["precision"]["arm_a_f_beta"])

        # Precision equals true TP/(TP+FP) across clean_cases scaling and multi-defect cases
        prec_10_10 = {
            "defects": [
                {
                    "case": f"p{i}",
                    "defect": "d1",
                    "split": "dev" if i < 3 else "heldout",
                    "arm_a_hits": 3,
                    "arm_a_trials": 6,
                    "arm_b_hits": 4,
                    "arm_b_trials": 6,
                    "arm_a_fp": 1 if i < 5 else 2,
                    "arm_b_fp": 0,
                }
                for i in range(10)
            ],
            "clean_cases": [
                {
                    "case": f"c{i}",
                    "split": "dev" if i < 3 else "heldout",
                    "arm_a_ok": 4 if i < 5 else 5,
                    "arm_a_trials": 6,
                    "arm_b_ok": 6,
                    "arm_b_trials": 6,
                    "arm_a_fp": 2 if i < 5 else 1,
                    "arm_b_fp": 0,
                }
                for i in range(10)
            ],
        }
        sc_p10 = self.bench.score_ab(prec_10_10, min_replicates=6)
        # Arm A: 30 TPs, 15 + 15 = 30 FPs -> TP/(TP+FP) = 0.5, recall = 0.5 -> F_1 = 0.5
        self.assertEqual(0.5, sc_p10["precision"]["arm_a_precision"])
        self.assertEqual(0.5, sc_p10["precision"]["arm_a_f_beta"])
        prec_10_30 = {
            "defects": prec_10_10["defects"],
            "clean_cases": [
                {
                    "case": f"c{k}_{c['case']}",
                    "split": c["split"],
                    "arm_a_ok": c["arm_a_ok"],
                    "arm_a_trials": c["arm_a_trials"],
                    "arm_b_ok": c["arm_b_ok"],
                    "arm_b_trials": c["arm_b_trials"],
                    "arm_a_fp": c["arm_a_fp"],
                    "arm_b_fp": c["arm_b_fp"],
                }
                for k in range(3)
                for c in prec_10_10["clean_cases"]
            ],
        }
        sc_p30 = self.bench.score_ab(prec_10_30, min_replicates=6)
        # Adding clean negatives with same FP rate gives 30 TPs vs 60 FPs -> P = 1/3, R = 1/2 -> F_1 = 0.4
        self.assertEqual(0.3333, sc_p30["precision"]["arm_a_precision"])
        self.assertEqual(0.4, sc_p30["precision"]["arm_a_f_beta"])

        multi_def_prec = {
            "defects": [
                {"case": "m1", "defect": "k1", "split": "dev", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "arm_a_fp": 12, "arm_b_fp": 0},
                {"case": "m1", "defect": "k2", "split": "dev", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
                {"case": "m2", "defect": "k1", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "arm_a_fp": 12, "arm_b_fp": 0},
                {"case": "m2", "defect": "k2", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
            ]
        }
        sc_mdp = self.bench.score_ab(multi_def_prec, min_replicates=6)
        # 24 TPs vs 24 FPs over 12 agent runs -> P = 0.5
        self.assertEqual(0.5, sc_mdp["precision"]["arm_a_precision"])

        # HTML report includes 4f/4g panels and --f-beta CLI works
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            rp = tdir / "res.json"
            hp = tdir / "rep.html"
            rp.write_text(json.dumps(fp_res), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "report", "--results", str(rp), "--f-beta", "2.0", "--out", str(hp)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            html_txt = hp.read_text(encoding="utf-8")
            self.assertIn("Multi-Metric FDR (BH / e-BH)", html_txt)
            self.assertIn("Item Difficulty, Jitter", html_txt)
            self.assertIn("Precision (TP/(TP+FP)):", html_txt)
            self.assertIn("pass^k", html_txt)

    def test_audit_sample_sanity_gate_hard_items_and_calibrate_grader(self):
        # 1. Stratified audit_sample: deterministic by seed, covers regression/clean_failed/heldout first
        res_sample = {
            "defects": [
                {"case": f"d{i}", "defect": "k", "split": "dev", "lang": ".py", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6}
                for i in range(4)
            ] + [
                {"case": "h_reg", "defect": "k", "split": "heldout", "lang": ".go", "arm_a_hits": 5, "arm_a_trials": 6, "arm_b_hits": 1, "arm_b_trials": 6},
                {"case": "h_zero", "defect": "k", "split": "heldout", "lang": ".rs", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6},
            ],
            "clean_cases": [
                {"case": "cn_fail", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 4, "arm_b_trials": 6},
                {"case": "cn_ok", "split": "dev", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }
        s1 = self.bench.audit_sample(res_sample, sample_size=4, seed=7)
        s2 = self.bench.audit_sample(res_sample, sample_size=4, seed=7)
        self.assertEqual(s1, s2)
        self.assertEqual(4, s1["selected_count"])
        picked_cases = {item["case"] for item in s1["selected"]}
        self.assertIn("h_reg", picked_cases)
        self.assertIn("cn_fail", picked_cases)

        # 2. sanity-gate separates legitimate hard_items (weak=0/N with context_sufficient=True & strong>0) from impossible floor items
        hard_suite = {
            "cases": [
                {"id": "d_hard", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k"], "context_sufficient": True, "weak_hits": 0, "weak_trials": 6, "strong_hits": 4, "strong_trials": 6},
                {"id": "h1", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"], "context_sufficient": True, "weak_hits": 1, "weak_trials": 6, "strong_hits": 5, "strong_trials": 6},
                {"id": "h2", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"], "context_sufficient": True, "weak_hits": 1, "weak_trials": 6, "strong_hits": 5, "strong_trials": 6},
                {"id": "c1", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                {"id": "c2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
            ]
        }
        gate_hard = self.bench.run_sanity_gate(hard_suite)
        self.assertTrue(gate_hard["passed"])
        self.assertTrue(gate_hard["checks"]["no_impossible_floor_items"])
        self.assertTrue(gate_hard["checks"]["not_ceiling_saturated"])
        self.assertIn("weak_recall", gate_hard["baselines"])
        self.assertEqual(["d_hard"], [x["id"] for x in gate_hard["item_difficulty"]["hard_items"]])
        self.assertEqual([], gate_hard["item_difficulty"]["impossible_floor_items"])
        self.assertEqual(
            {"annotated_positive_cases": 3, "total_positive_cases": 3, "complete": True},
            gate_hard["item_difficulty"]["weak_baseline_coverage"],
        )

        # Partial weak_hits coverage across positive cases must NOT auto-derive weak_recall or check ceiling saturation
        partial_suite = {
            "cases": [
                {"id": "p0", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k"], "weak_hits": 0, "weak_trials": 6},
                {"id": "p1", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                {"id": "p2", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                {"id": "p3", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                {"id": "p4", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                {"id": "c1", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                {"id": "c2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
            ]
        }
        gate_partial = self.bench.run_sanity_gate(partial_suite)
        self.assertNotIn("weak_recall", gate_partial["baselines"])
        self.assertNotIn("not_ceiling_saturated", gate_partial["checks"])
        self.assertEqual(
            {"annotated_positive_cases": 1, "total_positive_cases": 5, "complete": False},
            gate_partial["item_difficulty"]["weak_baseline_coverage"],
        )

        impossible_suite = json.loads(json.dumps(hard_suite))
        impossible_suite["cases"][0]["strong_hits"] = 0
        gate_imp = self.bench.run_sanity_gate(impossible_suite)
        self.assertFalse(gate_imp["passed"])
        self.assertFalse(gate_imp["checks"]["no_impossible_floor_items"])
        self.assertEqual(["d_hard"], [x["id"] for x in gate_imp["item_difficulty"]["impossible_floor_items"]])

        # 3. calibrate_grader: Rogan-Gladen + PPI++ variance reduction + Youden J <= 0 guard
        cal_good = {
            "calibration": (
                [{"human": 1, "grader": 1}] * 18
                + [{"human": 1, "grader": 0}] * 2
                + [{"human": 0, "grader": 1}] * 2
                + [{"human": 0, "grader": 0}] * 18
            ),
            "unlabeled_grader": ([1] * 90) + ([0] * 110),
        }
        cal_out = self.bench.calibrate_grader(cal_good, alpha=0.05)
        self.assertEqual("ok", cal_out["rogan_gladen"]["status"])
        self.assertAlmostEqual(0.8, cal_out["rogan_gladen"]["youden_j"], places=4)
        self.assertAlmostEqual((0.45 + 0.9 - 1.0) / 0.8, cal_out["rogan_gladen"]["adjusted_prevalence"], places=4)
        self.assertEqual("ok", cal_out["ppi_pp"]["status"])
        self.assertGreater(cal_out["ppi_pp"]["variance_reduction_pct"], 40.0)

        cal_bad_j = {
            "calibration": [
                {"human": 1, "grader": 0},
                {"human": 1, "grader": 0},
                {"human": 0, "grader": 1},
                {"human": 0, "grader": 1},
            ],
            "observed_positive": 50,
            "observed_total": 100,
        }
        bad_out = self.bench.calibrate_grader(cal_bad_j)
        self.assertEqual("uninformative_grader", bad_out["rogan_gladen"]["status"])
        self.assertIsNone(bad_out["rogan_gladen"]["adjusted_prevalence"])
        one_unlab = self.bench.calibrate_grader({
            "calibration": cal_good["calibration"],
            "unlabeled_grader": [1],
        })
        self.assertEqual("insufficient_calibration", one_unlab["ppi_pp"]["status"])
        single_cls = {
            "calibration": [
                {"human": 0, "grader": 0.1},
                {"human": 0, "grader": 0.8},
                {"human": 0, "grader": 0.3},
            ],
            "unlabeled_grader": [0.9, 0.8, 0.2, 0.7],
        }
        single_out = self.bench.calibrate_grader(single_cls)
        self.assertEqual("insufficient_calibration", single_out["rogan_gladen"]["status"])
        self.assertEqual("insufficient_calibration", single_out["ppi_pp"]["status"])

        # A 2-trial multi-defect pilot (2 defects x 0/2) must NOT trip the >=4 distinct-trial impossible_floor check
        multi_def_two_trials = {
            "defects": [
                {"case": "d_hard", "defect": "k1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 2, "arm_b_hits": 0, "arm_b_trials": 2},
                {"case": "d_hard", "defect": "k2", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 2, "arm_b_hits": 0, "arm_b_trials": 2},
                {"case": "h1", "defect": "k1", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 2, "arm_b_hits": 2, "arm_b_trials": 2},
            ]
        }
        gate_two = self.bench.run_sanity_gate(
            {
                "cases": [
                    {"id": "d_hard", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k1", "k2"]},
                    {"id": "h1", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k1"]},
                    {"id": "c1", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                    {"id": "c2", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                ]
            },
            pilot_results=multi_def_two_trials,
        )
        self.assertTrue(gate_two["checks"]["no_impossible_floor_items"])
        self.assertEqual([], gate_two["item_difficulty"]["impossible_floor_items"])

        # Mismatched pilot case IDs raise ValueError instead of silently passing, while whitespace-padded suite IDs strip cleanly
        with self.assertRaises(ValueError):
            self.bench.run_sanity_gate(
                {
                    "cases": [
                        {"id": "other_1", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                        {"id": "other_2", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                        {"id": "c1", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                        {"id": "c2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                    ]
                },
                pilot_results=multi_def_two_trials,
            )
        ws_gate = self.bench.run_sanity_gate(
            {
                "cases": [
                    {"id": " d_hard ", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k1", "k2"]},
                    {"id": " h1 ", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k1"]},
                    {"id": "c1", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                    {"id": "c2", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                ]
            },
            pilot_results=multi_def_two_trials,
        )
        self.assertEqual(["d_hard"], [x["id"] for x in ws_gate["item_difficulty"]["hard_items"]])

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cal_p = tdir / "cal.json"
            samp_p = tdir / "res.json"
            cal_p.write_text(json.dumps(cal_good), encoding="utf-8")
            samp_p.write_text(json.dumps(res_sample), encoding="utf-8")
            r_cal = subprocess.run([sys.executable, "-B", str(SCRIPT_PATH), "calibrate-grader", "--input", str(cal_p)], capture_output=True, text=True)
            self.assertEqual(0, r_cal.returncode, r_cal.stderr)
            single_cal_p = tdir / "single_cls.json"
            single_cal_p.write_text(json.dumps(single_cls), encoding="utf-8")
            r_cal_bad = subprocess.run([sys.executable, "-B", str(SCRIPT_PATH), "calibrate-grader", "--input", str(single_cal_p)], capture_output=True, text=True)
            self.assertEqual(1, r_cal_bad.returncode, r_cal_bad.stderr)
            self.assertEqual("insufficient_calibration", json.loads(r_cal_bad.stdout)["ppi_pp"]["status"])
            r_aud = subprocess.run([sys.executable, "-B", str(SCRIPT_PATH), "audit-sample", "--results", str(samp_p), "--size", "4"], capture_output=True, text=True)
            self.assertEqual(0, r_aud.returncode, r_aud.stderr)

            suite_p = tdir / "suite.json"
            suite_p.write_text(json.dumps({
                "cases": [
                    {"id": "d0", "split": "dev", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                    {"id": "h_zero", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                    {"id": "h_reg", "split": "heldout", "expected_verdict": "has-issues", "oracle_defects": ["k"]},
                    {"id": "c1", "split": "dev", "expected_verdict": "good", "oracle_defects": []},
                    {"id": "c2", "split": "heldout", "expected_verdict": "good", "oracle_defects": []},
                ]
            }), encoding="utf-8")
            # Pilot shows h_zero scored 0/6 on both weak and strong -> sanity-gate --pilot-results flags impossible floor (exit 1)
            r_sg = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sanity-gate", "--suite", str(suite_p), "--pilot-results", str(samp_p)],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_sg.returncode, r_sg.stderr)
            sg_out = json.loads(r_sg.stdout)
            self.assertFalse(sg_out["checks"]["no_impossible_floor_items"])
            self.assertEqual(["h_zero"], [x["id"] for x in sg_out["item_difficulty"]["impossible_floor_items"]])

    def test_mine_history_szz_whitespace_ignore_revs_and_pure_addition_ast(self):
        # 1. -w ignores whitespace formatting and .git-blame-ignore-revs skips cosmetic refactor commits; missing ignore SHA falls back cleanly
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "mod.py").write_text("def parse(x):\n    y = x + 1\n    return y\n", encoding="utf-8")
            (repo / "pkg").mkdir()
            (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add parser")

            (repo / "mod.py").write_text("def parse(x):\n    y   =   x   +   1\n    return y\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "style: reformat parser spacing")

            (repo / "mod.py").write_text("def parse(x):\n    val = x + 1\n    return val\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "refactor: rename internal local")
            refactor_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / ".git-blame-ignore-revs").write_text(f"# cosmetic refactor\n{refactor_sha}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "chore: ignore cosmetic rename")

            (repo / "mod.py").write_text("def parse(x):\n    val = max(0, x) + 1\n    return val\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: clamp negative parser input")

            # Newer fix populating previously empty pkg/__init__.py + touching mod.py must NOT disable .git-blame-ignore-revs on unrelated exit 128
            (repo / "pkg" / "__init__.py").write_text("PKG_READY = True\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: populate empty pkg init")

            mined_clean = self.bench.mine_history(repo)
            self.assertEqual(1, len(mined_clean["pairs"]))
            pair = mined_clean["pairs"][0]
            self.assertEqual("feat: add parser", pair["intro_subject"])
            self.assertEqual(".git-blame-ignore-revs", mined_clean["ignore_revs_file"])
            self.assertEqual([], mined_clean["warnings"])
            self.assertGreater(pair["top_blame_share"], 0.0)

            # Corrupt/shallow missing SHA inside .git-blame-ignore-revs falls back safely with warning
            (repo / ".git-blame-ignore-revs").write_text(("f" * 40) + "\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "chore: add shallow missing ignore sha")

            mined_fallback = self.bench.mine_history(repo)
            self.assertIsNone(mined_fallback["ignore_revs_file"])
            self.assertTrue(any(".git-blame-ignore-revs" in w for w in mined_fallback["warnings"]))
            self.assertEqual(1, len(mined_fallback["pairs"]))

        # 2. Pure-addition AST lookup, syntax-error fallback, JS diff -W fallback, and brand-new file skip
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "py_mod.py").write_text("def alpha(x):\n    res = x + 1\n    return res\n", encoding="utf-8")
            (repo / "web.js").write_text("function calc(x) {\n  return x + 1;\n}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add alpha and web calc")

            (repo / "py_mod.py").write_text(
                "def alpha(x):\n    res = x + 1\n    return res\n\n\ndef beta(x):\n    return x * 2\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: append beta")

            # Pure addition inside alpha(x) (old_count=0) must resolve enclosing alpha -> "feat: add alpha and web calc"
            (repo / "py_mod.py").write_text(
                "def alpha(x):\n    if x == 0:\n        return 0\n    res = x + 1\n    return res\n\n\ndef beta(x):\n    return x * 2\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: add pure-addition guard in alpha")

            # Historical syntax error in Python parent must not crash ast.parse
            (repo / "broken.py").write_text("def broken(:\n    x = 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add broken historical python file")

            (repo / "broken.py").write_text("# header note\ndef broken(:\n    x = 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: annotate syntax broken file via pure addition")

            # Non-Python pure addition falls back via git diff -W / hunk line
            (repo / "web.js").write_text("function calc(x) {\n  if (x == null) return 0;\n  return x + 1;\n}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: guard null in web calc via pure addition")

            # Brand-new file fix without trailer has no old_path and is skipped cleanly
            (repo / "brand_new.py").write_text("def brand_new():\n    return 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: add brand new standalone helper")

            mined_add = self.bench.mine_history(repo)
            by_fix = {p["fix_subject"]: p["intro_subject"] for p in mined_add["pairs"]}
            self.assertEqual("feat: add alpha and web calc", by_fix["fix: add pure-addition guard in alpha"])
            self.assertEqual("feat: add broken historical python file", by_fix["fix: annotate syntax broken file via pure addition"])
            self.assertEqual("feat: add alpha and web calc", by_fix["fix: guard null in web calc via pure addition"])
            self.assertNotIn("fix: add brand new standalone helper", by_fix)

        # 3. Pure-addition diff -W -M preserves rename pairing for non-Python files
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "old.js").write_text(
                "function first() {\n  return 1;\n}\n\nfunction second(x) {\n  return x + 1;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add first and second js")

            (repo / "old.js").write_text(
                "function first() {\n  return 1;\n}\n\nfunction second(x) {\n  return x + 1;\n}\n\nfunction third() {\n  return 3;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add third js")
            c2_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / "old.js").unlink()
            (repo / "new.js").write_text(
                "function first() {\n  return 1;\n}\n\nfunction second(x) {\n  if (x == null) return 0;\n  return x + 1;\n}\n\nfunction third() {\n  return 3;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: guard second while renaming to new.js")
            c3_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            span = self.bench._resolve_pure_addition_range(repo, c2_sha, c3_sha, "old.js", 5, new_path="new.js")
            self.assertIsNotNone(span)
            self.assertLessEqual(span[0], 5)
            self.assertGreaterEqual(span[1], 5)
            self.assertLess(span[1], 11)
            mined_ren = self.bench.mine_history(repo)
            self.assertEqual(1, len(mined_ren["pairs"]))
            self.assertEqual("feat: add first and second js", mined_ren["pairs"][0]["intro_subject"])

            # Deleting a column-0 '-- comment' line (diff renders '--- -- comment') must not clobber cur_old before pure addition
            (repo / "sql.js").write_text(
                "-- header comment\nfunction first() {\n  return 1;\n}\n\nfunction second(x) {\n  return x + 1;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add sql js with leading dashes")
            (repo / "sql.js").write_text(
                "-- header comment\nfunction first() {\n  return 1;\n}\n\nfunction second(x) {\n  return x + 1;\n}\n\nfunction third() {\n  return 3;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add third sql js fn")
            c_sql_p = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            (repo / "sql.js").write_text(
                "function first() {\n  return 1;\n}\n\nfunction second(x) {\n  if (x == null) return 0;\n  return x + 1;\n}\n\nfunction third() {\n  return 3;\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: guard sql js after removing dashed line")
            c_sql_f = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            sql_span = self.bench._resolve_pure_addition_range(repo, c_sql_p, c_sql_f, "sql.js", 7)
            self.assertIsNotNone(sql_span)
            self.assertLessEqual(sql_span[0], 7)
            self.assertGreaterEqual(sql_span[1], 7)
            self.assertLess(sql_span[1], 12)

    def test_mine_history_match_mode_trailers_and_triage_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "core.py").write_text("def score(items):\n    return sum(items)\n", encoding="utf-8")
            (repo / "other.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add initial scorer")
            sha1 = subprocess.check_output(["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, text=True).strip()

            (repo / "other.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: adjust helper")

            # Noise commits that must stay excluded even in broad match_mode
            (repo / "other.py").write_text("def helper():\n    return 3\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add crash handler")

            (repo / "other.py").write_text("def helper():\n    return 4\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", 'Revert "feat: add crash handler"')

            (repo / "core.py").write_text("def score(items):\n    return sum(items) + 0\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "chore(release): 1.0.0")

            (repo / "other.py").write_text("def helper():\n    \"\"\"Doc.\"\"\"\n    return 4\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: fix typo in docstring")

            # Non-conventional fix commit (captured ONLY in broad mode)
            (repo / "core.py").write_text("def score(items):\n    return sum(items) if items else 0\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "Fix crash on empty list")

            # Trailer-attributed new-file fix rejecting issue '#123' and '--option' before resolving real SHA
            (repo / "new_only.py").write_text("def empty_guard():\n    return 0\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "fix: repair via trailer ref",
                "-m",
                f"Fixes: #123\nIntroduced-by: --bad-opt\nFixes: {sha1}",
            )

            conv = self.bench.mine_history(repo, match_mode="conventional")
            self.assertEqual("conventional", conv["match_mode"])
            self.assertEqual(["fix: repair via trailer ref"], [p["fix_subject"] for p in conv["pairs"]])
            tr_pair = conv["pairs"][0]
            self.assertEqual("trailer", tr_pair["attribution_source"])
            self.assertEqual("feat: add initial scorer", tr_pair["intro_subject"])
            self.assertEqual(0.0, tr_pair["top_blame_share"])
            self.assertGreater(tr_pair["diff_lines"], 0)
            self.assertEqual(1, tr_pair["files_touched"])

            broad = self.bench.mine_history(repo, match_mode="broad")
            self.assertEqual("broad", broad["match_mode"])
            broad_subjs = [p["fix_subject"] for p in broad["pairs"]]
            self.assertIn("Fix crash on empty list", broad_subjs)
            self.assertIn("fix: repair via trailer ref", broad_subjs)
            for noisy in ("feat: add crash handler", 'Revert "feat: add crash handler"', "chore(release): 1.0.0", "fix: fix typo in docstring"):
                self.assertNotIn(noisy, broad_subjs)
            broad_c = next(p for p in broad["pairs"] if p["fix_subject"] == "Fix crash on empty list")
            self.assertEqual("blame", broad_c["attribution_source"])
            self.assertGreaterEqual(broad_c["top_blame_share"], 0.0)
            self.assertLessEqual(broad_c["top_blame_share"], 1.0)
            self.assertGreater(broad_c["diff_lines"], 0)
            self.assertEqual(1, broad_c["files_touched"])
            self.assertFalse(broad_c["has_regression_test"])
            self.assertTrue(self.bench._is_fix_subject("fix!: prevent crash", "conventional"))
            self.assertTrue(self.bench._is_fix_subject("fix(core)!: prevent crash", "conventional"))
            self.assertFalse(self.bench._is_fix_subject("feat!: fix startup", "broad"))
            self.assertFalse(self.bench._is_fix_subject("chore!: fix config", "broad"))

    def test_mine_history_verify_test_cmd_overlay_limits_tokenizer_and_cleanup(self):
        # 1. Tokenizer and command resolver unit checks across NT/POSIX
        with mock.patch.object(os, "name", "nt"):
            argv_nt = self.bench._split_command_argv(r'"C:\Program Files\Python\python.exe" -B -m unittest discover -s .\tests')
            self.assertEqual([r"C:\Program Files\Python\python.exe", "-B", "-m", "unittest", "discover", "-s", r".\tests"], argv_nt)
            self.assertEqual(["pytest", "-k=foo or bar"], self.bench._split_command_argv('pytest -k="foo or bar"'))
            self.assertEqual(["python", "-c", 'print("hi")'], self.bench._split_command_argv(r'python -c "print(\"hi\")"'))
            self.assertEqual([r"C:\dir\\"[0:-1]], self.bench._split_command_argv(r'"C:\dir\\"'))
            with self.assertRaises(ValueError):
                self.bench._split_command_argv('python -c "unclosed')
        with mock.patch.object(os, "name", "posix"):
            self.assertEqual(["python3", "-c", "print(1)"], self.bench._split_command_argv("'python3' -c 'print(1)'"))
        with self.assertRaises(ValueError):
            self.bench._split_command_argv("   ")
        with self.assertRaises(ValueError):
            self.bench._resolve_command_argv(["nonexistent_binary_cmd_xyz_999"])

        # 2. End-to-end isolated worktree verification with A/M/D/R test overlay, --verify-limit, cleanup, and CLI exit codes
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "app.py").write_text("def calc(x):\n    return 10 // x\n", encoding="utf-8")
            (repo / "mod2.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            tdir = repo / "tests"
            tdir.mkdir()
            (tdir / "test_app.py").write_text(
                "import unittest\nfrom app import calc\n\nclass T(unittest.TestCase):\n    def test_nz(self):\n        self.assertEqual(5, calc(2))\n",
                encoding="utf-8",
            )
            (tdir / "test_old.py").write_text(
                "import unittest\nfrom app import calc\n\nclass TOld(unittest.TestCase):\n    def test_old(self):\n        self.assertEqual(10, calc(1))\n",
                encoding="utf-8",
            )
            (tdir / "test_obsolete.py").write_text(
                "import unittest\n\nclass TObs(unittest.TestCase):\n    def test_obs(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (tdir / "test_mod2.py").write_text(
                "import unittest\nfrom mod2 import ok\n\nclass T2(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, ok())\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add app and initial tests")

            # Fix 1 touches app.py plus A (test_new_reg.py), M (test_app.py), R (test_old.py -> test_renamed.py), D (test_obsolete.py)
            (repo / "app.py").write_text("def calc(x):\n    return 0 if x == 0 else 10 // x\n", encoding="utf-8")
            (tdir / "test_app.py").write_text(
                "import unittest\nfrom pathlib import Path\nfrom app import calc\n\nclass T(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(0, calc(0))\n        self.assertFalse((Path(__file__).parent / 'test_old.py').exists())\n        self.assertFalse((Path(__file__).parent / 'test_obsolete.py').exists())\n",
                encoding="utf-8",
            )
            (tdir / "test_new_reg.py").write_text(
                "import unittest\nfrom app import calc\n\nclass TNew(unittest.TestCase):\n    def test_new_zero(self):\n        self.assertEqual(0, calc(0))\n",
                encoding="utf-8",
            )
            (tdir / "test_old.py").unlink()
            (tdir / "test_renamed.py").write_text(
                "import unittest\nfrom app import calc\n\nclass TRen(unittest.TestCase):\n    def test_ren(self):\n        self.assertEqual(5, calc(2))\n",
                encoding="utf-8",
            )
            (tdir / "test_obsolete.py").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: handle zero division with A/M/D/R test overlay")

            # Fix 2 modifies mod2.py without failing tests -> pass_on_both
            (repo / "mod2.py").write_text("def ok():\n    return 2 - 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: simplify ok constant")

            cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
            mined = self.bench.mine_history(repo, verify_test_cmd=cmd, verify_limit=10)
            self.assertEqual(2, len(mined["pairs"]))
            p_pass = next(p for p in mined["pairs"] if p["fix_subject"] == "fix: simplify ok constant")
            p_fail2pass = next(p for p in mined["pairs"] if p["fix_subject"].startswith("fix: handle zero"))

            self.assertEqual("pass_on_both", p_pass["verification"]["status"])
            self.assertFalse(p_pass["verification"]["verified_fail_to_pass"])

            v1 = p_fail2pass["verification"]
            self.assertEqual("fail_to_pass", v1["status"])
            self.assertTrue(v1["verified_fail_to_pass"])
            self.assertNotEqual(0, v1["pre_fix_exit"])
            self.assertEqual(0, v1["post_fix_exit"])
            self.assertEqual(
                ["tests/test_app.py", "tests/test_new_reg.py", "tests/test_renamed.py"],
                v1["overlaid_test_files"],
            )

            # Verify --verify-limit 1 checks newest pair and marks second skipped_limit
            mined_lim = self.bench.mine_history(repo, verify_test_cmd=cmd, verify_limit=1)
            self.assertEqual("pass_on_both", mined_lim["pairs"][0]["verification"]["status"])
            self.assertEqual("skipped_limit", mined_lim["pairs"][1]["verification"]["status"])
            self.assertFalse(mined_lim["pairs"][1]["verification"]["verified_fail_to_pass"])

            # Worktrees must be cleanly removed
            wt_list = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=repo, text=True)
            self.assertEqual(1, sum(1 for ln in wt_list.splitlines() if ln.startswith("worktree ")))

            # CLI exits 0 when at least one verified fail-to-pass exists, and 1 when only pass_on_both exists
            r_ok = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "mine-history", "--repo", str(repo), "--verify-test-cmd", cmd],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stderr)
            r_none = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "mine-history", "--repo", str(repo), "--limit", "1", "--verify-test-cmd", cmd],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_none.returncode, r_none.stderr)

        # 3. Regression checks: relative untracked runner from outside --repo, same-length pyc clean (-fdxq), and swap-safe two-pass overlay
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other_cwd:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.local_runner/\n", encoding="utf-8")
            (repo / "cmp_mod.py").write_text("def check(x):\n    return 1 if x > 5 else 0\n", encoding="utf-8")
            tdir = repo / "tests"
            tdir.mkdir()
            (tdir / "test_cmp.py").write_text(
                "import unittest\nfrom cmp_mod import check\n\nclass TCmp(unittest.TestCase):\n    def test_cmp(self):\n        self.assertEqual(1, check(1))\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add cmp module")

            # Same-byte-length fix ('>' -> '<')
            (repo / "cmp_mod.py").write_text("def check(x):\n    return 1 if x < 5 else 0\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: invert comparison direction")

            runner_dir = repo / ".local_runner"
            runner_dir.mkdir()
            if os.name == "nt":
                runner_rel = ".local_runner/run_tests.cmd"
                (runner_dir / "run_tests.cmd").write_text(f'@echo off\r\n"{sys.executable}" -m unittest discover -s tests\r\n', encoding="utf-8")
            else:
                runner_rel = "./.local_runner/run_tests.sh"
                sh_p = runner_dir / "run_tests.sh"
                sh_p.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m unittest discover -s tests\n', encoding="utf-8")
                os.chmod(sh_p, 0o755)

            resolved_rel = self.bench._resolve_command_argv([runner_rel], repo_root=repo)
            self.assertEqual(os.path.abspath(str(repo / runner_rel)), resolved_rel[0])

            # Conflicting runner in caller CWD must lose to target --repo's runner
            conflict_dir = Path(other_cwd) / ".local_runner"
            conflict_dir.mkdir(exist_ok=True)
            if os.name == "nt":
                (conflict_dir / "run_tests.cmd").write_text("@echo off\r\nexit /b 99\r\n", encoding="utf-8")
            else:
                csh = conflict_dir / "run_tests.sh"
                csh.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
                os.chmod(csh, 0o755)

            # Invoke from other_cwd with --repo <repo>; runs without -B, testing relative path resolution + git clean -fdxq against .pyc reuse
            r_rel = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "mine-history", "--repo", str(repo), "--verify-test-cmd", runner_rel],
                cwd=other_cwd,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, r_rel.returncode, r_rel.stderr)
            rel_out = json.loads(r_rel.stdout)
            self.assertEqual("fail_to_pass", rel_out["pairs"][0]["verification"]["status"])

            # Swapped/replaced test files in a single fix commit (A test_swap.py + R test_cmp.py -> test_cmp_b.py) must BOTH remain present
            (repo / "cmp_mod.py").write_text("def check(x):\n    return 1 if x < 5 else 0\n\ndef extra():\n    return 1\n", encoding="utf-8")
            (tdir / "test_cmp.py").unlink()
            (tdir / "test_cmp_b.py").write_text(
                "import unittest\nfrom cmp_mod import check\n\nclass TCmpB(unittest.TestCase):\n    def test_b(self):\n        self.assertEqual(1, check(1))\n",
                encoding="utf-8",
            )
            # Re-add new tests/test_cmp.py over the renamed-away path in the exact same commit
            (tdir / "test_cmp.py").write_text(
                "import unittest\nfrom cmp_mod import extra\n\nclass TCmpNew(unittest.TestCase):\n    def test_new(self):\n        self.assertEqual(1, extra())\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: refactor cmp with swapped test files")
            swap_fix = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            swap_parent = subprocess.check_output(["git", "rev-parse", "HEAD~1"], cwd=repo, text=True).strip()

            check_both_cmd = self.bench._resolve_command_argv([
                sys.executable,
                "-c",
                "import pathlib, sys; sys.exit(0 if (pathlib.Path('tests/test_cmp.py').exists() and pathlib.Path('tests/test_cmp_b.py').exists()) else 3)",
            ])
            v_swap = self.bench._verify_pair_with_worktree(repo, swap_parent, swap_fix, check_both_cmd, timeout=30)
            self.assertEqual(0, v_swap["pre_fix_exit"])
            self.assertEqual(0, v_swap["post_fix_exit"])

        # 4. Leaf symlink safety: _safe_worktree_leaf keeps unresolved leaf paths and overlay deletes symlink without touching target
        with tempfile.TemporaryDirectory() as wt_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            wt = Path(wt_tmp)
            wt_resolved = wt.resolve()
            (wt / "tests").mkdir()
            (wt / "tests" / "test_real.py").write_text("assert True\n", encoding="utf-8")
            self.assertEqual(wt / "tests" / "test_real.py", self.bench._safe_worktree_leaf(wt, wt_resolved, "tests/test_real.py"))
            with self.assertRaises(ValueError):
                self.bench._safe_worktree_leaf(wt, wt_resolved, "../outside.py")

            symlink_ok = True
            try:
                (wt / "tests" / "test_outside_alias.py").symlink_to(Path(outside_tmp) / "target.py")
                (wt / "escaped_dir").symlink_to(Path(outside_tmp), target_is_directory=True)
            except (OSError, NotImplementedError):
                symlink_ok = False
            if symlink_ok:
                self.assertEqual(
                    wt / "tests" / "test_outside_alias.py",
                    self.bench._safe_worktree_leaf(wt, wt_resolved, "tests/test_outside_alias.py"),
                )
                with self.assertRaises(ValueError):
                    self.bench._safe_worktree_leaf(wt, wt_resolved, "escaped_dir/test_x.py")

                with tempfile.TemporaryDirectory() as sym_repo_tmp:
                    srepo = Path(sym_repo_tmp)
                    _git(srepo, "init")
                    _git(srepo, "config", "user.email", "tester")
                    _git(srepo, "config", "user.name", "Tester")
                    _git(srepo, "config", "core.symlinks", "true")
                    (srepo / "tests").mkdir()
                    (srepo / "tests" / "test_real.py").write_text("import unittest\n", encoding="utf-8")
                    (srepo / "tests" / "test_alias.py").symlink_to("test_real.py")
                    _git(srepo, "add", "-A")
                    _git(srepo, "commit", "-m", "feat: add test fixture and symlink")
                    p_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=srepo, text=True).strip()

                    (srepo / "tests" / "test_alias.py").unlink()
                    _git(srepo, "add", "-A")
                    _git(srepo, "commit", "-m", "fix: remove alias symlink without deleting target")
                    f_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=srepo, text=True).strip()

                    sym_cmd = self.bench._resolve_command_argv([
                        sys.executable,
                        "-c",
                        "import pathlib, sys; p_r = pathlib.Path('tests/test_real.py'); p_a = pathlib.Path('tests/test_alias.py'); sys.exit(0 if (p_r.exists() and not p_a.is_symlink() and not p_a.exists()) else 4)",
                    ])
                    v_sym = self.bench._verify_pair_with_worktree(srepo, p_sha, f_sha, sym_cmd, timeout=30)
                    self.assertEqual(0, v_sym["pre_fix_exit"])
                    self.assertEqual(0, v_sym["post_fix_exit"])

                    # Typechange T (regular file -> 120000 symlink) must unlink regular file before os.symlink
                    (srepo / "tests" / "test_link_tc.py").write_text("assert True\n", encoding="utf-8")
                    _git(srepo, "add", "-A")
                    _git(srepo, "commit", "-m", "feat: add regular test file before typechange")
                    tc_p = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=srepo, text=True).strip()

                    (srepo / "tests" / "test_link_tc.py").unlink()
                    (srepo / "tests" / "test_link_tc.py").symlink_to("test_real.py")
                    _git(srepo, "add", "-A")
                    _git(srepo, "commit", "-m", "fix: typechange test file into symlink")
                    tc_f = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=srepo, text=True).strip()

                    tc_cmd = self.bench._resolve_command_argv([
                        sys.executable,
                        "-c",
                        "import pathlib, sys; sys.exit(0 if pathlib.Path('tests/test_link_tc.py').is_symlink() else 5)",
                    ])
                    v_tc = self.bench._verify_pair_with_worktree(srepo, tc_p, tc_f, tc_cmd, timeout=30)
                    self.assertEqual(0, v_tc["pre_fix_exit"])
                    self.assertEqual(0, v_tc["post_fix_exit"])

    def test_score_ab_and_report_wave1_review_regressions(self):
        rep_spec = importlib.util.spec_from_file_location("eval_report", SCRIPT_PATH.parent / "eval_report.py")
        eval_report = importlib.util.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)

        # 1. Canceled aggregate FP reduction (dev spike offsetting held-out drop) must not win precision_supported
        canceled_fp = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 24},
                *[
                    {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 4, "arm_b_fp": 0}
                    for i in range(1, 7)
                ],
            ],
            "clean_cases": [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 0},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 0},
            ],
        }
        sc_cancel_dev = self.bench.score_ab(canceled_fp, min_replicates=6, suite_role="dev_diagnostic")
        self.assertEqual(0.0, sc_cancel_dev["precision"]["fp_reduction_pct"])
        self.assertEqual("inconclusive", sc_cancel_dev["verdict"])
        sc_cancel_rg = self.bench.score_ab(canceled_fp, min_replicates=6, suite_role="release_gate")
        self.assertEqual("inconclusive", sc_cancel_rg["verdict"])
        self.assertTrue(any("aggregate false-positive rate" in f or "non-positive" in f for f in sc_cancel_rg["release_gate_failures"]))

        # 2. Unsplit clean failures must keep fp_heldout_complete=False and block precision_supported in release_gate
        unsplit_clean_fail = {
            "defects": [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0}
                for i in range(1, 7)
            ],
            "guardrails": {
                "arm_a_clean_ok": 4, "arm_a_clean_trials": 6,
                "arm_b_clean_ok": 4, "arm_b_clean_trials": 6,
                "arm_a_false_positives": 14, "arm_b_false_positives": 10,
            },
        }
        sc_unc = self.bench.score_ab(unsplit_clean_fail, min_replicates=6, suite_role="release_gate")
        self.assertFalse(sc_unc["precision"]["fp_heldout_complete"])
        self.assertNotEqual("precision_supported", sc_unc["verdict"])
        self.assertTrue(any("complete false-positive" in f for f in sc_unc["release_gate_failures"]))

        # 3. release_gate efficiency_supported rejects unsplit aggregate costs and partial held-out costs, accepts complete >=2 held-out costs
        def _eff_case(cid, split, ca=None, cb=None):
            row = {"case": cid, "defect": "o", "split": split, "arm_a_hits": 10, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
            if ca is not None and cb is not None:
                row["arm_a_cost"] = ca
                row["arm_b_cost"] = cb
            return row

        eff_clean = [
            {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
        ]
        eff_unsplit = {
            "defects": [_eff_case(f"d{i}", "dev") for i in range(5)] + [_eff_case(f"h{i}", "heldout") for i in range(6)],
            "clean_cases": eff_clean,
            "cost": {"arm_a_cost": 100.0, "arm_b_cost": 50.0, "metric": "usd", "unit": "USD"},
        }
        sc_eff_unsplit = self.bench.score_ab(eff_unsplit, min_replicates=6, non_inferiority_margin=0.05, suite_role="release_gate")
        self.assertFalse(sc_eff_unsplit["efficiency"]["heldout_cost_complete"])
        self.assertEqual("inconclusive", sc_eff_unsplit["verdict"])
        self.assertTrue(any("forbids unsplit aggregate results.cost" in f for f in sc_eff_unsplit["release_gate_failures"]))
        self.assertEqual("efficiency_supported", self.bench.score_ab(eff_unsplit, min_replicates=6, non_inferiority_margin=0.05, suite_role="dev_diagnostic")["verdict"])

        eff_partial = {
            "defects": (
                [_eff_case(f"d{i}", "dev", 100.0, 50.0) for i in range(5)]
                + [_eff_case("h0", "heldout", 100.0, 50.0)]
                + [_eff_case(f"h{i}", "heldout") for i in range(1, 6)]
            ),
            "clean_cases": eff_clean,
        }
        sc_eff_partial = self.bench.score_ab(eff_partial, min_replicates=6, non_inferiority_margin=0.05, suite_role="release_gate")
        self.assertFalse(sc_eff_partial["efficiency"]["heldout_cost_complete"])
        self.assertEqual("inconclusive", sc_eff_partial["verdict"])
        self.assertTrue(any("all held-out defect cases" in f for f in sc_eff_partial["release_gate_failures"]))

        eff_complete = {
            **_MATCHED_MODELS,
            "defects": (
                [_eff_case(f"d{i}", "dev", 100.0, 50.0) for i in range(5)]
                + [_eff_case(f"h{i}", "heldout", 100.0, 50.0) for i in range(6)]
            ),
            "clean_cases": eff_clean,
        }
        sc_eff_complete = self.bench.score_ab(eff_complete, min_replicates=6, non_inferiority_margin=0.05, suite_role="release_gate")
        self.assertTrue(sc_eff_complete["efficiency"]["heldout_cost_complete"])
        self.assertEqual("efficiency_supported", sc_eff_complete["verdict"])

        # 4. item_diagnostics puts significant discrimination before ceiling/floor Wilson bounds at high N
        hi_n = {
            "defects": [
                {"case": "c1", "defect": "o", "split": "dev", "arm_a_hits": 59, "arm_a_trials": 60, "arm_b_hits": 49, "arm_b_trials": 60},
                {"case": "c2", "defect": "o", "split": "dev", "arm_a_hits": 49, "arm_a_trials": 60, "arm_b_hits": 59, "arm_b_trials": 60},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 60, "arm_b_hits": 11, "arm_b_trials": 60},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 60, "arm_a_trials": 60, "arm_b_hits": 60, "arm_b_trials": 60},
            ]
        }
        sc_hin = self.bench.score_ab(hi_n, min_replicates=6)
        statuses = {item["case"]: item["status"] for item in sc_hin["item_diagnostics"]["items"]}
        self.assertEqual("discriminating_regressed", statuses["c1"])
        self.assertEqual("discriminating_improved", statuses["c2"])
        self.assertEqual("discriminating_improved", statuses["h1"])
        self.assertEqual("ceiling_item", statuses["h2"])

        # 5. by_lang computes exact pooled breakdown without running cluster/sign-flip inference per language
        multi_lang = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "lang": ".py", "arm_a_hits": 2, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "d2", "defect": "o", "split": "dev", "lang": ".ts", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 1, "arm_b_fp": 1},
                {"case": "h1", "defect": "o", "split": "heldout", "lang": ".py", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
                {"case": "h2", "defect": "o", "split": "heldout", "lang": ".go", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 2, "arm_b_trials": 6},
                {"case": "h3", "defect": "o", "split": "heldout", "lang": ".rs", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 5, "arm_b_trials": 6},
            ]
        }
        with mock.patch.object(self.bench, "cluster_robust_paired_inference", wraps=self.bench.cluster_robust_paired_inference) as cr_spy:
            sc_lang = self.bench.score_ab(multi_lang, min_replicates=6)
        # Only all/dev/heldout splits call cluster_robust_paired_inference, never the 4 language buckets
        self.assertEqual(3, cr_spy.call_count)
        self.assertEqual({"n_defects": 2, "n_cases": 2, "arm_a_rate": round(5 / 12, 4), "arm_b_rate": round(11 / 12, 4), "delta": 0.5, "arm_a_pooled": "5/12", "arm_b_pooled": "11/12", "arm_a_fp": 2, "arm_b_fp": 0}, sc_lang["by_lang"][".py"])
        self.assertIsNone(sc_lang["by_lang"][".go"]["arm_a_fp"])

        # 6. eval_report renders n/a (incomplete) when fp_totals_known is False, and plots per-trial rates for held-out FP SVG
        partial_report_data = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 1, "arm_b_fp": 0},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 12, "arm_b_hits": 3, "arm_b_trials": 6, "arm_a_fp": 6, "arm_b_fp": 4},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 3, "arm_a_trials": 6, "arm_b_hits": 3, "arm_b_trials": 6},
            ],
            "clean_cases": [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }
        sc_rep = self.bench.score_ab(partial_report_data, min_replicates=6)
        self.assertFalse(sc_rep["precision"]["fp_totals_known"])
        prec_svg = eval_report._render_precision_svg(sc_rep)
        self.assertIn("n/a (incomplete)", prec_svg)
        self.assertNotIn("0 -&gt; 0 total", prec_svg)
        self.assertNotIn("0.000/run", prec_svg)
        self.assertIn("Unseen (Held-out) FP / Trial", prec_svg)
        self.assertIn("0.250/trial (6)", prec_svg)
        self.assertIn("0.333/trial (4)", prec_svg)
        # Arm B rate regressed (0.333 > 0.250) despite lower raw count (4 < 6) -> red fill on Arm B bar
        self.assertIn('fill="#f43f5e" fill-opacity="0.9"/><text', prec_svg)
        html_rep = eval_report.render_html_report(
            sc_rep,
            fisher_dist=self.bench.fisher_exact_distribution(9, 15, 9, 9),
        )
        self.assertIn("FP/run: n/a (incomplete)", html_rep)
        self.assertIn("Total false positives: <strong>n/a (incomplete)</strong>", html_rep)

        # 7. Passing clean_cases without redundant 0/0 arm_*_fp match explicit 0/0 annotations in fp_sign_flip_heldout & per_case_fp_diffs
        implicit_clean = {
            "defects": [
                {"case": "d1", "defect": "o", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 3, "arm_b_fp": 0},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6, "arm_a_fp": 3, "arm_b_fp": 0},
            ],
            "clean_cases": [
                {"case": f"cn{i}", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6}
                for i in range(1, 5)
            ],
        }
        explicit_clean = json.loads(json.dumps(implicit_clean))
        for crow in explicit_clean["clean_cases"]:
            crow["arm_a_fp"] = 0
            crow["arm_b_fp"] = 0
        sc_imp = self.bench.score_ab(implicit_clean, min_replicates=6, suite_role="release_gate")
        sc_exp = self.bench.score_ab(explicit_clean, min_replicates=6, suite_role="release_gate")
        self.assertEqual(sc_exp["precision"]["fp_sign_flip_heldout"], sc_imp["precision"]["fp_sign_flip_heldout"])
        self.assertEqual(sc_exp["precision"]["per_case_fp_diffs"], sc_imp["precision"]["per_case_fp_diffs"])
        self.assertEqual(6, sc_imp["precision"]["fp_sign_flip_heldout"]["n_units"])

        # 8. sequential_check honors release_gate >= 2 held-out cases and clean-negative floors (library + CLI --suite-role)
        seq_1ho = {
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
                for i in range(12)
            ] + [
                {"case": "h0", "defect": "o", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6},
            ],
        }
        self.assertEqual("stop_supported", self.bench.sequential_check(seq_1ho, split="all")["recommended_action"])
        seq_rg_blocked = self.bench.sequential_check(seq_1ho, split="all", suite_role="release_gate")
        self.assertEqual("continue", seq_rg_blocked["recommended_action"])
        self.assertIn(">= 2 held-out independent cases", seq_rg_blocked["reason"])
        self.assertIn("clean-negative trials in both arms", seq_rg_blocked["reason"])

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "seq_rg.json"
            p.write_text(json.dumps(seq_1ho), encoding="utf-8")
            r_blk = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p), "--suite-role", "release_gate"],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_blk.returncode, r_blk.stderr)
            self.assertEqual("continue", json.loads(r_blk.stdout)["recommended_action"])

            seq_2ho_clean = json.loads(json.dumps(seq_1ho))
            seq_2ho_clean.update(_MATCHED_MODELS)
            seq_2ho_clean["suite_role"] = "release_gate"
            seq_2ho_clean["defects"].append(
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
            )
            seq_2ho_clean["clean_cases"] = [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ]
            p.write_text(json.dumps(seq_2ho_clean), encoding="utf-8")
            r_ok = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p)],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_ok.returncode, r_ok.stderr)
            self.assertEqual("stop_supported", json.loads(r_ok.stdout)["recommended_action"])

            # 9. release_gate also enforces held-out/clean floors on split='heldout' and refuses split='dev'
            seq_ho_noclean = {
                "defects": [
                    {"case": f"ho{i}", "defect": "o", "split": "heldout", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
                    for i in range(12)
                ],
            }
            self.assertEqual(
                "stop_supported",
                self.bench.sequential_check(seq_ho_noclean, split="heldout")["recommended_action"],
            )
            seq_ho_rg_blk = self.bench.sequential_check(seq_ho_noclean, split="heldout", suite_role="release_gate")
            self.assertEqual("continue", seq_ho_rg_blk["recommended_action"])
            self.assertIn("clean-negative trials in both arms", seq_ho_rg_blk["reason"])

            p_ho = Path(tmp) / "seq_ho.json"
            p_ho.write_text(json.dumps(seq_ho_noclean), encoding="utf-8")
            r_ho_blk = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p_ho), "--split", "heldout", "--suite-role", "release_gate"],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_ho_blk.returncode, r_ho_blk.stderr)
            self.assertEqual("continue", json.loads(r_ho_blk.stdout)["recommended_action"])

            seq_ho_rg_payload = json.loads(json.dumps(seq_ho_noclean))
            seq_ho_rg_payload["suite_role"] = "release_gate"
            p_ho.write_text(json.dumps(seq_ho_rg_payload), encoding="utf-8")
            r_ho_pay_blk = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p_ho), "--split", "heldout"],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_ho_pay_blk.returncode, r_ho_pay_blk.stderr)
            self.assertEqual("continue", json.loads(r_ho_pay_blk.stdout)["recommended_action"])

            seq_ho_rg_clean = json.loads(json.dumps(seq_ho_rg_payload))
            seq_ho_rg_clean.update(_MATCHED_MODELS)
            seq_ho_rg_clean["clean_cases"] = [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ]
            p_ho.write_text(json.dumps(seq_ho_rg_clean), encoding="utf-8")
            r_ho_ok = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p_ho), "--split", "heldout"],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_ho_ok.returncode, r_ho_ok.stderr)
            self.assertEqual("stop_supported", json.loads(r_ho_ok.stdout)["recommended_action"])

            r_dev_blk = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "sequential-check", "--results", str(p), "--split", "dev"],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_dev_blk.returncode, r_dev_blk.stderr)
            dev_blk_out = json.loads(r_dev_blk.stdout)
            self.assertEqual("continue", dev_blk_out["recommended_action"])
            self.assertIn("split='all' or 'heldout'", dev_blk_out["reason"])

            seq_dev_ho_regressed = {
                "suite_role": "release_gate",
                "defects": [
                    {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6}
                    for i in range(12)
                ] + [
                    {"case": "h0", "defect": "o", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6},
                    {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 6, "arm_a_trials": 6, "arm_b_hits": 0, "arm_b_trials": 6},
                ],
                "clean_cases": [
                    {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                ],
            }
            seq_dev_reg = self.bench.sequential_check(seq_dev_ho_regressed, split="dev")
            self.assertEqual("stop_regression", seq_dev_reg["recommended_action"])
            self.assertIn("heldout regressed", seq_dev_reg["reason"])

    def test_mine_history_wave1_review_regressions(self):
        # 1. _cleanup_worktree only runs git worktree prune when git worktree remove --force fails
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            tmp_parent = Path(tmp) / "wt_parent"
            tmp_parent.mkdir(parents=True)
            wt_dir = tmp_parent / "wt"
            calls = []

            def _fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch.object(subprocess, "run", side_effect=_fake_run):
                self.bench._cleanup_worktree(root, tmp_parent, wt_dir)
            self.assertEqual([["git", "worktree", "remove", "--force", str(wt_dir)]], calls)

            calls.clear()

            def _fail_remove(cmd, **kwargs):
                calls.append(list(cmd))
                rc = 1 if len(cmd) >= 3 and cmd[1] == "worktree" and cmd[2] == "remove" else 0
                return subprocess.CompletedProcess(cmd, rc, b"", b"")

            with mock.patch.object(subprocess, "run", side_effect=_fail_remove):
                self.bench._cleanup_worktree(root, tmp_parent, wt_dir)
            self.assertIn(["git", "worktree", "prune"], calls)

        # 2. mine_history clears git config blame.ignoreRevsFile both when ignore_revs_file is None and on exit-128 retry
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "blame.ignoreRevsFile", ".git-blame-ignore-revs")

            (repo / ".git-blame-ignore-revs").write_text("not-a-sha\n", encoding="utf-8")
            (repo / "app.py").write_text("def bug(x):\n    return x + 1\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add app")

            (repo / "app.py").write_text("def bug(x):\n    return x + 2\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: correct increment")

            mined = self.bench.mine_history(repo, limit=10)
            self.assertEqual(1, len(mined["pairs"]))
            self.assertTrue(any("not a valid 40-char commit SHA" in w for w in mined["warnings"]))

            # Also verify exit-128 runtime retry clears blame.ignoreRevsFile config
            with mock.patch.object(self.bench, "_resolve_ignore_revs_file", return_value=repo / ".git-blame-ignore-revs"):
                mined_retry = self.bench.mine_history(repo, limit=10)
            self.assertEqual(1, len(mined_retry["pairs"]))
            self.assertTrue(any("exited 128" in w for w in mined_retry["warnings"]))

            # And when blame.ignoreRevsFile points to a missing file on disk, --no-ignore-revs-file still avoids exit 128
            (repo / ".git-blame-ignore-revs").unlink()
            mined_missing = self.bench.mine_history(repo, limit=10)
            self.assertEqual(1, len(mined_missing["pairs"]))

        # 3. _verify_pair_with_worktree skips 160000 gitlink submodules under tests/ in both modified and deleted commits
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "sub"
            sub.mkdir()
            _git(sub, "init")
            _git(sub, "config", "user.email", "tester")
            _git(sub, "config", "user.name", "Tester")
            (sub / "v.txt").write_text("1\n", encoding="utf-8")
            _git(sub, "add", "-A")
            _git(sub, "commit", "-m", "feat: sub v1")
            sub1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub, text=True).strip()
            (sub / "v.txt").write_text("2\n", encoding="utf-8")
            _git(sub, "add", "-A")
            _git(sub, "commit", "-m", "feat: sub v2")
            sub2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub, text=True).strip()

            repo = Path(tmp) / "main"
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")
            (repo / "app.py").write_text("def val():\n    return 0\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom app import val\n\nclass T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(0, val())\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sub1},tests/sub_fixture")
            _git(repo, "commit", "-m", "feat: initial app with test submodule")

            # Fix 1 updates app.py + tests/test_app.py + gitlink tests/sub_fixture (Pass 2 must skip 160000)
            (repo / "app.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom app import val\n\nclass T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(1, val())\n",
                encoding="utf-8",
            )
            _git(repo, "add", "app.py", "tests/test_app.py")
            _git(repo, "update-index", "--cacheinfo", f"160000,{sub2},tests/sub_fixture")
            _git(repo, "commit", "-m", "fix: return 1 and bump test submodule")

            # Fix 2 deletes gitlink tests/sub_fixture (Pass 1 must skip 160000)
            (repo / "app.py").write_text("def val():\n    return 2\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\nfrom app import val\n\nclass T(unittest.TestCase):\n    def test_v(self):\n        self.assertEqual(2, val())\n",
                encoding="utf-8",
            )
            _git(repo, "add", "app.py", "tests/test_app.py")
            _git(repo, "update-index", "--force-remove", "tests/sub_fixture")
            _git(repo, "commit", "-m", "fix: return 2 and drop test submodule")

            cmd = f'"{sys.executable}" -B -m unittest discover -s tests'
            mined_sub = self.bench.mine_history(repo, verify_test_cmd=cmd, verify_limit=10)
            self.assertEqual(2, len(mined_sub["pairs"]))
            for pair in mined_sub["pairs"]:
                ver = pair["verification"]
                self.assertEqual("fail_to_pass", ver["status"])
                self.assertEqual(["tests/test_app.py"], ver["overlaid_test_files"])

        # 4. _parse_diff_path strips trailing tab and decodes C-quoted headers; mine_history & -W handle paths with spaces
        self.assertEqual("my app/calc.py", self.bench._parse_diff_path("a/my app/calc.py\t", "a/"))
        self.assertEqual("dir\tname/café.py", self.bench._parse_diff_path('"a/dir\\tname/caf\\303\\251.py"\t', "a/"))

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")
            (repo / "my app").mkdir()
            (repo / "my app" / "calc.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
            (repo / "my app" / "calc.js").write_text("function div(a, b) {\n  return a / b;\n}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add spaced files")

            # Modification hunk on Python file with spaces
            (repo / "my app" / "calc.py").write_text("def f(x):\n    return x + 2\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: patch spaced python file")

            # Pure-addition hunk on JS file with spaces (exercises diff -W header match)
            (repo / "my app" / "calc.js").write_text("function div(a, b) {\n  if (b === 0) return 0;\n  return a / b;\n}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: guard zero in spaced js file")

            mined_sp = self.bench.mine_history(repo, limit=10)
            self.assertEqual(2, len(mined_sp["pairs"]))
            fix_files = {p["fix_subject"]: p["code_files"] for p in mined_sp["pairs"]}
            self.assertEqual(["my app/calc.py"], fix_files["fix: patch spaced python file"])
            self.assertEqual(["my app/calc.js"], fix_files["fix: guard zero in spaced js file"])

        # 5. mine_history passes -M to git show so renames are preserved even under git config diff.renames=false
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "diff.renames", "false")
            (repo / "old_mod.py").write_text("def fn(x):\n    y = x + 1\n    return y\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat: add old_mod")
            intro_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()[:7]

            (repo / "old_mod.py").unlink()
            (repo / "new_mod.py").write_text("def fn(x):\n    y = x + 2\n    return y\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: rename and patch mod")

            mined_ren = self.bench.mine_history(repo, limit=10)
            self.assertEqual(1, len(mined_ren["pairs"]))
            self.assertTrue(mined_ren["pairs"][0]["intro_sha"].startswith(intro_sha))

    def test_guardrail_non_inferiority_margin_gates_and_cli(self):
        def _make_clean_14(bad_arm_b_ok: int, trials: int = 3, *, fp_bad: int | None = None):
            rows = []
            for idx in range(14):
                is_last = idx == 13
                ok_b = bad_arm_b_ok if is_last else trials
                row = {
                    "case": f"cl{idx + 1}",
                    "split": "dev" if idx < 2 else "heldout",
                    "arm_a_ok": trials,
                    "arm_a_trials": trials,
                    "arm_b_ok": ok_b,
                    "arm_b_trials": trials,
                    "arm_a_fp": 0,
                    "arm_b_fp": (fp_bad if fp_bad is not None else (trials - ok_b)) if is_last else 0,
                }
                rows.append(row)
            return rows

        def _make_strong_defects(n_cases: int = 12, trials: int = 6):
            return [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 1,
                    "arm_a_trials": trials,
                    "arm_b_hits": trials,
                    "arm_b_trials": trials,
                    "arm_a_fp": 0,
                    "arm_b_fp": 0,
                }
                for i in range(n_cases)
            ]

        base = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "defects": _make_strong_defects(),
            "clean_cases": _make_clean_14(bad_arm_b_ok=2, trials=3),  # 42/42 -> 41/42 overall, 36/36 -> 35/36 heldout
        }

        # 1. Validation rejects out-of-range, bool, non-finite, and non-numeric margins
        for bad_margin in (-0.01, 0.201, math.nan, math.inf, True, False, "0.05"):
            with self.subTest(bad_margin=bad_margin):
                with self.assertRaises(ValueError):
                    self.bench.score_ab(base, min_replicates=3, guardrail_non_inferiority_margin=bad_margin)
                with self.assertRaises(ValueError):
                    self.bench.sequential_check(base, guardrail_non_inferiority_margin=bad_margin)

        # 2. Default 0.0 preserves exact zero-tolerance regression behavior and omits guardrails.non_inferiority
        sc_zero = self.bench.score_ab(base, min_replicates=3)
        self.assertEqual("regression", sc_zero["verdict"])
        self.assertNotIn("non_inferiority", sc_zero["guardrails"])
        self.assertTrue(any("held-out clean specificity regressed" in m for m in sc_zero["guardrails"]["issues"]))

        # 3. harmful_fixes and missing Arm B clean trials NEVER relax even at max margin=0.20
        harm = json.loads(json.dumps(base))
        harm["clean_cases"][13]["arm_b_ok"] = 3
        harm["clean_cases"][13]["arm_b_fp"] = 0
        harm["guardrails"] = {"arm_a_harmful_fixes": 0, "arm_b_harmful_fixes": 1}
        sc_harm = self.bench.score_ab(harm, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_harm["verdict"])
        self.assertTrue(any("harmful-fix rate increased" in m for m in sc_harm["guardrails"]["issues"]))

        missing_clean = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "guardrails": {"arm_a_clean_ok": 12, "arm_a_clean_trials": 12},
        }
        sc_missing = self.bench.score_ab(missing_clean, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_missing["verdict"])
        self.assertTrue(any("missing clean-negative trials" in m for m in sc_missing["guardrails"]["issues"]))

        # 4. Genuine large regression (27/27 -> 17/27) STILL fails as regression even at max margin=0.20
        genuine_bad = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "clean_cases": [
                {
                    "case": f"taint{i + 1}",
                    "split": "heldout",
                    "arm_a_ok": 3,
                    "arm_a_trials": 3,
                    "arm_b_ok": 1 if i < 5 else 3,  # 17/27 vs 27/27
                    "arm_b_trials": 3,
                    "arm_a_fp": 0,
                    "arm_b_fp": 2 if i < 5 else 0,
                }
                for i in range(9)
            ],
        }
        sc_genuine = self.bench.score_ab(genuine_bad, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_genuine["verdict"])
        self.assertFalse(sc_genuine["guardrails"]["non_inferiority"]["passed"])

        # 5. Small-sample stochastic clean blip (36/36 -> 35/36 heldout): fails at 0.05 & 0.12 (MOVER +0.1318), passes at 0.14
        sc_05 = self.bench.score_ab(base, min_replicates=3, guardrail_non_inferiority_margin=0.05)
        self.assertEqual("regression", sc_05["verdict"])
        self.assertFalse(sc_05["guardrails"]["non_inferiority"]["passed"])
        sc_12_fail = self.bench.score_ab(base, min_replicates=3, guardrail_non_inferiority_margin=0.12)
        self.assertEqual("regression", sc_12_fail["verdict"])
        self.assertFalse(sc_12_fail["guardrails"]["non_inferiority"]["checks"]["heldout_clean_case_fp"]["passed"])

        sc_14 = self.bench.score_ab(base, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("supported", sc_14["verdict"])
        self.assertTrue(sc_14["guardrails"]["non_inferiority"]["passed"])
        self.assertEqual([], sc_14["guardrails"]["issues"])
        self.assertIn("heldout_clean_specificity", sc_14["guardrails"]["non_inferiority"]["tolerated"])
        self.assertTrue(any("Guardrail non-inferiority margin" in w for w in sc_14["presumption_warnings"]))
        self.assertIn("guardrails non-inferior within 14.0 pts", sc_14["reason"])

        # 6. Larger-sample stochastic blip (84/84 -> 83/84 across 14 cases): fails at 0.05, passes at 0.07
        larger = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "defects": _make_strong_defects(trials=6),
            "clean_cases": _make_clean_14(bad_arm_b_ok=5, trials=6),
        }
        self.assertEqual("regression", self.bench.score_ab(larger, min_replicates=3, guardrail_non_inferiority_margin=0.05)["verdict"])
        sc_72 = self.bench.score_ab(larger, min_replicates=3, guardrail_non_inferiority_margin=0.07)
        self.assertEqual("supported", sc_72["verdict"])

        # 7. release_gate case-cluster protection + unsplit/incomplete fail-closed + multi-FP per trial safety
        broken_one_case = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "clean_cases": [
                {
                    "case": f"cl{i + 1}",
                    "split": "heldout",
                    "arm_a_ok": 10,
                    "arm_a_trials": 10,
                    "arm_b_ok": 0 if i == 11 else 10,  # 110/120 = 91.7%, cluster mean=-0.083, t_crit*se pushes below -0.20!
                    "arm_b_trials": 10,
                    "arm_a_fp": 0,
                    "arm_b_fp": 10 if i == 11 else 0,
                }
                for i in range(12)
            ],
        }
        sc_broken_case = self.bench.score_ab(broken_one_case, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_broken_case["verdict"])

        unsplit_clean = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "guardrails": {"arm_a_clean_ok": 72, "arm_a_clean_trials": 72, "arm_b_clean_ok": 71, "arm_b_clean_trials": 72},
        }
        sc_unsplit = self.bench.score_ab(unsplit_clean, min_replicates=3, guardrail_non_inferiority_margin=0.10)
        self.assertEqual("regression", sc_unsplit["verdict"])

        incomplete_fp_agg = {
            "suite_role": "release_gate",
            "defects": [
                {k: v for k, v in row.items() if k not in ("arm_a_fp", "arm_b_fp")}
                for row in _make_strong_defects()
            ],
            "clean_cases": [
                {k: v for k, v in row.items() if k not in ("arm_a_fp", "arm_b_fp")}
                for row in _make_clean_14(bad_arm_b_ok=3, trials=3)
            ],
            "guardrails": {"arm_a_false_positives": 0, "arm_b_false_positives": 1},
        }
        sc_inc_fp = self.bench.score_ab(incomplete_fp_agg, min_replicates=3, guardrail_non_inferiority_margin=0.15)
        self.assertEqual("regression", sc_inc_fp["verdict"])

        # Multi-FP per trial (> 1.0 FP/trial on one case) must not crash
        multi_fp_case = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "clean_cases": _make_clean_14(bad_arm_b_ok=2, trials=3, fp_bad=5),  # 5 FPs in 3 trials
        }
        sc_multifp = self.bench.score_ab(multi_fp_case, min_replicates=3, guardrail_non_inferiority_margin=0.15)
        self.assertIn(sc_multifp["verdict"], ("regression", "supported"))
        self.assertIn("clean_case_fp", sc_multifp["guardrails"]["non_inferiority"]["checks"])

        # 8. Anti-gaming: precision_supported is NEVER awarded if any guardrail was tolerated via margin > 0
        precision_but_def_fp = {
            "suite_role": "release_gate",
            "defects": [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 4,
                    "arm_a_trials": 6,
                    "arm_b_hits": 4,
                    "arm_b_trials": 6,
                    "arm_a_fp": 0,
                    "arm_b_fp": 1 if i == 5 else 0,  # slight defect-case FP uptick (1/72), clean precision improved!
                }
                for i in range(12)
            ],
            "clean_cases": [
                {
                    "case": f"cl{i + 1}",
                    "split": "heldout",
                    "arm_a_ok": 2 if i < 6 else 6,
                    "arm_a_trials": 6,
                    "arm_b_ok": 6,
                    "arm_b_trials": 6,
                    "arm_a_fp": 4 if i < 6 else 0,
                    "arm_b_fp": 0,
                }
                for i in range(12)
            ],
        }
        sc_prec_blocked = self.bench.score_ab(precision_but_def_fp, min_replicates=3, guardrail_non_inferiority_margin=0.10)
        self.assertNotEqual("precision_supported", sc_prec_blocked["verdict"])

        # 9. Large-N clean specificity (-0.5 pp across 100 cases, 2000/2000 -> 1990/2000) clears 0.05 even with Fisher p < 0.05
        large_n = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "defects": _make_strong_defects(),
            "clean_cases": [
                {
                    "case": f"ln{i + 1}",
                    "split": "heldout",
                    "arm_a_ok": 20,
                    "arm_a_trials": 20,
                    "arm_b_ok": 18 if i >= 95 else 20,  # -10/2000 = -0.5 pp across 5/100 cases
                    "arm_b_trials": 20,
                    "arm_a_fp": 0,
                    "arm_b_fp": 2 if i >= 95 else 0,
                }
                for i in range(100)
            ],
        }
        sc_large_n = self.bench.score_ab(large_n, min_replicates=3, guardrail_non_inferiority_margin=0.05)
        self.assertLess(sc_large_n["precision"]["clean_fisher_p"], 0.05)
        self.assertEqual("supported", sc_large_n["verdict"])

        # 10. CLI end-to-end wiring for score-ab, sequential-check, and report
        with tempfile.TemporaryDirectory() as tmp:
            res_p = Path(tmp) / "results.json"
            html_p = Path(tmp) / "report.html"
            res_p.write_text(json.dumps(base), encoding="utf-8")

            r_score = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT_PATH), "score-ab",
                    "--results", str(res_p), "--min-replicates", "3",
                    "--guardrail-non-inferiority-margin", "0.14",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_score.returncode, r_score.stderr)
            self.assertEqual("supported", json.loads(r_score.stdout)["verdict"])

            r_seq_strict = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT_PATH), "sequential-check",
                    "--results", str(res_p), "--split", "all",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(1, r_seq_strict.returncode, r_seq_strict.stderr)
            self.assertEqual("stop_regression", json.loads(r_seq_strict.stdout)["recommended_action"])

            r_seq = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT_PATH), "sequential-check",
                    "--results", str(res_p), "--split", "all",
                    "--guardrail-non-inferiority-margin", "0.14",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_seq.returncode, r_seq.stderr)
            seq_out = json.loads(r_seq.stdout)
            self.assertEqual("stop_supported", seq_out["recommended_action"])
            self.assertEqual(0.14, seq_out["guardrail_non_inferiority_margin"])

            r_rep = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT_PATH), "report",
                    "--results", str(res_p), "--min-replicates", "3",
                    "--guardrail-non-inferiority-margin", "0.14",
                    "--out", str(html_p),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(0, r_rep.returncode, r_rep.stderr)
            html_txt = html_p.read_text(encoding="utf-8")
            self.assertIn("Guardrail non-inferiority margin", html_txt)
            self.assertIn("14.0 pts (one-sided)", html_txt)
            self.assertNotIn("&plusmn;14.0 pts", html_txt)
            self.assertIn("tolerated:", html_txt)
            self.assertNotIn("kept false alarms clean", html_txt)

        # 11. Implicit 0/0 FP on 100%-passing clean_cases preserves clean_case_fp denominator & release_gate fails closed when partial
        implicit_zero_fp = json.loads(json.dumps(base))
        for row in implicit_zero_fp["clean_cases"][:-1]:
            row.pop("arm_a_fp", None)
            row.pop("arm_b_fp", None)
        sc_implicit = self.bench.score_ab(implicit_zero_fp, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("supported", sc_implicit["verdict"])
        self.assertEqual("0/42", sc_implicit["guardrails"]["non_inferiority"]["checks"]["clean_case_fp"]["arm_a"])
        self.assertEqual("1/42", sc_implicit["guardrails"]["non_inferiority"]["checks"]["clean_case_fp"]["arm_b"])

        # Partial clean FP coverage (failing clean case omits arm_a_fp/arm_b_fp) fails closed in release_gate
        partial_clean_fp = json.loads(json.dumps(implicit_zero_fp))
        partial_clean_fp["clean_cases"][0]["arm_b_ok"] = 2
        partial_clean_fp["guardrails"] = {"arm_a_false_positives": 0, "arm_b_false_positives": 2}
        sc_partial_clean = self.bench.score_ab(partial_clean_fp, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_partial_clean["verdict"])

        # 12. sequential_check treats release_gate cluster abstention (< 2 clean cases, point/pooled within NI) as continue, not stop_regression
        batch1_abstain = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(n_cases=14, trials=6),
            "clean_cases": [
                {
                    "case": "cl_stream_1",
                    "split": "heldout",
                    "arm_a_ok": 50,
                    "arm_a_trials": 50,
                    "arm_b_ok": 49,
                    "arm_b_trials": 50,
                    "arm_a_fp": 0,
                    "arm_b_fp": 1,
                }
            ],
        }
        seq_abstain = self.bench.sequential_check(batch1_abstain, split="heldout", guardrail_non_inferiority_margin=0.12)
        self.assertEqual("continue", seq_abstain["recommended_action"])
        self.assertIn("needs >= 2 independent cases", seq_abstain["reason"])

        # Genuine point/pooled regression on 1 clean case STILL returns stop_regression immediately
        batch1_real_reg = json.loads(json.dumps(batch1_abstain))
        batch1_real_reg["clean_cases"][0]["arm_b_ok"] = 35
        batch1_real_reg["clean_cases"][0]["arm_b_fp"] = 15
        seq_real_reg = self.bench.sequential_check(batch1_real_reg, split="heldout", guardrail_non_inferiority_margin=0.12)
        self.assertEqual("stop_regression", seq_real_reg["recommended_action"])

        # 13. Garwood-MOVER field uses variable-alpha-safe key 'mover_ci' (no hardcoded 'mover_ci_95')
        sc_alpha01 = self.bench.score_ab(base, min_replicates=3, alpha=0.01, guardrail_non_inferiority_margin=0.15)
        self.assertEqual(0.01, sc_alpha01["guardrails"]["non_inferiority"]["alpha"])
        ov_chk = sc_alpha01["guardrails"]["non_inferiority"]["checks"]["overall_fp"]
        self.assertIn("mover_ci", ov_chk)
        self.assertNotIn("mover_ci_95", ov_chk)

        # 14. Partial defect FP coverage (missing aggregate FP & missing arm_a_fp/arm_b_fp on some defect cases) fails closed under release_gate
        partial_def_fp = {
            "suite_role": "release_gate",
            "defects": [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 1,
                    "arm_a_trials": 6,
                    "arm_b_hits": 6,
                    "arm_b_trials": 6,
                    **({"arm_a_fp": 0, "arm_b_fp": 1 if i == 2 else 0} if i < 11 else {}),
                }
                for i in range(12)
            ],
            "clean_cases": _make_clean_14(bad_arm_b_ok=3, trials=3),
        }
        sc_partial_def = self.bench.score_ab(partial_def_fp, min_replicates=3, guardrail_non_inferiority_margin=0.15)
        self.assertEqual("regression", sc_partial_def["verdict"])
        self.assertIn("defect_fp", sc_partial_def["guardrails"]["non_inferiority"]["checks"])
        self.assertFalse(sc_partial_def["guardrails"]["non_inferiority"]["checks"]["defect_fp"]["passed"])

        # 15. sequential_check with e-process stop_regression + only_cluster_abstained keeps stop_regression without abstention reason
        batch_e_reg = {
            "suite_role": "release_gate",
            "defects": [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 6,
                    "arm_a_trials": 6,
                    "arm_b_hits": 0,
                    "arm_b_trials": 6,
                    "arm_a_fp": 0,
                    "arm_b_fp": 0,
                }
                for i in range(14)
            ],
            "clean_cases": batch1_abstain["clean_cases"],
        }
        seq_e_reg = self.bench.sequential_check(batch_e_reg, split="heldout", guardrail_non_inferiority_margin=0.12)
        self.assertEqual("stop_regression", seq_e_reg["recommended_action"])
        self.assertNotIn("needs >= 2 independent cases", seq_e_reg.get("reason") or "")

        # 16. Held-out FP spikes are NEVER masked by dev zero-FP volume or dev FP drops
        dev_dilutes_ho_clean = {
            "suite_role": "release_gate",
            "defects": [
                {k: v for k, v in row.items() if k not in ("arm_a_fp", "arm_b_fp")}
                for row in _make_strong_defects()
            ],
            "clean_cases": [
                {"case": f"dcl{i + 1}", "split": "dev", "arm_a_ok": 20, "arm_a_trials": 20, "arm_b_ok": 20, "arm_b_trials": 20, "arm_a_fp": 0, "arm_b_fp": 0}
                for i in range(20)
            ] + [
                {"case": f"hcl{i + 1}", "split": "heldout", "arm_a_ok": 20, "arm_a_trials": 20, "arm_b_ok": 19, "arm_b_trials": 20, "arm_a_fp": 0, "arm_b_fp": 5}
                for i in range(3)
            ],
        }
        sc_ho_cl_spike = self.bench.score_ab(dev_dilutes_ho_clean, min_replicates=3, guardrail_non_inferiority_margin=0.20)
        self.assertEqual("regression", sc_ho_cl_spike["verdict"])
        self.assertIn("heldout_clean_case_fp", sc_ho_cl_spike["guardrails"]["non_inferiority"]["checks"])
        self.assertFalse(sc_ho_cl_spike["guardrails"]["non_inferiority"]["checks"]["heldout_clean_case_fp"]["passed"])

        dev_drop_hides_ho_def = {
            "suite_role": "release_gate",
            "defects": [
                {"case": f"d_dev_{i + 1}", "defect": "k1", "split": "dev", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "arm_a_fp": 5, "arm_b_fp": 0}
                for i in range(2)
            ] + [
                {"case": f"d_ho_{i + 1}", "defect": "k1", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 6, "arm_b_hits": 6, "arm_b_trials": 6, "arm_a_fp": 0, "arm_b_fp": 2 if i < 4 else 0}
                for i in range(10)
            ],
            "clean_cases": _make_clean_14(bad_arm_b_ok=3, trials=3),
        }
        sc_ho_def_spike = self.bench.score_ab(dev_drop_hides_ho_def, min_replicates=3, guardrail_non_inferiority_margin=0.10)
        self.assertEqual("regression", sc_ho_def_spike["verdict"])
        self.assertIn("heldout_defect_fp", sc_ho_def_spike["guardrails"]["non_inferiority"]["checks"])
        self.assertFalse(sc_ho_def_spike["guardrails"]["non_inferiority"]["checks"]["heldout_defect_fp"]["passed"])

        # 17. Unconditional partial FP coverage rejection in release_gate even when annotated subset improved (fp_b <= fp_a)
        partial_subset_improved = {
            "suite_role": "release_gate",
            "defects": _make_strong_defects(),
            "clean_cases": _make_clean_14(bad_arm_b_ok=3, trials=3),
        }
        partial_subset_improved["clean_cases"][12]["arm_a_ok"] = 2
        partial_subset_improved["clean_cases"][12]["arm_a_fp"] = 1
        partial_subset_improved["clean_cases"][12]["arm_b_fp"] = 0
        partial_subset_improved["clean_cases"][13]["arm_b_ok"] = 2
        partial_subset_improved["clean_cases"][13].pop("arm_a_fp", None)
        partial_subset_improved["clean_cases"][13].pop("arm_b_fp", None)
        sc_partial_cov = self.bench.score_ab(partial_subset_improved, min_replicates=3, guardrail_non_inferiority_margin=0.15)
        self.assertEqual("regression", sc_partial_cov["verdict"])
        self.assertIn("clean_case_fp_coverage", sc_partial_cov["guardrails"]["non_inferiority"]["checks"])

        # 18. Unsplit legacy 100%-passing clean guardrails omit distorted defect-only cluster bounds under dev_diagnostic and fail closed under release_gate
        unsplit_legacy_with_fp = {
            "defects": [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 1,
                    "arm_a_trials": 6,
                    "arm_b_hits": 6,
                    "arm_b_trials": 6,
                    "arm_a_fp": 0,
                    "arm_b_fp": 1 if i == 21 else 0,
                }
                for i in range(22)
            ],
            "guardrails": {
                "arm_a_false_positives": 0,
                "arm_b_false_positives": 1,
                "arm_a_clean_ok": 100,
                "arm_a_clean_trials": 100,
                "arm_b_clean_ok": 100,
                "arm_b_clean_trials": 100,
            },
        }
        sc_dev_unsplit = self.bench.score_ab(unsplit_legacy_with_fp, min_replicates=3, suite_role="dev_diagnostic", guardrail_non_inferiority_margin=0.05)
        self.assertEqual("supported", sc_dev_unsplit["verdict"])
        self.assertNotIn("cluster_robust", sc_dev_unsplit["guardrails"]["non_inferiority"]["checks"]["overall_fp"])
        sc_rg_unsplit = self.bench.score_ab(unsplit_legacy_with_fp, min_replicates=3, suite_role="release_gate", guardrail_non_inferiority_margin=0.05)
        self.assertEqual("regression", sc_rg_unsplit["verdict"])

        # 19. guardrails.non_inferiority.passed reports NI check status independently of hard never-relaxed guardrail failures
        harm_plus_tolerated = json.loads(json.dumps(base))
        harm_plus_tolerated["guardrails"] = {"arm_a_harmful_fixes": 0, "arm_b_harmful_fixes": 1}
        sc_harm_ni = self.bench.score_ab(harm_plus_tolerated, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("regression", sc_harm_ni["verdict"])
        self.assertTrue(sc_harm_ni["guardrails"]["non_inferiority"]["passed"])
        self.assertTrue(any("harmful-fix rate increased" in msg for msg in sc_harm_ni["guardrails"]["issues"]))

        # 20. Explicit non-zero aggregate FPs with incomplete split per-case FP coverage fail closed under release_gate even when fp_b <= fp_a
        agg_masks_ho_partial_clean = {
            "suite_role": "release_gate",
            "defects": [
                {
                    "case": f"d{i + 1}",
                    "defect": "k1",
                    "split": "dev" if i < 2 else "heldout",
                    "arm_a_hits": 1,
                    "arm_a_trials": 6,
                    "arm_b_hits": 6,
                    "arm_b_trials": 6,
                    "arm_a_fp": 5 if i == 0 else 0,
                    "arm_b_fp": 0,
                }
                for i in range(12)
            ],
            "clean_cases": _make_clean_14(bad_arm_b_ok=2, trials=3),
            "guardrails": {"arm_a_false_positives": 5, "arm_b_false_positives": 5},
        }
        agg_masks_ho_partial_clean["clean_cases"][-1].pop("arm_a_fp", None)
        agg_masks_ho_partial_clean["clean_cases"][-1].pop("arm_b_fp", None)
        sc_agg_mask_1 = self.bench.score_ab(agg_masks_ho_partial_clean, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("regression", sc_agg_mask_1["verdict"])
        self.assertFalse(sc_agg_mask_1["guardrails"]["non_inferiority"]["passed"])
        self.assertIn("overall_fp_coverage", sc_agg_mask_1["guardrails"]["non_inferiority"]["checks"])

        agg_masks_ho_no_case_fps = {
            "suite_role": "release_gate",
            "defects": [
                {k: v for k, v in row.items() if k not in ("arm_a_fp", "arm_b_fp")}
                for row in _make_strong_defects()
            ],
            "clean_cases": [
                {k: v for k, v in row.items() if k not in ("arm_a_fp", "arm_b_fp")}
                for row in _make_clean_14(bad_arm_b_ok=3, trials=3)
            ],
            "guardrails": {"arm_a_false_positives": 5, "arm_b_false_positives": 5},
        }
        sc_agg_mask_2 = self.bench.score_ab(agg_masks_ho_no_case_fps, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("regression", sc_agg_mask_2["verdict"])
        self.assertFalse(sc_agg_mask_2["guardrails"]["non_inferiority"]["passed"])
        self.assertIn("overall_fp_coverage", sc_agg_mask_2["guardrails"]["non_inferiority"]["checks"])

        # 21. Coverage and formatting edge invariants: omitted clean_cases / zero Arm B clean failures skip bogus 0/0 FP coverage;
        # fp_b == 0 aggregate FPs stay supported; negative cluster upper formats cleanly without "+-"
        omitted_clean_improving = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "defects": _make_strong_defects(),
            "guardrails": {
                "arm_a_clean_ok": 10,
                "arm_a_clean_trials": 12,
                "arm_b_clean_ok": 12,
                "arm_b_clean_trials": 12,
            },
        }
        sc_omit_clean = self.bench.score_ab(omitted_clean_improving, min_replicates=3, guardrail_non_inferiority_margin=0.05)
        self.assertEqual("supported", sc_omit_clean["verdict"])
        self.assertNotIn("clean_case_fp_coverage", sc_omit_clean["guardrails"]["non_inferiority"]["checks"])

        clean_b_100pct = {
            "suite_role": "release_gate",
            **_MATCHED_MODELS,
            "defects": _make_strong_defects(),
            "clean_cases": _make_clean_14(bad_arm_b_ok=3, trials=3),
        }
        clean_b_100pct["clean_cases"][0]["arm_a_ok"] = 2
        clean_b_100pct["clean_cases"][0].pop("arm_a_fp", None)
        clean_b_100pct["clean_cases"][0].pop("arm_b_fp", None)
        sc_clean_b_100 = self.bench.score_ab(clean_b_100pct, min_replicates=3, guardrail_non_inferiority_margin=0.05)
        self.assertEqual("supported", sc_clean_b_100["verdict"])
        self.assertNotIn("clean_case_fp_coverage", sc_clean_b_100["guardrails"]["non_inferiority"]["checks"])

        agg_zero_arm_b_fp = json.loads(json.dumps(agg_masks_ho_no_case_fps))
        agg_zero_arm_b_fp.update(_MATCHED_MODELS)
        agg_zero_arm_b_fp["guardrails"]["arm_b_false_positives"] = 0
        sc_agg_zero_b = self.bench.score_ab(agg_zero_arm_b_fp, min_replicates=3, guardrail_non_inferiority_margin=0.14)
        self.assertEqual("supported", sc_agg_zero_b["verdict"])
        self.assertNotIn("overall_fp_coverage", sc_agg_zero_b["guardrails"]["non_inferiority"]["checks"])

        neg_ok, _, neg_issue = self.bench._eval_fp_guardrail_ni(
            "defect-case false-positive rate",
            1,
            40,
            8,
            40,
            [-0.5, -0.5, -0.4],
            0.05,
            0.05,
            "release_gate",
        )
        self.assertFalse(neg_ok)
        self.assertIsNotNone(neg_issue)
        self.assertIn("cluster upper=-", neg_issue)
        self.assertNotIn("+-", neg_issue)

    def test_mine_history_traverses_no_ff_merged_branch_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init")
            _git(repo, "config", "user.email", "tester")
            _git(repo, "config", "user.name", "Tester")

            (repo / "README.md").write_text("# repo\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "chore: initial commit")
            main_branch = subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, text=True
            ).strip()

            _git(repo, "checkout", "-b", "b1")
            (repo / "core.py").write_text("def parse(items):\n    return items[0]\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat(core): add parser")
            sha1 = subprocess.check_output(["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, text=True).strip()

            (repo / "core.py").write_text(
                "def parse(items):\n    return items[0] if items else None\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests" / "test_core.py").write_text(
                "from core import parse\nassert parse([]) is None\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix(core): handle empty input", "-m", f"Fixes: {sha1}")

            _git(repo, "checkout", main_branch)
            _git(
                repo,
                "merge",
                "--no-ff",
                "-m",
                "Merge pull request #10 from test/b1",
                "-m",
                "feat(core): add parser",
                "b1",
            )

            _git(repo, "checkout", "-b", "b2")
            (repo / "util.py").write_text("def identity(v):\n    return v\n", encoding="utf-8")
            (repo / "tests" / "test_util.py").write_text(
                "from util import identity\nassert identity(1) == 1\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "feat(util): add helper")

            _git(repo, "checkout", main_branch)
            _git(
                repo,
                "merge",
                "--no-ff",
                "-m",
                "Merge pull request #11 from test/b2",
                "-m",
                "feat(util): add helper",
                "b2",
            )

            mined = self.bench.mine_history(repo)
            self.assertEqual(1, len(mined["pairs"]))
            pair = mined["pairs"][0]
            self.assertEqual("fix(core): handle empty input", pair["fix_subject"])
            self.assertEqual("feat(core): add parser", pair["intro_subject"])
            self.assertEqual("trailer", pair["attribution_source"])
            self.assertTrue(pair["has_regression_test"])
            clean_subjs = [c["subject"] for c in mined["clean_candidates"]]
            self.assertIn("feat(util): add helper", clean_subjs)

    def test_release_gate_blocks_dev_carried_supported_precision_and_efficiency(self):
        # 1a. Strong dev lift + single weak heldout win passes dev_diagnostic, fails release_gate
        clean_ok = [
            {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
        ]
        sup_1ho = {
            "defects": [
                {"case": f"d{i}", "defect": "k1", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
                for i in range(10)
            ] + [
                {"case": "h0", "defect": "k1", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 6, "arm_b_trials": 10},
                {"case": "h1", "defect": "k1", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 5, "arm_b_trials": 10},
                {"case": "h2", "defect": "k1", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 5, "arm_b_trials": 10},
                {"case": "h3", "defect": "k1", "split": "heldout", "arm_a_hits": 5, "arm_a_trials": 10, "arm_b_hits": 5, "arm_b_trials": 10},
            ],
            "clean_cases": clean_ok,
        }
        self.assertEqual("supported", self.bench.score_ab(sup_1ho, min_replicates=6, suite_role="dev_diagnostic")["verdict"])
        sc_1ho_rg = self.bench.score_ab(sup_1ho, min_replicates=6, suite_role="release_gate")
        self.assertNotEqual("supported", sc_1ho_rg["verdict"])
        self.assertTrue(any(">= 2 improved held-out independent cases" in m for m in sc_1ho_rg["release_gate_failures"]))
        self.assertTrue(any("held-out pooled Fisher" in m for m in sc_1ho_rg["release_gate_failures"]))
        self.assertTrue(any("held-out cluster-robust" in m for m in sc_1ho_rg["release_gate_failures"]))

        # 1b. Even with 2 improved heldout cases, noisy heldout (Fisher p >= 0.05 & cr_ho p >= 0.05) stays blocked by release_gate
        sup_2ho = json.loads(json.dumps(sup_1ho))
        sup_2ho["defects"][11]["arm_b_hits"] = 6
        self.assertEqual("supported", self.bench.score_ab(sup_2ho, min_replicates=6, suite_role="dev_diagnostic")["verdict"])
        sc_2ho_rg = self.bench.score_ab(sup_2ho, min_replicates=6, suite_role="release_gate")
        self.assertEqual(2, sc_2ho_rg["splits"]["heldout"]["improved_cases"])
        self.assertNotEqual("supported", sc_2ho_rg["verdict"])
        self.assertTrue(any("held-out pooled Fisher" in m for m in sc_2ho_rg["release_gate_failures"]))
        self.assertTrue(any("held-out cluster-robust" in m for m in sc_2ho_rg["release_gate_failures"]))

        # 2. Dev-carried clean specificity improvement passes dev_diagnostic, fails release_gate on noisy heldout clean cases
        prec_dev_carried = {
            "defects": [
                {"case": "d0", "defect": "k1", "split": "dev", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h0", "defect": "k1", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h1", "defect": "k1", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
            "clean_cases": [
                {"case": f"cnd{i}", "split": "dev", "arm_a_ok": 0, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6}
                for i in range(10)
            ] + [
                {"case": "cnh0", "split": "heldout", "arm_a_ok": 5, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cnh1", "split": "heldout", "arm_a_ok": 5, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cnh2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }
        self.assertEqual("precision_supported", self.bench.score_ab(prec_dev_carried, min_replicates=6, suite_role="dev_diagnostic")["verdict"])
        sc_prec_rg = self.bench.score_ab(prec_dev_carried, min_replicates=6, suite_role="release_gate")
        self.assertNotEqual("precision_supported", sc_prec_rg["verdict"])
        self.assertTrue(any("held-out clean_cases Fisher" in m for m in sc_prec_rg["release_gate_failures"]))
        self.assertTrue(any("held-out clean_cases case-cluster t-test" in m for m in sc_prec_rg["release_gate_failures"]))

        # 3. Dev-carried efficiency passes dev_diagnostic, fails release_gate when heldout n=3 gives sign-flip p=0.125; n=6 passes
        eff_dev_carried = {
            **_MATCHED_MODELS,
            "defects": [
                {"case": f"d{i}", "defect": "k1", "split": "dev", "arm_a_hits": 9, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_cost": 100.0, "arm_b_cost": 50.0}
                for i in range(10)
            ] + [
                {"case": f"h{i}", "defect": "k1", "split": "heldout", "arm_a_hits": 9, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_cost": 100.0, "arm_b_cost": 50.0}
                for i in range(3)
            ],
            "clean_cases": clean_ok,
        }
        self.assertEqual(
            "efficiency_supported",
            self.bench.score_ab(eff_dev_carried, min_replicates=6, non_inferiority_margin=0.15, min_cost_reduction=0.15, suite_role="dev_diagnostic")["verdict"],
        )
        sc_eff_rg = self.bench.score_ab(eff_dev_carried, min_replicates=6, non_inferiority_margin=0.15, min_cost_reduction=0.15, suite_role="release_gate")
        self.assertNotEqual("efficiency_supported", sc_eff_rg["verdict"])
        self.assertTrue(any("held-out shifted sign-flip" in m for m in sc_eff_rg["release_gate_failures"]))
        self.assertTrue(any("held-out per-case cost sign-flip" in m for m in sc_eff_rg["release_gate_failures"]))

        eff_ho6 = json.loads(json.dumps(eff_dev_carried))
        eff_ho6["defects"].extend(
            {"case": f"h{i}", "defect": "k1", "split": "heldout", "arm_a_hits": 9, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_cost": 100.0, "arm_b_cost": 50.0}
            for i in range(3, 6)
        )
        self.assertEqual(
            "efficiency_supported",
            self.bench.score_ab(eff_ho6, min_replicates=6, non_inferiority_margin=0.15, min_cost_reduction=0.15, suite_role="release_gate")["verdict"],
        )

    def test_model_provenance_enforcement_and_report_rendering(self):
        # Clean release_gate-ready payloads for supported, precision_supported, and efficiency_supported
        sup_payload = {
            "suite_role": "release_gate",
            "comparison_type": "skill_or_prompt",
            "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "arm_b_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
                for i in range(10)
            ] + [
                {"case": "h0", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
            ],
            "clean_cases": [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }
        self.assertEqual("supported", self.bench.score_ab(sup_payload, min_replicates=6)["verdict"])
        self.assertEqual("stop_supported", self.bench.sequential_check(sup_payload, split="all")["recommended_action"])

        # 1. Omitting arm models or comparison_type blocks release_gate supported and sequential stop_supported
        for drop_keys in (("arm_a_model", "arm_b_model"), ("comparison_type",)):
            missing_meta = json.loads(json.dumps(sup_payload))
            for k in drop_keys:
                missing_meta.pop(k)
            sc_missing = self.bench.score_ab(missing_meta, min_replicates=6)
            self.assertNotEqual("supported", sc_missing["verdict"])
            self.assertTrue(sc_missing["release_gate_failures"])
            seq_missing = self.bench.sequential_check(missing_meta, split="all")
            self.assertEqual("continue", seq_missing["recommended_action"])

        # 2. Invalid or bare harness placeholders raise ValueError / CLI exit 2 in all suite roles
        for bad_model in ("codex", "claude", "claude-code", "antigravity", "inherit", "default", "auto", "inherit:", "inherit:codex", "-flag", "a\nb"):
            bad_arm = json.loads(json.dumps(sup_payload))
            bad_arm["suite_role"] = "dev_diagnostic"
            bad_arm["arm_b_model"] = {"provider": "anthropic", "model_id": bad_model}
            with self.assertRaises(ValueError):
                self.bench.score_ab(bad_arm, min_replicates=6)

        with tempfile.TemporaryDirectory() as tmp:
            bad_p = Path(tmp) / "bad_model.json"
            bad_payload = json.loads(json.dumps(sup_payload))
            bad_payload["arm_b_model"] = {"provider": "openai", "model_id": "codex"}
            bad_p.write_text(json.dumps(bad_payload), encoding="utf-8")
            r_bad = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_PATH), "score-ab", "--results", str(bad_p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(2, r_bad.returncode, r_bad.stderr)

        # One-sided arm_a_model without arm_b_model or invalid comparison_type raises ValueError
        one_sided = json.loads(json.dumps(sup_payload))
        one_sided.pop("arm_b_model")
        with self.assertRaises(ValueError):
            self.bench.score_ab(one_sided, min_replicates=6)
        bad_cmp = json.loads(json.dumps(sup_payload))
        bad_cmp["comparison_type"] = "bogus"
        with self.assertRaises(ValueError):
            self.bench.score_ab(bad_cmp, min_replicates=6)

        # 3. Mismatched model_id or reasoning_effort blocks skill_or_prompt across supported, precision_supported, and efficiency_supported
        for override_b in (
            {"provider": "anthropic", "model_id": "claude-opus-4-6"},
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "reasoning_effort": "high"},
        ):
            mismatched = json.loads(json.dumps(sup_payload))
            mismatched["arm_a_model"] = {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "reasoning_effort": "low"}
            mismatched["arm_b_model"] = override_b
            sc_mis = self.bench.score_ab(mismatched, min_replicates=6)
            self.assertFalse(sc_mis["model_provenance"]["models_match"])
            self.assertNotEqual("supported", sc_mis["verdict"])
            self.assertTrue(any("skill_or_prompt" in f for f in sc_mis["release_gate_failures"]))
            self.assertEqual("continue", self.bench.sequential_check(mismatched, split="all")["recommended_action"])

        # Same mismatch intentionally comparing model_or_config is allowed under release_gate
        model_cmp = json.loads(json.dumps(sup_payload))
        model_cmp["comparison_type"] = "model_or_config"
        model_cmp["arm_b_model"] = {"provider": "openai", "model_id": "gpt-5.3-codex", "reasoning_effort": "medium"}
        sc_mc = self.bench.score_ab(model_cmp, min_replicates=6)
        self.assertEqual("supported", sc_mc["verdict"])
        self.assertFalse(sc_mc["model_provenance"]["models_match"])

        prec_mismatch = {
            "suite_role": "release_gate",
            "comparison_type": "skill_or_prompt",
            "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "arm_b_model": {"provider": "anthropic", "model_id": "claude-opus-4-6"},
            "defects": [
                {"case": "h0", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 4, "arm_a_trials": 6, "arm_b_hits": 4, "arm_b_trials": 6},
            ],
            "clean_cases": [
                {"case": f"cn{i}", "split": "heldout", "arm_a_ok": 1, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6}
                for i in range(4)
            ],
        }
        sc_pm = self.bench.score_ab(prec_mismatch, min_replicates=6)
        self.assertNotEqual("precision_supported", sc_pm["verdict"])
        self.assertTrue(any("skill_or_prompt" in f for f in sc_pm["release_gate_failures"]))

        eff_mismatch = {
            "suite_role": "release_gate",
            "comparison_type": "skill_or_prompt",
            "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "arm_b_model": {"provider": "anthropic", "model_id": "claude-opus-4-6"},
            "defects": [
                {"case": f"h{i}", "defect": "o", "split": "heldout", "arm_a_hits": 9, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10, "arm_a_cost": 100.0, "arm_b_cost": 50.0}
                for i in range(6)
            ],
            "clean_cases": sup_payload["clean_cases"],
        }
        sc_em = self.bench.score_ab(eff_mismatch, min_replicates=6, non_inferiority_margin=0.15, min_cost_reduction=0.15)
        self.assertNotEqual("efficiency_supported", sc_em["verdict"])
        self.assertTrue(any("skill_or_prompt" in f for f in sc_em["release_gate_failures"]))

        # 4. Multi-seat list canonical matching handles reordered/grouped identical seats & HTML rendering
        multi_seat = json.loads(json.dumps(sup_payload))
        multi_seat["arm_a_model"] = [
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "role": "reviewer", "count": 4},
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "role": "distiller"},
        ]
        multi_seat["arm_b_model"] = [
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "role": "distiller", "count": 1},
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "role": "reviewer", "count": 2},
            {"provider": "anthropic", "model_id": "claude-sonnet-4-6", "role": "reviewer", "count": 2},
        ]
        sc_ms = self.bench.score_ab(multi_seat, min_replicates=6)
        self.assertEqual("supported", sc_ms["verdict"])
        self.assertTrue(sc_ms["model_provenance"]["models_match"])

        rep_spec = importlib.util.spec_from_file_location("eval_report", SCRIPT_PATH.parent / "eval_report.py")
        eval_report = importlib.util.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)
        html_mc = eval_report.render_html_report(sc_mc, fisher_dist=self.bench.fisher_exact_distribution(5, 35, 36, 4))
        self.assertIn("Model Provenance", html_mc)
        self.assertIn("Intentional Model/Config Comparison", html_mc)
        self.assertIn("gpt-5.3-codex", html_mc)

    def test_preflight_parity_gating_and_report_rendering(self):
        base_payload = {
            "suite_role": "release_gate",
            "comparison_type": "skill_or_prompt",
            "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "arm_b_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"},
            "defects": [
                {"case": f"d{i}", "defect": "o", "split": "dev", "arm_a_hits": 0, "arm_a_trials": 10, "arm_b_hits": 10, "arm_b_trials": 10}
                for i in range(10)
            ] + [
                {"case": "h0", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h1", "defect": "o", "split": "heldout", "arm_a_hits": 2, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
                {"case": "h2", "defect": "o", "split": "heldout", "arm_a_hits": 1, "arm_a_trials": 10, "arm_b_hits": 9, "arm_b_trials": 10},
            ],
            "clean_cases": [
                {"case": "cn1", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
                {"case": "cn2", "split": "heldout", "arm_a_ok": 6, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6},
            ],
        }

        # Omitted preflight keeps legacy fixtures passing but logs an unattested-parity warning.
        sc_absent = self.bench.score_ab(base_payload, min_replicates=6)
        self.assertEqual("supported", sc_absent["verdict"])
        self.assertFalse(sc_absent["preflight"]["present"])
        self.assertTrue(any("preflight telemetry is absent" in w for w in sc_absent["presumption_warnings"]))

        # Clean preflight passes release_gate and sequential_check without warnings on tool asymmetry.
        clean_pf = json.loads(json.dumps(base_payload))
        clean_pf["preflight"] = {
            "arm_a_search_denials": 0,
            "arm_b_search_denials": 0,
            "snapshot_mutated": False,
            "unexpected_mcp_calls": 0,
            "unexpected_hooks": 0,
            "harness": "claude-code",
        }
        sc_clean = self.bench.score_ab(clean_pf, min_replicates=6)
        self.assertEqual("supported", sc_clean["verdict"])
        self.assertTrue(sc_clean["preflight"]["present"])
        self.assertTrue(sc_clean["preflight"]["passed"])
        self.assertEqual("stop_supported", self.bench.sequential_check(clean_pf, split="all")["recommended_action"])

        # Each declared violation blocks release_gate and sequential_check, and warns in dev_diagnostic.
        violations = (
            ({"arm_a_search_denials": 2}, "Arm A search denial"),
            ({"arm_b_search_denials": 1}, "Arm B search denial"),
            ({"snapshot_mutated": True}, "snapshot mutation"),
            ({"unexpected_mcp_calls": 3}, "unexpected MCP tool call"),
            ({"unexpected_hooks": 1}, "unexpected hook execution"),
        )
        for patch, needle in violations:
            bad = json.loads(json.dumps(clean_pf))
            bad["preflight"].update(patch)
            sc_bad = self.bench.score_ab(bad, min_replicates=6)
            self.assertNotEqual("supported", sc_bad["verdict"])
            self.assertFalse(sc_bad["preflight"]["passed"])
            self.assertTrue(any(needle in f for f in sc_bad["release_gate_failures"]))
            self.assertEqual("continue", self.bench.sequential_check(bad, split="all")["recommended_action"])

            dev_bad = json.loads(json.dumps(bad))
            dev_bad["suite_role"] = "dev_diagnostic"
            sc_dev = self.bench.score_ab(dev_bad, min_replicates=6)
            self.assertTrue(any(needle in w for w in sc_dev["presumption_warnings"]))

        # Tool asymmetry warns without blocking release_gate and escapes HTML in report rendering.
        asym = json.loads(json.dumps(clean_pf))
        asym["preflight"]["tool_asymmetry"] = "native search absent <shell-only>"
        sc_asym = self.bench.score_ab(asym, min_replicates=6)
        self.assertEqual("supported", sc_asym["verdict"])
        self.assertTrue(any("tool asymmetry" in w for w in sc_asym["presumption_warnings"]))

        rep_spec = importlib.util.spec_from_file_location("eval_report", SCRIPT_PATH.parent / "eval_report.py")
        eval_report = importlib.util.module_from_spec(rep_spec)
        rep_spec.loader.exec_module(eval_report)
        html = eval_report.render_html_report(sc_asym, fisher_dist=self.bench.fisher_exact_distribution(5, 35, 36, 4))
        self.assertIn("Clean-Room Preflight", html)
        self.assertIn("native search absent &lt;shell-only&gt;", html)

        # Invalid schemas raise ValueError (including empty/partial preflight dicts).
        for bad_pf in (
            "not-an-object",
            {},
            {
                "arm_a_search_denials": 0,
                "arm_b_search_denials": 0,
                "unexpected_mcp_calls": 0,
                "unexpected_hooks": 0,
            },
            {
                "arm_a_search_denials": 0,
                "arm_b_search_denials": 0,
                "snapshot_mutated": False,
                "unexpected_mcp_calls": 0,
            },
            {
                "arm_b_search_denials": 0,
                "snapshot_mutated": False,
                "unexpected_mcp_calls": 0,
                "unexpected_hooks": 0,
            },
            {"unknown_field": 1},
            {"arm_a_search_denials": -1, "arm_b_search_denials": 0, "snapshot_mutated": False, "unexpected_mcp_calls": 0, "unexpected_hooks": 0},
            {"arm_a_search_denials": 0, "arm_b_search_denials": True, "snapshot_mutated": False, "unexpected_mcp_calls": 0, "unexpected_hooks": 0},
            {"arm_a_search_denials": 0, "arm_b_search_denials": 0, "snapshot_mutated": "yes", "unexpected_mcp_calls": 0, "unexpected_hooks": 0},
            {"arm_a_search_denials": 0, "arm_b_search_denials": 0, "snapshot_mutated": False, "unexpected_mcp_calls": 1.5, "unexpected_hooks": 0},
            {"arm_a_search_denials": 0, "arm_b_search_denials": 0, "snapshot_mutated": False, "unexpected_mcp_calls": 0, "unexpected_hooks": 0, "harness": "bad\nline"},
            {"arm_a_search_denials": 0, "arm_b_search_denials": 0, "snapshot_mutated": False, "unexpected_mcp_calls": 0, "unexpected_hooks": 0, "tool_asymmetry": 42},
        ):
            invalid = json.loads(json.dumps(base_payload))
            invalid["preflight"] = bad_pf
            with self.assertRaises(ValueError):
                self.bench.score_ab(invalid, min_replicates=6)


if __name__ == "__main__":
    unittest.main()
