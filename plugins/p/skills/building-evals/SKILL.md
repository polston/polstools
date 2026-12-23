---
name: building-evals
description: Design, audit, and refine rigorous evaluations and benchmarks for skills, prompts, reviewers, or agents using real git-history failure pairs, clean negatives, three-tier discrimination, high-power multi-replicate runs, and exact statistical scoring.
---

# Building evals

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check building-evals`. If it
exits 1 or 2, stop and report its output. `<plugin-root>` is the absolute path
two directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/building-evals`; take it from this file's own path,
never from the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

The deterministic audit, git-history miner, power planner, and statistical
scorer is `<skill-root>/scripts/eval_bench.py`. Run it with
`<python> <skill-root>/scripts/eval_bench.py <subcommand>`.

## When NOT to use this skill

- One-off blinded A/B comparison of a skill on a single task: use `sparring-skills`.
- Single code or design review: use `adequacy-review`.
- Post-ship tracking (`keep`/`revise`/`revert`): use `reviewing-improvement-effects`.
- Ordinary unit tests for deterministic code: write unit tests directly.

## Core discipline (no eval theater)

Every benchmark built or refined with this skill must pass seven concrete gates
before its scores can justify changing a prompt, skill, or workflow:

1. **Real failure-mode corpus over contrived toys.**
   Prefer real historical `(intro -> later_fix)` pairs from repositories the
   operator owns, isolated at the `intro` snapshot so zero future commits leak.
   Run `<python> <skill-root>/scripts/eval_bench.py mine-history --repo <path> [--match-mode conventional|broad] [--verify-test-cmd <cmd> --verify-limit 10 --verify-timeout 60]`
   to extract candidate pairs (`-w -M -C`, resilient `.git-blame-ignore-revs`,
   AST / `-W` pure-addition attribution, verified `Fixes:` / `Introduced-by:`
   trailers, triage fields `top_blame_share`/`diff_lines`/`files_touched`,
   regression-test coverage, and optional isolated worktree fail-to-pass
   verification). When a
   single repository has too few pairs to cross the ICC case floor, aggregate
   pairs across multiple local repositories into a strictly user-local suite
   outside every Git repository (never commit harvested private data). Verify
   each selected fix was genuinely catchable on day 1 (mark context-blocked
   diffs with `"context_sufficient": false` so observable recall stays visible).
2. **Paired positives + audited clean negatives + held-out split.**
   Every detection, review, or classification benchmark must include:
   - Real positive cases with explicit ground-truth oracles.
   - At least 2 explicitly audited, test-verified **clean negative** cases
     (zero defects / no trigger) to measure false-positive restraint. Never
     assume an untouched historical commit is bug-free without auditing it —
     empirically, a substantial share of untouched commits harbor real latent bugs.
   - Separate **dev** and **held-out** (`>= 2` cases) splits. Inspect dev
     failures during error analysis; never echo dev-case specifics into prompts
     or rules, and require gains to hold on held-out cases.
3. **Executable ground truth first; group-blinded grading when semantic.**
   Prefer deterministic checks (unit tests that fail on `intro` and pass on
   `fix`, schema/AST/exit-code assertions). When semantic matching is needed
   (e.g., matching free-text findings to oracle keys), anonymize and coin-flip
   arm labels (`Group X` / `Group Y`) per case before grading so graders cannot
   favor the candidate arm, and audit every clean-case flag or miss by hand.
4. **Three-tier discrimination & ceiling gate.**
   Run `<python> <skill-root>/scripts/eval_bench.py sanity-gate --suite <suite.json> [--pilot-results <results.json>]`:
   - Dummy baselines (`always-negative`, `always-positive`) must fail.
   - Gold oracle must hit ceiling (`1.0`).
   - Run a **weak baseline** (e.g., a single naive prompt or lighter model on
     the exact same inputs) and pass `--weak-recall <rate>` to `sanity-gate`
     (or per-case `weak_hits`/`weak_trials` + `strong_hits`/`strong_trials`).
     If the weak baseline hits `>= 0.85` recall, the benchmark is
     **ceiling-saturated** — replace toy fixtures with harder multi-file or
     real historical diffs before drawing conclusions. Separate valid
     `hard_items` (weak baseline `0/N` with `context_sufficient=true` and
     non-zero strong/oracle feasibility) from `impossible_floor_items`.
