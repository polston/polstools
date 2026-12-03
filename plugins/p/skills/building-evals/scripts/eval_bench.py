#!/usr/bin/env python3
"""Deterministic git-history miner, sanity gate, power planner, and statistical A/B scorer.

Stdlib-only Python 3. Follows the polstools exit-code convention:
  0 = ran clean and all gates passed / verdict supported
  1 = ran clean and flagged a gate failure, ceiling saturation, or inconclusive/underpowered verdict
  2 = invalid input or unable to run
"""
from __future__ import annotations

import argparse
from collections import Counter
from fractions import Fraction
import itertools
import json
import math
from pathlib import Path
import random
import re
from statistics import NormalDist
import subprocess
import sys

FIX_RE = re.compile(r"^fix(?:\([^)]*\))?:", re.I)
FEAT_RE = re.compile(r"^feat(?:\([^)]*\))?:", re.I)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CODE_EXTS = frozenset({".py", ".sh", ".ps1", ".js", ".ts", ".tsx", ".go", ".rs", ".json"})

DEFAULT_MIN_REPLICATES = 6
DEFAULT_CEILING_MAX_WEAK_RECALL = 0.85


def _git(*args: str, cwd: Path) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _is_test_file(path: str) -> bool:
    norm = path.replace("\\", "/")
    name = Path(norm).name
    stem = Path(norm).stem
    lower = name.lower()
    return (
        "/tests/" in f"/{norm}"
        or "/__tests__/" in f"/{norm}"
        or lower.startswith("test_")
        or stem.lower().endswith("_test")
        or ".test." in lower
        or ".spec." in lower
    )


def _is_code_file(path: str) -> bool:
    norm = path.replace("\\", "/")
    p = Path(norm)
    if _is_test_file(norm) or norm.startswith("docs/") or norm == "CHANGELOG.md":
        return False
    return p.suffix in CODE_EXTS or (p.parent.name == "bin" and p.suffix == "")


def _parse_diff_path(raw: str, prefix: str) -> str | None:
    cleaned = raw.rstrip("\r\n")
    if cleaned == "/dev/null":
        return None
    if cleaned.startswith(prefix):
        return cleaned[len(prefix):]
    return cleaned


def mine_history(repo: Path, *, ref: str = "HEAD", limit: int = 120) -> dict:
    """Mine real (intro_commit -> later_fix_commit) pairs and untouched feat candidates."""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
        raise ValueError("ref must be a non-empty git revision not starting with '-'")
    if not repo.exists():
        raise ValueError(f"not a git repository: {repo}")
    try:
        top = _git("rev-parse", "--show-toplevel", cwd=repo).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"not a git repository: {repo}") from exc
    if not top:
        raise ValueError(f"not a git repository: {repo}")
    repo_root = Path(top)

    raw = _git(
        "log", "--first-parent", "--no-merges", "-n", str(limit),
        "--format=%h\t%H\t%s", ref, cwd=repo_root,
    )
    commits = []
    subjects: dict[str, str] = {}
    shorts: dict[str, str] = {}
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        short, full, subj = line.split("\t", 2)
        if subj.startswith("chore(release):"):
            continue
        commits.append((short, full, subj))
        subjects[full] = subj
        shorts[full] = short

    pairs = []
    fixed_intros: set[str] = set()
    for short, full, subj in commits:
        if not FIX_RE.match(subj):
            continue
        diff = _git(
            "show", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
            "--unified=0", "--format=", full, cwd=repo_root,
        )
        in_header = False
        old_path: str | None = None
        new_path: str | None = None
        code_files: set[str] = set()
        test_files: set[str] = set()
        ranges: list[tuple[str, int, int]] = []
        for line in diff.splitlines():
            if line.startswith("diff --git "):
                in_header = True
                old_path = None
                new_path = None
                continue
            if in_header:
                if line.startswith("--- "):
                    old_path = _parse_diff_path(line[4:], "a/")
                    continue
                if line.startswith("+++ "):
                    new_path = _parse_diff_path(line[4:], "b/")
                    target_path = new_path or old_path
                    if target_path:
                        if _is_code_file(target_path):
                            code_files.add(target_path)
                        elif _is_test_file(target_path):
                            test_files.add(target_path)
                    in_header = False
                    continue
            if line.startswith("@@ "):
                in_header = False
                if old_path and _is_code_file(old_path):
                    match = HUNK_RE.match(line)
                    if match:
                        old_start = int(match.group(1))
                        old_count = int(match.group(2)) if match.group(2) is not None else 1
                        if old_count > 0:
                            ranges.append((old_path, old_start, old_start + old_count - 1))
                        elif old_start > 0:
                            ranges.append((old_path, old_start, old_start))
        if not code_files or not ranges:
            continue
        blamed: Counter[str] = Counter()
        parent = f"{full}~1"
        for filepath, start, end in ranges:
            try:
                out = _git("blame", "--porcelain", "-L", f"{start},{end}", parent, "--", filepath, cwd=repo_root)
            except subprocess.CalledProcessError:
                continue
            for bline in out.splitlines():
                if bline.startswith("\t"):
                    continue
                parts = bline.split()
                if (
                    len(parts) >= 3
                    and len(parts[0]) == 40
                    and all(c in "0123456789abcdef" for c in parts[0])
                    and parts[1].isdigit()
                    and parts[2].isdigit()
                ):
                    blamed[parts[0]] += 1
        if not blamed:
            continue
        intro_full, blamed_lines = blamed.most_common(1)[0]
        if intro_full == full:
            continue
        fixed_intros.add(intro_full)
        intro_subj = subjects.get(intro_full, "")
        if not intro_subj:
            try:
                intro_subj = _git("show", "-s", "--format=%s", intro_full, cwd=repo_root).strip()
            except subprocess.CalledProcessError:
                intro_subj = ""
        intro_short = shorts.get(intro_full, intro_full[:len(short)])
        pairs.append({
            "intro_sha": intro_short,
            "intro_subject": intro_subj,
            "fix_sha": short,
            "fix_subject": subj,
            "blamed_lines": blamed_lines,
            "code_files": sorted(code_files),
            "test_files": sorted(test_files),
            "has_regression_test": bool(test_files),
        })

    clean_candidates = []
    for short, full, subj in commits:
        if FIX_RE.match(subj) or full in fixed_intros or not FEAT_RE.match(subj):
            continue
        files = _git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", full, cwd=repo_root).splitlines()
        code_f = [f for f in files if _is_code_file(f)]
        test_f = [f for f in files if _is_test_file(f)]
        if code_f and test_f:
            clean_candidates.append({
                "sha": short,
                "subject": subj,
                "code_files": sorted(code_f),
                "test_files": sorted(test_f),
                "audit_warning": "Untouched in git history does not guarantee zero latent bugs; audit before using as a clean negative.",
            })

    return {
        "schema_version": 1,
        "scanned_commits": len(commits),
        "pairs": pairs,
        "clean_candidates": clean_candidates,
    }


