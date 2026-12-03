# Automatic workflow evidence

Run `retro-eval-workflow run` for a bounded local investigation of Claude, Codex, and Antigravity session history. The agent operates the study without requiring a case manifest, external model service, or scheduler. Legacy `retro.py` and `retro-eval-*` commands remain available in [EVALUATION.md](EVALUATION.md).

## Quick start

From an installed skill, `<plugin-root>` is two directories above `SKILL.md` and `<python>` is `sh <plugin-root>/bin/python-launcher` (quote both paths). From this repository:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow run
sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow inspect
sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow status
```

| Setting | Default / Behavior |
|---|---|
| Private store | `RETRO_HOME/workflow` (or local user data `retro/workflow`); override with `--store PATH` before the subcommand. Must stay outside every Git repository. |
| Source roots | `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `RETRO_ANTIGRAVITY_HOME` (or harness defaults). Override with `run --source NAME=ROOT`. |
| Reporting session | Automatically excluded where the harness exposes its session ID. |
| Exit codes | `0` clean, `1` findings / coverage gaps / partial receipt, `2` could not run. |

## Platform coverage

The evidence contracts are OS-independent; filesystem open safety is the platform boundary:

- **POSIX:** source capture and planning header reads walk directory descriptors (`openat` / `O_DIRECTORY` / `O_NOFOLLOW`) without following replacement symlinks.
- **Windows (checked open):** walks every resolved path component with `os.lstat`, refuses links/reparse points (`ELOOP`), requires a regular file, opens read-only binary, checks `os.fstat` `(st_dev, st_ino)` identity, and verifies the opened handle's canonical path via `GetFinalPathNameByHandleW`.
- **Fail-closed:** platforms with neither mechanism refuse capture rather than falling back to an unchecked pathname open. Full Windows tests run in CI; macOS results do not establish Windows or Linux support.

## Default budgets, capture, and coverage

### Default plan limits

| Limit | Default | Notes |
|---|---|---|
| Window | 14-day bootstrap (or last completed cutoff) | Sparse older exploration is marked separately |
| Runtime | 10 minutes | Cooperative deadline; does not kill an in-flight OS call |
| Fragments / file reads | 100 candidate fragments / 1,000 source reads | Header selection hints count toward read budgets |
| Captured / derived bytes | 100 MiB captured / 25 MiB derived | Derived limits exclude SQLite bookkeeping/RAM |
| Attention / external | 3 attention cards, 0 provider calls, 0 human annotations | Override positive integers via `run --limits FILE`; filter packs via `run --pack NAME` |

- **Usage scope:** immutable report `used` covers `source_operation_reservations`; live run receipts, `status`, and investigation inspection expose `all_run_operation_reservations`. Reconcile shared allowances from the live receipt.
- **Partial runs & cutoffs:** unreadable directories, truncated inventories, parse errors, unknown/invalid record types, or invalid timestamps remain explicit coverage/interpretation gaps, return exit `1`, and **do not advance the committed review cutoff**. A source with zero eligible evidence cannot be masked by another working source.
- **Record classification (mapping v5 / classification v1):** reports `observations.record_coverage` and `coverage.<source>.record_classification`. Recognizes validated Codex `token_usage_record`, Claude title/mode/permission metadata, empty `atis-latch`, and numeric token-budget attachments without warnings; malformed shapes become `invalid_metadata_record` and compaction/world-state/system records remain `unmapped_context_record` (never reclassified retroactively in frozen runs).

### Exclusions and Codex provenance

- **Exclusions (`excluded_session_ids`):** additive with runtime reporting-session exclusions, snapshotted into plans so `--resume` keeps both the original and current reporting exclusions. **Non-guarantee:** excluded captures still retain raw bytes for replay (producing no excerpts or candidate records); exclusion is a study-selection rule, not a promise that the source is never read or stored.
- **Codex wrappers & envelopes (adapter v11 / ledger v13):** positional `content_item_kinds` holding only `agents_md.instructions` and `environments.environment_context` are excluded from prompts; `<image` is not treated as machine provenance; complete question-reply envelopes contribute answers as user text and questions as context. None of these prove human authorship or intent.
- **Verification receipts:** bind selected evidence within an artifact via RFC 6901 JSON Pointers (checking binding/provenance, not authenticating external producers).

