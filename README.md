# polstools

One `p` plugin for **Claude Code**, **Codex**, and **Antigravity**: home/work skill activation, repository safety, cross-harness diagnostics and goal design, workflow evidence, evaluation, aligned status lines, and small platform fixes. Runtime scripts use only POSIX `sh` or Python's standard library.

The plugin installs no session or prompt hooks and does not prescribe a response format.

## Requirements

- **Python 3.12 or newer** and a POSIX `sh` (Git Bash on Windows). Scripts locate Python automatically via `plugins/p/bin/python-launcher`.
- **Windows support:** source capture runs natively on Windows via a checked open (refusing links/reparse points along the path and verifying the opened handle's real path). Full tests run on Windows in CI; see [workflow platform coverage](plugins/p/WORKFLOW.md#platform-coverage).

## Install

### Claude Code

```sh
claude plugin marketplace add polston/polstools
claude plugin install p@polstools --scope user
```

### Codex

```sh
codex plugin marketplace add polston/polstools
codex plugin add p@polstools
```

### Antigravity (`agy`)

From GitHub:

```sh
agy plugin install https://github.com/polston/polstools/tree/main/plugins/p
```

Or from a local checkout:

```sh
agy plugin install ./plugins/p
```

Start a new session after installing or updating. Invoke skills explicitly as `/p:<skill>` in Claude Code and Antigravity, or `$p:<skill>` in Codex. On Antigravity, prefer `/p:<skill>` over `/<skill>` because seven legacy names exist as both commands and skills.

## Configure and recover host settings

Installation leaves host settings alone. From this checkout, run the read-only check or start the interactive selector with no arguments.

```sh
sh plugins/p/bin/python-launcher -B plugins/p/bin/p-setup check
sh plugins/p/bin/python-launcher -B plugins/p/bin/p-setup
```

Choose a harness and its settings explicitly. For example, this command opts the current Codex installation into the status line.

```sh
sh plugins/p/bin/python-launcher -B plugins/p/bin/p-setup apply --harness codex --statusline
```

The selector lists the SessionStart and terminal options available on that host. Codex prompts for native hook review before its first run. Antigravity manages its own status line. With no selections, `apply` only examines a legacy rollback. Identify ambiguous original paths with `--legacy-target codex=PATH`, `--legacy-target claude=PATH` or `--legacy-target ccstatusline=PATH`, using an absolute path for each.

`reconcile` verifies existing selections. `teardown --installation-key KEY` restores one installation. Omitting the key restores every recorded installation. Setup reports conflicts and keeps the original settings available for recovery. After native uninstall, use `p-setup-teardown.cmd` (which wraps `p-setup-teardown.ps1` with `-ExecutionPolicy Bypass`) under `%LOCALAPPDATA%\polstools\setup` on Windows or `p-setup-teardown` under `${XDG_STATE_HOME:-$HOME/.local/state}/polstools/setup` on Linux and macOS. Pass the installation key as its sole argument to recover one installation.

## Diagnose

Run `/p:doctor` (Claude Code, Antigravity) or `$p:doctor` (Codex). From a checkout, compare live installations directly against your working tree:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-doctor --repo-root .
```

- Checks manifest/version drift, obsolete polstools plugins, Python discovery, installed file digests, activation policy, and status-line health.
- Read-only; omits local paths and raw command errors.
- Exit codes: `0` healthy, `1` actionable drift, `2` available harness unreadable.

## Update

Run the plugin-owned updater from a repository checkout (from an installed plugin root, omit the `plugins/p/` prefix):

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --dry-run
```

- Fetches `p` once into a plugin-owned snapshot directory (printing `SOURCE` with version and commit), then updates every installed harness that has `p` (**Claude Code**, **Codex**, **Antigravity**) through its adapter.
- Missing harnesses are skipped; a failing harness prints `FAIL` without blocking the others.
- Verifies every updated harness by **file content** (not version alone) and runs `p-doctor` from the obtained copy.
- The Codex adapter preserves prior Codex cache snapshots for running sessions and refreshes Codex catalog entries via `skill-profile-ctl sync-native` when `p` owns a config region. If Codex re-add fails, run `codex plugin add p@polstools` once fixed.
- Adapters load from the running copy of `p`, so a newly published adapter takes effect on the run after `p-update` updates.
- Exit codes: `0` all harnesses match, `1` harness failure or doctor/follow-up warning, `2` source error, active update lock, or no harness has `p`. Start new sessions to load the new version. See [p-update guide](plugins/p/skills/update/README.md) for the full pipeline.

## Skill activation and status lines

### Home / work profiles

- `/p:work` (Claude Code, Antigravity) or `$p:work` (Codex): keeps repository-publication audits out of the current session while allowing local session-history workflows.
- `/p:home` or `$p:home`: restores the default profile where every skill is enabled.
- `managing-skill-activation`: inspects effective policy, sets global defaults, and manages overrides.
- Per-session switches require the harness session ID in the environment (`ANTIGRAVITY_CONVERSATION_ID` on Antigravity). Without one, `skill-profile-ctl work` exits `2` (`no supported harness session id is set`); use `skill-profile-ctl use work --global` for a global default.
- **Advisory boundary:** activation is advisory on every harness — each governed skill runs its check first and stops if disabled, but no harness hard-blocks a skill that skips the check. Only Codex can hide disabled skills from fresh catalogs via explicit `skill-profile-ctl sync-native`.

### Status lines

- **Claude Code:** shows `p:h` / `p:w` (plus optional retro nudge counts).
- **Codex:** keeps its native footer and confirms profile switches in command output.
- **Antigravity:** plugins cannot register a status line automatically. Check whether `p`'s renderer is active with:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/statusline-ctl antigravity
```

When inactive, it exits `1` and prints the `/statusline <command>` line to run in Antigravity.

## Capabilities

| Area | Skills or commands | Purpose |
|---|---|---|
| Plugin health | `doctor`, [`update`](plugins/p/skills/update/README.md) | Compare every harness's live install and update without breaking active sessions |
| Skill activation | `home`, `work`, `managing-skill-activation` | Switch session profiles and manage defaults or overrides |
| Repository safety | [`auditing-a-repo-for-private-data`](plugins/p/skills/auditing-a-repo-for-private-data/README.md), `checking-branch-base-before-a-pr`, `finding-what-a-change-made-false` | Catch private data, branch-base mistakes, and documentation drift |
| Workflow evidence | `auditing-workflow-rules-against-behavior`, `counting-stopped-promises`, `deciding-the-prompt-cache-ttl`, `finding-friction-in-recent-sessions`, `scouting-tools-for-open-frictions` | Measure recurring friction before changing rules or tools |
| Global guidance | `tuning-global-guidance` | Audit bloated global instruction files and side-channel hooks, run calibrated isolated A/B benchmarks, and cut over reversibly |
| Agent contracts | `auditing-agent-contracts` | Diagnose dispatch scope, missing inputs, unusable results, and parent rework before adding agent roles |
| Improvement follow-up | `reviewing-improvement-effects` | Bind a reversible pilot to comparable evidence, quality constraints, and a keep/revise/revert or insufficient-evidence review |
| Goals, plans and decisions | [`writing-goals`](plugins/p/skills/writing-goals/README.md), [`writing-plans`](plugins/p/skills/writing-plans/README.md), `robust-over-simple` | Bound autonomous work, plan executable dependencies and preserve expandable design seams |
| Investigation and improvement | `investigating-and-improving` | Research competing explanations, test improvements and preserve evidence across bounded iterations; see [operation and limits](plugins/p/INVESTIGATION.md) |
| Interface fixes | `aligning-statuslines`, `shift-enter-in-windows-terminal` | Align harness status information and repair multiline input |
| Evaluation | [`building-evals`](plugins/p/skills/building-evals/README.md), `reviewing-evaluation-taxonomies`, `sparring-skills` | Build and audit statistically powered evals, resume local taxonomy review, and run blinded A/B skill sparring with anti-bloat edit gates |
| Review command | [`adequacy-review`](plugins/p/skills/adequacy-review/README.md) | Run portable blinded ensemble review from one versioned contract |
| Statusline commands | `statusline-apply`, `statusline-check`, `statusline-preview`, `statusline-restore` | Apply, inspect, preview, or restore aligned status lines |

## Workflow evidence and evaluation

- **Automatic workflow evidence ([plugins/p/WORKFLOW.md](plugins/p/WORKFLOW.md)):** bounded cross-harness discovery, inspection packets, replay comparisons, review/design evaluation, and recurring follow-ups via `sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow run`. Installs no scheduler, provider call, or global instruction edit.
- **Local evaluation layer ([plugins/p/EVALUATION.md](plugins/p/EVALUATION.md)):** adapters, metrics, rubrics, taxonomy/label review UI, and checkpoint replay. All transcripts, stores, labels, and reports stay outside Git under an operator-selected `RETRO_HOME`.

## Session history coverage

- `retro.py extract` reads Claude, Codex, and Antigravity CLI transcripts; `retro.py pack --days 7` includes redacted moments from each source. Set `RETRO_HOME` outside every repository first.
- Antigravity defaults to `~/.gemini/antigravity-cli` (override with `RETRO_ANTIGRAVITY_HOME`) and reads one export per conversation, preferring `transcript_full.jsonl`.
- Antigravity exports do not expose authoritative main-session populations or per-step token usage; its moments are candidate-sampled rather than ranked in main-session rates. Packs select sessions by start date (active sessions are snapshots, not completed outcomes).

## Local development

Commit your changes first, then install an unreleased branch across **Claude Code**, **Codex**, and **Antigravity** without pushing or publishing:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --source <path-to-checkout> --ref <branch>
```

`--source` accepts a URL or local path and `--ref` a branch or tag. Start a new session, then run `p-doctor --repo-root <path-to-checkout>`.

### Adding a harness

Add one module under `plugins/p/lib/p_harness/adapters/` plus its unit tests (auto-discovered by `p-update` and `p-doctor`). Export an instance as `ADAPTER` subclassing `HarnessAdapter` (`plugins/p/lib/p_harness/base.py`) implementing:

1. `name` (lowercase; sets `P_UPDATE_<NAME>` / `P_DOCTOR_<NAME>` overrides) and `label`.
2. `locate(ctx)` -> executable path or `None`.
3. `copies(ctx, exe)` -> list of `Copy(version, root, scope)` (raise `AdapterError` if unreadable).
4. `plugins(ctx, exe)` -> list of normalized `{id, version, enabled, root, scope}` plugin dicts for `p-doctor` (raise `AdapterError` if unreadable).
5. `install(ctx, exe, source, copies)` -> install from `source.plugin_dir` / `source.marketplace_root`, passing `mutates=True` to `ctx.run` for `--dry-run` support.
6. Optional `expected_version(ctx, exe)`, `finish(ctx, exe, source, copies)`, and `doctor_checks(ctx, exe, plugins)`.

## Validate a checkout

Run the CI contract locally (Linux Python 3.12/3.14 + POSIX `sh -n` + full Windows Python 3.14 suite):

```sh
sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests
sh plugins/p/bin/python-launcher -B plugins/p/bin/stopped-promises.py --selftest
sh plugins/p/bin/p-validate
sh plugins/p/bin/repo-privacy-audit -C .
git diff --check 4b825dc642cb6eb9a060e54bf8d69288fbee4904 HEAD
```

- `p-validate` verifies all three harness manifests, both marketplaces, command adapters, adequacy-review contract/adapters, activation coverage, a relocated plugin copy, and `agy plugin validate` when `agy` is installed (read-only); see [package validation guide](plugins/p/VALIDATION.md).
- `p-validate --base <revision>` checks that `plugins/p` changes include a version bump (exit `2` if `<revision>` is missing). On `main`, `.github/workflows/release-bump.yml` handles manifest bumps and `CHANGELOG.md` automatically.

## Uninstall

Each command removes only the plugin registration:

```sh
claude plugin uninstall p@polstools --scope user
codex plugin remove p@polstools
agy plugin uninstall p
```

Remove marketplaces separately with `claude plugin marketplace remove polstools` or `codex plugin marketplace remove polstools`. Use the name shown by `agy plugin list` for Antigravity.