def _score_suite_predictions(cases: list[dict], predictions: dict[str, dict]) -> dict:
    total_true = total_confirmed = total_fp = 0
    clean_total = clean_ok = 0
    for case in cases:
        cid = case["id"]
        pred = predictions[cid]
        oracle_keys = set(case.get("oracle_defects") or ())
        matched = set(pred.get("matched_defects") or ()) & oracle_keys
        fp = int(pred.get("false_positives", 0))
        total_true += len(oracle_keys)
        total_confirmed += len(matched)
        total_fp += fp
        if case["expected_verdict"] == "good":
            clean_total += 1
            if pred.get("verdict") == "good" and fp == 0:
                clean_ok += 1
    precision = total_confirmed / (total_confirmed + total_fp) if (total_confirmed + total_fp) else 1.0
    recall = total_confirmed / total_true if total_true else 1.0
    clean_spec = clean_ok / clean_total if clean_total else 1.0
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "clean_specificity": round(clean_spec, 4),
    }


def _require_unit_closed_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0.0 <= value <= 1.0)
    ):
        raise ValueError(f"{label} must be between 0.0 and 1.0")
    return float(value)


def run_sanity_gate(
    suite: dict,
    *,
    min_clean: int = 2,
    min_heldout: int = 2,
    weak_recall: float | None = None,
    max_weak_recall: float = DEFAULT_CEILING_MAX_WEAK_RECALL,
) -> dict:
    """Validate suite balance, splits, dummy discrimination, and ceiling saturation."""
    if not isinstance(suite, dict):
        raise ValueError("suite must be a JSON object")
    _require_nonneg_int(min_clean, "min_clean")
    _require_nonneg_int(min_heldout, "min_heldout")
    if (
        isinstance(max_weak_recall, bool)
        or not isinstance(max_weak_recall, (int, float))
        or not math.isfinite(max_weak_recall)
        or not (0.0 < max_weak_recall <= 1.0)
    ):
        raise ValueError("max_weak_recall must be in (0.0, 1.0]")
    max_weak_recall = float(max_weak_recall)

    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("suite.cases must be a non-empty list")

    ids = set()
    pos_count = clean_count = dev_count = heldout_count = heldout_pos_count = 0
    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"case {idx} must be an object")
        cid = case.get("id")
        if not isinstance(cid, str) or not cid.strip() or cid in ids:
            raise ValueError(f"case {idx} has missing or duplicate id")
        ids.add(cid)
        split = case.get("split")
        if split not in ("dev", "heldout"):
            raise ValueError(f"case {cid} split must be 'dev' or 'heldout'")
        if split == "dev":
            dev_count += 1
        else:
            heldout_count += 1
        verdict = case.get("expected_verdict")
        if verdict not in ("good", "has-issues"):
            raise ValueError(f"case {cid} expected_verdict must be 'good' or 'has-issues'")
        defects = case.get("oracle_defects")
        if not isinstance(defects, list) or not all(isinstance(d, str) and d.strip() for d in defects):
            raise ValueError(f"case {cid} oracle_defects must be a list of non-empty strings")
        if verdict == "good":
            if defects:
                raise ValueError(f"clean case {cid} cannot declare non-empty oracle_defects")
            clean_count += 1
        else:
            if not defects:
                raise ValueError(f"positive case {cid} must declare at least one oracle defect")
            pos_count += 1
            if split == "heldout":
                heldout_pos_count += 1

    always_good = {
        c["id"]: {"verdict": "good", "matched_defects": [], "false_positives": 0}
        for c in cases
    }
    always_complain = {
        c["id"]: {
            "verdict": "has-issues",
            "matched_defects": list(c["oracle_defects"]),
            "false_positives": max(2, len(c["oracle_defects"]) + 1),
        }
        for c in cases
    }
    gold = {
        c["id"]: {"verdict": c["expected_verdict"], "matched_defects": list(c["oracle_defects"]), "false_positives": 0}
        for c in cases
    }
    s_good = _score_suite_predictions(cases, always_good)
    s_bad = _score_suite_predictions(cases, always_complain)
    s_gold = _score_suite_predictions(cases, gold)

    checks = {
        "has_positives": pos_count > 0,
        "has_min_clean_negatives": clean_count >= min_clean,
        "has_dev_split": dev_count > 0,
        "has_min_heldout_split": heldout_count >= min_heldout,
        "has_heldout_positives": heldout_pos_count > 0,
        "always_good_fails_recall": s_good["recall"] == 0.0,
        "always_complain_fails_clean_specificity": s_bad["clean_specificity"] == 0.0 and s_bad["precision"] < 0.75,
        "gold_reaches_ceiling": s_gold["recall"] == 1.0 and s_gold["precision"] == 1.0 and s_gold["clean_specificity"] == 1.0,
    }
    if weak_recall is not None:
        weak_recall = _require_unit_closed_float(weak_recall, "weak_recall")
        checks["not_ceiling_saturated"] = weak_recall < max_weak_recall

    return {
        "schema_version": 1,
        "passed": all(checks.values()),
        "checks": checks,
        "counts": {
            "cases": len(cases),
            "positive": pos_count,
            "clean_negative": clean_count,
            "dev": dev_count,
            "heldout": heldout_count,
            "oracle_defects": sum(len(c["oracle_defects"]) for c in cases),
        },
        "baselines": {
            "always_good": s_good,
            "always_complain": s_bad,
            "gold": s_gold,
            **({"weak_recall": weak_recall, "max_weak_recall": max_weak_recall} if weak_recall is not None else {}),
        },
    }


def _require_open_unit_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0.0 < value < 1.0)
    ):
        raise ValueError(f"{label} must be strictly between 0 and 1")
    return float(value)


def _require_nonneg_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative int")
    return value


