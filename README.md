# polstools

One `p` plugin for Claude Code, Codex, and Antigravity: home/work skill activation,
repository safety, cross-harness diagnostics and goal design, workflow
evidence, evaluation, aligned status lines, and small
platform fixes. Runtime scripts use only POSIX shell or Python's standard
library.

## Requirements

Python 3.12 or newer and a POSIX `sh`. The scripts are started through `sh`; on
Windows that is the one Git Bash provides. They find a suitable Python
themselves through `plugins/p/bin/python-launcher`.

**Windows source capture:** the workflow's source-file capture runs natively on
Windows. Windows has no directory-relative no-follow open, so capture refuses
links along the path, then asks Windows where the opened file really is and
refuses anything that is not the checked path. The Windows CI job runs the full
test suite.
See [workflow platform coverage](plugins/p/WORKFLOW.md#platform-coverage).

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

Start a new session after installing or changing the plugin. Skills may trigger
from their descriptions; invoke one explicitly as `/p:<skill>` in Claude Code and
Antigravity, or `$p:<skill>` in Codex. Antigravity also accepts `/<skill>`, but
seven names are both a command and a skill there and the short form is
ambiguous for them, so use `/p:<skill>`.

The plugin installs no session or prompt hooks and does not prescribe a
response format.

## Diagnose

Run `/p:doctor` in Claude Code or Antigravity, or `$p:doctor` in Codex. From a development
checkout, compare the live installations with that checkout directly:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-doctor --repo-root .
```

The doctor reports package-metadata drift, installed-version drift, disabled or
obsolete polstools plugins, Python discovery failures, installed-file drift,
activation policy, and status line health. It is read-only and omits
installation paths and raw command errors.
Exit 0 is healthy, exit 1 found actionable drift, and exit 2 means an available
harness could not be checked.

## Update

Use the plugin-owned updater from a checkout or installed plugin root:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update
```

The updater obtains p once from the public repository into a directory it
owns, and prints what it got as a `SOURCE` line (version and commit). It then
points every harness that has p (Claude Code, Codex, Antigravity) at that copy
and updates each through its own adapter. A harness that is not installed or
has no p is skipped. A harness that cannot be read or fails gets a `FAIL` line
and the others still update. Afterwards each harness is checked by file
content against the obtained copy, not only by version number, and the doctor
runs from that copy. The Codex adapter preserves prior Codex cache snapshots so
already-running sessions keep valid skill paths, and regenerates Codex
skill-activation entries with `skill-profile-ctl sync-native` when p owns a
region of the Codex config. If the Codex re-add fails, the updater prints a
`FAIL` line naming `codex plugin add p@polstools`; run it once the cause is
fixed. Start new sessions to load the new version.

Exit 0 means every harness matches the obtained copy. Exit 1 means a harness
failed, or the doctor or a follow-up step flagged something. Exit 2 means the
source could not be obtained, another update is running, or no harness has p.
Antigravity needs nothing extra, also when it is the only harness with p.

`--dry-run` prints the commit it would obtain and each harness's planned
commands without changing anything:

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --dry-run
```

Adapters are loaded from the copy of p that is running, so an adapter newly
published to the remote takes effect on the run after the updater itself was
updated.

## Local development

To install a branch of a checkout instead of the published `main`, name it.
Only commits are obtained, so commit the work first. This changes only the
harnesses' local plugin registrations; it does not push or publish anything.
One command covers every harness that has p (Claude Code, Codex, Antigravity).

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --source <path-to-checkout> --ref <branch>
```

`--source` takes a repository URL or a local path and `--ref` a branch or tag.
Start a new session, then run the doctor against `<path-to-checkout>`.

### Adding a harness

One adapter module under `plugins/p/lib/p_harness/adapters/` is all a new
harness needs, plus that adapter's own tests. The updater and the doctor find
adapters by listing that package, so nothing else is edited. The module defines
a `HarnessAdapter` subclass (`plugins/p/lib/p_harness/base.py`) and exports an
instance as `ADAPTER`; a module without `ADAPTER` is rejected. The subclass
provides:

1. `name` (lowercase; also the `P_UPDATE_<NAME>` and `P_DOCTOR_<NAME>`
   override for the executable) and `label` (the name printed).
2. `locate(ctx)`: the executable, or `None` when the harness is not installed.
3. `copies(ctx, exe)`: the `Copy(version, root, scope)` list of p it holds; an
   empty list means no p, and `AdapterError` means it could not be read.
4. `install(ctx, exe, source, copies)`: install p from the obtained copy
   (`source.plugin_dir`, or `source.marketplace_root` for a marketplace),
   running every command through `ctx.run` and passing `mutates=True` for one
   that changes anything, so `--dry-run` can print it. Raise `AdapterError` on
   failure.
5. Optionally `finish(ctx, exe, source, copies)` for follow-up lines and
   `doctor_checks(ctx, exe, plugins)` for harness-specific doctor checks.

## Uninstall

Each command removes only the plugin registration.

```sh
claude plugin uninstall p@polstools --scope user
codex plugin remove p@polstools
agy plugin uninstall p
```

Remove a marketplace registration separately with
`claude plugin marketplace remove polstools` or
`codex plugin marketplace remove polstools`. The name Antigravity expects is
the one `agy plugin list` shows.

## Capabilities

| Area | Skills or commands | Purpose |
|---|---|---|
| Plugin health | `doctor`, `update` | Compare every harness's live install and update without breaking active sessions |
| Skill activation | `home`, `work`, `managing-skill-activation` | Switch session profiles and manage defaults or overrides |
| Repository safety | `auditing-a-repo-for-private-data`, `checking-branch-base-before-a-pr`, `finding-what-a-change-made-false` | Catch private data, branch-base mistakes, and documentation drift |
| Workflow evidence | `auditing-workflow-rules-against-behavior`, `counting-stopped-promises`, `deciding-the-prompt-cache-ttl`, `finding-friction-in-recent-sessions`, `scouting-tools-for-open-frictions` | Measure recurring friction before changing rules or tools |
| Agent contracts | `auditing-agent-contracts` | Diagnose dispatch scope, missing inputs, unusable results, and parent rework before adding agent roles |
| Improvement follow-up | `reviewing-improvement-effects` | Bind a reversible pilot to comparable evidence, quality constraints, and a keep/revise/revert or insufficient-evidence review |
| Goals, plans and decisions | `writing-goals`, `writing-plans`, `robust-over-simple` | Bound autonomous work, plan executable dependencies and preserve expandable design seams |
| Investigation and improvement | `investigating-and-improving` | Research competing explanations, test improvements and preserve evidence across bounded iterations; see [operation and limits](plugins/p/INVESTIGATION.md) |
| Interface fixes | `aligning-statuslines`, `shift-enter-in-windows-terminal` | Align harness status information and repair multiline input |
| Evaluation | `building-evals`, `reviewing-evaluation-taxonomies`, `sparring-skills` | Build and audit statistically powered evals, resume local taxonomy review, and run blinded A/B skill sparring with anti-bloat edit gates |
| Review command | `adequacy-review` | Run portable blinded ensemble review from one versioned contract |
| Statusline commands | `statusline-apply`, `statusline-check`, `statusline-preview`, `statusline-restore` | Apply, inspect, preview, or restore aligned status lines |

## Validate a checkout

The CI workflow runs these commands on Linux under Python 3.12 and 3.14, plus
a shell syntax check of the POSIX scripts, the stopped-promises self-test, and
the Windows Python 3.14 job, which runs a smoke subset and then the full test suite. Run the same contract locally before integration:

```sh
sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests
sh plugins/p/bin/python-launcher -B plugins/p/bin/stopped-promises.py --selftest
sh plugins/p/bin/p-validate
sh plugins/p/bin/repo-privacy-audit -C .
git diff --check 4b825dc642cb6eb9a060e54bf8d69288fbee4904 HEAD
```

`p-validate` checks the three harness manifests and both marketplace entries,
canonical skill adapters, the adequacy-review contract and native adapters,
activation coverage, and one relocated copy of the plugin run from a path
other than the checkout. When `agy` is installed
it also runs Antigravity's own validator on a temporary copy under a scratch
home; without `agy` that check is skipped. It does not register, install,
publish, or otherwise change any harness. `p-validate --base <revision>` also
fails when `plugins/p` differs from that revision without a version increase;
a revision the clone does not have exits 2. On `main`,
`.github/workflows/release-bump.yml` bumps the plugin manifests and
`CHANGELOG.md` automatically after a PR touching `plugins/p/` merges.

Use `/p:work` (Claude Code, Antigravity) or `$p:work` (Codex) to keep
repository-publication audits and local session-history workflows out of the
current work session. Use `/p:home` or `$p:home` to restore the compatibility
profile where every skill is enabled. The `managing-skill-activation` skill
reports the effective policy, sets a global default, and manages individual
overrides. A per-session switch needs the harness's session id in the agent's
shell; on Antigravity the controller looks for `ANTIGRAVITY_CONVERSATION_ID`.
Without a session id, `skill-profile-ctl work` exits 2 with "no supported
harness session id is set", and `skill-profile-ctl use work --global` sets the
default for every session instead.

Activation is advisory on every harness: each governed skill checks its profile
first and stops when told to, but no harness blocks a skill that skips the
check. Only Codex can hide disabled skills from its catalog, through an
explicit `skill-profile-ctl sync-native`.

Claude's supported statusline paths show the active session as `p:w` or `p:h`;
Codex keeps its native footer and confirms the selection in the command
response. An Antigravity plugin cannot register a status line. Check whether
its p renderer is active with
`sh plugins/p/bin/python-launcher plugins/p/bin/statusline-ctl antigravity`;
when it is not, the command exits 1 and prints the `/statusline <command>` line
to type in an Antigravity session.

The optional local evaluation layer is documented in
[`plugins/p/EVALUATION.md`](plugins/p/EVALUATION.md). Transcripts, labels,
manifests, telemetry, and generated reports remain outside Git under an
operator-selected `RETRO_HOME`.

The [automatic workflow evidence framework](plugins/p/WORKFLOW.md) adds bounded
cross-harness discovery, evidence-linked inspection, case outcomes, replay
comparisons, review/design evaluation, and recurring follow-up state. Run
`sh plugins/p/bin/python-launcher plugins/p/bin/retro-eval-workflow run`;
the agent chooses the study parameters and inspects the private output.
No scheduler, provider call, global instruction change, or response format is
installed. See [plugins/p/WORKFLOW.md](plugins/p/WORKFLOW.md) and
[plugins/p/EVALUATION.md](plugins/p/EVALUATION.md) for the workflow contract,
rubric boundaries, and executable coverage.

## Session history coverage

`retro.py extract` reads Claude, Codex, and Antigravity CLI transcripts;
`retro.py pack --days 7` includes redacted moments from each source. Set
`RETRO_HOME` to a directory outside every repository before extracting.
Antigravity's data directory defaults to `~/.gemini/antigravity-cli` and can be
overridden for ingestion with `RETRO_ANTIGRAVITY_HOME`. Only one transcript
export per conversation is measured, preferring `transcript_full.jsonl`.

Antigravity session populations are not observable in these exports, and token
usage is not measured: exports do not carry it on every step. Its moments are
explicitly candidate-sampled, not ranked or included in main-session rates. The
separate evaluation adapters read Antigravity exports as well. Packs select
sessions by their start date; an active session is a snapshot, not a completed
outcome.
