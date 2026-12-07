# Adequacy Review

Blinded, grounded multi-reviewer code and design review that runs from one versioned contract across **Claude Code**, **Codex**, and **Antigravity**.

It catches reinvention, over-complex choices, subtle specification mismatches, operational/state-transition bugs, and documentation drift without letting conversation history or author rationale bias the reviewers.

## When to use it

- **Use `adequacy-review`** before merging a non-trivial PR, after implementing a feature or refactor, or when reviewing a standalone file, directory, or Git commit range.
- **Skip it** for trivial typo fixes, formatting-only diffs, or runtime performance profiling (the helper never executes reviewed code on the host).

## How to invoke

- **Claude Code / Antigravity:** `/p:adequacy-review <target> [spec:<path>] [exclude:<path>...]`
- **Codex:** `$p:adequacy-review <target> [spec:<path>] [exclude:<path>...]`

### Arguments

| Argument | Required | Description |
|---|---|---|
| `<target>` | Yes | A file path, directory path, or Git range (e.g., `main..HEAD`). For a Git range whose right side looks like a filename, append ` --`; for a file path containing `..`, prefix with `./`. |
| `spec:<path>` | No | A sealed requirements-only specification the target must satisfy. Must exclude author rationale, progress logs, prior reviews, and remediation history. If omitted, reviewers infer intended behavior from docstrings, types, names, and tests. |
| `exclude:<path>` | No (repeatable) | Paths containing author rationale, progress, prior reviews, or remediation history. Excluded from both the diff (via Git `:(exclude)` pathspecs) and repository grounding. |
| Reviewer count | No | Defaults to `4` (configured in `contract-v1.json`). Setting `4` or more enables the paired Core + Operational lenses. |

### Examples

```text
/p:adequacy-review main..HEAD
/p:adequacy-review plugins/p/bin/p-update spec:docs/spec.md exclude:docs/notes.md
$p:adequacy-review HEAD~3..HEAD exclude:CHANGELOG.md
```

## How it works

All review policy lives in `contract-v1.json`. The deterministic helper (`scripts/adequacy_review.py`) renders prompts, binds every stage with SHA-256 digests, and produces the final report; thin harness adapters (`references/claude-code.md`, `references/codex.md`, `references/antigravity.md`) handle only native subagent transport.

```mermaid
flowchart TD
    A["Operator invokes adequacy-review<br/>(target, optional spec, exclusions, reviewers=4)"] --> B["Stage 0: adequacy_review.py packet<br/>Appends Git :(exclude) pathspecs<br/>Hashes contract + inputs -> run_id & request_ids"]

    B --> C1["Core Reviewer 1<br/>(blinded, read-only)"]
    B --> C2["Core Reviewer 2<br/>(blinded, read-only)"]
    B --> O1["Operational Reviewer 3<br/>(blinded, read-only)"]
    B --> O2["Operational Reviewer 4<br/>(blinded, read-only)"]

    C1 -. "GROUND 1-hop callers/callees/configs<br/>TRACE boundaries, errors, OS assumptions" .- C2
    O1 -. "CHALLENGE state, CWD/OS, fail-open exits<br/>QUESTION workarounds & error boundaries" .- O2

    C1 --> D["Stage 1 validation: adequacy_review.py distiller-packet<br/>Checks count, canonical order, schema, request_ids<br/>Computes reviews_sha256"]
    C2 --> D
    O1 --> D
    O2 --> D

    D --> V["Stage 2: Adversarial Skeptical Verifier<br/>(1 blinded read-only subagent)<br/>1. Semantically clusters paraphrased findings<br/>2. Checks critical/important clusters line-by-line against code"]

    V --> E["Stage 3: adequacy_review.py distill (deterministic)<br/>Verifies reviews_sha256 & 1-to-1 finding coverage"]

    E --> R1{"Verification &<br/>agreement"}
    R1 -- "confirmed blocking (2+ or 1/N promoted)<br/>or 2+ agreed suggestion" --> S1["Fix first<br/>(capped at 5 total;<br/>critical/important uncapped)"]
    R1 -- "downgrade_to_suggestion<br/>or unpromoted 1-reviewer" --> S2["Single-reviewer / contested<br/>(capped at 5)"]
    R1 -- "refuted (or downgraded record)" --> S3["Filtered / downgraded by verification<br/>(audit trail with 1-line code reason)"]
    E --> S4["Not checked (deduped, capped at 5)<br/>+ Summary & Reviewer verdicts"]
```

### Why the pipeline is shaped this way

1. **Blinding prevents confirmation bias.** Reviewers are launched cold with zero conversation history and never see commit messages, author rationale, or progress logs.
2. **Paired 2+2 lenses (`reviewers >= 4`).** Half the ensemble checks specification alignment, 1-hop repository grounding, and boundary/error traces; the other half hunts operational failures (non-idempotent toggles, CWD/OS coupling, silent fail-open exits, and questionable workarounds).
3. **Strict severity calibration.** A reviewer may mark a finding `critical` or `important` only when it provides a `concrete_trigger` — a realistic input, state sequence, or environment condition that causes real breakage.
4. **Adversarial Stage-2 verification.** A single blinded verifier semantically merges paraphrased findings across reviewers and inspects the target code line-by-line for every blocking cluster:
   - `confirmed`: keeps agreed bugs and promotes verified single-reviewer catches (`1/N, verified`) into **Fix first**.
   - `downgrade_to_suggestion`: moves defensive hardening or polish down to `suggestion` and logs why.
   - `refuted`: removes factually wrong or already-guarded claims from active findings and logs the reason.
5. **Digest-bound determinism.** `adequacy_review.py` rejects stale, missing, reordered, or extra reviewer responses before rendering, and reports `distilled` verbatim so the parent session cannot editorialize or re-rank findings.

## Reading the report

| Section | Meaning |
|---|---|
| `Summary` | Verdict tally, count and severity breakdown of agreed/verified findings, and single-reviewer count. |
| `Fix first (agreed by 2+ reviewers)` | Blocking defects confirmed by Stage 2 (including `1/N, verified` promotions) plus any finding agreed by `2+` reviewers. `critical` and `important` entries are never truncated by the cap; when none exist, the report prints a clean line. |
| `Single-reviewer / contested` | Unpromoted single-reviewer findings and downgraded suggestions (capped at 5). |
| `Filtered / downgraded by verification` | Shown when Stage 2 refuted or downgraded any cluster, citing the factual basis. |
| `Not checked` | Deduplicated runtime, integration, or external-contract behavior reviewers could not verify (capped at 5). |
| `Reviewer verdicts` | Per-reviewer `good` / `has-issues` summary. |

## Safety and cross-harness notes

- **No host execution:** `scripts/adequacy_review.py` never runs reviewed code. Reviewers may run a small confirmation only inside an isolated harness sandbox; otherwise they reason by reading and list gaps under `Not checked`.
- **Cross-harness parity:** `references/claude-code.md`, `references/codex.md`, and `references/antigravity.md` use each harness's native parallel subagents while calling the exact same contract and Python helper. See also [ADR 0004](https://github.com/polston/polstools/blob/main/docs/adr/0004-portable-blinded-adequacy-review.md).