5. **Do not skimp on replicates or statistical power.**
   Never declare a winner from a single trial or a single ensemble draw.
   - Plan sample size first with
     `<python> <skill-root>/scripts/eval_bench.py plan-replicates [--cases <N> --baseline-rate <P0>] --target-lift <DELTA> [--icc <RHO>] [--paired-corr <R>] [--from-pilot <results.json>]`.
     Pass `--icc` (e.g. `0.3`–`0.6`) to check Kish's design effect and see when
     adding more independent cases is required rather than more replicates of
     the same cases.
   - Enforce a floor of **at least 6 independent agent runs per arm per case**
     (e.g., `8` baseline + `6` candidate per case across `8+` cases, or
     `>= 100` total independent agent evaluations for multi-case benchmarks)
     when fanning out parallel workers.
   - Score with
     `<python> <skill-root>/scripts/eval_bench.py score-ab --results <results.json> [--suite-role dev_diagnostic|release_gate] [--betting mixture|agrapa|hedged_capital] [--f-beta <BETA>] [--guardrail-non-inferiority-margin <DELTA>]`
     to compute Wilson 95% confidence intervals, Newcombe-Wilson difference CIs,
     exact two-sided Fisher p-values, case-level exact paired sign-flip
     permutation p-values (valid under intra-case correlation), anytime-valid
     sequential e-values and confidence sequences (Ville's inequality, default
     permutation-invariant `mixture` or predictable `agrapa` / `hedged_capital`),
     multi-metric BH and e-BH FDR adjustment, `pass^k` / `pass@k` reliability,
     severity-weighted recall and rate-normalized `F_beta`, jitter-resistant item
     diagnostics, automatic presumption warnings, optional non-inferiority +
     cost-efficiency gating
     (`--non-inferiority-margin <delta> --min-cost-reduction <frac>`, enabling
     `efficiency_supported` with optional Tango paired score test), optional
     guardrail non-inferiority gating
     (`--guardrail-non-inferiority-margin <delta>` in `[0.0, 0.2]`, default
     `0.0` strict zero-tolerance; when `> 0`, checks one-sided Newcombe /
     Garwood-MOVER bounds plus `release_gate` case-cluster bounds for FP rates
     and clean specificity while keeping `harmful_fixes`, missing clean trials,
     and `precision_supported` strictly zero-tolerance), optional exact
     hypergeometric combinatorial ensemble expectations
     (`--ensemble-draw <K> --ensemble-mode {pure,hybrid}`, e.g. `4 Core` vs.
     `4 Candidate` or `2 Core + 2 Lens`), rate-normalized guardrails, and a
     per-case/per-defect flip table.
   - Stream/early-stop checks: run
     `<python> <skill-root>/scripts/eval_bench.py sequential-check --results <results.json> [--split all|heldout|dev --margin 0.0 --alpha 0.05 --suite-role dev_diagnostic|release_gate --betting mixture|agrapa|hedged_capital --guardrail-non-inferiority-margin <DELTA>]`
     after any batch of cases to decide `stop_supported`, `stop_regression`, or
     `continue` without inflating Type I error from peeking.
   - Generate a zero-dependency interactive HTML report with
     `<python> <skill-root>/scripts/eval_bench.py report --results <results.json> [--suite <suite.json> --weak-recall <rate> --non-inferiority-margin <delta> --guardrail-non-inferiority-margin <delta> --suite-role dev_diagnostic|release_gate --betting mixture|agrapa|hedged_capital --f-beta <BETA>] --out <report.html>`
     to visually inspect ceiling saturation, dev vs. held-out CIs, exact Fisher
     tail bars, case-level paired deltas, anytime-valid e-value curves & CS,
     FDR/reliability/item diagnostics, non-inferiority/cost panels, and
     interactive power/ICC curves.
   - Stratified manual audit & noisy-grader calibration: run
     `<python> <skill-root>/scripts/eval_bench.py audit-sample --results <results.json> [--size 10 --seed 0 --strata split_and_outcome|split|lang]`
     to draw deterministic audit samples across regressions/splits/languages, and
     `<python> <skill-root>/scripts/eval_bench.py calibrate-grader --input <calibration.json> [--alpha 0.05]`
     for Rogan-Gladen + unbiased PPI++ prevalence calibration of LLM graders.
   - If the scorer reports `underpowered` or `inconclusive`, collect more
     replicates or harder cases instead of declaring victory.
