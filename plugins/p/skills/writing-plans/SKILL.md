---
name: writing-plans
description: Create or revise an executable plan for consequential multi-step work, including dependencies, uncertain decisions, verification and adaptation during execution. Use when a plan or handoff is needed; ordinary small edits need no separate planning ceremony.
---

# Writing plans

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check writing-plans`. If it exits
1 or 2, stop and report its output. `<plugin-root>` is the absolute path two
directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/writing-plans`; take it from this file's own path.
`<python>` is `sh <plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

Produce a concise, revisable route reusing existing requirements and bounds
(planning alone needs no new goal or runtime bound). Never claim planned checks
ran, and do not add meta-disclaimers about plan authority or list omitted
sections. For unattended runs, `writing-goals` owns the run contract; link the
plan.

## Ground the route

Inspect the relevant implementation, consumers, constraints, and checks.
Distinguish observed facts, chosen decisions, and unresolved assumptions.
Resolve accessible facts yourself; when an approach depends on an unknown, plan
the smallest informative probe first (or use the investigation skill for deep
uncertainty) and state what different results change. Reserve operator gates
for intent or authority evidence cannot settle—never empirical probes—continuing
independent work.

Work backward from acceptance to outputs, then forward from current state for
feasibility. Derive each task's dependencies from everything it consumes,
including probe findings, and name each consumed condition or artifact. Task
order alone does not guarantee prerequisites hold—audit intervening writes,
including background or concurrent ones, against read-only boundaries, shared
state, schema changes, and retained/frozen inputs (producer edits do not alter
already-serialized continuation inputs); hold a condition a long step needs
for its whole duration, not only at its start.

## Make the next work executable

Use the project's plan location and convention when a durable plan helps. Pick
a compact layout—state each fact, file list, or invariant once:

- Outcome, protected requirements, and authoritative inputs.
- Tasks with deliverables, dependencies, files/interfaces, and checks
  distinguishing success from plausible wrong results. State non-overlap
  boundaries for ambiguous siblings and add a compact boundary or data-flow map
  only for cross-boundary work.
- Next ready task only for live backlogs; omit authorization ceremony and
  per-task owner/status boilerplate in standalone or single-executor plans,
  keeping status consistent with handoffs.
- Consequential assumptions, invalidating observations, and rollback/recovery
  constraints.

Plan known work concretely (commit to one design per task, no unresolved
"A or B" branches); gate uncertain work. Verify paths, APIs, CLI flags
(`--help`), defaults, and exact-set tests before prescribing them; mark proposed
interfaces as proposed and reference raw payloads by ID. Include exact values
only where ambiguity breaks correctness; cut full implementations, boilerplate,
and scratchpad asides.

Match checks to scope: use local fixtures for offline edits without
deployment/live-traffic ceremony, and when recovery touches retained state,
separate historical rescue from fresh normal-operation checks. A mental trace
or reviewer agreement cannot certify runtime behavior.

## Revise from observed state

When execution changes a relevant fact, repair dependent tasks and checks while
preserving unaffected work and the original bound. Reconsider the approach if a
central assumption fails; never silently weaken acceptance.

Check for newly satisfied prerequisites that remove work, confirming no
consumer still needs their other effects before deleting a task. Reconcile
uncertain pending effects before repeating operations; a missing result is not
proof it did not run.

Record changes and evidence alongside the plan, not in a second backlog. Act on
the next ready task if authorized; else hand off. To evaluate or improve this
skill, read `references/follow-up.md`.
