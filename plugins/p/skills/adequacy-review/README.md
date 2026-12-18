# Adequacy Review

Multi-reviewer code and design review with hidden author rationale, surrounding codebase checks, and one versioned contract across **Claude Code**, **Codex**, and **Antigravity**.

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
| `spec:<path>` | No | A requirements-only specification the target must satisfy (must exclude author rationale, progress logs, prior reviews, and remediation history). If omitted, reviewers infer intended behavior from docstrings, types, names, and tests. |
| `exclude:<path>` | No (repeatable) | Paths containing author rationale, progress, prior reviews, or remediation history. Excluded from surrounding codebase checks and, for Git ranges, appended to the target via `:(exclude)` pathspecs. |
| Reviewer count | No | Defaults to `4` (configured in `contract-v1.json`; specify in the request or pass `-k`/`--reviewers` to the helper). Setting `4` or more enables the paired Core + Operational lenses. |

### Examples

```text
/p:adequacy-review main..HEAD
/p:adequacy-review plugins/p/bin/p-update spec:docs/spec.md exclude:docs/notes.md
$p:adequacy-review HEAD~3..HEAD exclude:CHANGELOG.md
```

## How it works

All review rules live in `contract-v1.json`. A Python helper (`scripts/adequacy_review.py`) builds the prompts, checks response integrity with SHA-256 digests, and produces the final report, while each tool-specific adapter (`references/claude-code.md`, `references/codex.md`, `references/antigravity.md`) only runs native subagents.

```mermaid
flowchart TD
    A["You ask for a review<br/>(file, directory, or Git range; optional spec, exclusions; default 4 reviewers)"] --> B["Prepare blinded prompts<br/>Hide conversation history and excluded notes.<br/>Lock the inputs so responses cannot be mixed up."]

    subgraph Core["Core check (2 of 4 default reviewers; sole check if under 4)"]
        C1["Reviewer 1<br/>Checks spec fit, callers, config, and edge cases"]
        C2["Reviewer 2<br/>Checks spec fit, callers, config, and edge cases"]
    end

    subgraph Ops["Operational check (2 of 4 default reviewers; added at 4+)"]
        O1["Reviewer 3<br/>Checks state bugs, OS quirks, and silent failures"]
        O2["Reviewer 4<br/>Checks state bugs, OS quirks, and silent failures"]
    end

    B --> C1
    B --> C2
    B --> O1
    B --> O2

    C1 --> D["Collect and validate responses<br/>Confirm every reviewer returned complete structured findings"]
    C2 --> D
    O1 --> D
    O2 --> D

    D --> V["Verify with one blinded reader (Stage 2)<br/>1. Group duplicate findings across reviewers<br/>2. Check critical or important claims line-by-line against code"]

    V --> E["Assemble the final report<br/>Confirm every reviewer finding is accounted for"]

    E --> R1{"What survived<br/>verification?"}
    R1 -- "Confirmed blocking bug<br/>(verified in code, or 2+ blocking)" --> S1["Fix first<br/>Blocking bugs, plus any<br/>2+ agreed suggestions"]
    R1 -- "Only 2+ agreed suggestions<br/>(no confirmed blocking bugs)" --> S1B["Marked Clean +<br/>Agreed suggestions (non-blocking)"]
    R1 -- "No agreed or verified findings" --> S1C["Marked Clean +<br/>Fix first: None."]
    R1 -- "1 reviewer (unconfirmed)<br/>or downgraded to suggestion" --> S2["Single-reviewer / contested"]
    R1 -- "Refuted in code or<br/>downgraded to suggestion" --> S3["Filtered / downgraded by verification<br/>(shown only if any; cites code reason)"]
    E --> S4["Summary, Not checked,<br/>and Reviewer verdicts"]
```

### Why the pipeline is shaped this way

