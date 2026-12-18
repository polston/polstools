# polstools — agent instructions

A single plugin distributed through its marketplace: skills, commands, and
scripts shared across AI coding harnesses from one repository. Everything
committed here is published to a git remote — write accordingly.

## CRITICAL — no private data, and no other project by name

Nothing personally identifiable, confidential, or secret enters this
repository: not tracked files, not history, not commit messages, not fixtures.
That covers credentials of any kind, emails, real names, account or machine
names, LAN IPs, hostnames, MAC addresses, absolute paths from the author's
machine, session ids, and harvested command or session history.

**No other project of the author's is named here, ever.** The skills and design
documents in this repo are usually written from experience gained elsewhere.
Refer to that experience conceptually — "a previous attempt grew into a
compiled binary and stopped running" — and never by name, path, language,
schema, count, or any other detail that identifies which project it was. This
applies equally to prose, examples, code comments, and commit messages.

If any of it turns up — in a file, in a diff, or already in history — stop and
report it before doing anything else. Removal is the author's decision, and
publishing is the author's decision every time.

One deliberate exception: author identity metadata, including standard
`Co-Authored-By` trailers, is published with this repository on purpose and is
not to be scrubbed. The privacy scan treats those records as accepted metadata,
not findings. Nothing else in this section has an exception.

`plugins/p/bin/repo-privacy-audit` catches the mechanical cases. It cannot
recognise a project name, so that half is on the writer.

## Commit messages and pull requests

Commit subjects and PR titles feed `CHANGELOG.md` directly (`.github/scripts/release_bump.py`
walks first-parent history and reads PR titles from GitHub merge commits or
direct commit subjects, stripping the Conventional Commits prefix and grouping
entries by category so branch commits stay intact without leaking pre-merge
fixes into releases). Write them for a human reader, not a diff dump:

- **Subject / PR title:** `type(scope): plain-English outcome`, at most 72
  characters, single focus, consistent kebab-case scope (`adequacy-review`,
  `building-evals`, `retro-eval`, `writing-goals`, `docs`, `ci`, etc.). Phrase
  it so the description reads cleanly once `type(scope): ` is stripped.
- **Body / PR description:** concise plain prose explaining **what changed**,
  **why**, **how**, and **how it affects users, operators, or harnesses**
  (breaking changes, behavior changes, migration steps, or "none"). Do not dump
  raw `* sub-commit` logs or symbol-by-symbol tours of internal helpers.
- **Cold-reader check:** before posting public PR descriptions, issue updates,
  or docs, run a cold-reader subagent on the draft to cut AI fluff, insider
  jargon, self-congratulatory framing or promotional adjectives ("rigorous",
  "anti-theater", "battle-tested", absolute "prevents/catches" guarantees), and
  unverified commit or benchmark claims so a stranger understands what changed,
  why, and the real impact in 30 seconds.
- **Shell safety:** never pass commit messages through a double-quoted shell
  string (`git commit -m "…"`), because backticks and `$(…)` execute silently
  and paste their output into repository metadata. Use `git commit -F -` fed by
  a single-quoted heredoc, or write no backticks at all, and read the message
  back afterwards.
- **Merges and eval-ready bug fixes:** prefer regular merge commits (`--no-ff`
  locally and standard merge commits on GitHub PRs) over squash or rebase
  merges so individual commit SHAs and bug-introduction history stay intact.
  Commit small logical checkpoints before review or testing; when catching a
  real bug in an already-committed slice, commit the fix on top rather than
  amending or squashing it away. Reserve `fix(scope): ...` strictly for real
  behavioral bug fixes, include a regression test when practical, and add a
  `Fixes: <intro-sha>` footer trailer (7–40 hex commit SHA, not `#issue`)
  pointing to the introducing commit so `eval_bench.py mine-history` can resolve
  it directly. Do not rebase commits already referenced by a `Fixes: <sha>`
  trailer without updating the trailer.

## No behavioral merge without benchmark proof

Passing unit tests, CI, `p-validate`, or a single-task (`n = 1`) sparring round
is necessary but **never sufficient** to merge a new skill or a behavioral
change to an existing skill, prompt, lens, or review/planning/goal workflow.

Before opening or merging a PR that changes agent behavior:

- Prove the change on a blinded, leak-free multi-case benchmark (real historical
  failure pairs + audited clean negatives + a sealed, untouched `heldout` split)
  with adequate replicates and statistical scoring (`building-evals`).
- Require a passing held-out verdict (`supported`, `precision_supported`, or
  `efficiency_supported`) showing measurable lift, false-positive reduction, or
  non-inferior cost reduction without regressing guardrails (`false_positives`,
  `clean_specificity`, `harmful_fixes`).
