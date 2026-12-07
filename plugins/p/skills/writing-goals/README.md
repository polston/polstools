# Writing Goals

Draft or tighten bounded autonomous `/goal` contracts for **Claude Code**, **Codex**, and **Antigravity** — especially for unattended runs and goals that churn, loop, or stop prematurely.

## When to use (and not use) it

- **Use `writing-goals`** when handing off a coherent, bounded autonomous outcome to `/goal`, converting a durable plan into a runnable goal contract, or repairing an existing `/goal` that stalled, looped, or weakened its own checks.
- **Split or use another skill when:**
  - You have multiple independent finish lines → split into separate goals (one finish line per goal).
  - You still need to design the route and dependencies → use `writing-plans` first, then link the durable plan from the goal.
  - You need open-ended research before committing to an implementation target → use `investigating-and-improving`.

## How to invoke

- **Claude Code / Antigravity:** `/p:writing-goals <objective, plan path, or existing goal to review>`
- **Codex:** `$p:writing-goals <objective, plan path, or existing goal to review>`

### Examples

```text
/p:writing-goals Draft a /goal contract for Phase 2 of docs/migration-plan.md.
/p:writing-goals Audit this /goal — it keeps stopping before the integration tests pass.
$p:writing-goals Turn this bugfix and test command into a bounded unattended /goal.
```

## Anatomy of a goal contract

Every goal shares one core contract (omitting fields that do not apply to the run):

| Field | What it defines |
|---|---|
| **Objective** | One coherent outcome — larger than a single prompt, smaller than an open-ended backlog. |
| **Baseline** *(optional)* | Already-verified measurements or defects so the run does not waste turns rediscovering them. |
| **Read first** | Exact durable plan path/sections or repository files (never ephemeral paths or cross-phase dumps). |
| **Evidence** | Existing or plan-authorized commands and exact pass conditions that distinguish real success from plausible wrong results. |
| **Protected scope** | Invariants, standing repository rules (commit/push/release), git boundaries, and live-host boundaries only when host state is in scope. |
| **Execution loop** | Checkpoints, validation after meaningful changes, and a concise progress record. |
| **Other exits** | Mutually exclusive non-completion exits: `Review needed`, `Blocked` (`PARKED`), and hard bounds when applicable. |
| **Handoff** | Final artifacts, validation receipts, before/after delta, and unresolved items. |

### Terminal states (mutually exclusive)

- **`Completed`:** All required evidence passed after the final change without weakening tests or dropping scope.
- **`Review needed`:** A genuine design/scope discrepancy not covered by the governing plan requires operator judgment.
- **`Blocked` (`PARKED`):** Names the exact failure, attempted remedies, missing authority or external state, and the exact resume check.
- **Reached bound:** Pauses execution and preserves completed work; **a reached bound never counts as `Completed`** and never auto-renews without an explicit new operator grant.

## Harness differences

The skill routes through one thin adapter per harness so the contract matches how that harness actually evaluates and controls `/goal`:

| Harness | Adapter | How `/goal` behaves | Contract shape |
|---|---|---|---|
| **Claude Code** | `references/claude-code.md` | A separate evaluator model judges the conversation transcript after each turn without calling tools or reading files. | Compressed ~120-word transcript-judgeable condition with 5 slots (`EVIDENCE`, `ARTIFACT`, `CONSTRAINTS`, `PARKED`, `BOUNDS`) embedding decisive command outputs directly. |
| **Codex** | `references/codex.md` | Durable long-running objective with explicit lifecycle commands (`/goal edit`, `/goal pause`, `/goal resume`, `/goal clear`) and headless browser evidence rules when needed. | Readable structured objective pointing longer detail to a durable file rather than compressing away execution context. |
| **Antigravity** | `references/antigravity.md` | Autonomous multi-step execution directive that runs checks directly, uses reactive waits, writes session artifacts, and supports sequential multi-goal phasing. | Structured directive (`OBJECTIVE`, optional `BASELINE`, `READ FIRST`, `ARTIFACTS`, `CONSTRAINTS & AUTHORITY`, `EVIDENCE`, `EXECUTION LOOP`, `EXITS`, `HANDOFF`) without Claude Code's 120-word compression. |

## Key safeguards built into the skill

- **No invented gates or weakened checks:** Verifies referenced plans, manifests, and CLI flags before hard-gating them; copies check commands and step order faithfully.
- **Rollback and hygiene alignment:** Aligns git rollback with commit cadence, preserves failing diffs/reproductions before rollback, runs commit-dependent checks only after committing, and keeps persistent worktrees outside `/tmp`.
- **Clean pre-launch boundary:** Keeps operator pre-launch notes outside the fenced `/goal` block while making the block itself self-contained.
- **Right-sized scope:** Includes host-state cleanup or subagent guidance only when the task actually touches host state or benefits from delegation.
