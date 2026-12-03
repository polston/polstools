# ADR 0003: One-source updater with immutable snapshots and pluggable harness adapters

- **Status:** Accepted
- **Date:** 2026-11-27

## Context

Updating `p` independently in Claude Code, Codex, and Antigravity caused version drift between harnesses, risked mutating plugin files out from under active sessions (Claude Code and Antigravity may read from installed directories while a session is running, and Codex sessions hold paths into versioned cache snapshots), and hard-coded harness CLI quirks directly inside `p-update` and `p-doctor`.

## Decision

Route all updates through one plugin-owned updater (`plugins/p/bin/p-update`) backed by a shared adapter package (`plugins/p/lib/p_harness/`):

1. **Fetch once into an immutable snapshot store.** `p-update` resolves the target ref once (`plugins/p/profiles/update-source.json` by default, or `--source`/`--ref` for local testing) into a plugin-owned state directory (`P_UPDATE_STATE_DIR` or platform user-data dir). Each commit lands in an immutable `snapshots/<commit>/` directory finalized with a `.p-complete` marker and atomic rename; catalog files point at `./snapshots/<commit>/plugins/p`.
2. **Never mutate active sessions in place.** Because snapshots are immutable and prior Codex cache snapshots are preserved until superseded past the retention window (and never while referenced by any harness copy), already-running sessions keep valid skill paths. An exclusive lock file prevents concurrent updates.
3. **One adapter module per harness.** `plugins/p/lib/p_harness/registry.py` discovers every module in `p_harness/adapters/` exporting `ADAPTER` (`HarnessAdapter` subclass implementing `locate`, `copies`, `install`, plus optional `finish` and `doctor_checks`). A failing or unreadable harness emits a `FAIL` line without blocking the remaining harnesses.
4. **Content verification, not version-number trust.** After installing, every harness copy is verified by file-content digest against the obtained snapshot, followed by `p-doctor`.
5. **Lives in `plugins/p/lib/`, not `retro_eval/`.** `retro_eval` belongs to the optional evaluation layer and must never execute external scripts, so harness adapters live in the stdlib shared library under `plugins/p/lib/p_harness/`.

## Alternatives rejected

- **Updating a single mutable checkout in place:** breaks running Claude Code, Codex, or Antigravity sessions mid-turn.
- **Letting each harness pull from GitHub separately:** harnesses can land on different commits and fail inconsistently without a single verified source of truth.
- **Hard-coding harness branches in `p-update` and `p-doctor`:** duplicates executable discovery, digest checks, and CLI parsing across scripts.

## Consequences

- Adding a new harness requires one adapter module under `plugins/p/lib/p_harness/adapters/` plus its unit tests; updater core and doctor verification need no edits.
- Because adapters load from the running copy of `p`, a newly published adapter takes effect on the run after `p-update` itself is updated.
- Local paths and raw command errors stay out of default doctor/updater output.
