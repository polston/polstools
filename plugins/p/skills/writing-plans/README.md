# Writing Plans

Create or revise a concise executable plan for multi-step work — covering dependencies, open decisions, checks that distinguish success from plausible wrong results, and updates as observed state changes.

## When to use (and not use) it

- **Use `writing-plans`** when a task spans multiple interdependent steps, crosses module or service boundaries, carries real design uncertainty, or needs a durable handoff to another session or unattended run.
- **Skip it** for ordinary small edits where direct implementation is clearer and faster.
- **Pair with other skills when needed:**
  - Deep open-ended uncertainty → `investigating-and-improving` first.
  - Unattended autonomous execution → `writing-goals` owns the run contract and links to the durable plan instead of duplicating it.

## How to invoke

- **Claude Code / Antigravity:** `/p:writing-plans <what you want planned or revised>`
- **Codex:** `$p:writing-plans <what you want planned or revised>`

### Examples

```text
/p:writing-plans Plan migrating the config loader from v1 to v2 with rollback checks.
/p:writing-plans Revise docs/migration-plan.md now that step 2 revealed a read-only mount.
$p:writing-plans Create a handoff plan for splitting the parser package.
```

## How the skill structures planning

`writing-plans` organizes planning into three phases:

### 1. Ground the route
- Inspects the actual code, callers, constraints, and existing tests before prescribing steps.
- Separates **observed facts**, **chosen decisions**, and **unresolved assumptions**.
- Plans the smallest informative empirical probe first when an approach depends on an unknown, reserving operator questions only for intent or authority that evidence cannot settle.
- Works backward from acceptance criteria to outputs, then forward from current state for feasibility — auditing intervening writes against read-only boundaries, shared state, schema changes, and already-serialized continuation inputs.

### 2. Make the next work executable
Produces a compact layout (stating each fact, file list, or invariant once) containing:
- **Outcome, protected requirements, and authoritative inputs.**
- **Tasks** with deliverables, explicit consumed dependencies, files/interfaces, and checks that distinguish real success from plausible wrong results (with non-overlap boundaries or a compact data-flow map only when work crosses boundaries).
- **Consequential assumptions, invalidating observations, and rollback/recovery constraints.**
- **Verified mechanics:** paths, APIs, CLI flags (`--help`), defaults, and exact-set assertions (testing exact membership rather than subset matches) are checked before being prescribed; proposed interfaces are labeled as proposed; known work commits to one concrete design instead of unresolved "A or B" branches.
- **Scope-matched checks:** uses local fixtures for offline edits without unnecessary live-deployment steps, and separates historical-state rescue checks from fresh normal-operation checks.

### 3. Revise from observed state
- When execution changes a relevant fact, repairs dependent tasks and checks while preserving unaffected work and the original bound.
- Never silently weakens acceptance criteria if a central assumption fails.
- Checks whether newly satisfied prerequisites remove redundant tasks (without breaking other consumers) and reconciles uncertain pending effects before repeating operations.
- Records changes and evidence alongside the plan rather than spawning a second backlog.

## Evaluating whether plans actually help

A longer document or more checkboxes does not prove a plan worked. See `references/follow-up.md` for how to evaluate plan quality through execution outcomes — verified delivery, avoidable rework, prevented wrong actions, and preserved requirements — rather than document length or checkbox counts.
