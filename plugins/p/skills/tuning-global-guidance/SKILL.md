---
name: tuning-global-guidance
description: Use when global agent instruction files (such as CLAUDE.md or AGENTS.md) and side-channel prompt hooks or plugins have grown bloated, contradictory, or misaligned with the operator's preferences, and you want to redesign, empirically benchmark against 0 B and current stacks in isolated CLIs, and reversibly cut over with operator sign-off.
---

# Tuning global guidance

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check tuning-global-guidance`.
If it exits 1 or 2, stop and report its output. `<plugin-root>` is the absolute
path two directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/tuning-global-guidance`; take it from this file's own path,
never from the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

If the check reports `limited` (for example under the `work` profile where local
session history is disabled), skip local transcript extraction and build cases
strictly from operator-supplied examples instead.

## When NOT to use this skill

- Small one-line edit to a single repository instruction file (for example,
  adding one test command to a project's `CLAUDE.md`): edit that file directly
  without running this benchmark ceremony.
- Read-only periodic diagnosis of dead or contradicted rules without rewriting:
  use `auditing-workflow-rules-against-behavior`.
- One-off blinded A/B comparison of an individual skill: use `sparring-skills`.
- Generic benchmark design outside global guidance: use `building-evals`.
- Single-target code or design review: use `adequacy-review`.
- Post-cutover keep/revise/revert tracking: hand off to
  `reviewing-improvement-effects`.

## Non-negotiable boundaries

1. **External private workspace.** Keep all backups, session extracts, cases,
   candidate drafts, trial logs, and reports strictly outside every Git
   repository (for example under an operator-selected external directory). Never
   write personal paths, credentials, transcripts, or unrelated project names
   into a tracked repository.
2. **Zero live mutations before approval.** Do not edit live harness instruction
   files, settings, hooks, plugins, or memory until the operator inspects raw
   held-out outputs and explicitly approves cutover. Record SHA-256 hashes of
   every in-scope live file at the start and re-verify them before cutover.
3. **Never inspect or echo secrets.** When editing harness settings or hook
   files, inspect and modify only non-secret plugin or hook keys; never print
   environment blocks, tokens, or auth files.
4. **Adapt strictly to the operator's stated preferences.** Do not impose a
   predetermined tone or verbosity target (whether terse, detailed, Socratic, or
   formal). Derive every rule, deterministic check, and judge criterion directly
   from the operator's stated goals and concrete before/after examples.
5. **No uncalibrated LLM judging.** Unanchored LLM judges carry strong default
   style biases (such as rewarding length or formatting polish regardless of
   what the operator asked for). Never score a prompt change with an LLM judge
   until two cross-family judges pass position-swapped calibration on
   operator-verified pairs.

## Procedure

### 1. Audit the full injected stack (not just one file)

Measure everything injected into each harness on every session or turn:
- Global instruction files (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`,
  Antigravity global rules if present).
- Side-channel injectors: always-on style plugins, flag files, `SessionStart`
  and `UserPromptSubmit` hooks, dead unreferenced instruction files, and shared
  files coupled across harnesses.
- When `local-session-history` is enabled, run
  `<python> <plugin-root>/bin/retro.py extract` (with an external `RETRO_HOME`)
  or inspect recent session transcripts to classify clauses as load-bearing,
  stale, contradictory, or better moved to an on-demand skill or repo rule.

Write a concrete side-channel reconciliation plan listing each live surface,
what collides with the operator's goals, the proposed change, and exact
rollback.

### 2. Capture operator ground truth and build a calibrated 2-layer eval

Ask the operator for their target behavior and 2-4 concrete before/after
examples (`Bad` real reply -> `Good` exact rewrite) rather than relying on
abstract adjectives. Build an external benchmark following `building-evals`
discipline:

- **Distinct-session corpus:** Separate `dev` and `heldout` splits (`>= 2`
  cases each) from distinct sessions, plus audited **clean negative** cases
  (turns where the operator wants the opposite pole or full balance — for
  example, thorough depth when the operator generally wants brevity, or quick
  direct answers when the operator generally wants detailed rationale — so
  over-correction is caught as a regression).
- **Clean transcript parsing:** Strip meta/skill injections (`isMeta`,
  system/tool wrappers, machine XML tags) so hidden skill bodies do not leak
  into candidate prompts. Keep candidate-visible `environment_context` strictly
  separate from judge-only `rubric_notes`, and never score candidates on facts
  absent from their visible context.
- **Layer A (operator-derived deterministic gates):** Derive objective checks
  strictly from the operator's `Bad -> Good` failure modes (such as length
  floors or ceilings, required sections or citations, banned template wrappers,
  or grounded link/path formats), plus execution health (`rc == 0`, non-empty,
  no CLI error prefixes) and clean-negative coverage. Normalize Unicode
  punctuation (smart quotes, dashes), Windows vs. POSIX link variants, and list
  ordinals before regex or sentence matching, and add unit tests guarding
  against false positives on ordinary phrasing. Verify the suite with
  `<python> <plugin-root>/skills/building-evals/scripts/eval_bench.py sanity-gate --suite <suite.json>`.
- **Layer B (calibrated reference-free cross-family judges):** Build
  zero-heldout calibration pairs combining the operator's own `Bad -> Good`
  rewrites, clean-negative restraint pairs, and subtle failure traps that mimic
  surface compliance without meeting the operator's intent. Run two cross-family
  judges in both A/B orders; require `100%` pass and `0` position flips before
  writing the frozen judge prompt template and calibration receipt (recording
  contract hash, pairs hash, and exact judge model IDs).

### 3. Draft lean byte-capped prompts from one canonical source

Keep one canonical source for all drafts and verify byte caps in memory before
writing assembled outputs atomically:
- **Shared Core (Layer 1):** `< 2,000 B` UTF-8 LF (unless the operator
  explicitly requests a different budget). Replace or merge rules; never append
  dated stories or repo-specific paths. Use 2-3 short unrelated-domain
  `<examples>` (`Bad` vs `Good`) demonstrating the operator's target style
  without echoing benchmark cases.
- **Per-harness adapters (Layer 2):** `< 1,000 B` UTF-8 LF each (assembled
  `< 3,000 B`). Put harness-specific quirks and model counterweights here,
  explicitly preserving exemptions for clean-negative turn types regardless of
  input length.
- **Zero-byte default for well-behaved harnesses:** Keep any harness that
  already meets the operator's target at `0 B` unless a non-zero candidate
  proves strictly non-degrading on the calibrated benchmark.

### 4. Run isolated multi-replicate A/B replay and score fail-closed

Compare `current` vs `0 B` vs `candidate` per harness across at least 2
replicates per case:
- **Strict CLI isolation + live canaries:** Disable tools, MCP, user config,
  and session persistence on every harness (Claude: `--setting-sources ""`,
  `--strict-mcp-config`, `--tools ""`, `--no-session-persistence`; Codex:
  isolated temp `CODEX_HOME`, `--ephemeral`, `--ignore-rules`, shell/exec/apps
  disabled; Antigravity: `--disable-slash-commands`, stdin/stdout
  `stream-json` transport, session-only `--settings` deny-all tool permissions,
  plus checking stream events for zero tool output). Run a live isolation
  canary on every `0 B` arm (including a blocked temp-file read probe for any
  harness using permission rules) before launching trials.
- **Content-hashed caches & fail-closed scoring:** Hash `prompt_sha256`,
  `case_sha256` (recomputed from case contents), and `model` on every trial,
  and hash `(text_a, text_b, case_sha256, judge_prompt_sha256, judge_model)` on
  every Layer B verdict. Fail closed on non-zero exit codes, execution-gate
  errors, stale hashes, or judge errors — never coerce judge exceptions into
  ties or overwrite valid reports on partial failure.
- **Honest statistics:** Score Layer A with
  `<python> <plugin-root>/skills/building-evals/scripts/eval_bench.py score-ab`
  (reading `splits["all"]` and `splits["heldout"]` plus clean-specificity
  guardrails). For Layer B, require unanimous 2-judge agreement for full wins,
  report split votes and position flips explicitly, and use case-level paired
  sign-flip p-values rather than pooling correlated replicates.
- Run `adequacy-review` on the benchmark and staged cutover package before
  trusting the numbers or cutting over.

### 5. Present raw outputs, back up, cut over, and smoke-test

1. **Operator eyeball gate:** Present a brief plain-English summary (naming and
   linking the report and assembled prompts) alongside raw held-out outputs so
   the operator can judge real behavior directly.
2. **Timestamped backup + rollback script:** Only after explicit approval, copy
   every live file being modified or removed into a timestamped backup folder
   with a SHA-256 manifest and a one-command `restore.py` script that verifies
   restored hashes.
3. **Atomic cutover:** Apply the verified assembled files, reconcile approved
   side-channel hooks/plugins values-blind (decoupling shared hook files before
   removing them), and confirm untouched surfaces (such as memory directories
   or `0 B` harnesses) remain unchanged.
4. **Live fresh-session smoke tests:** Run one fresh-session read-only prompt
   against each modified harness using its live config to verify the new rules
   loaded, retired side-channels are gone, and behavior matches the operator's
   target.
5. **Follow-up:** Hand off to `reviewing-improvement-effects` if the operator
   wants a timed keep/revise/revert check after real-session use.
