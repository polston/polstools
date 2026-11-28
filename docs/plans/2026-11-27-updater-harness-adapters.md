# Plan: one p updater, one source, one adapter per harness

Durable location once work starts: `docs/plans/2026-11-27-updater-harness-adapters.md`
in the polstools repository (the repo's dated-plan convention).

## Outcome

Running `p-update` once:

1. obtains p from the remote repository into a directory the updater owns,
   and reports exactly what it obtained (version and commit);
2. updates p in every harness on the computer that has p, each through its own
   adapter, from that one obtained copy;
3. skips and reports a harness that is missing, has no p, cannot be read, or
   fails, and still updates the rest;
4. fails (non-zero exit, a `FAIL` line naming the harness) when any harness
   ends up on files other than the obtained copy, comparing file content, not
   only the version number.

Adding a harness later means adding one adapter file under the adapter package
plus that adapter's own tests. The updater core, the source store, the doctor's
version and content checks, and the update skill need no edit for it.

## Protected requirements

1. Python standard library only; Python 3.9 through 3.14 (the CI matrix runs
   3.9 and 3.14 on Ubuntu, macOS and Windows). `git` is used as an external
   program, as the harnesses themselves use it.
2. Running sessions keep working during and after an update. Concretely: no
   directory a harness may be loading from is modified in place or deleted
   while it can still be in use. Codex versioned cache snapshots stay preserved
   exactly as today.
3. No private data in the repository: tests build everything in temp
   directories; updater output prints no local paths (the doctor already has
   this rule).
4. Repository rules (`CLAUDE.md` / `AGENTS.md` at the repo root): `bin/` is
   stdlib Python or POSIX sh; shared modules go in `plugins/p/lib/`; a tracked
   file is executable exactly when it starts with a shebang; a change under
   `plugins/p` ships with an equal version bump across the three manifests and
   `.claude-plugin/marketplace.json` plus a `CHANGELOG.md` entry; commit
   messages go through `git commit -F -` with a single-quoted heredoc; the
   author tags and publishes, never the executor.
5. Exit-code convention for `bin/` scripts: `0` clean, `1` ran and flagged
   something, `2` could not run.

## Authoritative inputs

- Current code: `origin/main` (1.22.2, commit `50e524a`). The plan was drafted
  against `217b1b5` (1.22.1); the one commit between them touches only the
  sparring-skills files and the version metadata. A stale local `main` is
  never the base.
- `plugins/p/bin/p-update` (614 lines), `plugins/p/bin/p-doctor` (865 lines),
  `plugins/p/skills/update/SKILL.md`, `plugins/p/tests/test_update.py`,
  `plugins/p/tests/test_doctor.py`, `plugins/p/tests/fake_harness.py`,
  `README.md` sections "Update" and "Local development".

## Observed facts this plan relies on

Checked on this computer on 2026-11-27 (values that are local paths were read
without printing them):

1. `claude plugin list --json` reports, for `p@polstools`, an `installPath`
   inside Claude Code's plugin cache, and also `readFromFolder` (the
   marketplace's own `plugins/p` directory) and `folderVersion`. Which of the
   two a running Claude Code session loads is not established; the design
   below is safe under either answer.
2. `codex plugin list --json` reports `marketplaceSource.sourceType: "local"`
   on the p entry; `codex plugin marketplace list --json` returns a `polstools`
   row with `name` and `root` and no `marketplaceSource` field. The current
   `_codex_marketplace_is_git` already treats a missing field as "not git".
3. CLI surfaces, from `--help`:
   - Claude Code: `plugin marketplace add <source> [--scope user|project|local]`,
     `plugin marketplace remove <name>`, `plugin marketplace update [name]`,
     `plugin marketplace list --json`, `plugin update <plugin> [--scope ...]`,
     `plugin install <plugin> [--scope user|project|local]`.
   - Codex: `plugin marketplace add <local path | owner/repo[@ref] | git URL> [--ref]`,
     `plugin marketplace remove <name>`, `plugin marketplace upgrade`,
     `plugin add <plugin@marketplace>`, `plugin remove`.
   - Antigravity: `plugin install <target>` (rejects anything that is not a
     directory), `plugin list [--json]` only.
4. The existing updater reads harnesses through functions it imports from
   `p-doctor` (`_find_executable`, `query_agy`, `normalize_agy_plugins`,
   `codex_installed_root`), and `test_doctor.py` has a test that the doctor's
   Codex cache layout matches the updater's `codex_cache_root()`.
5. `p-doctor --repo-root <root>` compares every installed copy's file digests
   with `<root>/plugins/p` and needs `<root>/.claude-plugin/marketplace.json`.
6. Tests swap the module-level `RUN` of `p-update` and `p-doctor` for a
   `FakeHarness`; executables are found through `P_UPDATE_<NAME>` /
   `P_DOCTOR_<NAME>` environment overrides.
7. An adapter pattern already exists in `plugins/p/retro_eval/adapters/`, but
   that package belongs to the optional evaluation layer and "never executes a
   script"; the updater adapters therefore live in `plugins/p/lib/`, not there.

## Design decisions

1. **Source store** (new, harness-neutral). Owned root, overridable by
   `P_UPDATE_STATE_DIR`:
   - Windows `%LOCALAPPDATA%/p/update`, macOS `~/Library/Application Support/p/update`,
     otherwise `${XDG_DATA_HOME:-~/.local/share}/p/update`.
   - Layout: `<root>/marketplace/` is the marketplace every harness is pointed
     at. It holds `.claude-plugin/marketplace.json` and
     `.agents/plugins/marketplace.json`, copied from the obtained commit with
     only p's `source` rewritten to `./snapshots/<commit>/plugins/p`, and
     `snapshots/<commit>/`, one immutable shallow clone per commit.
   - Obtaining: `git ls-remote <remote> refs/heads/<ref>` gives the commit; if
     `snapshots/<commit>/.p-complete` exists it is reused, otherwise
     `git clone --depth 1 --branch <ref> <remote> <staging>`, check
     `git rev-parse HEAD`, write `.p-complete` last, `os.replace` staging into
     place. The catalog files are rewritten by write-to-temp then `os.replace`.
   - Remote and ref default from a new data file
     `plugins/p/profiles/update-source.json` (`{"remote": "https://github.com/polston/polstools", "ref": "main"}`,
     the public URL the README already publishes); `--source <url-or-path>` and
     `--ref <branch-or-tag>` override for development.
   - Why immutable snapshots plus a rewritten catalog, rather than one
     directory updated in place: fact 1 leaves open that Claude Code may read
     straight from the marketplace folder, and Antigravity may load from what
     it was given. A snapshot never changes after it is complete, so every
     session keeps valid files whichever way the harness reads.
   - Retention: a snapshot superseded for 30 days is pruned, using the same
     superseded-ledger rule the Codex cache uses today, never the current
     snapshot and never one that any harness copy's root lies inside.
   - A lock file (`<root>/update.lock`, created exclusively, removed in
     `finally`) stops a second concurrent `p-update`; a run that finds it exits
     2 with "another p update is running".
2. **Adapter package**: `plugins/p/lib/p_harness/` (proposed name).
   - `base.py`: `Copy(version, root, scope)`, `Source(repo_root, plugin_dir,
     marketplace_root, version, commit)`, `Context(run, dry_run, env, out)`
     where `run(argv, mutates)` runs reads always and records mutating commands
     without running them under dry run, `AdapterError`, and the
     `HarnessAdapter` base class.
   - Adapter contract (proposed):
     - `name` (lowercase, also the env override `P_UPDATE_<NAME>` /
       `P_DOCTOR_<NAME>`), `label` (printed name).
     - `locate(ctx) -> executable | None`: present or not.
     - `copies(ctx, exe) -> list[Copy]`: which p it has; `[]` means no p;
       raises `AdapterError` when unreadable.
     - `install(ctx, exe, source, copies) -> None`: install p from `source`;
       raises `AdapterError` on failure. Under dry run it performs no file
       writes and its mutating commands are recorded as `PLAN` lines.
     - Optional `finish(ctx, exe, source, copies) -> list[Line]` for
       harness-specific follow-up (default none), and optional
       `doctor_checks(ctx, exe, plugins) -> list[Check]` (default none).
   - `registry.py`: `discover()` imports every module in
     `p_harness/adapters/` with `pkgutil.iter_modules`, takes its `ADAPTER`,
     sorts by `name`. Adding a harness is adding one module there.
   - `common.py`: `run_utf8`, `find_executable(name, prefix, extra_candidates)`,
     `tree_digest`, `atomic_copytree`, `prune_superseded(roots, keep, ledger)`
     moved out of `p-update` / `p-doctor` so both use one definition.
3. **Adapters** (`p_harness/adapters/claude.py`, `codex.py`, `antigravity.py`):
   - Claude Code: `copies` from `plugin list --json`, root = `installPath`.
     `install`: if the `polstools` marketplace is not a `directory` source at
     `source.marketplace_root`, repoint it (exact steps settled by the
     investigation, Task 0); then `plugin marketplace update polstools` and
     `plugin update p@polstools --scope <s>` for each scope that had p.
     Post-install check inside the adapter: when `readFromFolder` is reported
     it must lie inside the current snapshot, else `AdapterError`. `finish`:
     `statusline-ctl profile-sync` from the updated copy (today's
     `sync_status_indicator`, same exit mapping).
   - Codex: everything Codex-specific moves here unchanged in behaviour: cache
     root, snapshot backup under `<CODEX_HOME>/p-update/cache-snapshots`, the
     re-add marker `<CODEX_HOME>/p-update/codex-readd-pending` and its
     recovery on the next run, `preserve_cache_versions`, refusal to remove
     without an installed snapshot. Sequence: back up snapshots, write marker,
     `plugin remove p@polstools`, repoint the `polstools` marketplace to
     `source.marketplace_root` when it is registered anywhere else
     (`marketplace remove` then `marketplace add <root>`), `plugin add
     p@polstools`, clear marker, reconcile snapshots. The `marketplace
     upgrade` branch disappears once the marketplace is local and owned.
     `finish`: prune superseded cache snapshots; `skill-profile-ctl
     sync-native` from the Codex copy when the p region is present in the
     Codex config.
   - Antigravity: `copies` via the moved `normalize_agy_plugins`/`query_agy`.
     `install`: `agy plugin install <source.plugin_dir>`, which is a directory
     as the CLI requires. It no longer depends on another harness's copy, so
     `--agy-source` and the "Antigravity alone" refusal are removed.
4. **Updater core** (`plugins/p/bin/p-update`, rewritten): contains no harness
   name or label (enforced by a test). Flow:
   1. take the lock; obtain the source (failure: exit 2, nothing changed);
      print `SOURCE p <version> at <commit7> from <remote> <ref>`.
   2. for each adapter: `locate` (absent: `SKIP <label> is not installed`),
      `copies` (error: `FAIL <label> could not be read: ...`; empty:
      `SKIP <label> does not have p`).
   3. for each adapter with p: `install`, then re-read `copies` and compare
      each copy's `tree_digest` with the snapshot's `plugins/p` and its version
      with the source version. Match: `PASS <label> on p <version> (<commit7>)`.
      Otherwise `FAIL <label> ended on <version>, <n> files differ from the
      obtained copy`. An `AdapterError` gives `FAIL <label>: <reason>` and the
      loop continues.
   4. `finish` for each passed adapter; prune source snapshots; run the doctor
      from `snapshot/plugins/p/bin/p-doctor --repo-root <snapshot>`.
   5. Exit: `2` if the source could not be obtained, the lock is held, or no
      harness has p; else `1` if any harness has a `FAIL` from steps 2-3 or
      the doctor or a `finish` step flagged something; else `0`. A failed
      harness is "ran and flagged" under the repo's exit convention.
   - `--dry-run`: obtains nothing; runs `ls-remote` to print the commit it
     would obtain, reads every harness, prints each adapter's recorded
     `PLAN` commands, changes no file and no harness.
   - Behaviour change, stated in the changelog: today an unreadable harness
     stops the whole update with nothing changed; afterwards it is reported
     and the others update (agreed direction 4).
5. **Doctor**: its per-harness discovery, plugin listing, version and content
   checks go through `registry.discover()`; the obsolete-ID and Codex-config
   checks move into the adapters' `doctor_checks`. Without this, a fourth
   harness would update but be invisible to the doctor, which breaks "one
   adapter and nothing else". The doctor stays offline: it compares against
   the marketplace the harness is registered with, which after an update is the
   owned catalog.

Boundary map:

```
profiles/update-source.json --(remote, ref)--> lib/p_harness/source.py
source.py --(Source: snapshot, catalog root, version, commit)--> bin/p-update (core)
bin/p-update --(Context, Source)--> lib/p_harness/adapters/<harness>.py --> harness CLI
bin/p-update --(snapshot/plugins/p/bin/p-doctor --repo-root snapshot)--> doctor
bin/p-doctor --(registry.discover, copies, doctor_checks)--> adapters
```

Non-overlap: `p_harness` adapters answer only "present / which copy / install
from here" and their optional follow-ups; `retro_eval/adapters` reads session
history for evaluation and is untouched. `p-update` mutates; `p-doctor` stays
read-only.

## Tasks

Dependencies are explicit; tasks with the same "after" set can run at once in
separate worktrees (one branch each, forked from the feature branch). All
lanes are file-disjoint as listed.

Setup (before Task 0): `git fetch`, create the feature
worktree and branch from `origin/main` (not local `main`), and run the full
test command once to record the baseline:
`sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests`.

### Task 0. Settle the two harness questions the repoint depends on

After: setup. Files: none committed; findings recorded in the plan's
change log.

Questions, answered from the harness documentation first; only if the docs do
not settle them, by one probe per harness in an isolated home
(`CLAUDE_CONFIG_DIR=<temp>` for Claude Code, `CODEX_HOME=<temp>` for Codex)
with a fixture marketplace whose catalog points at
`./snapshots/<x>/plugins/p`. Before and after the probe, record a digest of the
live `claude plugin list --json` and `codex plugin list --json` output; they
must be identical, proving the live setup was untouched.

1. Do Claude Code and Codex accept a local marketplace whose p `source` is a
   nested relative path (`./snapshots/<commit>/plugins/p`) and install from it?
   - Yes: design decision 1 as written.
   - No for a harness: the catalog instead carries `plugins/p` as a full copy
     of the current snapshot's plugin directory, written to a new sibling and
     swapped by rename; Task 2 gains that step, and the Claude adapter's
     `readFromFolder` check then requires that harness to load from its cache
     (if it does not, stop and bring the trade-off to the operator: in-place
     catalog versus a per-update marketplace re-registration).
2. Does `claude plugin marketplace remove polstools` uninstall p, and in
   which scopes? Does `marketplace add` with an existing name replace it?
   - Remove keeps p's entries: repoint = remove, add, then the per-scope update.
   - Remove uninstalls p: repoint = record scopes, write a Claude re-add
     marker in the owned root, remove, add, `plugin install p@polstools
     --scope <s>` for each recorded scope, clear marker; recovery on the next
     run mirrors Codex's.
   - Add replaces in place: repoint = add only.

### Task 1. Adapter package skeleton and shared helpers

After: setup (independent of Task 0). Files: new `plugins/p/lib/p_harness/__init__.py`,
`base.py`, `common.py`, `registry.py`, `adapters/__init__.py`; new
`plugins/p/tests/test_harness_registry.py`.

Deliverable: the contract in design decision 2; helpers moved by copy (the
originals are deleted in Tasks 4 and 5, so nothing breaks in between).
Checks:
- registry discovers a fixture adapter module dropped into a temp package
  path, ordered by name, and rejects a module without `ADAPTER`;
- `Context.run` under dry run records a mutating command and still runs a
  read;
- `prune_superseded` keeps the `keep` set and anything younger than 30 days
  (port the existing retention test).

### Task 2. Source store

After: Task 1. Files: new `plugins/p/lib/p_harness/source.py`, new
`plugins/p/profiles/update-source.json`, new `plugins/p/tests/test_update_source.py`.

Tests use a real local git repository built in a temp dir with a fixture
plugin (`write_plugin`) and both marketplace files, as the remote. Checks:
- first obtain creates `snapshots/<commit>/` with `.p-complete` and a catalog
  whose p source is `./snapshots/<commit>/plugins/p`, and whose other fields
  equal the source's catalog;
- a second obtain at the same commit makes no clone (assert via a recording
  runner) and returns the same `Source`;
- a new commit on the fixture remote yields a second snapshot; the first
  stays byte-identical (digest before and after);
- an interrupted clone (staging left behind, no `.p-complete`) is discarded
  and redone, never reused;
- an unreachable remote raises and leaves the catalog unchanged;
- the lock: a second acquire fails while the first is held.

### Task 3a / 3b / 3c. The three adapters

After: Task 1; the repoint step of 3a and 3b also after Task 0. Run as three
parallel lanes. Files, one lane each:
- 3a `lib/p_harness/adapters/claude.py`, `tests/test_adapter_claude.py`;
- 3b `lib/p_harness/adapters/codex.py`, `tests/test_adapter_codex.py`;
- 3c `lib/p_harness/adapters/antigravity.py`, `tests/test_adapter_antigravity.py`.

Each lane drives its adapter against `FakeHarness` (existing
`tests/fake_harness.py`, unchanged) through a `Context` whose runner is the
fake. Checks per lane:
- present/absent through `P_UPDATE_<NAME>`, including the Windows fallback
  candidate paths the doctor has today (`claude.exe` under `~/.local/bin`,
  `codex.exe` under `%LOCALAPPDATA%/Programs/OpenAI/Codex/bin`);
- `copies` on the current CLI shapes (port the shape tests from
  `test_doctor.py` and `test_update.py`), `[]` for no p, `AdapterError` for
  non-zero exit, invalid JSON and non-UTF-8 output (reuse `garbled_cli`);
- `install` issues exactly the expected command sequence, including repoint
  when the marketplace is registered elsewhere and no repoint when it already
  points at the owned catalog;
- dry run issues no mutating command and writes no file.
Lane-specific:
- 3a: every scope that had p is updated; `readFromFolder` outside the current
  snapshot raises; `finish` calls `statusline-ctl profile-sync` from the given
  root and maps exit codes as today.
- 3b: port every `CachePreservationTests` and `SnapshotSafetyTests` case and
  the interrupted-re-add recovery tests unchanged in substance; the cache
  layout test now compares the adapter's cache root with the doctor's (moved
  into this lane's tests).
- 3c: install passes `source.plugin_dir`; a pre-existing copy with the same
  version and different files is replaced (two copies can carry one version number and different files).

### Task 4. Updater core rewrite

After: Task 1 (developed against fixture adapters); its integration tests
after Tasks 2 and 3a-3c merge. Files: `plugins/p/bin/p-update`,
`plugins/p/tests/test_update.py` (rewritten; harness-specific cases now live in
the adapter tests).

Checks (fixture adapters plus a fixture source):
- a test reads `bin/p-update` and asserts it contains none of the discovered
  adapters' `name` or `label` strings;
- absent harness: `SKIP ... is not installed`; no p: `SKIP ... does not have p`;
- one adapter raising on `copies` and one raising on `install`: both `FAIL`,
  the others `PASS`, exit 1;
- an adapter whose post-install copy has the right version but one changed
  file: `FAIL ... files differ`, exit 1 (the same-version case);
- a held lock exits 2; no harness with p exits 2;
- one test starts the shipped `bin/p-update` as a subprocess through
  `python-launcher`, with fake harness executables via `P_UPDATE_<NAME>`, a
  local git fixture remote via `--source`, and `P_UPDATE_STATE_DIR` in a temp
  dir, and asserts the `SOURCE` and `PASS` lines, the exit code, and that no
  temp path appears in the output;
- all match, doctor returns 1: exit 1; all match, doctor 0: exit 0;
- `--dry-run`: no install calls, no file under the owned root created, `PLAN`
  lines printed;
- output contains no temp-dir path (assert the temp root string is absent).
Integration (after merge of 2 and 3a-3c): `FakeHarness` with all three
harnesses, a local git fixture remote, end to end: all three end on the
fixture commit; rerun is idempotent (no clone, same PASS lines); Codex
interrupted re-add is recovered by the rerun.

### Task 5. Doctor reads harnesses through the adapters

After: Tasks 3a-3c. Files: `plugins/p/bin/p-doctor`, `plugins/p/tests/test_doctor.py`.

Remove the doctor's copies of the moved helpers and normalizers; discovery and
listing go through `registry.discover()`; obsolete-ID and Codex-config checks
come from `doctor_checks`. Check keys and messages stay as they are (`claude.*`,
`codex.*`, `agy.*`), so existing assertions hold. Check: every existing
`test_doctor.py` test passes with only import-path edits, plus one new test
that a fixture fourth adapter appears in the doctor's version and content
checks without a doctor edit.

### Task 6. Docs, skill, version

After: Tasks 0 and 4 (content), may be drafted in parallel with Task 5.
Files: `plugins/p/skills/update/SKILL.md`, `README.md` (Update, Local
development), `CHANGELOG.md`, the three manifests and
`.claude-plugin/marketplace.json` (bump to 1.23.0).

- The skill and README describe: obtained once from the remote into an owned
  directory, every harness repointed to it, a failing harness reported while
  the rest update, `--source`/`--ref` for development builds replacing the
  manual marketplace-repoint recipe, `--agy-source` gone.
- `PackagingTests` in `test_update.py` currently asserts the README contains
  "preserves prior Codex cache snapshots" and the update command line; keep
  both phrases true or update the assertions in the same commit.
- Run the `finding-what-a-change-made-false` pass over the branch for any
  other doc still describing `--agy-source`, the Codex marketplace upgrade
  branch, or the "unreadable harness stops everything" rule (grep those
  strings across the repo).

### Task 7. Gate

After: all of the above merged into the feature branch. Run:
- the full unit test command above;
- `sh plugins/p/bin/p-validate` and `sh plugins/p/bin/p-validate --base origin/main`;
- `sh plugins/p/bin/repo-privacy-audit -C .`;
- `git diff --check origin/main HEAD`.
Join check: Tasks 3b and 4 both touch the Codex interrupted-re-add path
(adapter recovery, core rerun). Read both sides of that call on the joined
branch and confirm the integration test covers the rerun.

### Task 8. Real run on this computer

After: Task 7. Changes the operator's live harness registrations (that change
is the outcome asked for); pushing is not part of it.

1. `p-update --dry-run` from the worktree: expect one `SOURCE` line at the
   remote's current `main` commit, `PLAN` repoint lines for Claude Code and
   Codex (both registered at the stale checkout), an Antigravity install
   `PLAN`, and nothing changed (live `plugin list --json` digests identical
   before and after).
2. `p-update` from the worktree, defaulting to the public remote: expect all
   three harnesses `PASS` at the remote's version and commit, which replaces
   the stale 1.10.1 in Claude Code and Codex and the differing Antigravity
   copy. Expect the doctor's content checks to PASS against the snapshot.
3. Confirm a session started before step 2 still runs a p skill (its files
   are in a Codex snapshot or a cache copy that still exists).
Until the operator publishes the branch, the remote holds the old updater;
the operator then gets the new updater from the remote on the next run.

### Task 9. Guard the sparring helper's permission call on Windows

After: setup. Independent lane. Files:
`plugins/p/skills/sparring-skills/scripts/skill_spar.py`,
`plugins/p/tests/test_sparring_skills.py`.

`os.fchmod` does not exist on Windows before Python 3.13, so the helper's
anonymize step raises there and `p-validate` fails its sparring self-check.
Guard the call with `hasattr(os, "fchmod")`. One test patches `os.fchmod` out
and asserts the file is still written.

## Stated limitation

Adapters are discovered from the copy of p that is running. An adapter newly
published to the remote takes effect on the run after the updater itself was
updated. No re-execution of the obtained copy is added. The update skill, the
README "Update" section and the changelog say so.

## Next ready task

Setup, then Task 0 and Task 1 in parallel (Task 1 does not depend on Task 0).
Both are authorized by the agreed direction; Task 8 changes live harness
registrations and runs after the gate.

## Assumptions and what would overturn them

1. Codex reads a local marketplace's catalog live from its root (no snapshot
   of the catalog itself). Overturned if, after the catalog is rewritten,
   `codex plugin add` installs the previous commit; the core's digest check
   would report it as `FAIL`. Response: the Codex adapter re-registers the
   marketplace (remove, add) on every install instead of only on repoint.