## Inventory and stateless fragments

### Metadata inventory (`inventory`)

Check source metadata on an existing store without capturing content, parsing, or advancing cutoffs:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow inventory \
  --output /tmp/workflow-inventory.json [--previous /tmp/earlier-inventory.json]
```

- Options: `--source NAME=ROOT`, `--file-limit` (default `1,000`), `--runtime-seconds` (default `30`). Output must sit outside repos, store, and source roots and is never overwritten.
- `--previous` (max 64 MiB) classifies newly observed, changed-metadata, equal-metadata, and not-observed files for matching source name + root. Gaps or incomparable sources return exit `1`.
- **Non-guarantees:** a missing entry **never establishes deletion** even with complete coverage; equal metadata does not prove unchanged bytes; changed metadata is only a retrieval lead.

### Stateless fragment capture (`fragment`)

Capture a bounded raw slice of an oversized source file without opening a workflow store or running adapters/packs:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow fragment \
  --source-root ROOT --file RELATIVE_FILE --tail --max-bytes 1048576 --output NEW_EXTERNAL_DIR
```

- Use `--offset BYTE_OFFSET` instead of `--tail` for an explicit range. Limit: **default 1 MiB, maximum 64 MiB**. Writes raw bytes to `fragment.bin` and offsets/digest/metadata to `capture.json` last (never overwrites; an output dir missing `capture.json` is incomplete).
- Exit codes: `0` whole observed file captured with unchanged metadata (**not** proof of session completion or an atomic snapshot), `1` partial or changed-source capture, `2` capture failed.
- **Non-guarantees:** fragments are discovery only — they can split JSON/UTF-8 boundaries and must never be fed into whole-session normalization or treated as complete sessions.

## Status, attention, and dispositions

- **`status` (read-only):** reads record-backed state inside one SQLite read transaction (artifact files are checked separately). Exit `0` means the query ran, not that runs succeeded — always inspect `current_applicability`, per-run `result_applicability`, and `status.recurring_followups`.
- **Attention states:** `ready_for_review`, `waiting_for_due_time`, `trigger_unknown`, `inactive`, `needs_reconciliation`, and `invalid_metadata` (`attention_metadata_issues`). Stale/missing evidence takes precedence (`next_action` directs reconciliation; `recorded_next_action` preserves the original). A due time never establishes benefit or execution authority.
- **Dispositions:** `disposition KEY STATE --reason TEXT [--due-at ISO-TIME]` records local state (`active`, `snoozed`, `dismissed`, `provisional`, `adopted`, `retired`; `snoozed` requires `--due-at`). Returning to `active` keeps display history; use `--due-at` to request re-display on the next new run. Dispositions never apply global changes.

## Inspection, pilots, and domain packs

### Assisted inspection (`inspect`)

- Read coverage, populations, unavailable fields, and applicability first; session fragments and passing tests do not establish delivery.
- `inspect` (`--candidate KEY`, `--run ID`) returns balanced candidates plus up to 2 non-candidate contrasts per source (selection rule v3). Inspection is assisted discovery, **never blind calibration truth**.
- Repeated-call taxonomy v7 recognizes `edit_file`/`write_file` as mutations and `sleep` as polling (multi-action tools like `manage_task`/`schedule` still require context).

### Blind replay and custom pilots

- **Installed blind replay:** `pilot prepare` writes a blind-label packet before predictions run (edit only `label`, `reason`, `assessor_type`); `pilot compare --labels FILE` verifies unchanged rubric/evidence bindings and freezes submitted labels on first comparison (identical resubmission recovers the analysis; changed post-exposure labels exit `2`).
- **Exposure hygiene:** never run `inspect` on held-out pilot families before comparison. Recorded exposure persists across corrections and across copied/extended path aliases via raw-capture digests.
- **Custom pilots:** `pilot register --spec FILE`, `pilot review --spec FILE`, and `evidence FILE --sha256 HASH` (see [custom-pilots.md](skills/reviewing-improvement-effects/references/custom-pilots.md)) track bespoke trials and surface due reviews in `status.pilot_followups` and reports. Keep/revert decisions never auto-apply changes.

