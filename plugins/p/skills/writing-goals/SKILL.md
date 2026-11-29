---
name: writing-goals
description: Draft or review bounded autonomous /goal contracts for Claude Code, Codex, or another harness, especially for unattended work and goals that churn or stop early.
---

# Writing Goals

Treat a `/goal` as the contract for one autonomous outcome, not as an
open-ended backlog.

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

## Overview

Draft a bounded `/goal` contract or tighten one that churns, stalls, or stops
early.

## Route before drafting

Identify the active harness before drafting. Use session context when it already
answers the question; do not ask the operator to identify a known environment.
Read exactly one adapter:

1. Claude Code: `references/claude-code.md`
2. Codex: `references/codex.md`
3. Antigravity: `references/antigravity.md`

For another harness, verify its official goal lifecycle and evaluator semantics
before drafting. Apply the shared contract below, but do not borrow mechanics
from either adapter.

## Shared contract

Include only fields that control the run:

| Field | Requirement |
|---|---|
| Objective | One coherent outcome, larger than a normal prompt and smaller than an open backlog |
| Baseline | *(Optional)* Verified starting measurements or observed defects already established, so the run does not repeat completed discovery |
| Read first | Durable files, plans, logs, or context that must ground the work |
| Evidence | Use existing or plan-authorized checks. When compressing a plan into a standalone goal, keep the test case that distinguishes success from a plausible wrong result, and name its expected result. |
| Protected scope | Invariants, explicit reconciliation with repo standing rules, and boundaries on git or live host-machine mutations |
| Execution loop | Checkpoints, validation after meaningful changes, and a short progress record |
| Other exits | Exact review gate, blocker evidence and resume check, and any applicable bound |
| Handoff | Final artifacts, validation results, before/after delta, and unresolved items |

## Shared rules

1. Derive evidence and artifacts from the repo or a durable authoritative plan.
   Verify the plan exists and read its checks. Copy each required check and the
   plan's step order as written: never a weaker command or a reordered step (a
   rule that asks what each service holds is not met by a total). Never cite
   ephemeral temp/scratch paths in `Read first`; if the plan is not durable, inline its non-inferable
   contracts (schemas, allowlists, build order) inside the goal instead. When a
   durable plan is in `Read first`, cite its sections rather than re-pasting.
2. Never invent wrapper commands or success phrases; establish greenfield checks
   first. Verify CLI syntax and flag-separator (`--`) order, syntax-check inline commands
   (no cross-shell vars; check exit code `1` on negated greps so error `2`
   cannot false-pass), map each invariant to a check, keep compile/lint checks
   running when live services are skipped, keep setup mutations in the loop,
   route post-commit artifacts to tempdirs, verify final counts/stdout, and run
   commit-dependent checks post-commit.
3. Keep one finish line. If two conditions can complete independently, they are
   separate goals. Necessary supporting work stays inside the selected outcome.
   When phasing work across an open decision, put a short up-front options block
   so runnable phases proceed while gated phases park cleanly.
4. Replace vague outcomes with countable evidence. Include execution limits only
   when supplied by the operator or grounded in a verified operational constraint.
   Ask for missing scope-changing thresholds rather than inventing them. State
   what to preserve and how to recover after failure. Keep pre-launch notes outside the
   fenced `/goal` block while copying every operational default inside so the
   pasted block stays self-contained. A pre-launch note never hands the
   operator a step the run can take itself.
5. Keep terminal states (`Completed`, `Review needed`, `Blocked`, reached bound)
   mutually exclusive; a reached bound pauses an incomplete run rather than
   completing it. A finding the plan already repairs continues under that
   repair; `Review needed` is for a difference no plan section covers. Every
   re-check the goal names states what each result does: continue, apply a
   named repair, or stop.
6. A blocked exit names the exact failure, relevant attempted remedies, missing
   authority or external state, and the check that resumes work.
7. Preserve completed work across pauses, compaction, and handoffs. Hide
   harness-internal details the operator need not act on.
8. Reconcile authority boundaries across repo and live host state: explicitly
   affirm or override standing repo rules (commit/push/release), and require
   pre-mutation verification before destructive cleanup outside git (installed
   binaries, user configs/skills, hooks, state logs).
9. Right-size subagent delegation for cost, speed, and reasoning: delegate
   independent parallel work or context-heavy scans to fast read-only tiers,
   isolate concurrent mutating probes in tempdirs or worktrees, reserve deeper
   reasoning for root-cause debugging or architecture, and skip trivial
   lookups. Keep contracts free of harness tool names or model IDs.
