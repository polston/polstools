# Antigravity goal adapter

## Capability or semantic

Google Antigravity (`agy`) treats `/goal` as an autonomous execution directive
for multi-step, bounded tasks. Antigravity supports multi-agent pair programming,
background command execution, schedule/liveness timers, subagent delegation,
and structured artifact generation.

Unlike Claude Code's transcript-only evaluator, Antigravity executes and
validates directly (inspecting repo state, running checks, and writing
artifacts). Do not impose Claude Code's 120-word compression here; keep
essential grounding (read-first, authority, handoff) while staying concise.
An active goal runs until evidence passes, a blocker needs direction, or an
applicable bound is reached.

## Adapter

Preserve the shared contract as an actionable, structured directive. Include
only the canonical slots needed for the run (omit `BASELINE` when none exists,
omit `BOUNDS` unless a limit applies, state each requirement once, and cite a
governing durable plan's sections rather than copying its procedure list):

| Slot | Requirement |
|---|---|
| OBJECTIVE | One bounded, coherent outcome. Must not span multiple independent finish lines. |
| BASELINE | *(Optional)* Verified starting measurements, observed defects, or before-state numbers already established so the run does not waste turns re-auditing. |
| READ FIRST | Durable plans, repository working agreements (`AGENTS.md`), contracts, or schemas that ground the run before making changes. |
| ARTIFACTS | Concrete file paths and structures that must exist and be verified upon completion. |
| CONSTRAINTS & AUTHORITY | Invariants, explicit reconciliation with repo standing rules (affirm or override auto-push/auto-release per phase), git boundaries, and live host boundaries only when host state is in scope. |
| EVIDENCE | Deterministic verification commands (tests, linters, types) and the exact exit status or output required. Exclude setup mutations; run commit-dependent gates (privacy scans, base-diff validators) after committing. |
| EXECUTION LOOP | Checkpoints, validation after meaningful changes, and brief progress tracking; include background-task/subagent cleanup only when the run uses them. |
| EXITS | Distinct stop conditions: `Review needed` (operator choice required), `PARKED` (exact failure, attempted remedies, missing authority/state, resume check), and `BOUNDS` when an operator or operational limit applies. |
| HANDOFF | Final artifacts, validation results, before/after delta, and unresolved items. |

### Grounding and Execution Rules

1. **Ground Before Mutating (`BASELINE` + `READ FIRST`):**
   Record already-verified measurements in `BASELINE` and inspect referenced
   durable plans, handoffs, and working agreements (`AGENTS.md`) before
   modifying code. Never assume architecture from memory.
2. **Authority Boundaries (`CONSTRAINTS & AUTHORITY`):**
   State permitted actions (e.g., local checkpoint commits) vs. forbidden
   actions (e.g., `git push`, PR creation, test weakening, or destructive
   cleanup without confirmation). Explicitly reconcile with repo standing rules.
   Only when scope mutates or removes live host state outside git (binaries,
   configs, skills, hooks, logs), verify ownership/targets and protect unrelated
   configs and logs; omit host precautions when out of scope.
3. **Subagent Delegation & Right-Sizing:**
   When delegation fits scope (broad scans, parallel checks, long verification),
   apply Shared Rule 9; omit delegation and teardown boilerplate for focused
   single-executor work. Keep contracts expressed in behavioral
   roles and capability tiers rather than hardcoding internal tool names or
   model IDs.
4. **Structured Artifacts:**
   Store complex plans, diffs, and validation summaries as session artifacts
   rather than cluttering the conversational transcript.
5. **Sequential Multi-Goal Phasing:**
   Split phases only at real write-boundary or decision seams; factor shared
   authority once above phased contracts, cite plan sections instead of copying
   prose, and inherit shared invariants from prior handoffs.

## Lifecycle

In the chat UI or CLI, `/goal <contract>` launches autonomous execution.
Progress is reported at task checkpoints, external builds or waits use reactive
notifications rather than polling loops, and any launched background tasks or
subagents are retired before declaring completion. The agent concludes when all
evidence is verified, a `Review needed` or `PARKED` stop condition triggers, or
the bound is reached. Upon completion, update durable repository tracking
documents following the repository's own conventions (e.g., `HANDOFF.md`),
preserving verifiable receipts without relying on ephemeral chat state.

## Equivalent outcome

Execution proceeds toward one bounded objective, supported by concrete
verification commands and artifact checks, and stops cleanly at the designated
finish line.

## Disposition

Convergence test: if Antigravity, Claude Code, and Codex officially adopt the
same evaluator visibility, lifecycle controls, and contract shape, move the
remaining common rules into `SKILL.md` and delete this adapter.