2. Claude Code's `plugin update` installs a changed version from a directory
   marketplace after `marketplace update`. Overturned by the same digest
   `FAIL`; response as in 1 for the Claude adapter.
3. `git` is on PATH wherever a harness is installed. Overturned by a
   `FileNotFoundError` from the clone; the source store reports "git is not
   available", exit 2, nothing changed. No fallback is planned.
4. A same-version, different-content release reaching Claude Code or Codex
   may not be reinstalled by those CLIs. The updater reports it as `FAIL`
   rather than forcing an uninstall that could remove files a running session
   uses; the repo's version-bump rule (`p-validate --base`) is what prevents
   such releases.

Rollback: until Task 8, nothing outside the worktree and temp dirs changes.
After Task 8, the previous state is restored by re-registering the
`polstools` marketplace at the checkout (README "Local development" recipe)
and rerunning the 1.22.1 updater; Codex snapshots and the owned snapshots are
retained for 30 days, so running sessions are unaffected either way.

## Change log

- 2026-11-27: plan written against `origin/main` 1.22.1 (`217b1b5`).
- 2026-11-27: amended before execution: harness failure exits 1; exit 2 only
  for source, lock, or no harness with p; subprocess test of the shipped
  entry point; stated first-run limitation for new adapters; Task 9 added.
