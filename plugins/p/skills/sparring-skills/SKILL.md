---
name: sparring-skills
description: Run blinded parallel A/B skill comparisons (harness default vs. candidate skill) with context-inferred zero-argument defaults, blinded judging, anti-bloat edit gating, and multi-stage chaining.
---

# Sparring skills

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check sparring-skills`. If it
exits 1 or 2, stop and report its output. `<plugin-root>` is the absolute path
two directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/sparring-skills`; take it from this file's own path,
never from the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

After activation succeeds, run `<python> <skill-root>/scripts/check_version.py`
once before starting workers (use `--skip-version-check` or
`P_SPAR_SKIP_VERSION_CHECK=1` for offline/dev runs). Continue on exit 0; on
mismatch or lookup error, report its message and stop.

The canonical policy is `<skill-root>/contract-v1.json`; the deterministic
helper is `<skill-root>/scripts/skill_spar.py`. Do not restate policy rules or
schemas in an adapter.

## When NOT to use this skill

- Single-target code or design review: use `adequacy-review`.
- Technical diagnosis outside skill calibration: use `investigating-and-improving`.
- Post-ship tracking (`keep`/`revise`/`revert`): hand off to `reviewing-improvement-effects`.
- Trivial edits where parallel A/B workers are disproportionate overhead.

## Zero-argument defaults

On a bare invocation, infer context read-only (conversation, active plan/goal,
git branch, tracked diff) and run `<python> <skill-root>/scripts/skill_spar.py resolve-defaults`
with observed inputs. Ask at most one concise question only if `resolve-defaults` exits 1.

- Follow `contract-v1.json`: a discussed/edited skill runs single-stage; an
  existing plan starts at `writing-goals`; a task with no plan runs the default
  chain (`writing-plans` -> `chain-advance` -> `writing-goals`).
- If `recursive_guard` is true, produce the artifact directly without nested workers.
- Stage candidate edits outside the repo to run `edit-gate` without mutating it.
  Pause on contested Stage 1 verdicts or before mutating/pushing the plugin repo
  or executing the winning goal, presenting one consolidated approval summary
  (verdicts, staged edits, winning goal).

## Procedure

1. Ground the shared brief once read-only and pick an external work directory
   outside every Git repository.
2. Identify the active harness from session context. Read exactly one adapter:
   - Claude Code: `references/claude-code.md`
   - Codex: `references/codex.md`
   - Antigravity: `references/antigravity.md`
3. Follow that adapter: `init`, fresh isolated parallel workers, `anonymize`,
   `judge-packet`, fresh cold comparative judges, and `unblind-score`.
4. For generalizable improvements, tighten prose first, add a regression test,
   and run `edit-gate`; reject edits that fail.
5. For chained stages, run `chain-advance` with the promoted artifact and pass
   it via `--context-file` to the next `init` so downstream workers and judges
   inherit verified context without judge commentary. Hand off the pilot draft
   to `reviewing-improvement-effects` after execution.