6. **Error-analysis refinement loop.**
   After a baseline run, inspect misses and false positives in order:
   - Fix under-specified oracles or buggy "clean" fixtures first, then re-run.
   - Diagnose correlated blind spots across replicates before editing the
     system under test.
   - Separate **target metrics** (what the change is meant to improve) from
     **guardrail metrics** (`false_positives`, `clean_specificity`,
     `harmful_fixes`). Reject any change that lifts recall by spiking false
     positives or breaking clean negatives.
7. **Clean-room harness parity preflight.**
   Before spending a multi-replicate batch on any harness or arm, run a
   1-trial dry preflight per arm/harness confirming:
   - Read-only search and file-read tools succeed with zero unintended
     permission denials in both Arm A and Arm B (a blanket command block on a
     harness without native search tools silently handicaps the baseline).
   - Target snapshot hashes remain unchanged after the trial.
   - Zero unauthorized MCP tool calls or background hooks run.
   - Any structural tool asymmetry across harnesses (for example, native search
     tools vs. shell-command search) is recorded in `preflight.tool_asymmetry`.
   Record results in the optional `results.json` `preflight` object; any
   declared denial, mutation, unexpected MCP call, or unexpected hook blocks
   `release_gate` and `sequential-check` promotion (exit `1`) and emits a
   warning in `dev_diagnostic`.

## Procedure

1. Define the concrete claim, **target metric(s)**, and **guardrail metric(s)**.
2. Build or mine the corpus (`mine-history` for repo history + audited clean
   negatives), tagging every case `dev` or `heldout`.
3. Run `sanity-gate` (including a weak-baseline ceiling check) and fix any
   fixture or oracle defects before running the A/B comparison.
4. Run `plan-replicates` to set an adequate replicate count (`>= 6` independent
   runs per arm per case; never ship off 1 trial).
5. Run a 1-trial clean-room parity preflight per arm/harness and record the
   counts in `preflight`.
6. Execute all arms in parallel with strict temporal isolation (no future
   commits or workspace leakage), then grade with randomized group blinding.
7. Run `score-ab` and inspect the per-defect flip table, dev vs. held-out
   splits, Wilson CIs, exact p-values, and guardrails. Keep only changes that
   improve target metrics on held-out without regressing guardrails; otherwise
   diagnose failures and iterate.

## Input JSON schemas

- `suite.json` (for `sanity-gate` / `report --suite`):
  `{"cases": [{"id": "c1", "split": "dev" | "heldout", "expected_verdict": "has-issues" | "good", "oracle_defects": ["key1"], "context_sufficient": true, "weak_hits": 2, "weak_trials": 6, "strong_hits": 5, "strong_trials": 6}]}`
  (`good` cases must declare `oracle_defects: []`; `has-issues` cases must declare at least one key; `heldout` must include at least one positive case; `context_sufficient`, `weak_hits`/`weak_trials`, and `strong_hits`/`strong_trials` are optional per-case diagnostics, and suite-wide `weak_recall` is auto-derived from case counts only when every positive case supplies `weak_hits`/`weak_trials`).
