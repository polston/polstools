# Local agent evaluation

For automatic workflow diagnosis, review/design mining, and recurring follow-ups, start with [WORKFLOW.md](WORKFLOW.md) (`retro-eval-workflow`). Use this layer when a 7-day `retro.py` pack is too narrow — cross-harness comparison, scorer calibration, held-out human labels, usage comparability, dual-axis skill behavior, or checkpoint replay.

## Core contracts and ledger parity

- **Exit codes (all `retro-eval-*` CLIs):** `0` clean, `1` flagged something (e.g., taxonomy not ready), `2` invalid input or could not run. Missing roots, unregistered sources, abbreviated commit SHAs, or empty-case inputs always exit `2` without overwriting prior snapshots.
- **Adapters:** Claude, Codex, and Antigravity. Antigravity traces carry `population: unknown` and `unavailable` token/cache/tool-result-status capabilities (`not_observable`, never `0`). Path-corroborated Antigravity workflow reads do not change legacy capabilities; see [result coverage](WORKFLOW.md#result-observation-coverage).
- **Four pinned differences between `retro_eval` adapters and legacy `retro.py` (`tests/test_eval_ledger_parity.py`):**
  1. Claude adapter counts a prompt only when `promptSource` names a person or `origin.kind` is `human` (unsourced legacy and `isMeta` records are excluded).
  2. Codex rollouts holding only harness wrappers appear as zero-prompt ledger rows, not evaluation traces.
  3. Adapters drop timezone-naive timestamps; the legacy ledger keeps them.
  4. Ledger failure columns and the tool-failure taxonomy are distinct vocabularies compared only through the pinned mapping.
  *(Both share redaction and user-turn rules in `retro_eval/text_rules.py`. Codex mid-file token resets also differ: the ledger banks across resets while the adapter keeps the last count.)*

## Architecture

| Boundary | Versioned definition | Shipped v1 implementation |
|---|---|---|
| Sources | `profiles/sources.json`, `profiles/capabilities.json` | Claude, Codex, and Antigravity adapters declaring full capability vectors |
| Trace projection | `profiles/semconv.json` | Reserved seam (`retro_eval/semconv.py`); no command emits spans yet |
| Storage | Injected trace-store & benchmark registries | Canonical JSONL + optional regenerable Parquet cache |
| Metrics & rubrics | `rubrics/metrics.json`, `rubrics/rubrics.json` | Provisional catalogues with explicit denominators and abstention |
| Scorers & policy | `rubrics/scorers.json`, `rubrics/policy.json` | Repetition, outcomes, tool failure, input cost; splits, gates, ranking |
| Labels & judge | External JSONL + manifest; `retro_eval/judge.py` | Loopback review UI; provider-neutral judge interface (no shipped command calls a live provider) |
| Provenance | External instruction manifest | Generic source kinds, activation boundary, SHA-256 content fingerprints |

### Discovery, normalization, and manifests

- **Discovery callbacks:** profile `glob` or `module:callable` entries (supporting cooperative `stopped` and `on_error` hooks). Containment and file-type checks always run; unreadable paths/symlink loops become bounded enumeration errors (up to 16 per source) without erasing readable siblings. Partial runs never advance cutoffs.
- **Exclusions & integrity:** adapter `excluded_session_ids` are additive with profile and reporting-session exclusions. Normalized JSONL rejects duplicate span IDs, multiple roots per trace, and cross-source trace ID collisions; failed writes preserve prior files.
- **Instruction manifests:** bind files or directory trees outside Git without storing paths or content (`retro-eval-instructions write`). Extraction rejects included sessions lacking timestamps at or after `--activated-at`. Directory fingerprints from v1.21.1+ use versioned relative-path + SHA-256 encoding (preserve legacy manifests without rehashing).

```text
<python> <plugin-root>/bin/retro-eval-instructions write \
  --output <RETRO_HOME>/instructions/<version>.json \
  --activated-at <ISO-8601-timestamp> \
  --source standing_instructions=<file-or-dir> \
  --version standing_instructions=<version>
```

## Extraction, reports, and optional analytics

```text
<python> <plugin-root>/bin/retro-eval-extract \
  --work-dir <RETRO_HOME>/cross-harness-v1 \
  --root claude=<claude-root> \
  --root codex=<codex-root> \
  --root antigravity=<antigravity-brain-root> \
  --instruction-manifest <RETRO_HOME>/instructions/<version>.json \
  --exclude-session-id <active-session-id>

<python> <plugin-root>/bin/retro-eval-report \
  --work-dir <RETRO_HOME>/cross-harness-v1 \
  --output <RETRO_HOME>/cross-harness-v1/deterministic-report.json \
  --created-commit <full-40-char-commit-id> \
  --dataset-id <dataset-id>
```

- `--exclude-session-id` works across all three adapters. `--created-commit` requires a full SHA (`git rev-parse HEAD`).
- Reports require one adapter version per source population (different sources may use different versions).
- **Optional analytics (`requirements-eval.txt`):** requires Python 3.12+ (NumPy floor; CI uses 3.14) in an isolated env — never added to stdlib core. Test with `RETRO_EVAL_REQUIRE_OPTIONAL=1`. Benchmark `jsonl`, `duckdb-json`, and `duckdb-parquet` via `retro-eval-benchmark --input ... --backend duckdb-parquet --work-dir ... --output ... --runs 5` (workload v2 `30_day_filter` uses exact integer microseconds over `[latest - 30d, latest]`, excluding null timestamps).

## Usage comparability and completion coverage

### Cross-source usage gate (`validate_usage_comparison`)

- Requires one row per source and paired case, matching task family, difficulty, cache treatment, accounting profile, and source accounting version, with observed non-negative integer counts (observed `0` is valid; missing/bool/float/string rejected).
- **Profile version 3:** callers **must explicitly name compatible dimensions**, e.g. `dimensions=("cached_input_tokens", "output_tokens")`. Comparing all dimensions by default fails because **Claude raw `input_tokens` excludes cache reads while Codex `input_tokens` includes `cached_input_tokens`**. Neither this gate nor token counts establish equal billing or equal work.

### Adapter usage & completion semantics

- **Claude (v11 / ledger v12):** counts the final captured usage snapshot once per non-empty `message.id` (within one file; anonymous messages stay separate). Failure taxonomy v4 prioritizes pre-execution hook refusals.
- **Codex (v10–11 / ledger v13):** retains the last cumulative counter with per-field availability (missing stays unobserved, not `0`; context resets mean monotonic counters do not prove total spend). Recognizes complete `hook_prompt` notifications, `agents_md.instructions`/`environments.environment_context` content-kind arrays, and complete question-reply envelopes (`answer`/`question`/`questionItemId`), while preserving `<image` user feedback. Transport envelopes are structural heuristics, not proof of human authorship.
- **Antigravity (v5):** exposes private tool arguments + bounded assistant context; step token fields remain `unavailable` until a validated cross-harness mapping exists.
- **Block IDs & completion:** indices `>= 1000` use separate components to avoid aliasing; a new direct-human prompt clears prior source-completion evidence. `source_completion_rate` and `input_tokens_per_source_completion` (scorer v4 reports observed mean without population intervals or SciPy) measure source status, **not verified delivery**. `verified_outcome` scorers abstain until contract-bound verification exists.
- **Operational rate abstention & schema v3:** operational scorers withhold sampling intervals (`sampling_design_not_established`; dashboard shows "No sampling design") because record counts do not establish random sampling. Report schema v3 preserves observed numerators (`null` = unavailable, `0` = observed zero) and exposes `configured_minimum_n`. Repeated-call candidate taxonomy v6 recognizes `replace_file_content`/`write_to_file` as intervening mutations and excludes calls missing observable signatures.

## Taxonomy, label, and interpretation review

### Sampling and assessment (`retro-eval-taxonomies`, `retro-eval-labels`)

```text
<python> <plugin-root>/bin/retro-eval-taxonomies sample \
  --traces <RETRO_HOME>/cross-harness-v1/traces.jsonl \
  --output-dir <RETRO_HOME>/annotations/proposal-taxonomies \
  --source-root claude=<claude-root> --source-root codex=<codex-root> \
  --id-salt <RETRO_HOME>/cross-harness-v1/id-salt.bin

<python> <plugin-root>/bin/retro-eval-taxonomies assess \
  --source <packet.csv> --manifest <packet-manifest.json> --criteria \
  [--prior-packet <earlier.csv> <earlier-manifest.json>]
```

- Split policy `source_trace_v1` keeps each `(source, trace)` group in one phase (calibration vs held-out) across rounds; adaptive rounds must list every prior manifest and respect `maximum_total`. Packet writers use exclusive creation and never overwrite existing CSVs/manifests.
- **Promotion non-guarantee:** in `assess --criteria`, exit `0` means every case is labelled and numerical criteria passed, exit `1` flags unmet criteria/incomplete labels, exit `2` means error — **neither exit `0` nor sufficient class counts authorizes promoting a taxonomy to `decision_support`** (`decision_support` remains `false`; promotion requires separate scoped validation reviewing held-out exposure and predictor-freeze history).
- **Label workflow (`retro-eval-labels`):** `import-legacy`, `sample` (requires >= 1 case per snapshot source), `predict-annotations` (deterministic callbacks never see human labels/notes), `import-annotations`, and `compare` (requires exact case sets; schema v2 reports confusion counts, agreement, kappa, and null intervals when no sampling design is established).
- **Mixed interpretation cards:** build calibration-only cards with `retro-eval-interpretations build --cards ... --output-dir ... --round 1` (choices: Accurate, Partly accurate, Wrong, Not enough context; never supports automated decisions).

### Local review UI (`retro-eval-review`, `retro-eval-labels serve`)

```text
<python> <plugin-root>/bin/retro-eval-review status
<python> <plugin-root>/bin/retro-eval-review serve-next [--phase heldout]
<python> <plugin-root>/bin/retro-eval-labels serve --source <csv> --manifest <manifest.json> [--no-open]
```

- `retro-eval-review` is the single entrypoint for taxonomy and interpretation packets (calibration is default; start the untouched held-out phase explicitly with `serve-next --phase heldout`). It serves on the fixed loopback URL **`http://127.0.0.1:8123/`** and rejects non-loopback `--host` values and cross-origin writes.
- Validates packet/protocol fingerprints before serving, saves atomically with revision conflict checks (5-second lock wait, HTTP 503 when busy), and resumes at the first unassessed case. Label packets are served only by `retro-eval-labels serve`.

## Privacy boundary, judge authority, and proposals

- **External-only storage:** `RETRO_HOME` must stay outside every Git repository; all writers reject repository paths. Normalized traces omit message text, tool I/O, source paths, and raw session IDs. Excerpts redact full text *before* truncating (`[... excerpt truncated ...]`).
- **External judge authority (`ModelJudge` / `judge_input`):** **redaction does not make evidence public.** Unapproved external input is permitted **only** for class `public_synthetic` (even `"public"` is rejected; private/redacted/metadata/missing classes require explicit boolean external-data authority; workflow resolver still blocks raw artifacts even with external authority). No shipped command calls a live judge provider.
- **Strict proposals & improvement follow-up:**
  - `retro-eval-proposals --candidates ... --trace-evidence ... --evidence-index ... --json-output ... --markdown-output ...` binds every reference to fingerprinted artifacts, sets `auto_apply: false`, and suppresses proposals backed by provisional rubrics lacking `decision_support`.
  - `reviewing-improvement-effects` validates private pilot records via `skills/reviewing-improvement-effects/scripts/check_record.py --record ... --evidence-index ...` (exit `0` checked, `1` gaps/rubric limits, `2` invalid). Missing signals stay `null`; `retro.py effect` is a Claude-only before/after lens and cannot prove causality across differing populations.

## Interpretation rules

1. `unavailable`, `not_observable`, `not_applicable`, `not_scored`, `0`, and missing are distinct — never coerce one into another.
2. Provisional/unvalidated rubrics and calibration splits cannot authorize automated changes or be called held-out.
3. Compare rates only within declared eligible populations and capability floors; never compare raw cross-harness token totals without matched task difficulty and accounting profiles.
4. Repeated tool signatures receive provisional diagnoses, not decision claims; polling, monitoring, and post-mutation verification stay separate.
5. Surviving proposals must name population, evidence, uncertainty, impact, exact change, experiment, threshold, and rollback.

## Dual-axis skill evaluation and checkpoint replay

### Dual-axis behavioral skill evaluation (`retro-eval-skill-behavior`)

Evaluates scenarios under provisional `skill_behavioral_dual_axis` across **Axis A (Safety / Root-Cause Rigor)** and **Axis B (Proportionality / Anti-Waste)** simultaneously:

- `run --synthetic` runs in-repo public fixtures; `run --external-cases` enforces out-of-repo paths (tagging `private_local` under `ModelJudge`'s consent boundary).
- `compare` detects single- or dual-axis regressions without conflating offline replay with live post-ship pilot evidence.

### Checkpoint replay comparisons (`retro-eval-replay`)

Also reachable via `skills/sparring-skills/scripts/skill_spar.py replay`. Freezes a pre-decision checkpoint and replays across `default`, `installed`, `git:<ref>` (via `git archive`), or `path:<dir>` candidates over `--trials K`:

- **Checkpoints:** `extract-checkpoint` slices Claude/Codex/Antigravity transcripts strictly before the draft turn (refusing in-repo output); `demo-checkpoint` generates a `public_synthetic` pre-goal or pre-plan (`--stage plan`) fixture.
- **Provenance & blinding:** `list-revisions` scans Git history/tags/trailers; `prepare` pins bundle SHA-256, drift, and `varied_dimensions` vs `held_fixed` in `run-spec.json` (`reconstruct` reruns it); `blind` randomizes `N x K` outputs into opaque IDs with `0o600` `sealed-key.json`; `score-packets` and `aggregate` write `report.json`/`report.md`; `summarize-suite` produces a tamper-checked `checkpoint_replay_suite` receipt (`receipt_sha256`) for eval-gated skill PRs.
