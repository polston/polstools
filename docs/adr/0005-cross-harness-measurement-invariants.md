# ADR 0005: Cross-harness session measurement, redaction, and evaluation invariants

- **Status:** Accepted
- **Date:** 2026-08-12 (updated through 2026-12-01 for workflow registry, replay, and self-audit)

## Context

Session retrospectives and workflow evaluation inspect local Claude Code, Codex, and Antigravity transcripts. Earlier attempts built heavy daemon miners that stopped being maintained, and naive first-pass metric definitions repeatedly miscounted real transcripts by orders of magnitude.

## Decision

Keep measurement on-demand, transcript-derived, privacy-bounded, and grounded in measured corpus properties:

1. **Two-tier on-demand storage — no daemon, scheduler, or auto-apply.**
   - *Legacy flat-file CLI layer:* `bin/retro.py` (incremental JSONL ledger) and `bin/stopped-promises.py` (self-contained script) remain stdlib-only and dependency-free.
   - *Workflow & evaluation layer (`plugins/p/retro_eval/`):* `retro-eval-workflow` maintains an immutable content-addressed registry (`objects/` + stdlib `sqlite3` `workflow.sqlite`), checkpoint replay (`checkpoint_replay.py`), and detector precision self-audit + due-followup nudge cache (feeding the status-line badge). Optional analytics dependencies (`requirements-eval.txt`) are confined to `retro_eval/`. Dependencies run one way: `bin/retro.py` imports shared rules from `retro_eval/text_rules.py`, and `retro_eval` never executes a `bin/` script.
2. **External privacy boundary and load-bearing redaction order.** All derived data, packs, SQLite registries, labels, and reports live outside every Git repository under `RETRO_HOME`. Quoted moments are redacted at write time. The account-name redaction rule **must run last** — running it before the home-directory rule rewrites the username inside the path and lets the rest of the home path survive unredacted.
3. **One population per ratio and honest unobservability.**
   - Rows are keyed by `(harness, transcript)`, never `session_id` alone (subagent transcripts would overwrite parent rows).
   - Subagent, automation, and unknown transcripts are segregated from `main` session rates.
   - Antigravity exports expose no authoritative parent/main population or token/tool-error/interrupt markers, so they record `population: unknown` and `not_observable` rather than fabricating zeros or entering main-session rates. Only one export per conversation is read (preferring `transcript_full.jsonl`). `<USER_REQUEST>` envelopes are unwrapped at classifier boundaries while keeping stored `private_prompt_evidence` raw for replay compatibility.
   - Prompt-history files are not used as a metric source (incomplete coverage and frequent disagreement with transcripts).
4. **Corpus-settled metric definitions (avoiding obvious miscounts):**
   - `permission_mode_changes` counts transitions between consecutive records, not raw snapshot records (raw records overcounted by ~83x).
   - `repeat_calls` hashes exact tool inputs; normalizing whitespace/numbers caused ~83% false positives on sequential offset reads.
   - `tool_errors` reads `is_error` on `tool_result` content blocks, not `toolUseResult`.
   - `skill_runs` collapses contiguous assistant records sharing `attributionSkill` rather than counting every turn.
   - `queued_prompts` counts only `enqueue` operations, not paired `dequeue`/`remove` records.
   - No "abandoned session" counter is emitted because trailing-turn heuristics cannot separate abandoned sessions from completed replies.
   - `stopped-promises.py` conditions on **turn-ending messages** as its denominator (counting across all action-committing messages merely measured how much prose preceded tool calls) and groups main-thread assistant records by `message.id` after filtering out interleaved non-assistant records. It duplicates small progress helpers rather than importing `retro.py` to keep the script self-contained, and names other present harness directories so Claude-only runs never masquerade as whole-machine coverage.
5. **Shared text rules with four pinned ledger-vs-eval differences.** `retro.py` and `retro_eval` adapters share redaction and user-turn rules (`retro_eval/text_rules.py`) and intentionally differ on four points pinned by `test_eval_ledger_parity.py`: strict human prompt-origin filtering on Claude, dropping wrapper-only Codex rollouts from eval traces, dropping timezone-naive timestamps in eval adapters, and separate failure vocabularies mapped explicitly.

## Alternatives rejected

- **Background daemon + auto-applied rule edits:** maintenance burden killed prior attempts and bypassed operator judgment.
- **Treating missing harness fields as zero:** silently corrupts cross-harness comparisons.
- **Unverified heuristic counts reported as findings:** `stopped-promises` candidate counts vary 2x by detector strictness, so verified rates require hand-marked verdicts.

## Consequences

- Metrics remain comparable across harnesses because unavailable fields stay explicitly `not_observable`.
- Carrying both the legacy flat-file scripts and the newer `retro_eval/workflow/` registry adds maintenance surface; new capabilities land in `retro_eval/workflow/` while `retro.py` stays minimal for backward compatibility.
- Any change to redaction ordering or the four parity boundaries is immediately caught by unit tests, and historical session evidence stays strictly outside Git.
