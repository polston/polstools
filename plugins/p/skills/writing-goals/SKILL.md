---
name: writing-goals
description: Draft or review bounded autonomous /goal contracts for Claude Code, Codex, or another harness, especially for unattended work and goals that churn or stop early.
---

# Writing Goals

Treat a `/goal` as the contract for one autonomous outcome, not an open-ended
backlog.

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check writing-goals`. If it exits
1 or 2, stop and report its output. `<plugin-root>` is the absolute path two
directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/writing-goals`; take it from this file's own path, never
from the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

## Route before drafting

Identify the active harness from context; read one adapter:

1. Claude Code: `references/claude-code.md`
2. Codex: `references/codex.md`
3. Antigravity: `references/antigravity.md`

For other harnesses, verify their official lifecycle/evaluator semantics first and apply the shared contract without borrowing other adapters' mechanics.

## Shared contract

Include only fields and precautions controlling the run; omit inapplicable boilerplate:

| Field | Requirement |
|---|---|
| Objective | One coherent outcome, larger than a prompt, smaller than a backlog |
| Baseline | *(Optional)* Verified metrics/defects so discovery isn't repeated |
| Read first | Milestone-scoped governing durable plan (exact path/sections) or files, never cross-phase dumps |
| Evidence | One check per required outcome of the request or plan, from existing or plan-authorized checks; in a standalone goal, keep the test case distinguishing success from a plausible wrong result and its expected result |
| Protected scope | Invariants, repo rule reconciliation, and applicable git/live-host boundaries |
| Execution loop | Checkpoints, validation after meaningful changes, short progress record |
| Other exits | Exact review gate, stop/kill rules, blocker resume check, hard bounds |
| Handoff | Final artifacts, validation results, before/after delta, unresolved items |

## Shared rules

1. Derive evidence/artifacts from the repo or a durable plan. Verify the plan
   exists, audit inherited steps against protected invariants, and check
   inherited commands against repo manifests before hard-gating them. Copy each
   check and step order as written: never a weaker command or a reordered step
   (a per-service rule is not met by a total). Never cite ephemeral paths in
   `Read first`; cite durable plan sections (exact path/sections, retaining
   finish conditions and discriminating checks without copying procedure lists),
   or summarize non-inferable contracts concisely when no plan exists.
2. Never invent wrappers, file paths, or success phrases (the run finds a path
   its inputs leave open); establish greenfield checks first.
   Verify CLI syntax and flag-separator (`--`, `'--'` in PowerShell),
   syntax-check inline commands (no cross-shell vars; require exit code `1` on
   negated greps), map invariants to recursive tracked+untracked checks (clear
   stale outputs first), keep compile/lint checks running when live services
   skip, place persistent worktrees in durable non-`/tmp` paths with idempotent
   resume, keep setup mutations in the loop, self-init evidence tempdirs, route
   post-commit artifacts to tempdirs, verify final counts/stdout, check diff
   hygiene against pinned base SHAs before merging PRs, and run commit-dependent
   checks only after committing.
3. Keep one finish line; split independent outcomes into separate goals. Put a
   short options block up front so runnable phases proceed while gated phases
   park cleanly.
4. Replace vague outcomes with countable evidence. Add bounds only when
   operator-supplied or grounded in a verified operational constraint; reconcile
   aggregate call and total wall-clock caps (distinguishing task cases from
   multi-turn calls; no open-ended per-segment caps).
   Ask for missing scope-changing thresholds rather than inventing them. For a failed change,
   preserve the failing diff and reproduction before rollback. Align git
   rollback to commit cadence with a pre-flight clean-tree/base-HEAD check, use
   per-checkpoint commits/patches for overlapping edits, trigger fallback at the
   stated threshold, and specify per-phase live runtime rollback plus stop/kill
   rules whenever releasing. Keep pre-launch notes outside the fenced `/goal`
   block while copying defaults inside so it stays self-contained; it never
   hands the operator a step the run can take itself.
5. Keep terminal states (`Completed`, `Review needed`, `Blocked`, reached bound)
   mutually exclusive; a reached bound pauses, not completes. A finding the plan
   already repairs continues under that repair; `Review needed` names each
   difference no plan section covers that would change what gets built, never a
   catch-all such as "any other difference"; smaller ones are recorded and work
   continues. Every re-check states what each result does: continue, apply a
   named repair, or stop.
6. A blocked exit names the failure, attempted remedies, missing authority or
   external state, and the resume check.
7. Preserve completed work across pauses, compaction, and handoffs; hide
   harness-internal details the operator need not act on.
8. Reconcile standing repo rules (commit/push/release). Only when scope touches
   live host state outside git, isolate tests from host files and verify target
   ownership/backups before mutating or removing host binaries, configs, skills,
   hooks, or logs; omit host-cleanup precautions when out of scope.
9. Only when delegation fits scope, right-size subagents for cost, speed, and
   reasoning (fast read-only scans, isolated mutating probes, deeper reasoning
   for root-cause/architecture; skip trivial lookups) and omit subagent/teardown
   boilerplate otherwise. Omit harness tool names or model IDs.
