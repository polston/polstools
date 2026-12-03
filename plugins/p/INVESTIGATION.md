# Bounded investigation and improvement

The `investigating-and-improving` skill takes a subject, desired outcome, and time ceiling, researches competing explanations, runs discriminating checks, and preserves evidence within that bound. The native agent performs the work; `plugins/p/bin/investigation` is an optional helper for transactional state and structural audits — it does not schedule execution, certify research quality, or install a response format.

## Starting an investigation

Ask the agent to use `investigating-and-improving`, name the subject and desired outcome, set a maximum elapsed time (a ceiling, not a target), and include constraints it cannot infer (e.g., `"design only"` or `"keep the file format"`).

- **Testing an unreleased checkout:** explicitly ask the agent to read `<checkout>/plugins/p/skills/investigating-and-improving/SKILL.md` from its canonical path so relative helper resolution uses the checkout under test.
- **Decision loop:** pick a consequential decision -> investigate -> run a discriminating check -> verify -> decide disposition -> take the next useful action. Enabling repairs return to the unblocked investigation; unavailable evidence blocks only dependent work.
- **Stopping conditions:** verified acceptance, elapsed ceiling, explicit stop, or a grounded finding that no authorized useful action remains. Expired deadlines never auto-renew. For unattended execution, pair with `writing-goals`.
- **Examples:**
  - *Software:* "Use investigating-and-improving on this importer. Find the top reliability bugs, compare fixes, implement justified changes, and test realistic inputs. Keep output format. 6-hour bound."
  - *History:* "Use investigating-and-improving to find why sessions reopen 'finished' work using authorized local history; test an improvement if supported. 4-hour bound."
  - *Guide / design:* "Use investigating-and-improving on this guide; verify facts and prepare concrete taste alternatives. Design only; 2-hour bound."

## Operation: notes vs. stored runs

Run helpers via `sh plugins/p/bin/python-launcher plugins/p/bin/investigation` (`--help` for args, `contract` for event schemas; see [state.md](skills/investigating-and-improving/references/state.md)).

- **Default to ordinary private checkpoints/notes** with [adaptive-v1.md](skills/investigating-and-improving/references/adaptive-v1.md).
- **Use stored state (`begin` in a private store outside Git) only for a concrete transactional accounting, correction, or audit need** — a long duration alone is insufficient (in small comparisons, structured state did not beat ordinary notes on quality or speed).
- **Stored-run lifecycle:**
  1. Select methods with `methods --domain DOMAIN` (creates no store).
  2. Create a root with `begin`; record research, conjectures, and questions.
  3. Call `admit` before native execution (skip dispatch if action ID already exists), then bind outputs with `settle`. Uncertain executions retain reservations.
  4. Recover with `checkpoint` (shared grants never exceed parent limits or restart deadlines).
  5. Verify acceptance against actual evidence and run `audit` (a structural audit does not verify semantic judgment).

### Workflow bridge (`collect-workflow` & `inspect-workflow`)

- `collect-workflow` runs `retro-eval-workflow` under a root-bounded deadline and recorded action (requires `local-session-history` authority and active profile capability gate; zero provider calls; byte allowance covers captured + derived bytes, excluding state metadata).
- New captures freeze the admission event reference into the nested workflow plan. Replaying an interrupted `collect-workflow` inspects linked runs without re-capturing, extending the deadline, or settling.
- **Read-only recovery:** `inspect-workflow --store STORE --root KEY --action-id ID` returns linked runs and views without writable access or the original capture config.

## Questions, evidence, and corrections

- **Escalation rules:** resolve accessible facts first. Technical questions require attempted methods or explained infeasibility; taste questions require concrete alternatives; missing authority can escalate immediately. Children ask parents first; independent work continues while waiting.
- **Answer & evidence binding:** answers bind exact question/frame/respondent/artifact (simulated answers cannot satisfy pending questions; late answers to changed frames need explicit reconciliation). Evidence selectors must resolve for passing acceptance.
- **Result corrections:** interpretations can be corrected via the versioned correction extension without rewriting execution receipts (`current_interpretation` + history; see [state.md](skills/investigating-and-improving/references/state.md#correcting-a-result-interpretation)). Superseded interpretations invalidate dependent acceptance (`completion_current` vs historical completion) and require explicit revalidation.
- **Resuming:** blocked/stopped runs accept reconciliation of admitted work; requester-attributed `resume` reactivates before the original deadline without replenishing resources.

## Persistence and format migration

- **Format 1 -> Format 2 upgrade:** legacy workflow-only stores stay at format 1. The **first investigation write** saves and verifies a **format-1 database backup**, then upgrades the registry to **format 2**.
- **Compatibility:** new readers read both formats; **older readers refuse format 2 on open** (stop running old processes before migrating; do not upgrade a shared production store mid-experiment).
- **Backup boundary:** backups contain **only the SQLite database — not immutable artifact objects** (`objects/`). Preserve both to restore, test restores in a separate private store, and never overwrite newer evidence during rollback.
- **Contract digest & correction pinning:** roots bind their canonical contract digest (resume requires the same plugin/contract version; recreating a root does not reset allowance). Export before opting a run into correction events, because base v1 readers reject correction events.
- **Package boundary:** `retro_eval.workflow` owns wire validation/replay invariants; `retro_eval.investigation` owns orchestration/CLI; neither executes a script to import the other.

## Recovery evaluation helpers (library API)

Optional stdlib library modules (`retro_eval.investigation.recovery`, `telemetry`, `process_barrier`) — not automatic harness hooks or schedulers:

| Helper | Role & key boundary |
|---|---|
| `reconcile_attempts` / `evaluate_recovery` | Merges explicit attempt IDs across dispatch/admission/ack without summing source counts; missing trace != nondispatch; held reservations stay charged. |
| `trial_integrity` | Checks freeze/fault/visibility/cleanup/bound receipts before comparison; keeps invalid assignments in the denominator. |
| `read_jsonl_usage` / `summarize_usage` | Strict Codex turn JSONL + normalized adapter usage (`null` = unmeasured, `0` = observed zero; cached input is a subset of input; not cross-harness billing). |
| `OwnedProcess` / `successor_allowed` | POSIX process-group cleanup adapter using file streams (not pipes). Always pass `expected_owner=owned.owner_id` from trusted controller state (missing/wrong/legacy-unbound receipts fail closed). Does not contain session-detached children or remote effects. |

## Experimental recovery summaries

`retro_eval.investigation.recovery_summary` (and `python3 -B -m retro_eval.investigation.recovery_local WORKSPACE [--json]`) provides an opt-in, read-only projection for the narrow `isolated-local-service-v1` fixture protocol (`task.json`, `client-journal.jsonl`, `transport/<id>.sent`/`.response`, `recovery-barrier.json`). `summarize` and `check_current` are snapshot checks (not locks) emitting `path@sha256#selector` references.

- **Empirical status (why ordinary notes remain the default):** in the registered comparison across 16 valid matched tasks, the full recovery summary saved a **median paired 0.44 seconds** — far below the required 10 seconds and 20% bar (2 of 54 successors had provider failures; all 52 completed recoveries preserved protected constraints). **Keep ordinary notes as the default** and treat recovery summaries as experimental until fresh evidence justifies adoption.
