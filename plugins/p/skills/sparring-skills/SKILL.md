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

Infer context read-only (conversation, active plan/goal, git branch, tracked
diff) and run `<python> <skill-root>/scripts/skill_spar.py resolve-defaults`
with observed inputs. Ask at most one concise question if it exits 1.

- Follow `contract-v1.json`: a discussed/edited skill runs single-stage; an
  existing plan starts at `writing-goals`; tasks without a plan route by
  dominant uncertainty (`--start-with {auto,plan,goal,goal-plan}`, observable
  flags `--acceptance-concrete` / `--design-uncertain` /
  `--finish-line-unsettled`), surfacing `route_rationale`:

| Route | Dominant uncertainty | Why it starts here |
|---|---|---|
| `plan -> goal` | Design / architecture | Multi-module or open-ended work settles *how* in `writing-plans` before drafting `/goal`. |
| `goal`-only | Execution / verification | Concrete narrow checks (failing test, mechanical edit) skip a 4-worker planning round. |
| `goal -> plan` | Finish line / trade-offs | Unsettled stopping criteria lock the done-contract first so planning works backward from it. |

- If `recursive_guard` is true, produce the artifact directly without nested workers.
- Stage candidate edits outside the repo for `edit-gate`. Pause on contested
  Stage 1 verdicts or before executing the winning application goal; keep
  application-goal approval separate from skill publication approval.

## Procedure

1. Ground the brief once read-only; pick an external work directory outside every Git repo.
2. Identify the active harness from session context. Read exactly one adapter:
   - Claude Code: `references/claude-code.md`
   - Codex: `references/codex.md`
   - Antigravity: `references/antigravity.md`
3. Follow that adapter: `init`, parallel isolated workers, `anonymize`,
   `judge-packet`, cold comparative judges, and `unblind-score`.
4. When a comparison finds actionable feedback for any participating skill
   (including `sparring-skills`), tighten prose first, add a regression check,
   run `edit-gate`, and run `publish-feedback` to resolve the owning repo and
   check open PRs/issues:
   - Ready edit passing `edit-gate`: include the publication-safe motivating
     artifact difference and regression check; open a PR or link an existing
     matching PR when authorized, or ask once for that specific PR.
   - Needs another experiment: state what evidence is missing and open or link
     a tracking issue when authorized (or ask once).
   - No actionable finding: finish without creating paperwork.
5. End with a terminal summary giving any PR or issue link and who acts next.
   On chained stages, pass `chain-advance`'s promoted artifact via
   `--context-file` to the next `init` without judge commentary, and hand off
   the pilot draft to `reviewing-improvement-effects` after execution.
6. For multi-revision, cross-harness, or multi-trial checkpoint replays, use
   `skill_spar.py replay` (or `<plugin-root>/bin/retro-eval-replay`): freeze a
   pre-draft checkpoint (`extract-checkpoint` or `demo-checkpoint`), `prepare`
   alternatives (`default`, `installed`, `git:<ref>`, `path:<dir>`) with
   `--trials K`, run isolated workers, then `blind`, `score-packets`, and
   `aggregate` for per-criterion distributions and provenance.
