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

Produce a concise, revisable route reusing existing bounds (planning alone needs
no new goal or runtime bound). Never claim planned checks ran, and do not add
meta-disclaimers about plan authority or list omitted sections. For unattended
runs, `writing-goals` owns the run contract; link the plan.

## Ground the route

Inspect the relevant implementation, consumers, constraints, and checks.
Distinguish facts, decisions, and unresolved assumptions. Resolve accessible
facts yourself; for real unknowns, plan the smallest informative probe first (or
use the investigation skill) and state what each outcome changes. Reserve
operator gates for intent or authority—never empirical probes—while continuing
independent work.

Work backward from acceptance to outputs, then forward from current state for
feasibility. Name each dependency's consumed condition or artifact. Task order
alone cannot guarantee prerequisites—audit intervening writes against read-only
boundaries, shared state, schema changes, and retained/frozen inputs (producer
edits do not alter already-serialized continuation inputs).

## Make the next work executable

Use the project's plan location when a durable plan helps. Pick a compact
layout—state each fact, file list, or invariant once instead of repeating it
across sections:

- Outcome, protected requirements, and authoritative inputs.
- Tasks with deliverables, dependencies, files/interfaces, and checks separating
  success from plausible wrong results. State sibling non-overlap boundaries;
  add a compact data-flow map only for cross-boundary work.
- Next ready task only for live backlogs; omit authorization ceremony and
  owner/status boilerplate in single-executor plans, keeping status consistent
  with handoffs.
- Consequential assumptions, invalidating observations, and rollback/recovery
  constraints.

Commit to one concrete design per known task (no unresolved "A or B" branches);
gate uncertain work. Verify paths, APIs, CLI flags (`--help`), defaults, and
exact-set tests before prescribing them; mark proposed interfaces as proposed
and reference raw payloads by ID. Audit new feature defaults across execution
modes (headless, compat, test), guard ordering (apply offsets before safety
clips), and numeric formula-to-assertion math—confirming each check enables the
feature it tests. Cut full implementations, boilerplate, and think-aloud asides.

Match checks to scope: use local fixtures for offline edits without live
ceremony, and when recovery touches retained state, separate historical rescue
from fresh normal-operation checks. A mental trace or reviewer agreement cannot
certify runtime behavior.

## Revise from observed state

When execution changes a relevant fact, repair dependent tasks and checks while
preserving unaffected work and the original bound. Reconsider the approach if a
central assumption fails; never silently weaken acceptance.

Before deleting a newly satisfied task, confirm no consumer still needs its side
effects. Reconcile uncertain pending effects before retrying; a missing result
is not proof it did not run.

Record changes and evidence alongside the plan, not in a second backlog. Act on
the next ready task if authorized; else hand off. To evaluate or improve this
skill, read `references/follow-up.md`.