- Record and state exact provider, model ID, and reasoning effort (when
  applicable) for every arm and subagent role in an evaluation or experiment.
  Never refer to a model by harness name alone, never assert or assume two
  models belong to the same capability or pricing class without verifying
  current provider specifications and pricing, and never attribute a benchmark
  gain to a prompt, skill, or diversity change when arms differ in model ID,
  capability class, or reasoning effort.
- Purely deterministic plumbing, packaging, bug fixes in scripts, or
  documentation edits still require unit tests and `p-validate`, and do not
  need an LLM A/B benchmark unless they alter skill prompts or judgment policy.
- Document experiment findings on the tracking issue or PR — including negative,
  inconclusive, or blocked runs — covering concrete findings, reproduction
  steps, confidence level, suggested next action, and invariants verified or
  worth falsifying. Keep all private data and external project details strictly
  out of issues, PRs, and git.
- After merging a `polstools` PR that changes `plugins/p`, automatically run
  `p-update` once `.github/workflows/release-bump.yml` finishes so all installed
  harnesses pick up the new version without asking.

## Framework investigation time bound

For future investigations of this framework, use six hours as the default maximum
elapsed time when the operator says “continue,” unless they specify another bound.
Do not ask for the time limit again when this default applies. For a new run,
record its actual start and absolute deadline. Continuing an active run retains
its original deadline; this default does not silently renew an exhausted grant.
The default supplies a time bound, not additional task scope or permissions.

## Layout and conventions

- `.claude-plugin/marketplace.json` and `.agents/plugins/marketplace.json` list
  the same `p` source for Claude and universal Codex packaging respectively.
- `plugins/p/.claude-plugin/plugin.json`,
  `plugins/p/.codex-plugin/plugin.json`, and `plugins/p/plugin.json` are the
  harness manifests for Claude, Codex, and Antigravity; release metadata must
  stay in step across all three and the marketplace entries.
- `plugins/p/skills/<skill>/SKILL.md` — one directory per canonical skill.
- `plugins/p/bin/` — POSIX `sh` or stdlib-only Python 3. No build step, no
  dependencies, no compiled artifacts. A tracked file is executable in the git
  index exactly when it starts with a shebang; `p-validate` enforces that.
- `plugins/p/lib/` — Python modules shared by several `bin/` scripts and copied
  beside the bundled status line renderers.
- `plugins/p/renderer/` — the status line renderers `statusline-ctl` installs
  into harness settings.
- `plugins/p/profiles/` — JSON data read by scripts: skill-activation and
  status line profiles, and the evaluation catalogues.
- `plugins/p/retro_eval/`, `plugins/p/rubrics/`, `plugins/p/ui/` — the optional
  local evaluation layer (package, versioned rubric data, annotation page),
  described in `plugins/p/EVALUATION.md`. Only this layer may use the optional
  dependencies in `plugins/p/requirements-eval.txt`. Dependencies run one way:
  `bin/retro.py` imports the package (the redaction and user-turn rules both
  share live in `retro_eval/text_rules.py`), and the package never executes a
  script.
- `plugins/p/commands/<command>.md` — Claude compatibility adapters,
  namespaced as `/p:<command>`, which forward to matching canonical skills.
  Only the seven behaviours that began as slash commands have one; a new skill
  needs none, because Claude Code already lists every skill as `/p:<skill>`.
  `p-validate` checks that each adapter forwards to its skill with
  `$ARGUMENTS`. In a command adapter, refer to plugin files
  as `${CLAUDE_PLUGIN_ROOT}/…`. In a `SKILL.md`, `<plugin-root>` is the absolute
  path two directories above that file and every program runs as
  `sh <plugin-root>/bin/python-launcher <plugin-root>/bin/<program>`, because
  only Claude Code substitutes the variable. Never write a path under the
  author's home directory.
- Complex cross-harness skills keep canonical policy beside `SKILL.md` in a
  versioned contract. Thin files under `references/` own harness transport;
  helpers under `scripts/` own deterministic computation without duplicating
  the policy.
- `plugins/p/tests/` — stdlib `unittest`, no runner or dependency. Run with
  `sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests`.
- `docs/adr/` — numbered architecture decision records for enduring design
  boundaries (see `docs/adr/README.md`). One-off task checklists belong in PR
  descriptions or local notes, not tracked here.
- Changes under `plugins/p` are versioned automatically on merge to `main` by
  `.github/workflows/release-bump.yml`, which reads Conventional Commits PR
  titles, updates all four version manifests in lockstep, and prepends a
  `CHANGELOG.md` entry. Do not manually bump manifest versions or
  `CHANGELOG.md` in feature PRs (`p-validate --base <revision>` remains
  available for manual checks). The author tags a release (`vX.Y.Z`) and
  publishes it; do neither unasked.

Scripts in any `bin/` share one exit-code convention: `0` ran clean and flagged
nothing, `1` ran clean and flagged something, `2` could not run.

---

This file is kept identical in substance to `CLAUDE.md`; edit both together.