1. **Blinding removes author framing.** Reviewers start with no conversation history and never see commit messages, author rationale, or progress logs.
2. **Two complementary review angles (when using 4+ reviewers).** Half the reviewers (rounding up for the core check on odd counts) check specification alignment, neighboring callers and configs, and error or boundary paths; the rest check operational failure modes (state-transition bugs such as blind toggles or partial-failure leftovers, working-directory or OS assumptions, silent fail-open exits, and workarounds).
3. **Evidence required for blocking findings.** Reviewers are instructed to mark a finding `critical` or `important` only when they can name a concrete trigger — a specific, realistic input, state sequence, or environment condition that causes the bug.
4. **Independent second-stage verification (Stage 2).** One blinded reader merges paraphrased duplicates across reviewers and checks the code line-by-line for every `critical` or `important` claim:
   - **Confirmed bugs** stay in **Fix first** — including single-reviewer catches once verified in the code.
   - **Defensive polish** gets downgraded to a non-blocking suggestion in **Single-reviewer / contested**, with the reason logged under **Filtered / downgraded by verification**.
   - **Factually wrong claims** (or behavior already guarded in code) are filtered out into an audit trail citing the code.
5. **Integrity-checked final assembly.** The helper checks SHA-256 digests so stale, missing, reordered, or extra responses are rejected before building the report, and the skill instructions tell the assistant to show the finished report verbatim without re-ranking findings.

## Reading the report

| Section | Meaning |
|---|---|
| `Clean:` line *(top of report)* | Printed above `Summary` whenever zero `critical` or `important` findings reached 2+ blocking agreement (without being refuted or downgraded) or passed Stage-2 verification. |
| `Summary` | Verdict tally, count and severity breakdown of agreed/verified findings, and single-reviewer count. |
| `Fix first (agreed by 2+ reviewers)` | Blocking defects (2+ blocking unless refuted or downgraded, plus verified single-reviewer catches), plus any `2+`-agreed suggestions when blocking defects exist. `critical` and `important` entries are never truncated; `suggestion` entries past the `5`-item section cap move to an omission count and `Omitted:` title index. Prints `None.` if there are zero `2+`-agreed or promoted findings. |
| `Agreed suggestions (2+ reviewers; non-blocking)` | Replaces the `Fix first` heading when zero blocking defects remain and only `2+`-agreed non-blocking `suggestion` items exist (capped at `5`, with an `Omitted:` title index if exceeded). |
| `Single-reviewer / contested` | Unpromoted single-reviewer findings and findings downgraded to suggestions (even if 2+ reviewers raised them; capped at `5`, with an `Omitted:` title index if exceeded). |
| `Filtered / downgraded by verification` | Shown only when Stage 2 refuted or downgraded a finding, citing the factual basis. |
| `Not checked` | Deduplicated runtime, integration, or external-contract behavior reviewers could not verify (capped at `5`, with an `Omitted:` index of clipped items if exceeded). |
| `Reviewer verdicts` | Per-reviewer `good` / `has-issues` summary. |

## Safety and cross-harness notes

- **No host execution:** `scripts/adequacy_review.py` never runs reviewed code. Reviewer prompts forbid host execution and allow a small confirmation only inside an isolated harness sandbox; otherwise reviewers reason by reading and list gaps under `Not checked`.
- **Single-pass review (bound re-reviews):** `adequacy-review` is a single-pass check, not an unbounded fix-and-recheck loop. If you fix findings and re-run it, stop after `1–2` passes, and never treat a `Clean:` result on a repeated pass of the same ensemble as proof that all design flaws are gone—identical passes hit correlated blind spots.
- **Shared contract across harnesses:** `references/claude-code.md`, `references/codex.md`, and `references/antigravity.md` use each harness's native parallel subagents while calling the exact same contract and Python helper (model defaults still depend on each harness adapter). See also [ADR 0004](https://github.com/polston/polstools/blob/main/docs/adr/0004-portable-blinded-adequacy-review.md).