- `results.json` (for `score-ab` / `sequential-check` / `report`):
  `{"suite_role": "dev_diagnostic" | "release_gate", "comparison_type": "skill_or_prompt" | "model_or_config", "arm_a_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"}, "arm_b_model": {"provider": "anthropic", "model_id": "claude-sonnet-4-6"}, "preflight": {"arm_a_search_denials": 0, "arm_b_search_denials": 0, "snapshot_mutated": false, "unexpected_mcp_calls": 0, "unexpected_hooks": 0, "harness": "claude-code", "tool_asymmetry": ""}, "defects": [{"case": "c1", "defect": "key1", "split": "dev" | "heldout", "arm_a_hits": 2, "arm_a_trials": 8, "arm_b_hits": 5, "arm_b_trials": 6, "lang": ".py", "context_sufficient": true, "arm_a_fp": 2, "arm_b_fp": 0, "arm_a_cost": 0.25, "arm_b_cost": 0.295, "arm_a_cost_breakdown": {"claude": {"usd": 0.25}}, "arm_b_cost_breakdown": {"claude": {"usd": 0.16}, "codex": {"uncached_input_tokens": 58000, "cached_input_tokens": 180000, "output_tokens": 4000}}}], "clean_cases": [{"case": "clean1", "split": "dev" | "heldout", "arm_a_ok": 4, "arm_a_trials": 6, "arm_b_ok": 6, "arm_b_trials": 6, "arm_a_fp": 2, "arm_b_fp": 0}], "guardrails": {"arm_a_false_positives": 4, "arm_b_false_positives": 0, "arm_a_harmful_fixes": 0, "arm_b_harmful_fixes": 0, "arm_a_clean_ok": 4, "arm_a_clean_trials": 6, "arm_b_clean_ok": 6, "arm_b_clean_trials": 6}, "cost": {"metric": "total_cost_usd", "unit": "USD", "pricing": {"codex": {"input_per_1m": 1.25, "cached_input_per_1m": 0.125, "output_per_1m": 10.0}}}, "paired_counts": {"n11": 50, "n10": 1, "n01": 1, "n00": 8}}`
  (optional `preflight` records clean-room parity dry-run checks — when provided, all five core attestation fields `arm_a_search_denials`, `arm_b_search_denials`, `snapshot_mutated`, `unexpected_mcp_calls`, and `unexpected_hooks` are required while `harness` and `tool_asymmetry` remain optional; non-zero counts or `snapshot_mutated: true` block `release_gate` and `sequential-check` promotion, while `tool_asymmetry` logs an informational warning and omitting `preflight` logs an unattested-parity warning; each `(case, defect)` pair must be unique, each `case` must belong to a single split, and `clean_cases` IDs must not collide with `defects`; `comparison_type`, `arm_a_model`, and `arm_b_model` — each a `{provider, model_id, reasoning_effort?, role?, count?}` object or non-empty list, rejecting bare harness/placeholder names like `codex`, `claude`, `inherit`, `default`, `auto` — are required under `release_gate`, which also blocks `skill_or_prompt` promotions when Arm A and Arm B differ in model ID, provider, role, count, or reasoning effort; `suite_role`, `clean_cases`, `lang`, `category`, `severity` (`critical` | `important` | `suggestion`), `weight`, `context_sufficient`, paired `arm_a_fp`/`arm_b_fp`, per-row `arm_a_cost`/`arm_b_cost` sharing `cost.metric`/`cost.unit` (or aggregate `cost.arm_a_cost`/`arm_b_cost` when per-row costs are omitted; if both are given they must agree), optional multi-provider breakdowns (`arm_a_cost_breakdown`/`arm_b_cost_breakdown` on defect/clean rows or aggregate `cost.arm_a_providers`/`cost.arm_b_providers`, plus optional `cost.pricing` rates per 1M tokens — when all active providers have `usd` or `pricing` rates, combined USD auto-populates/reconciles defect `per_case_cost` and checks combined defect+clean cost reduction, while any provider without `usd` and missing from `cost.pricing` marks `cost_breakdown.complete = false` and fail-closed blocks `efficiency_supported`), and `paired_counts` are optional and unlock `release_gate` cluster-robust / case-count promotion checks, split-verified `clean_cases` specificity checks, weighted recall, precision (`TP/(TP+FP)`), & `F_beta`, multi-metric BH / e-BH FDR adjustment, `pass^k` / `pass@k` reliability, item diagnostics, the observable split, language breakdown, per-case FP and scale-invariant cost sign-flip tests, held-out & outlier-gated `efficiency_supported` / `precision_supported` verdicts, Tango paired non-inferiority, cost presumption warnings, and interactive report filters).
- `calibration.json` (for `calibrate-grader`):
  `{"calibration": [{"human": 0 | 1, "grader": 0.0..1.0}], "unlabeled_grader": [0.0..1.0]}`
  (or summary `{"tp": 18, "fn": 2, "tn": 27, "fp": 3, "observed_positive": 110, "observed_total": 300}` for Rogan-Gladen without paired PPI++ variance reduction).
