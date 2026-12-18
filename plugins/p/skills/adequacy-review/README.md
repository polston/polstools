# Adequacy Review

Multi-reviewer code and design review with hidden author rationale, 1-hop repository checks, and one versioned contract across **Claude Code**, **Codex**, and **Antigravity**.

It inspects diffs, files, or directories for reinvention, unnecessary complexity, specification mismatches, operational/state-transition bugs, and documentation drift while hiding conversation history and author rationale from the reviewers.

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
| `exclude:<path>` | No (repeatable) | Paths containing author rationale, progress, prior reviews, or remediation history. Excluded from repository grounding and, for Git ranges, appended to the target via `:(exclude)` pathspecs. |
| Reviewer count | No | Defaults to `4` (configured in `contract-v1.json`; specify in the request or pass `-k`/`--reviewers` to the helper). Setting `4` or more enables the paired Core + Operational lenses. |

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
    A["Operator invokes adequacy-review<br/>(target, optional spec, exclusions, reviewers=4)"] --> B["Stage 0: adequacy_review.py packet<br/>Applies exclusions (Git :(exclude) for ranges)<br/>Hashes contract + inputs -> run_id & request_ids"]

    subgraph Core["Core lens (2 reviewers): GROUND 1-hop callers/configs · TRACE boundaries & errors"]
        C1["Core Reviewer 1<br/>(blinded, read-only)"]
        C2["Core Reviewer 2<br/>(blinded, read-only)"]
    end

    subgraph Ops["Operational lens (2 reviewers): CHALLENGE state, CWD/OS, fail-open · QUESTION workarounds"]
        O1["Operational Reviewer 3<br/>(blinded, read-only)"]
        O2["Operational Reviewer 4<br/>(blinded, read-only)"]
    end

    B --> C1
    B --> C2
    B --> O1
    B --> O2

    C1 --> D["Stage 1 validation: adequacy_review.py distiller-packet<br/>Checks count, canonical order, schema, request_ids<br/>Computes reviews_sha256"]
    C2 --> D
    O1 --> D
    O2 --> D

    D --> V["Stage 2: Verifier<br/>(1 blinded read-only subagent)<br/>1. Semantically clusters paraphrased findings<br/>2. Checks critical/important clusters line-by-line against code"]

    V --> E["Stage 3: adequacy_review.py distill (deterministic)<br/>Verifies reviews_sha256 & 1-to-1 finding coverage"]

    E --> R1{"Verification &<br/>agreement"}
    R1 -- "confirmed blocking (2+ or 1/N, verified)<br/>(+ any 2+ suggestions if present)" --> S1["Fix first (agreed by 2+ reviewers)<br/>(cap 5, critical/important uncapped;<br/>+ Omitted: title index if capped)"]
    R1 -- "only 2+ agreed suggestions<br/>(zero blocking)" --> S1B["Prepends Clean: line +<br/>Agreed suggestions (2+ reviewers; non-blocking)<br/>(cap 5 + Omitted: title index if capped)"]
    R1 -- "zero blocking &<br/>zero 2+ agreed" --> S1C["Prepends Clean: line +<br/>Fix first (agreed by 2+ reviewers):<br/>None."]
    R1 -- "downgrade_to_suggestion<br/>or unpromoted 1-reviewer" --> S2["Single-reviewer / contested<br/>(cap 5 + Omitted: title index if capped)"]
    R1 -- "refuted (or downgraded record)" --> S3["Filtered / downgraded by verification<br/>(audit trail with 1-line code reason)"]
    E --> S4["Not checked (deduped, cap 5 + Omitted:)<br/>+ Summary & Reviewer verdicts"]
```

### Why the pipeline is shaped this way

1. **Blinding removes author framing.** Reviewers are launched cold with no conversation history and never see commit messages, author rationale, or progress logs.
2. **Paired 2+2 lenses (`reviewers >= 4`).** Half the ensemble checks specification alignment, 1-hop repository grounding, and boundary/error traces; the other half checks operational failure modes (non-idempotent toggles, CWD/OS coupling, silent fail-open exits, and workarounds).
3. **Severity calibration.** A reviewer marks a finding `critical` or `important` only when it states a `concrete_trigger` — a specific input, state sequence, or environment condition that reproduces the issue.
4. **Stage-2 verification.** A single blinded verifier semantically merges paraphrased findings across reviewers and checks the target code line-by-line for every blocking cluster:
   - `confirmed`: keeps agreed bugs and promotes verified single-reviewer catches (`1/N, verified`) into **Fix first**.
   - `downgrade_to_suggestion`: moves defensive hardening or polish down to `suggestion` and logs why.
   - `refuted`: removes factually wrong or already-guarded claims from active findings and logs the reason.
5. **SHA-256 response verification.** `adequacy_review.py` rejects stale, missing, reordered, or extra reviewer responses before rendering, and skill instructions tell the parent session to report `distilled` verbatim without editorializing or re-ranking findings.

## Reading the report

| Section | Meaning |
|---|---|
| `Clean:` line *(top of report)* | Printed above `Summary` whenever zero `critical` or `important` findings survived agreement or Stage-2 verification. |
| `Summary` | Verdict tally, count and severity breakdown of agreed/verified findings, and single-reviewer count. |
| `Fix first (agreed by 2+ reviewers)` | Blocking defects confirmed by Stage 2 (including `1/N, verified` promotions), plus any `2+`-agreed suggestions when blocking defects exist. `critical` and `important` entries are never truncated; `suggestion` entries past the `5`-item section cap move to an omission count and `Omitted:` title index. Prints `None.` if there are zero `2+`-agreed or promoted findings. |
| `Agreed suggestions (2+ reviewers; non-blocking)` | Replaces the `Fix first` heading when zero blocking defects remain and only `2+`-agreed non-blocking `suggestion` items exist (capped at `5`, with an `Omitted:` title index if exceeded). |
| `Single-reviewer / contested` | Unpromoted single-reviewer findings and downgraded suggestions (capped at `5`, with an `Omitted:` title index if exceeded). |
| `Filtered / downgraded by verification` | Shown when Stage 2 refuted or downgraded any cluster, citing the factual basis. |
| `Not checked` | Deduplicated runtime, integration, or external-contract behavior reviewers could not verify (capped at `5`, with an `Omitted:` index of clipped items if exceeded). |
| `Reviewer verdicts` | Per-reviewer `good` / `has-issues` summary. |

## Safety and cross-harness notes

- **No host execution:** `scripts/adequacy_review.py` never runs reviewed code. Reviewer prompts forbid host execution and allow a small confirmation only inside an isolated harness sandbox; otherwise reviewers reason by reading and list gaps under `Not checked`.
- **Single-pass review (bound re-reviews):** `adequacy-review` is a single-pass check, not an unbounded fix-and-recheck loop. If you fix findings and re-run it, stop after `1–2` passes, and never treat a `Clean:` result on a repeated pass of the same ensemble as proof that all design flaws are gone—identical passes hit correlated blind spots.
- **Shared contract across harnesses:** `references/claude-code.md`, `references/codex.md`, and `references/antigravity.md` use each harness's native parallel subagents while calling the exact same contract and Python helper (model defaults still depend on each harness adapter). See also [ADR 0004](https://github.com/polston/polstools/blob/main/docs/adr/0004-portable-blinded-adequacy-review.md).