### Review, design, proportionality, and statistics

- **Review (`evaluate_review`):** deduplicates findings, retains confirmed singletons, and separates `oracle_scope` (`seed_set`, `reported_findings` where recall stays `null`, `independent_reference_set`). Reviewer agreement is not an oracle.
- **Design (`evaluate_design`):** compares acceptance against a withheld change challenge with a simpler alternative in matching effort units. Missing effort stays `null` (never `0`) and prevents naming a least-effort winner.
- **Opt-in `proportionality` pack (v1):** enable with `retro-eval-workflow run --pack proportionality` alongside `diagnosis`, `review`, and `design`. Flags candidate process waste: repeated subagent dispatch signatures (abstaining when subagent identity is unobserved), scratch-like writes in working trees outside `/tmp`, and verification/documentation ceremony vastly outnumbering code edits. Leads require contextual inspection.
- **Verification cues & cadence:** diagnosis pack v2 retrieves test-summary shapes without certifying execution. `cadence_days` stays `null` until confirmed outcomes support periodic runs; no command installs a schedule.
- **Statistical bounds:** `paired_effect(..., method='hoeffding')` carries `coverage_scope: single_prespecified_look` (not valid for repeated peeking without sequential control; early rollback for harm remains allowed). For missing binary outcomes, use `missingness_bounds` rather than observed-only precision.

## Recovery, read-only SQLite, and portability

- **Resuming (`run --resume ID`):** preserves original deadline, budgets, authority, and frozen adapter/pack composition (changed shipped code or custom callbacks cannot resume as unchanged). Ambiguous provider executions retain their reservations; no-charge receipts never refund call admission. Plans started by an investigation store an optional `invocation_ref`.
- **Read-only store safety (`status`, `packet`, `export`):** opens existing rollback-journal stores read-only without initializing missing stores. Inspects WAL headers in a fresh child process (avoiding SQLite POSIX descriptor-lock hazards); WAL mode is rejected.
  - **Hot journal (crashed writer):** read-only commands report **`store_recovery_required`** and leave the database and journal untouched. Retain the journal, recover with authorized writable SQLite access, then retry.
  - **Active writer lock:** reports **`store_busy`**; retry after the writer commits.
- **Bundles & legacy imports:** `export FILE` / `import FILE` preserve records, bindings, receipts, and reservations (imported self-declared public artifacts become private). `manifest FILE` supplies explicit cases; `effect-import --record FILE --evidence-index FILE` surfaces v1 declarations under `status.legacy_effects` without promoting authored claims or parsing prose triggers into schedules.

## Result observation coverage

- **Mapping v4+ (`observations.tool_results`, `result_observations_ref`):** reports per-source `coverage.<source>.tool_results`. Old captures remain readable without inferred observations; new `jsonl_pointer` selectors require this release's resolver.
- **Association levels (v1):** `identifier_bound`, `path_corroborated`, `adjacent_context`, `ambiguous`, and `unavailable`. Claude and Codex match unique call/result IDs (duplicates abstain). Antigravity corroborates single file reads from adjacent path headers + ordered timestamps — never promoted to a call-ID match or tool-success claim.
- **Evidence & sizes:** `resolve_evidence` verifies digests against one-based `jsonl_pointer` lines and JSON pointers (preserving `private_raw`; duplicate candidates capped at 4 with omitted count). Observed sizes count Unicode characters including wrappers (not tokens, billing, or completeness). Missing mapped sources report `null` counts, never `0`.

See [EVALUATION.md](EVALUATION.md) for adapter/rubric/privacy contracts and `plugins/p/tests/` for executable coverage.