def plan_replicates(
    *,
    cases: int,
    baseline_rate: float,
    target_lift: float,
    min_replicates: int = DEFAULT_MIN_REPLICATES,
    alpha: float = 0.05,
    power: float = 0.80,
    icc: float = 0.0,
) -> dict:
    """Estimate independent agent replicates per arm per case, accounting for optional intra-case correlation (ICC)."""
    if type(cases) is not int or cases < 1:
        raise ValueError("cases must be a positive integer")
    baseline_rate = _require_open_unit_float(baseline_rate, "baseline_rate")
    if isinstance(target_lift, bool) or not isinstance(target_lift, (int, float)) or not math.isfinite(target_lift):
        raise ValueError("target_lift must be a finite non-zero number")
    target_lift = float(target_lift)
    p2 = baseline_rate + target_lift
    if not (0.0 < p2 <= 1.0) or target_lift == 0.0:
        raise ValueError("baseline_rate + target_lift must lie in (0, 1] with non-zero lift")
    if type(min_replicates) is not int or min_replicates < 1:
        raise ValueError("min_replicates must be >= 1")
    alpha = _require_open_unit_float(alpha, "alpha")
    power = _require_open_unit_float(power, "power")
    if power <= alpha / 2.0:
        raise ValueError("power must be strictly greater than alpha / 2")
    if isinstance(icc, bool) or not isinstance(icc, (int, float)) or not math.isfinite(icc) or not (0.0 <= icc < 1.0):
        raise ValueError("icc must be in [0.0, 1.0)")
    icc = float(icc)

    nd = NormalDist()
    z_alpha = nd.inv_cdf(1.0 - alpha / 2.0)
    z_beta = nd.inv_cdf(power)
    p_bar = (baseline_rate + p2) / 2.0
    z_sum = (
        z_alpha * math.sqrt(2.0 * p_bar * (1.0 - p_bar))
        + z_beta * math.sqrt(baseline_rate * (1.0 - baseline_rate) + p2 * (1.0 - p2))
    )
    if z_sum <= 0.0:
        raise ValueError("power is too low relative to alpha for a two-sided power calculation")
    num = z_sum ** 2
    total_obs_per_arm = math.ceil(num / (target_lift ** 2))
    icc_frac = Fraction(str(icc))
    prod_frac = total_obs_per_arm * icc_frac
    min_cases_at_icc = (prod_frac.numerator // prod_frac.denominator) + 1 if icc_frac > 0 else 1

    if icc_frac == 0:
        reachable = True
        reps_for_power: int | None = math.ceil(total_obs_per_arm / cases)
        recommended_replicates = max(min_replicates, reps_for_power)
        icc_warning = None
    elif Fraction(cases) <= prod_frac:
        reachable = False
        reps_for_power = None
        recommended_replicates = min_replicates
        icc_warning = (
            f"At ICC={icc}, {cases} cases cannot reach {int(power * 100)}% power regardless of replicate count "
            f"(design effect asymptote); increase independent cases to at least {min_cases_at_icc}."
        )
    else:
        reachable = True
        exact_reps = (total_obs_per_arm * (1 - icc_frac)) / (Fraction(cases) - prod_frac)
        reps_for_power = math.ceil(exact_reps)
        recommended_replicates = max(min_replicates, reps_for_power)
        icc_warning = None

    deff = 1.0 + (recommended_replicates - 1) * icc
    eff_obs = (cases * recommended_replicates) / deff
    out = {
        "schema_version": 1,
        "cases": cases,
        "baseline_rate": baseline_rate,
        "target_rate": round(p2, 4),
        "target_lift": target_lift,
        "alpha": alpha,
        "power": power,
        "icc": icc,
        "min_replicates_floor": min_replicates,
        "total_observations_per_arm_for_power": total_obs_per_arm,
        "min_cases_required_at_icc": min_cases_at_icc,
        "replicates_reachable_at_icc": reachable,
        "replicates_per_case_for_power": reps_for_power,
        "recommended_replicates_per_arm_per_case": recommended_replicates,
        "design_effect_at_recommended": round(deff, 4),
        "effective_observations_per_arm": round(eff_obs, 2),
        "total_agent_runs_both_arms": recommended_replicates * cases * 2,
    }
    if icc_warning:
        out["icc_warning"] = icc_warning
    return out


def wilson_ci(hits: int, total: int, z: float = 1.959964) -> tuple[float, float]:
    """Wilson score 95% confidence interval for a binomial proportion."""
    _require_nonneg_int(hits, "hits")
    _require_nonneg_int(total, "total")
    if hits > total:
        raise ValueError("hits cannot exceed total")
    if total == 0:
        return (0.0, 1.0)
    p = hits / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return (round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4))


def fisher_exact_distribution(a: int, b: int, c: int, d: int, *, max_bins: int = 41) -> dict:
    """Exact discrete hypergeometric probability support for 2x2 table [[a, b], [c, d]]."""
    for label, val in (("a", a), ("b", b), ("c", c), ("d", d)):
        _require_nonneg_int(val, label)
    row1 = a + b
    row2 = c + d
    col1 = a + c
    total = row1 + row2
    if total == 0:
        return {"observed_x": 0, "p_two_sided": 1.0, "bins": [{"x": 0, "prob": 1.0, "in_tail": True, "is_observed": True}]}
    denom = math.comb(total, col1)
    log_denom = math.log(denom)

    def numer(x: int) -> int:
        return math.comb(row1, x) * math.comb(row2, col1 - x)

    obs_num = numer(a)
    lo = max(0, col1 - row2)
    hi = min(row1, col1)
    tail_num = 0
    all_bins = []
    for x in range(lo, hi + 1):
        nx = numer(x)
        in_tail = nx <= obs_num
        if in_tail:
            tail_num += nx
        prob = math.exp(math.log(nx) - log_denom) if nx > 0 else 0.0
        all_bins.append({"x": x, "prob": round(prob, 6), "in_tail": in_tail, "is_observed": x == a})

    window_clipped = len(all_bins) > max_bins
    if window_clipped:
        # Keep a strictly contiguous window anchored around the null mode (including obs if within span)
        mode_idx = max(range(len(all_bins)), key=lambda i: all_bins[i]["prob"])
        obs_idx = next(i for i, b_item in enumerate(all_bins) if b_item["is_observed"])
        half = max_bins // 2
        if abs(obs_idx - mode_idx) < max_bins:
            center = (mode_idx + obs_idx) // 2
        else:
            center = mode_idx
        start = max(0, min(len(all_bins) - max_bins, center - half))
        display_bins = all_bins[start : start + max_bins]
    else:
        display_bins = all_bins

    p_val = 0.0 if tail_num <= 0 else (1.0 if tail_num >= denom else math.exp(math.log(tail_num) - log_denom))
    return {
        "observed_x": a,
        "expected_x": round((row1 * col1) / total, 2),
        "p_two_sided": round(min(1.0, p_val), 6),
        "support_range": [lo, hi],
        "window_clipped": window_clipped,
        "observed_in_window": any(b_item["is_observed"] for b_item in display_bins),
        "bins": display_bins,
    }


