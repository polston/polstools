# ADR 0004: Portable blinded adequacy review from one versioned contract

- **Status:** Accepted
- **Date:** 2026-08-25 (updated through 2026-12-01 for paired lenses and Stage-2 verification)

## Context

Code and design reviews run across Claude Code, Codex, and Antigravity, each with its own subagent transport. Earlier harness-specific review prompts drifted in what reviewers saw, how findings were clustered, and what blocked a clean verdict. Reviewers also suffered from confirmation bias when given author rationale or progress logs, high false-alarm rates on clean diffs, and silent blind spots on diff-only context gaps or unchecked runtime behavior.

## Decision

Separate canonical review policy from harness transport and deterministic aggregation:

1. **One versioned contract (`contract-v1.json`).** Inputs, reviewer lenses, prompts, output schemas, agreement thresholds, severity ranking, caps, and TUI-native card rendering live in a single JSON contract beside `plugins/p/skills/adequacy-review/SKILL.md`.
2. **Thin harness adapters under `references/`.** `claude-code.md`, `codex.md`, and `antigravity.md` own only native subagent spawn, wait, model selection, and temporary-file transfer. Adapters never restate review policy.
3. **Deterministic stdlib helper under `scripts/`.** `adequacy_review.py` validates the contract, builds canonical blinded reviewer packets, binds requests and ordered results with digests (rejecting stale, partial, reordered, or excess inputs), validates single-line output safety, and deterministically distills/renders the report.
4. **Paired 2+2 lenses with 1-hop grounding.** Cold reviewers receive no conversation history or author rationale, with evolving plans, progress, and prior reviews excluded from both target and grounding. At `reviewers >= 4`, reviewers split into 2 Core (spec alignment, boundaries) and 2 Operational (state transitions, CWD/OS portability, non-idempotent toggles, fail-open exits) lenses, each instructed to inspect 1-hop callers/callees/configs and supply a `concrete_trigger` for blocking severities. Every reviewer must disclose unchecked runtime or spec behavior.
5. **Stage-2 Adversarial Skeptical Verifier & uncapped blocking bugs.** The Stage-2 distiller semantically clusters paraphrased root causes and adversarially checks critical/important clusters against the target code (`confirmed`, `downgrade_to_suggestion`, `refuted`) — promoting verified single-reviewer catches (`1/N, verified`) and filtering refuted false alarms without adding extra agent calls. Agreed blocking (`critical`/`important`) findings are never truncated; only suggestions remain capped.
6. **Never execute reviewed code on the host from the helper.** The helper is strictly non-executing; reviewers disclose anything they cannot safely verify in an isolated sandbox.

## Alternatives rejected

- **Duplicating prompts and ranking rules in per-harness skill files:** causes silent policy drift across harnesses.
- **Keying agreement on reviewer-authored strings:** misses paraphrased duplicates of the same root cause.
- **Showing author rationale or conversation history to reviewers:** biases reviewers toward confirming the author's framing instead of checking the code against requirements.
- **Diff-only homogeneous reviewers without skeptical verification:** missed ~45% of historical bugs needing 1-hop context and over-flagged clean commits in multi-case benchmarks.

## Consequences

- This contract/references/scripts split is the repository convention for complex cross-harness skills.
- Policy changes happen in one versioned file, apply across all three harnesses, and are tested with deterministic fixtures plus multi-case blinded benchmarks before merge.
