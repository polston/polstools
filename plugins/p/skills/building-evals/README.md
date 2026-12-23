# Building Evals

Design, audit, and score multi-replicate benchmarks for skills, prompts, reviewers, or agents using real git-history failure pairs, audited clean negatives, ceiling-saturation checks, power planning, and statistical A/B scoring (Fisher/permutation tests, confidence intervals, and anytime-valid e-values).

All deterministic mining, validation, power calculation, statistical scoring, and HTML reporting live in `scripts/eval_bench.py` and `scripts/eval_report.py` (Python 3 stdlib only).

## When to use (and not use) it

- **Use `building-evals`** before merging a new skill or a behavioral change to an existing skill, prompt, lens, or review/planning/goal workflow, or whenever you need multi-case statistical evidence of lift, precision gain, or non-inferior cost reduction.
- **Do not use it for:**
  - Quick single-task blinded A/B sparring → use `sparring-skills`.
  - A single code or design review → use `adequacy-review`.
  - Post-ship pilot follow-up (`keep`/`revise`/`revert`) → use `reviewing-improvement-effects`.
  - Deterministic code behavior → write unit tests directly.

## How to invoke

- **Claude Code / Antigravity:** `/p:building-evals <goal or benchmark task>`
- **Codex:** `$p:building-evals <goal or benchmark task>`

You can also invoke the helper directly from a checkout:

```sh
sh plugins/p/bin/python-launcher plugins/p/skills/building-evals/scripts/eval_bench.py --help
```

## How it works

Every benchmark must pass seven structural and statistical checks before its verdict can justify a behavioral change:

```mermaid
flowchart TD
    S["1. Define claim, target metrics,<br/>and guardrail metrics"] --> M["2. Corpus & splits: mine-history<br/>Real (intro -> fix) pairs + >=2 audited clean negatives<br/>Tag dev vs. sealed heldout (>=2 cases)"]

    M --> G["3. Sanity & ceiling gate: sanity-gate<br/>Dummy baselines fail? Gold oracle = 1.0?<br/>Weak baseline below 0.85? Hard vs. impossible items split?"]

    G -- "Gate failed or<br/>ceiling-saturated" --> FIX1["Fix oracles, audit clean fixtures,<br/>or replace toy cases"]
    FIX1 --> G

    G -- "Pass" --> P["4. Power planning: plan-replicates<br/>Compute replicates (>=6/arm/case) using<br/>baseline rate, target lift, and ICC / pilot data"]

    P --> RUN["5. Isolated execution & blinded grading<br/>Run Arms A & B at isolated intro snapshot<br/>Executable ground truth first, or coin-flipped<br/>Group X / Group Y semantic grading"]

    RUN -. "Optional quality checks" .-> AUD["audit-sample (stratified manual review)<br/>calibrate-grader (Rogan-Gladen / PPI++)"]

    RUN --> SEQ{"Streaming batch?<br/>sequential-check<br/>(anytime-valid e-values)"}
    SEQ -- "continue" --> RUN
    SEQ -- "stop_supported /<br/>stop_regression /<br/>batch complete" --> SCORE["6. Statistical scoring & report<br/>score-ab + report (interactive HTML)<br/>Wilson/Newcombe CIs, exact Fisher & paired sign-flip,<br/>e-values, BH/e-BH FDR, pass^k/pass@k, guardrails"]

    SCORE --> V{"score-ab verdict"}
    V -- "supported /<br/>precision_supported /<br/>efficiency_supported" --> SHIP["Promote / merge change"]
    V -- "regression" --> REJ["Reject change & diagnose root cause"]
    V -- "underpowered /<br/>inconclusive /<br/>directional_positive" --> ITER["Error-analysis loop (dev split only)<br/>Fix oracle/fixture issues, add cases/replicates,<br/>or refine system under test"]
    ITER --> RUN
```

## The seven checks