def paired_sign_flip_p(
    diffs: list[float],
    *,
    max_exact_n: int = 16,
    mc_resamples: int = 20000,
    seed: int = 0,
) -> dict:
    """Exact (or seeded Monte Carlo) paired sign-flip permutation test on independent units."""
    if not isinstance(diffs, list):
        raise ValueError("diffs must be a list of numbers")
    cleaned = []
    for val in diffs:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("diffs entries must be finite numbers")
        cleaned.append(float(val))
    n = len(cleaned)
    if n == 0:
        return {"n_units": 0, "mean_diff": None, "p_positive": 1.0, "p_two_sided": 1.0, "method": "exact"}
    obs = sum(cleaned) / n
    if n <= max_exact_n:
        method = "exact"
        ge = two = 0
        total = 1 << n
        for signs in itertools.product((-1.0, 1.0), repeat=n):
            mean_val = sum(s * d for s, d in zip(signs, cleaned)) / n
            if mean_val >= obs - 1e-12:
                ge += 1
            if abs(mean_val) >= abs(obs) - 1e-12:
                two += 1
        p_pos = ge / total
        p_two = two / total
    else:
        method = "monte_carlo"
        rng = random.Random(seed)
        ge = two = 0
        for _ in range(mc_resamples):
            mean_val = sum((1.0 if rng.getrandbits(1) else -1.0) * d for d in cleaned) / n
            if mean_val >= obs - 1e-12:
                ge += 1
            if abs(mean_val) >= abs(obs) - 1e-12:
                two += 1
        p_pos = (ge + 1) / (mc_resamples + 1)
        p_two = (two + 1) / (mc_resamples + 1)
    return {
        "n_units": n,
        "mean_diff": round(obs, 4),
        "p_positive": round(min(1.0, p_pos), 6),
        "p_two_sided": round(min(1.0, p_two), 6),
        "method": method,
    }


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Exact two-sided Fisher test p-value for a 2x2 table [[a, b], [c, d]]."""
    for label, val in (("a", a), ("b", b), ("c", c), ("d", d)):
        _require_nonneg_int(val, label)
    row1 = a + b
    row2 = c + d
    col1 = a + c
    total = row1 + row2
    if total == 0:
        return 1.0
    denom = math.comb(total, col1)

    def numer(x: int) -> int:
        return math.comb(row1, x) * math.comb(row2, col1 - x)

    obs_num = numer(a)
    lo = max(0, col1 - row2)
    hi = min(row1, col1)
    tail_num = sum(n for x in range(lo, hi + 1) if (n := numer(x)) <= obs_num)
    if tail_num <= 0:
        return 0.0
    if tail_num >= denom:
        return 1.0
    p_val = math.exp(math.log(tail_num) - math.log(denom))
    return round(min(1.0, p_val), 6)


def exact_ensemble_probs(
    hits_a: int,
    n_a: int,
    hits_b: int,
    n_b: int,
    *,
    draw: int = 4,
    mode: str = "pure",
) -> dict:
    """Exact hypergeometric catch probabilities for Arm A vs. Arm B (pure) or 50/50 A+B (hybrid)."""
    for label, val in (("hits_a", hits_a), ("n_a", n_a), ("hits_b", hits_b), ("n_b", n_b)):
        _require_nonneg_int(val, label)
    if hits_a > n_a or hits_b > n_b:
        raise ValueError("hits cannot exceed trials in exact_ensemble_probs")
    if mode not in ("pure", "hybrid"):
        raise ValueError("ensemble mode must be 'pure' or 'hybrid'")
    if type(draw) is not int or draw < 1:
        raise ValueError("ensemble draw must be a positive integer")
    if mode == "hybrid":
        if draw < 2 or draw % 2 != 0:
            raise ValueError("hybrid ensemble draw must be an even integer >= 2")
        half = draw // 2
        if n_a < draw or n_b < half:
            raise ValueError(
                f"insufficient trials for hybrid ensemble draw={draw}: arm_a={n_a} (need >= {draw}), arm_b={n_b} (need >= {half})"
            )
    else:
        if n_a < draw or n_b < draw:
            raise ValueError(
                f"insufficient trials for pure ensemble draw={draw}: arm_a={n_a}, arm_b={n_b} (need >= {draw})"
            )

    def _ratio(num: int, denom: int) -> float:
        if denom <= 0 or num <= 0:
            return 0.0
        if num >= denom:
            return 1.0
        return math.exp(math.log(num) - math.log(denom))

    def p_one(hits: int, total: int, k_draw: int, min_hits: int) -> float:
        denom = math.comb(total, k_draw)
        num = sum(
            math.comb(hits, i) * math.comb(total - hits, k_draw - i)
            for i in range(min_hits, min(hits, k_draw) + 1)
            if 0 <= k_draw - i <= total - hits
        )
        return _ratio(num, denom)

    def p_two(h1: int, n1: int, d1: int, h2: int, n2: int, d2: int, min_hits: int) -> float:
        denom = math.comb(n1, d1) * math.comb(n2, d2)
        num = 0
        for i in range(0, min(h1, d1) + 1):
            if not (0 <= d1 - i <= n1 - h1):
                continue
            w1 = math.comb(h1, i) * math.comb(n1 - h1, d1 - i)
            for j in range(0, min(h2, d2) + 1):
                if i + j < min_hits or not (0 <= d2 - j <= n2 - h2):
                    continue
                num += w1 * math.comb(h2, j) * math.comb(n2 - h2, d2 - j)
        return _ratio(num, denom)

    if mode == "hybrid":
        half = draw // 2
        return {
            "arm_a_p_any": round(p_one(hits_a, n_a, draw, 1), 4),
            "arm_a_p_2plus": round(p_one(hits_a, n_a, draw, 2), 4),
            "hybrid_ab_p_any": round(p_two(hits_a, n_a, half, hits_b, n_b, half, 1), 4),
            "hybrid_ab_p_2plus": round(p_two(hits_a, n_a, half, hits_b, n_b, half, 2), 4),
        }
    return {
        "arm_a_p_any": round(p_one(hits_a, n_a, draw, 1), 4),
        "arm_a_p_2plus": round(p_one(hits_a, n_a, draw, 2), 4),
        "arm_b_p_any": round(p_one(hits_b, n_b, draw, 1), 4),
        "arm_b_p_2plus": round(p_one(hits_b, n_b, draw, 2), 4),
    }


def score_ab(
    results: dict,
    *,
    min_replicates: int = DEFAULT_MIN_REPLICATES,
    ensemble_draw: int | None = None,
    ensemble_mode: str = "pure",
) -> dict:
    """Score multi-replicate A vs. B results with exact statistics and power enforcement."""
    if not isinstance(results, dict):
        raise ValueError("results must be a JSON object")
    if type(min_replicates) is not int or min_replicates < 1:
        raise ValueError("min_replicates must be >= 1")
    defects = results.get("defects")
    if not isinstance(defects, list) or not defects:
        raise ValueError("results.defects must be a non-empty list")

    guardrails_raw = results.get("guardrails")
    if guardrails_raw is None:
        guardrails: dict = {}
    elif isinstance(guardrails_raw, dict):
        guardrails = guardrails_raw
    else:
        raise ValueError("results.guardrails must be an object")

    per_defect = []
    min_n_a = min_n_b = None
    seen_case_splits: dict[str, str] = {}
    seen_pairs: set[tuple[str, str]] = set()
    case_runs_a: dict[str, int] = {}
    case_runs_b: dict[str, int] = {}
    case_fps: dict[str, tuple[str, int, int]] = {}
    has_ctx_flag = False
    for idx, row in enumerate(defects):
        if not isinstance(row, dict):
            raise ValueError(f"defect row {idx} must be an object")
        cid = row.get("case")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"defect row {idx} must provide a non-empty string 'case'")
        cid = cid.strip()
        dk = row.get("defect")
        if not isinstance(dk, str) or not dk.strip():
            raise ValueError(f"defect row {idx} must provide a non-empty string 'defect'")
        dk = dk.strip()
        split = row.get("split")
        if split not in ("dev", "heldout"):
            raise ValueError(f"defect {cid}/{dk} split must be 'dev' or 'heldout'")
        if cid in seen_case_splits and seen_case_splits[cid] != split:
            raise ValueError(f"case {cid!r} appears in both '{seen_case_splits[cid]}' and '{split}' splits")
        seen_case_splits[cid] = split
        if (cid, dk) in seen_pairs:
            raise ValueError(f"duplicate (case, defect) row: ({cid!r}, {dk!r})")
        seen_pairs.add((cid, dk))
        h_a, n_a = row.get("arm_a_hits"), row.get("arm_a_trials")
        h_b, n_b = row.get("arm_b_hits"), row.get("arm_b_trials")
        for label, val in (("arm_a_hits", h_a), ("arm_a_trials", n_a), ("arm_b_hits", h_b), ("arm_b_trials", n_b)):
            _require_nonneg_int(val, f"defect {cid}/{dk} {label}")
        if n_a == 0 or n_b == 0 or h_a > n_a or h_b > n_b:
            raise ValueError(f"defect {cid}/{dk} has invalid hits/trials counts")
        min_n_a = n_a if min_n_a is None else min(min_n_a, n_a)
        min_n_b = n_b if min_n_b is None else min(min_n_b, n_b)
        case_runs_a[cid] = max(case_runs_a.get(cid, 0), n_a)
        case_runs_b[cid] = max(case_runs_b.get(cid, 0), n_b)

        ctx_ok = row.get("context_sufficient")
        if ctx_ok is not None:
            if type(ctx_ok) is not bool:
                raise ValueError(f"defect {cid}/{dk} context_sufficient must be a boolean")
            has_ctx_flag = True
        lang = row.get("lang")
        if lang is not None:
            if not isinstance(lang, str) or not lang.strip():
                raise ValueError(f"defect {cid}/{dk} lang must be a non-empty string")
            lang = lang.strip()
        category = row.get("category")
        if category is not None:
            if not isinstance(category, str) or not category.strip():
                raise ValueError(f"defect {cid}/{dk} category must be a non-empty string")
            category = category.strip()
        row_fp_a = row.get("arm_a_fp")
        row_fp_b = row.get("arm_b_fp")
        if (row_fp_a is None) != (row_fp_b is None):
            raise ValueError(f"defect {cid}/{dk} must provide both arm_a_fp and arm_b_fp together")
        if row_fp_a is not None:
            _require_nonneg_int(row_fp_a, f"defect {cid}/{dk} arm_a_fp")
            _require_nonneg_int(row_fp_b, f"defect {cid}/{dk} arm_b_fp")
            if cid in case_fps and (case_fps[cid][1], case_fps[cid][2]) != (row_fp_a, row_fp_b):
                raise ValueError(f"case {cid!r} has conflicting per-case arm_a_fp/arm_b_fp counts across defects")
            case_fps[cid] = (split, row_fp_a, row_fp_b)

        rate_a = h_a / n_a
        rate_b = h_b / n_b
        p_val = fisher_exact_two_sided(h_a, n_a - h_a, h_b, n_b - h_b)
        direction = "improved" if rate_b > rate_a else ("regressed" if rate_b < rate_a else "tied")
        entry = {
            "case": cid,
            "defect": dk,
            "split": split,
            "arm_a": f"{h_a}/{n_a}",
            "arm_b": f"{h_b}/{n_b}",
            "arm_a_rate": round(rate_a, 4),
            "arm_b_rate": round(rate_b, 4),
            "delta": round(rate_b - rate_a, 4),
            "fisher_p": p_val,
            "direction": direction,
        }
        if ctx_ok is not None:
            entry["context_sufficient"] = ctx_ok
        if lang is not None:
            entry["lang"] = lang
        if category is not None:
            entry["category"] = category
        if row_fp_a is not None:
            entry["arm_a_fp"] = row_fp_a
            entry["arm_b_fp"] = row_fp_b
        if ensemble_draw is not None:
            entry.update(
                exact_ensemble_probs(h_a, n_a, h_b, n_b, draw=ensemble_draw, mode=ensemble_mode)
            )
        per_defect.append(entry)

    def summarize(rows: list[dict]) -> dict:
        if not rows:
            return {"n_defects": 0, "n_cases": 0}
        tot_ha = sum(int(r["arm_a"].split("/")[0]) for r in rows)
        tot_na = sum(int(r["arm_a"].split("/")[1]) for r in rows)
        tot_hb = sum(int(r["arm_b"].split("/")[0]) for r in rows)
        tot_nb = sum(int(r["arm_b"].split("/")[1]) for r in rows)
        rate_a = tot_ha / tot_na
        rate_b = tot_hb / tot_nb

        # Case-level paired aggregation (independent sampling unit = case, immune to replicate ICC)
        by_case: dict[str, list[float]] = {}
        for r in rows:
            by_case.setdefault(r["case"], []).append(r["arm_b_rate"] - r["arm_a_rate"])
        per_case_deltas = [
            {"case": cid, "mean_delta": round(sum(ds) / len(ds), 4)}
            for cid, ds in by_case.items()
        ]
        case_sign_flip = paired_sign_flip_p([item["mean_delta"] for item in per_case_deltas])

        out = {
            "n_defects": len(rows),
            "n_cases": len(by_case),
            "arm_a_pooled": f"{tot_ha}/{tot_na}",
            "arm_b_pooled": f"{tot_hb}/{tot_nb}",
            "arm_a_rate": round(rate_a, 4),
            "arm_b_rate": round(rate_b, 4),
            "arm_a_wilson_95ci": list(wilson_ci(tot_ha, tot_na)),
            "arm_b_wilson_95ci": list(wilson_ci(tot_hb, tot_nb)),
            "delta": round(rate_b - rate_a, 4),
            "pooled_fisher_p": fisher_exact_two_sided(tot_ha, tot_na - tot_ha, tot_hb, tot_nb - tot_hb),
            "case_level_sign_flip": case_sign_flip,
            "per_case_deltas": per_case_deltas,
            "improved": sum(1 for r in rows if r["direction"] == "improved"),
            "regressed": sum(1 for r in rows if r["direction"] == "regressed"),
            "tied": sum(1 for r in rows if r["direction"] == "tied"),
        }
        if ensemble_draw is not None:
            out["expected_ensemble_a_any"] = round(sum(r["arm_a_p_any"] for r in rows) / len(rows), 4)
            out["expected_ensemble_a_2plus"] = round(sum(r["arm_a_p_2plus"] for r in rows) / len(rows), 4)
            if ensemble_mode == "hybrid":
                out["expected_ensemble_hybrid_ab_any"] = round(sum(r["hybrid_ab_p_any"] for r in rows) / len(rows), 4)
                out["expected_ensemble_hybrid_ab_2plus"] = round(sum(r["hybrid_ab_p_2plus"] for r in rows) / len(rows), 4)
            else:
                out["expected_ensemble_b_any"] = round(sum(r["arm_b_p_any"] for r in rows) / len(rows), 4)
                out["expected_ensemble_b_2plus"] = round(sum(r["arm_b_p_2plus"] for r in rows) / len(rows), 4)
        return out

    splits = {
        "all": summarize(per_defect),
        "dev": summarize([r for r in per_defect if r["split"] == "dev"]),
        "heldout": summarize([r for r in per_defect if r["split"] == "heldout"]),
    }
    if has_ctx_flag:
        obs_rows = [r for r in per_defect if r.get("context_sufficient") is True]
        splits["observable"] = summarize(obs_rows)
        splits["observable_heldout"] = summarize([r for r in obs_rows if r["split"] == "heldout"])

    by_lang: dict[str, dict] = {}
    lang_rows_map: dict[str, list[dict]] = {}
    for r in per_defect:
        if "lang" in r:
            lang_rows_map.setdefault(r["lang"], []).append(r)
    for lang_key in sorted(lang_rows_map):
        lrows = lang_rows_map[lang_key]
        lsum = summarize(lrows)
        l_cases = {r["case"] for r in lrows}
        l_fp_a = sum(case_fps[c][1] for c in l_cases if c in case_fps)
        l_fp_b = sum(case_fps[c][2] for c in l_cases if c in case_fps)
        by_lang[lang_key] = {
            "n_defects": lsum["n_defects"],
            "n_cases": lsum["n_cases"],
            "arm_a_rate": lsum["arm_a_rate"],
            "arm_b_rate": lsum["arm_b_rate"],
            "delta": lsum["delta"],
            "arm_a_pooled": lsum["arm_a_pooled"],
            "arm_b_pooled": lsum["arm_b_pooled"],
            "arm_a_fp": l_fp_a if any(c in case_fps for c in l_cases) else None,
            "arm_b_fp": l_fp_b if any(c in case_fps for c in l_cases) else None,
        }

    fp_a = _require_nonneg_int(guardrails.get("arm_a_false_positives", 0), "guardrails.arm_a_false_positives")
    fp_b = _require_nonneg_int(guardrails.get("arm_b_false_positives", 0), "guardrails.arm_b_false_positives")
    harm_a = _require_nonneg_int(guardrails.get("arm_a_harmful_fixes", 0), "guardrails.arm_a_harmful_fixes")
    harm_b = _require_nonneg_int(guardrails.get("arm_b_harmful_fixes", 0), "guardrails.arm_b_harmful_fixes")
    clean_a_ok = _require_nonneg_int(guardrails.get("arm_a_clean_ok", 0), "guardrails.arm_a_clean_ok")
    clean_a_n = _require_nonneg_int(guardrails.get("arm_a_clean_trials", 0), "guardrails.arm_a_clean_trials")
    clean_b_ok = _require_nonneg_int(guardrails.get("arm_b_clean_ok", 0), "guardrails.arm_b_clean_ok")
    clean_b_n = _require_nonneg_int(guardrails.get("arm_b_clean_trials", 0), "guardrails.arm_b_clean_trials")
    if clean_a_ok > clean_a_n:
        raise ValueError("guardrails.arm_a_clean_ok cannot exceed arm_a_clean_trials")
    if clean_b_ok > clean_b_n:
        raise ValueError("guardrails.arm_b_clean_ok cannot exceed arm_b_clean_trials")

    agent_runs_a = sum(case_runs_a.values()) + clean_a_n
    agent_runs_b = sum(case_runs_b.values()) + clean_b_n
    fp_rate_a = fp_a / agent_runs_a
    fp_rate_b = fp_b / agent_runs_b
    harm_rate_a = harm_a / agent_runs_a
    harm_rate_b = harm_b / agent_runs_b
    clean_rate_a = (clean_a_ok / clean_a_n) if clean_a_n > 0 else None
    clean_rate_b = (clean_b_ok / clean_b_n) if clean_b_n > 0 else None

    clean_fisher_p = (
        fisher_exact_two_sided(clean_a_ok, clean_a_n - clean_a_ok, clean_b_ok, clean_b_n - clean_b_ok)
        if clean_a_n > 0 and clean_b_n > 0
        else None
    )
    clean_delta = round(clean_rate_b - clean_rate_a, 4) if (clean_rate_a is not None and clean_rate_b is not None) else None
    fp_all_diffs = [a_fp - b_fp for (_, a_fp, b_fp) in case_fps.values()]
    fp_ho_diffs = [a_fp - b_fp for (sp, a_fp, b_fp) in case_fps.values() if sp == "heldout"]
    fp_sf_all = paired_sign_flip_p(fp_all_diffs) if fp_all_diffs else None
    fp_sf_ho = paired_sign_flip_p(fp_ho_diffs) if fp_ho_diffs else None
    fp_reduction_pct = round((fp_a - fp_b) / fp_a, 4) if fp_a > 0 else None

    precision_stats = {
        "arm_a_clean_rate": round(clean_rate_a, 4) if clean_rate_a is not None else None,
        "arm_b_clean_rate": round(clean_rate_b, 4) if clean_rate_b is not None else None,
        "arm_a_clean_wilson_95ci": list(wilson_ci(clean_a_ok, clean_a_n)) if clean_a_n > 0 else None,
        "arm_b_clean_wilson_95ci": list(wilson_ci(clean_b_ok, clean_b_n)) if clean_b_n > 0 else None,
        "clean_delta": clean_delta,
        "clean_fisher_p": clean_fisher_p,
        "fp_reduction_pct": fp_reduction_pct,
        "fp_sign_flip_all": fp_sf_all,
        "fp_sign_flip_heldout": fp_sf_ho,
        "per_case_fp_diffs": [
            {"case": cid, "split": sp, "arm_a_fp": a_fp, "arm_b_fp": b_fp, "fp_reduction": a_fp - b_fp}
            for cid, (sp, a_fp, b_fp) in case_fps.items()
        ],
    }

    guardrail_issues = []
    if fp_rate_b > fp_rate_a + 1e-12:
        guardrail_issues.append(
            f"false-positive rate increased ({fp_a}/{agent_runs_a}={round(fp_rate_a, 4)} -> {fp_b}/{agent_runs_b}={round(fp_rate_b, 4)})"
        )
    if harm_rate_b > harm_rate_a + 1e-12:
        guardrail_issues.append(
            f"harmful-fix rate increased ({harm_a}/{agent_runs_a}={round(harm_rate_a, 4)} -> {harm_b}/{agent_runs_b}={round(harm_rate_b, 4)})"
        )
    if clean_rate_a is not None and clean_rate_b is None:
        guardrail_issues.append(
            f"arm B missing clean-negative trials (arm A ran {clean_a_n} clean trials)"
        )
    elif clean_rate_a is not None and clean_rate_b is not None and clean_rate_b + 1e-9 < clean_rate_a:
        guardrail_issues.append(f"clean specificity regressed ({round(clean_rate_a, 4)} -> {round(clean_rate_b, 4)})")

    underpowered = (min_n_a or 0) < min_replicates or (min_n_b or 0) < min_replicates
    has_heldout = splits["heldout"]["n_defects"] > 0
    all_delta = splits["all"]["delta"]
    heldout_delta = splits["heldout"]["delta"] if has_heldout else 0.0
    p_all = splits["all"]["pooled_fisher_p"]

    clean_sig_win = (
        clean_delta is not None
        and clean_delta > 0
        and clean_fisher_p is not None
        and clean_fisher_p < 0.05
    )
    fp_ho_sig_win = (
        fp_sf_ho is not None
        and fp_sf_ho["mean_diff"] > 0
        and fp_sf_ho["p_two_sided"] < 0.05
    )

    if underpowered:
        verdict = "underpowered"
        reason = f"minimum replicates per arm ({min(min_n_a or 0, min_n_b or 0)}) is below required floor ({min_replicates})"
    elif guardrail_issues:
        verdict = "regression"
        reason = "; ".join(guardrail_issues)
    elif all_delta < 0 or (has_heldout and heldout_delta < 0):
        verdict = "regression"
        reason = f"recall regressed (all delta={all_delta}, heldout delta={heldout_delta})"
    elif not has_heldout:
        verdict = "inconclusive"
        reason = "no heldout split present; cannot rule out dev overfitting"
    elif all_delta > 0 and heldout_delta > 0 and p_all < 0.05:
        verdict = "supported"
        reason = f"statistically significant lift (all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}) with clean guardrails"
    elif all_delta >= 0 and heldout_delta >= 0 and (clean_sig_win or fp_ho_sig_win):
        verdict = "precision_supported"
        parts = []
        if fp_ho_sig_win:
            parts.append(
                f"held-out per-case FP reduction sign-flip p={fp_sf_ho['p_two_sided']} (mean -{fp_sf_ho['mean_diff']}/case)"
            )
        if clean_sig_win:
            parts.append(
                f"clean specificity +{round(clean_delta * 100, 1)} pts ({clean_a_ok}/{clean_a_n} -> {clean_b_ok}/{clean_b_n}, Fisher p={clean_fisher_p})"
            )
        reason = f"statistically significant precision improvement ({'; '.join(parts)}) with non-inferior recall (all delta={all_delta}, heldout delta={heldout_delta})"
    elif all_delta > 0 and heldout_delta > 0 and splits["all"]["regressed"] == 0:
        verdict = "directional_positive"
        reason = f"consistent zero-regression lift across splits (all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}); more cases or replicates needed for p < 0.05"
    else:
        verdict = "inconclusive"
        reason = f"no clear lift over noise (all delta={all_delta}, heldout delta={heldout_delta}, Fisher p={p_all})"

    presumption_warnings: list[str] = []
    case_sf_all = splits["all"]["case_level_sign_flip"]
    if p_all < 0.05 and case_sf_all["p_two_sided"] >= 0.05:
        presumption_warnings.append(
            f"Pooled Fisher p={p_all} assumes independent trials across replicates, but case-level paired sign-flip "
            f"p={case_sf_all['p_two_sided']} across n={case_sf_all['n_units']} cases (mean delta={case_sf_all['mean_diff']}); "
            f"lift may be concentrated in a subset of cases — add independent cases to confirm cross-case generality."
        )
    if has_heldout and splits["heldout"]["n_cases"] < 2:
        presumption_warnings.append(
            f"Held-out split has only {splits['heldout']['n_cases']} independent case(s); add >= 2 held-out cases for reliable generalization."
        )
    if has_heldout and splits["dev"]["n_defects"] > 0:
        dev_gap = splits["dev"]["delta"] - heldout_delta
        if dev_gap >= 0.15:
            presumption_warnings.append(
                f"Dev lift (+{splits['dev']['delta']}) exceeds held-out lift (+{heldout_delta}) by {round(dev_gap, 4)}; inspect for dev overfitting."
            )
    if clean_a_n == 0 and clean_b_n == 0:
        presumption_warnings.append(
            "No clean-negative trials recorded; false-positive restraint on clean inputs is unverified."
        )
    if agent_runs_a != agent_runs_b:
        presumption_warnings.append(
            f"Unequal arm agent-run totals ({agent_runs_a} vs {agent_runs_b}); false-positive and harmful-fix guardrails are compared as per-run rates."
        )
    if has_ctx_flag:
        unobs = sum(1 for r in per_defect if r.get("context_sufficient") is False)
        if unobs / len(per_defect) >= 0.30:
            presumption_warnings.append(
                f"{unobs}/{len(per_defect)} ({round(unobs / len(per_defect) * 100, 1)}%) defects lacked sufficient context in the frozen packet "
                f"(context_sufficient=false); raw recall mixes unobservable bugs with observable ones — inspect the Observable split too."
            )

    output = {
        "schema_version": 1,
        "verdict": verdict,
        "reason": reason,
        "min_replicates_required": min_replicates,
        "observed_min_replicates": {"arm_a": min_n_a, "arm_b": min_n_b},
        "splits": splits,
        "precision": precision_stats,
        "guardrails": {
            "arm_a_false_positives": fp_a,
            "arm_b_false_positives": fp_b,
            "arm_a_fp_per_trial": round(fp_rate_a, 4),
            "arm_b_fp_per_trial": round(fp_rate_b, 4),
            "arm_a_harmful_fixes": harm_a,
            "arm_b_harmful_fixes": harm_b,
            "arm_a_harm_per_trial": round(harm_rate_a, 4),
            "arm_b_harm_per_trial": round(harm_rate_b, 4),
            "arm_a_clean_specificity": f"{clean_a_ok}/{clean_a_n}" if clean_a_n else "n/a",
            "arm_b_clean_specificity": f"{clean_b_ok}/{clean_b_n}" if clean_b_n else "n/a",
            "issues": guardrail_issues,
        },
        "presumption_warnings": presumption_warnings,
        "per_defect": per_defect,
    }
    if by_lang:
        output["by_lang"] = by_lang
    if ensemble_draw is not None:
        output["ensemble_draw"] = ensemble_draw
        output["ensemble_mode"] = ensemble_mode
    return output


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    mine = sub.add_parser("mine-history", help="Mine real (intro -> fix) pairs from git history")
    mine.add_argument("--repo", type=Path, default=Path("."))
    mine.add_argument("--ref", default="HEAD")
    mine.add_argument("--limit", type=int, default=120)

    gate = sub.add_parser("sanity-gate", help="Validate benchmark suite balance, dummies, and ceiling saturation")
    gate.add_argument("--suite", type=Path, required=True)
    gate.add_argument("--min-clean", type=int, default=2)
    gate.add_argument("--min-heldout", type=int, default=2)
    gate.add_argument("--weak-recall", type=float)
    gate.add_argument("--max-weak-recall", type=float, default=DEFAULT_CEILING_MAX_WEAK_RECALL)

    plan = sub.add_parser("plan-replicates", help="Compute independent agent replicates needed for statistical power")
    plan.add_argument("--cases", type=int, required=True)
    plan.add_argument("--baseline-rate", type=float, required=True)
    plan.add_argument("--target-lift", type=float, required=True)
    plan.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    plan.add_argument("--alpha", type=float, default=0.05, help="Two-sided significance level in (0, 1) (default: 0.05)")
    plan.add_argument("--power", type=float, default=0.80, help="Target statistical power in (0, 1) (default: 0.80)")
    plan.add_argument("--icc", type=float, default=0.0, help="Assumed intra-case correlation in [0.0, 1.0) (default: 0.0)")

    score = sub.add_parser("score-ab", help="Score multi-replicate A/B eval results with CIs, Fisher p-value, case-level sign-flip, and power gate")
    score.add_argument("--results", type=Path, required=True)
    score.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    score.add_argument(
        "--ensemble-draw",
        type=int,
        help="Optional ensemble draw size for exact hypergeometric catch probabilities",
    )
    score.add_argument(
        "--ensemble-mode",
        choices=("pure", "hybrid"),
        default="pure",
        help="Ensemble comparison mode: 'pure' (draw of A vs draw of B) or 'hybrid' (draw of A vs draw/2 A + draw/2 B)",
    )

    rep = sub.add_parser("report", help="Generate a self-contained interactive HTML report explaining stats, power, and presumptions")
    rep.add_argument("--results", type=Path, required=True)
    rep.add_argument("--out", type=Path, required=True, help="Output path for self-contained HTML report")
    rep.add_argument("--title", default="Evaluation Report", help="Report heading")
    rep.add_argument("--suite", type=Path, help="Optional suite JSON to include three-tier discrimination & ceiling gauge")
    rep.add_argument("--weak-recall", type=float, help="Optional weak-baseline recall for ceiling-saturation gauge")
    rep.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    rep.add_argument("--ensemble-draw", type=int)
    rep.add_argument("--ensemble-mode", choices=("pure", "hybrid"), default="pure")

    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "mine-history":
            out = mine_history(args.repo, ref=args.ref, limit=args.limit)
            code = 0 if out["pairs"] else 1
        elif args.command == "sanity-gate":
            suite = json.loads(args.suite.read_text(encoding="utf-8-sig"))
            out = run_sanity_gate(
                suite,
                min_clean=args.min_clean,
                min_heldout=args.min_heldout,
                weak_recall=args.weak_recall,
                max_weak_recall=args.max_weak_recall,
            )
            code = 0 if out["passed"] else 1
        elif args.command == "plan-replicates":
            out = plan_replicates(
                cases=args.cases,
                baseline_rate=args.baseline_rate,
                target_lift=args.target_lift,
                min_replicates=args.min_replicates,
                alpha=args.alpha,
                power=args.power,
                icc=args.icc,
            )
            code = 0 if out["replicates_reachable_at_icc"] else 1
        elif args.command == "report":
            script_dir = str(Path(__file__).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
            import eval_report  # noqa: E402

            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            scored = score_ab(
                results,
                min_replicates=args.min_replicates,
                ensemble_draw=args.ensemble_draw,
                ensemble_mode=args.ensemble_mode,
            )
            weak_recall_val = None
            if args.weak_recall is not None:
                weak_recall_val = _require_unit_closed_float(args.weak_recall, "weak_recall")
            gate_out = None
            if args.suite is not None:
                suite = json.loads(args.suite.read_text(encoding="utf-8-sig"))
                gate_out = run_sanity_gate(suite, weak_recall=weak_recall_val)
            ha, na = (int(x) for x in scored["splits"]["all"]["arm_a_pooled"].split("/"))
            hb, nb = (int(x) for x in scored["splits"]["all"]["arm_b_pooled"].split("/"))
            fisher_dist = fisher_exact_distribution(ha, na - ha, hb, nb - hb)
            html_doc = eval_report.render_html_report(
                scored,
                fisher_dist=fisher_dist,
                sanity_gate=gate_out,
                weak_recall=weak_recall_val,
                title=args.title,
            )
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(html_doc, encoding="utf-8")
            out = {
                "schema_version": 1,
                "report_path": str(args.out),
                "bytes": len(html_doc.encode("utf-8")),
                "verdict": scored["verdict"],
                "presumption_warnings": len(scored["presumption_warnings"]),
            }
            code = 0
        else:
            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            out = score_ab(
                results,
                min_replicates=args.min_replicates,
                ensemble_draw=args.ensemble_draw,
                ensemble_mode=args.ensemble_mode,
            )
            code = 0 if out["verdict"] in ("supported", "precision_supported") else 1
    except (ValueError, OSError, UnicodeError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    json.dump(out, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
