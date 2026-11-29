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

Produce a concise route an executor can use and revise; a plan is not execution
authority or completion proof. Reuse existing requirements, decisions, and
bounds—planning alone needs no new goal or runtime bound. For authorized
unattended runs, `writing-goals` owns the run contract; link the plan rather
than duplicating it.

## Ground the route

Inspect the relevant implementation, consumers, constraints, and checks.
Distinguish observed facts, chosen decisions, and unresolved assumptions.
Resolve accessible facts yourself; when an approach depends on an unknown, plan
the smallest informative probe first (or use the investigation skill for deep
uncertainty) and state what different results change. Reserve operator gates
for intent, taste, or authority evidence cannot settle—not empirical
probes—continuing independent work meanwhile.

Work backward from acceptance to outputs, then forward from current state for
feasibility. Name each dependency's consumed condition or artifact. Task order
alone does not guarantee prerequisites hold—audit intervening writes against
read-only boundaries, shared state, schema changes, and still-used inputs.

## Make the next work executable

Use the project's plan location and convention when a durable plan helps. Pick
a compact layout—state each fact, file list, or invariant once rather than
repeating it across summary, flow, and task sections:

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
(`--help`), library defaults, runtime value sets, and exact-set tests before
prescribing them. Mark proposed interfaces as proposed; keep additive derived
schemas flat and reference raw payloads by ID instead of cloning blobs. Include
exact values where ambiguity breaks correctness; cut full implementations,
boilerplate, and scratchpad asides.

Trace consequential paths through intermediate states and verification. Use
existing tests, dry runs, or isolated probes within authority; label unexecuted
checks as planned. A mental trace or reviewer agreement cannot certify runtime
behavior. Keep plan-writing, implementation, integration, and later-use
evidence distinct.

## Revise from observed state

When execution changes a relevant fact, repair dependent tasks and checks while
preserving unaffected work and the original bound. Reconsider the approach if a
central assumption fails; never silently weaken acceptance.

Check for newly satisfied prerequisites that remove work, confirming no
consumer still needs their other effects before deleting a task. Reconcile
uncertain pending effects before repeating operations; a missing result is not
proof it did not run.

Record consequential changes and evidence alongside the plan without creating a
second backlog. If authorized, act on the next ready task; otherwise hand off
the plan and decision needs. When evaluating or improving this skill, read
`references/follow-up.md`.