- 2026-11-27: base moved to `50e524a` (1.22.2). Target version stays 1.23.0.
- 2026-11-27: setup baseline on Windows, Python 3.12, before any change: the
  full unittest command ran 1437 tests with 217 distinct failing tests, none
  in `test_update` or `test_doctor`; `p-validate` failed only its
  sparring-skills self-check; `repo-privacy-audit` reported one category with
  hits already in published history. The gate on this platform is therefore:
  no test fails that passed at baseline, every updater, doctor and adapter
  test passes, and the privacy audit reports nothing new.
- 2026-11-27: Task 0 settled, from the harness documentation and one probe
  per harness in an isolated home (live plugin listings and state files
  byte-identical before and after):
  - Both harnesses accept a local marketplace whose p source is the nested
    relative path `./snapshots/<commit>/plugins/p`. Design decision 1 stands
    as written; the fallback branch is not needed.
  - Claude Code loads a relative-path plugin of a local marketplace in place,
    from the folder the catalog names. Rewriting the catalog moves
    `readFromFolder` at once, with no command. `plugin update` then brings
    the recorded version and the cache copy in step.
  - Claude Code `plugin marketplace add <dir>` for a name that is already
    registered re-points it and keeps the installed plugin.
    `plugin marketplace remove` uninstalls every plugin installed from it.
    The Claude adapter therefore re-points with `marketplace add` alone and
    never removes; no re-add marker is needed for Claude Code.
  - Claude Code's plugin commands ran in a home with no login.
  - Codex reads the catalog when `plugin add` runs and copies the plugin into
    its versioned cache. `plugin marketplace remove` leaves the cache in
    place. The Codex adapter sequence stands as written.
  - In a home under the system temp directory Codex prints a warning line
    before its JSON; adapter tests cover output with a leading non-JSON line
    being rejected as unreadable.
