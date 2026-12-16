"""Differential oracle tests comparing stdlib eval_bench math against SciPy/NumPy."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent
SCRIPT_PATH = PLUGIN_ROOT / "skills" / "building-evals" / "scripts" / "eval_bench.py"

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from eval_optional import requires  # noqa: E402


def _load_bench():
    spec = importlib.util.spec_from_file_location("eval_bench", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EvalBenchScipyOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bench = _load_bench()

    @requires("scipy")
    def test_student_t_two_sided_p_matches_scipy(self):
        from scipy import stats

        for df in (1, 2, 3, 5, 11, 30, 100):
            for t_stat in (0.0, 1e-6, 0.25, 1.0, 2.345, 5.5, 25.0, -3.75, 1e6):
                with self.subTest(df=df, t_stat=t_stat):
                    got = self.bench._student_t_two_sided_p(t_stat, df)
                    expected = 2.0 * float(stats.t.sf(abs(t_stat), df))
                    self.assertAlmostEqual(expected, got, delta=1e-10)

    @requires("scipy")
    def test_student_t_quantile_matches_scipy(self):
        from scipy import stats

        for df in (1, 2, 3, 5, 11, 30, 100):
            for q in (0.01, 0.025, 0.1, 0.5, 0.85, 0.95, 0.975, 0.995):
                with self.subTest(df=df, q=q):
                    got = self.bench._student_t_quantile(q, df)
                    expected = float(stats.t.ppf(q, df))
                    self.assertAlmostEqual(expected, got, delta=1e-9)

    @requires("scipy")
    def test_fisher_exact_two_sided_matches_scipy(self):
        from scipy import stats

        tables = (
            (1, 9, 11, 3),
            (0, 10, 8, 2),
            (15, 5, 5, 15),
            (120, 80, 95, 105),
        )
        for a, b, c, d in tables:
            with self.subTest(table=(a, b, c, d)):
                got = self.bench.fisher_exact_two_sided(a, b, c, d)
                expected = float(stats.fisher_exact([[a, b], [c, d]], alternative="two-sided").pvalue)
                self.assertAlmostEqual(expected, got, delta=1e-5)

    @requires("numpy")
    @requires("scipy")
    def test_cluster_robust_paired_inference_matches_scipy_ttest_and_t_ci(self):
        import numpy as np
        from scipy import stats

        deltas = [0.12, 0.35, -0.05, 0.40, 0.28, 0.19, 0.52, 0.22]
        res = self.bench.cluster_robust_paired_inference(
            deltas,
            pooled_hits_a=250,
            pooled_trials_a=1000,
            pooled_hits_b=500,
            pooled_trials_b=1000,
            alpha=0.05,
        )
        self.assertEqual("ok", res["status"])
        arr = np.asarray(deltas, dtype=float)
        tt = stats.ttest_1samp(arr, 0.0)
        lo, hi = stats.t.interval(0.95, df=len(arr) - 1, loc=float(np.mean(arr)), scale=float(stats.sem(arr)))
        self.assertAlmostEqual(float(tt.statistic), res["t_stat"], delta=1e-3)
        self.assertAlmostEqual(float(tt.pvalue), res["p_two_sided"], delta=1e-5)
        self.assertAlmostEqual(max(-1.0, float(lo)), res["t_ci_lower"], delta=1e-3)
        self.assertAlmostEqual(min(1.0, float(hi)), res["t_ci_upper"], delta=1e-3)

    @requires("numpy")
    def test_compute_paired_delta_icc_matches_numpy_bessel_anova(self):
        import numpy as np

        cases_trials = [
            ("c1", [1, 0, 1, 0, 1, 1], [1, 1, 1, 1, 1, 1]),
            ("c2", [0, 0, 0, 0, 1, 0], [0, 0, 1, 0, 1, 0]),
            ("c3", [1, 1, 1, 0, 0, 0, 1, 0], [1, 1, 1, 1, 1, 1, 1, 1]),
            ("c4", [1, 1, 0, 0, 0, 0], [1, 1, 1, 0, 0, 1]),
            ("c5", [0, 0, 0, 1, 0, 0], [1, 1, 1, 1, 0, 1]),
            ("c6", [1, 0, 1, 1, 1, 1], [1, 1, 1, 1, 0, 1]),
        ]
        defects = []
        case_means = []
        sampling_vars = []
        within_vars = []
        for cid, a_vec, b_vec in cases_trials:
            xa = np.asarray(a_vec, dtype=float)
            xb = np.asarray(b_vec, dtype=float)
            defects.append({
                "case": cid,
                "defect": "d1",
                "split": "dev",
                "arm_a_hits": int(xa.sum()),
                "arm_a_trials": len(xa),
                "arm_b_hits": int(xb.sum()),
                "arm_b_trials": len(xb),
            })
            va = float(np.var(xa, ddof=1))
            vb = float(np.var(xb, ddof=1))
            case_means.append(float(np.mean(xb) - np.mean(xa)))
            sampling_vars.append(va / len(xa) + vb / len(xb))
            within_vars.append(va + vb)

        s_between = float(np.var(np.asarray(case_means, dtype=float), ddof=1))
        tau_sq = max(0.0, s_between - float(np.mean(sampling_vars)))
        sig_w = float(np.mean(within_vars))
        icc_ref = 0.0 if (tau_sq + sig_w) <= 0.0 else tau_sq / (tau_sq + sig_w)

        got = self.bench.compute_paired_delta_icc({"defects": defects})
        self.assertEqual("ok", got["status"])
        self.assertAlmostEqual(icc_ref, got["icc"], delta=1e-4)
        self.assertAlmostEqual(tau_sq, got["between_case_var"], delta=1e-6)
        self.assertAlmostEqual(sig_w, got["within_case_replicate_var"], delta=1e-6)

    @requires("scipy")
    def test_benjamini_hochberg_matches_scipy(self):
        from scipy import stats

        p_map = {"recall": 0.003, "clean_specificity": 0.041, "fp": 0.022, "cost": 0.31, "extra": 0.011}
        got = self.bench.benjamini_hochberg(p_map, alpha=0.05)
        keys = list(p_map)
        expected = stats.false_discovery_control([p_map[k] for k in keys], method="bh")
        for k, exp_p in zip(keys, expected):
            self.assertAlmostEqual(float(exp_p), got["adjusted_p"][k], delta=1e-6)

    @requires("numpy")
    @requires("scipy")
    def test_calibrate_grader_ppi_pp_matches_numpy_scipy(self):
        import numpy as np
        from scipy import stats

        cal = [
            {"human": 1, "grader": 0.92},
            {"human": 1, "grader": 0.81},
            {"human": 0, "grader": 0.14},
            {"human": 1, "grader": 0.65},
            {"human": 0, "grader": 0.09},
            {"human": 0, "grader": 0.44},
            {"human": 1, "grader": 0.88},
            {"human": 0, "grader": 0.21},
            {"human": 1, "grader": 0.73},
            {"human": 0, "grader": 0.18},
        ]
        unlab = [0.85, 0.12, 0.62, 0.91, 0.30, 0.15, 0.77, 0.54, 0.08, 0.69, 0.88, 0.41, 0.23, 0.79, 0.34]
        got = self.bench.calibrate_grader({"calibration": cal, "unlabeled_grader": unlab}, alpha=0.05)["ppi_pp"]

        y = np.asarray([r["human"] for r in cal], dtype=float)
        f = np.asarray([r["grader"] for r in cal], dtype=float)
        u = np.asarray(unlab, dtype=float)
        cov_mat = np.cov(y, f, ddof=1)
        cov_yf = float(cov_mat[0, 1])
        var_f_cal = float(cov_mat[1, 1])
        var_f_u = float(np.var(u, ddof=1))
        lam = cov_yf / (var_f_cal + (len(y) / len(u)) * var_f_u)
        est = float(np.mean(y) + lam * (np.mean(u) - np.mean(f)))
        var_rect = float(np.var(y - lam * f, ddof=1))
        se = float(np.sqrt(var_rect / len(y) + (lam ** 2) * var_f_u / len(u)))
        t_crit = float(stats.t.ppf(0.975, len(y) - 1))

        self.assertEqual("ok", got["status"])
        self.assertAlmostEqual(lam, got["lambda_ppi"], delta=1e-6)
        self.assertAlmostEqual(est, got["estimate"], delta=1e-4)
        self.assertAlmostEqual(se, got["se"], delta=1e-6)
        self.assertAlmostEqual(max(0.0, est - t_crit * se), got["ci_lower"], delta=1e-4)
        self.assertAlmostEqual(min(1.0, est + t_crit * se), got["ci_upper"], delta=1e-4)

    @requires("scipy")
    def test_poisson_rate_ci_matches_scipy_chi2(self):
        from scipy import stats

        for alpha in (0.05, 0.01):
            for k in (0, 1, 2, 5, 25, 250, 2500):
                for n in (1, 36, 162, 1000):
                    with self.subTest(alpha=alpha, k=k, n=n):
                        exp_two_lo = 0.0 if k == 0 else float(stats.chi2.ppf(alpha / 2.0, 2 * k)) / 2.0
                        exp_two_hi = float(stats.chi2.ppf(1.0 - alpha / 2.0, 2 * (k + 1))) / 2.0
                        exp_one_lo = 0.0 if k == 0 else float(stats.chi2.ppf(alpha, 2 * k)) / 2.0
                        exp_one_hi = float(stats.chi2.ppf(1.0 - alpha, 2 * (k + 1))) / 2.0

                        self.assertAlmostEqual(exp_two_lo, self.bench._poisson_mean_lower(k, alpha / 2.0), delta=1e-9)
                        self.assertAlmostEqual(exp_two_hi, self.bench._poisson_mean_upper(k, alpha / 2.0), delta=1e-9)
                        self.assertAlmostEqual(exp_one_lo, self.bench._poisson_mean_lower(k, alpha), delta=1e-9)
                        self.assertAlmostEqual(exp_one_hi, self.bench._poisson_mean_upper(k, alpha), delta=1e-9)

                        got = self.bench.poisson_rate_ci(k, n, alpha=alpha)
                        self.assertEqual("garwood_exact_poisson", got["method"])
                        self.assertAlmostEqual(exp_two_lo / n, got["ci_lower"], delta=1e-6)
                        self.assertAlmostEqual(exp_two_hi / n, got["ci_upper"], delta=1e-6)
                        self.assertAlmostEqual(exp_one_lo / n, got["one_sided_lower"], delta=1e-6)
                        self.assertAlmostEqual(exp_one_hi / n, got["one_sided_upper"], delta=1e-6)


if __name__ == "__main__":
    unittest.main()
