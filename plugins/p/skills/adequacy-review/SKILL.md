---
name: adequacy-review
description: Blinded, grounded ensemble review that catches reinvention, over-complex choices, subtle specification mismatches, and documentation drift.
---

# Adequacy review

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check adequacy-review`. If it
exits 1 or 2, stop and report its output. `<plugin-root>` is the absolute path
two directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/adequacy-review`; take it from this file's own path,
never from the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

The canonical policy is `<skill-root>/contract-v1.json`; the deterministic
renderer and distiller is `<skill-root>/scripts/adequacy_review.py`. Do not
restate either in an adapter or improvise their behavior.

1. Parse the invocation arguments: the first token or tokens identify a file,
   directory, or Git range; an optional `spec:` value identifies the sealed
   requirements-only specification; zero or more `exclude:` values identify
   author-only context. Exclude author rationale, progress, prior reviews, and
   remediation history from the target itself and from repository grounding.
   For a Git range, `adequacy_review.py` idempotently appends matching
   `:(exclude)` pathspecs when rendering prompts (force Git-range handling
   on a range ending in a file-like suffix with trailing ` --`, or
   disambiguate a file containing `..` with a leading `./`).
   Never rely only on keeping the sealed spec clean.
2. Identify the active harness from session context. Read exactly one adapter:
   - Claude Code: `references/claude-code.md`
   - Codex: `references/codex.md`
   - Antigravity: `references/antigravity.md`
3. Follow that adapter with the filtered `target`, optional `spec`, inferred
   repository root, every exclusion, optional reviewer count, explicit
   `--reviewer-model`, explicit `--distiller-model`, and optional
   `--reasoning-effort`. Reject bare harness or placeholder names (`auto`,
   `default`, `inherit`, `claude`, `codex`); when intentionally matching the
   parent session model, resolve it to an explicit ID or pass
   `inherit:<explicit-model-id>`. The skill explicitly authorizes the adapter's
   native parallel subagent calls.
4. Report the helper result's `distilled` field verbatim. It already contains
   reviewer verdicts. Do not editorialize or re-rank the result.

The helper never executes reviewed code. Reviewers may execute a small trace
only through an isolated sandbox exposed by the active harness; otherwise they
must reason by reading and disclose the unchecked behavior.

`adequacy-review` is a single-pass primitive, not an unbounded fix-and-recheck
loop. Bound any caller fix -> re-review loop to 1–2 passes, and never treat a
`Clean:` result on a repeated pass of the same ensemble as proof that all
design flaws are exhausted—repeated identical passes hit correlated blind spots.