1. **Real failure-mode corpus over toy fixtures (`mine-history`).** Extracts historical `(intro -> later_fix)` pairs using git blame (`-w -M -C`, `.git-blame-ignore-revs`, AST/`-W` attribution, `Fixes:`/`Introduced-by:` trailers) and optional fail-to-pass worktree verification. Because it traverses merged branches rather than only first-parent history, non-squash merge commits do not hide fix commits or `Fixes:`/`Introduced-by:` pairs on feature branches. Multi-repo corpora must be saved outside any Git repository so private history is not committed.
2. **Paired positives, audited clean negatives, and a sealed held-out split.** Requires at least 2 clean negatives (manually audited and test-verified per skill instructions; never assume an untouched commit is bug-free) plus separate `dev` and `heldout` (`>= 2` cases) splits. Error analysis inspects `dev` only; promotion requires gains to hold on `heldout`.
3. **Executable ground truth first; group-blinded semantic grading.** Prefer deterministic checks (failing-to-passing tests, AST/schema/exit-code assertions). When semantic grading is unavoidable, anonymize and coin-flip arm labels (`Group X` / `Group Y`) per case, spot-check with `audit-sample`, and calibrate noisy LLM graders with `calibrate-grader`.
4. **Three-tier discrimination & ceiling gate (`sanity-gate`).** Rejects suites where dummy baselines pass, the gold oracle misses `1.0`, or a weak baseline reaches `>= 0.85` recall (ceiling-saturated). Separates valid `hard_items` from `impossible_floor_items`.
5. **Multi-replicate power & cluster-aware statistics (`plan-replicates`, `score-ab`, `sequential-check`).** Defaults to a floor of 6 independent runs per arm per case, models intra-case correlation (`--icc`, Kish's design effect) so you know when more independent cases are required rather than extra replicates of the same cases, and computes case-level paired sign-flip p-values (exact up to `16` cases) plus anytime-valid e-values (Ville's inequality) so streaming checks control Type I error under sequential peeking.
6. **Error-analysis refinement loop with guardrails.** Separates target metrics from safety guardrails (`false_positives`, `clean_specificity`, `harmful_fixes`) so a change cannot pass by trading accuracy for false alarms. By default (`--guardrail-non-inferiority-margin 0.0`), any increase in false-positive rate or drop in clean-case pass rate fails a powered run as a `regression`. Passing `--guardrail-non-inferiority-margin <delta>` (up to `0.2`) allows bounded one-sided non-inferiority on false-positive rates and clean specificity so a minor noisy blip does not block an otherwise clear win—while keeping `harmful_fixes`, missing clean-negative trials, and eligibility for `precision_supported` strictly unrelaxed.
7. **Clean-room harness parity preflight.** Runs a 1-trial dry check per arm/harness before launching full replicate batches, confirming read-only search/read tools work without unintended denials, snapshots stay unchanged, no unauthorized MCP calls or hooks fire, and any structural tool asymmetry is recorded. Declared preflight violations block `release_gate` and `sequential-check` promotion.

## CLI subcommands (`scripts/eval_bench.py`)

| Subcommand | Purpose | Key flags |
|---|---|---|
| `mine-history` | Mine candidate `(intro -> fix)` pairs from Git history | `--repo`, `--match-mode {conventional,broad}`, `--verify-test-cmd`, `--verify-limit`, `--verify-timeout` |
| `sanity-gate` | Audit suite balance, dummy checks, ceiling saturation, and item difficulty | `--suite`, `--weak-recall`, `--max-weak-recall`, `--pilot-results` |
| `plan-replicates` | Compute replicates/cases required for target power under optional ICC | `--target-lift`, `--cases`, `--baseline-rate`, `--icc`, `--paired-corr`, `--from-pilot` |
| `audit-sample` | Draw a deterministic stratified sample for manual grading audit | `--results`, `--size`, `--seed`, `--strata {split_and_outcome,split,lang}` |
| `calibrate-grader` | Calibrate noisy automated grader prevalence (Rogan-Gladen + PPI++) | `--input`, `--alpha` |
| `score-ab` | Score multi-replicate A/B results with CIs, p-values, e-values, FDR, guardrails, and optional ensemble or non-inferiority checks | `--results`, `--suite-role {dev_diagnostic,release_gate}`, `--betting {mixture,agrapa,hedged_capital}`, `--f-beta`, `--ensemble-draw`, `--ensemble-mode {pure,hybrid}`, `--non-inferiority-margin`, `--guardrail-non-inferiority-margin`, `--min-cost-reduction` |
| `sequential-check` | Anytime-valid early-stopping check across streaming case batches (`stop_supported`, `stop_regression`, `continue`) | `--results`, `--split {all,dev,heldout}`, `--margin`, `--alpha`, `--suite-role`, `--betting`, `--guardrail-non-inferiority-margin` |
| `report` | Generate a zero-dependency interactive HTML report with charts, flip table, and power/ICC explorer | `--results`, `--out`, `--suite`, `--weak-recall`, `--suite-role`, `--non-inferiority-margin`, `--guardrail-non-inferiority-margin` |

### Exit codes

- `0`: ran clean and all gates passed / verdict supported (`supported`, `precision_supported`, `efficiency_supported`, or `stop_supported`).
- `1`: ran clean and flagged a gate failure, ceiling saturation, `regression`, `stop_regression`, `directional_positive`, `underpowered`, `inconclusive`, or `continue` outcome (or empty `mine-history` / `audit-sample` output, unreachable `plan-replicates` power, or uncalibrated grader input).
- `2`: invalid input or unable to run.

> **Note on `report`:** `eval_bench.py report` always exits `0` once the HTML file is written, regardless of verdict or `--suite` sanity-gate status. For automated CI or release gating, check the exit code of `score-ab`, `sanity-gate`, or `sequential-check`.

## Suite tiers and input files

- **`dev_diagnostic` vs. `release_gate` (`--suite-role`):** Use `dev_diagnostic` during exploratory iteration; use `release_gate` before merging behavioral changes to enforce cluster-robust and case-count promotion checks across splits.
- **`suite.json`:** Declares cases with `id`, `split` (`dev` | `heldout`), `expected_verdict` (`has-issues` | `good`), `oracle_defects`, and optional `context_sufficient`, `weak_hits`/`weak_trials`, and `strong_hits`/`strong_trials`.
- **`results.json`:** Declares per-defect arm hit/trial counts (`defects`), optional `preflight` clean-room parity metadata, optional `clean_cases`, `guardrails`, per-row or aggregate `cost`, and optional `paired_counts` (for Tango paired non-inferiority).
- **`calibration.json`:** Declares paired human/grader labels plus unlabeled grader scores for PPI++, or confusion-matrix summary counts for Rogan-Gladen calibration.

See `SKILL.md` for the complete JSON field definitions.
