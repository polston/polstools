# Updating `p` (`p-update`)

Plugin-owned, single-source updater that fetches `p` once into a versioned snapshot directory and updates every installed harness (**Claude Code**, **Codex**, and **Antigravity**) without breaking running sessions.

## When to use it

- After a new `p` release is published on `main`.
- When testing a local branch or tag across all installed harnesses before pushing (`--source` + `--ref`).
- To preview what would change without modifying any harness (`--dry-run`).

## How to invoke

- **Claude Code / Antigravity:** `/p:update`
- **Codex:** `$p:update`
- **Directly from a repository checkout:**

```sh
sh plugins/p/bin/python-launcher plugins/p/bin/p-update
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --dry-run
sh plugins/p/bin/python-launcher plugins/p/bin/p-update --source . --ref <branch>
```

- **Directly from an installed plugin root:**

```sh
sh bin/python-launcher bin/p-update
sh bin/python-launcher bin/p-update --dry-run
```

### Options

| Flag | Purpose |
|---|---|
| `--dry-run` | Resolves the target commit, surveys every harness, and prints the planned commands without fetching snapshots or changing files. |
| `--source <url-or-path>` | Repository URL or local checkout path to obtain `p` from (defaults to the plugin's configured upstream remote). |
| `--ref <branch-or-tag>` | Branch or tag to obtain (defaults to `main`). |

## How it works

`bin/p-update` acquires an update lock, obtains `p` once, drives each installed harness through its adapter (`plugins/p/lib/p_harness/adapters/`), verifies every installation by **file-content digest** (not version number alone), reconciles setup state, safely prunes unreferenced old snapshots, and runs `bin/p-doctor` from the obtained copy:

```mermaid
flowchart TD
    A["Run p-update<br/>(optional --dry-run, --source, --ref)"] --> DR{"--dry-run?"}

    DR -- "Yes" --> DRY["Resolve commit (no lock/fetch)<br/>Survey harnesses & print PLAN lines<br/>Exit 0 (1 if read/plan failed, 2 if source/none)"]

    DR -- "No (live)" --> L["Acquire source lock &<br/>validate setup registry"]
    L -- "Lock held or invalid setup" --> E2["Exit 2: nothing changed"]

    L --> S["Obtain p once into snapshot store<br/>Print SOURCE version & commit"]
    S -- "Source unreachable" --> E2
    S --> V["Survey all harness adapters<br/>(Claude Code, Codex, Antigravity)"]

    V -->|"Harness absent or<br/>does not have p"| SK["Print SKIP"]
    V -->|"Harness unreadable"| FR["Print FAIL (others continue)"]
    V -->|"No harness has p"| E2B["Exit 2 (or 1 if read failed)"]

    V -->|"Harnesses with p"| I["Install per harness via adapter<br/>(failing harness does not block others)"]
    I --> C["Verify every installed copy<br/>by file-content digest & version"]
    C -- "Mismatch" --> F1["Print FAIL"]
    C -- "Exact match" --> P1["Print PASS"]

    P1 --> FIN["Run adapter follow-ups<br/>(Claude statusline, Codex sync-native)"]
    FIN --> REC["Run scoped p-setup reconcile<br/>from obtained copy"]
    F1 --> REC
    REC --> PR{"All steps clean &<br/>inventory complete?"}
    PR -- "Yes" --> PRUNE["Lock setup roots & prune old snapshots<br/>(uncertain inventory prints SKIP & flags exit 1)"]
    PR -- "No" --> SKIPP["Print SKIP pruning"]

    PRUNE --> DOC["Run p-doctor --repo-root snapshot<br/>from the obtained copy"]
    SKIPP --> DOC

    DOC --> RES{"Any FAIL / FLAG / prune error<br/>or uncertain-inventory SKIP /<br/>doctor exit != 0?"}
    RES -- "No" --> E0["Exit 0: verified<br/>Start new sessions to load new version"]
    RES -- "Yes" --> E1["Exit 1: inspect reported lines &<br/>rerun p-update after fixing"]
```

## Key design properties

- **Session-safe snapshots:** Prior cache snapshots referenced by active sessions or setup pointers are preserved during updates and only pruned when inventory is complete and locked.
- **Content-verified, not version-trusted:** Every installed copy is compared file-by-file (`tree_digest`) against the obtained snapshot so stale files under a matching version number are caught.
- **Fault isolation across harnesses:** Missing harnesses print `SKIP`; a failing harness prints `FAIL` without blocking healthy harnesses from updating.
- **Adapter bootstrap limitation:** Adapters load from the currently running copy of `p`, so a newly published adapter takes effect on the run *after* the updater itself is updated.
- **Safe to rerun:** After an interrupted or failed run, fix the reported cause and rerun `p-update` rather than replaying individual steps by hand. If Codex re-add fails, the output names `codex plugin add p@polstools` to run once fixed.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Every harness matches the obtained copy, follow-ups and setup reconciliation succeeded, and `p-doctor` passed. Start new sessions to load the new version. |
| `1` | A harness failed to read/install/verify, a follow-up or setup reconciliation failed, snapshot pruning failed or skipped due to uncertain inventory, or `p-doctor` flagged drift. |
| `2` | Source could not be obtained, another `p-update` holds the lock, the setup registry is invalid, or no available harness has `p` installed. |

See also [ADR 0003](https://github.com/polston/polstools/blob/main/docs/adr/0003-one-source-updater-with-harness-adapters.md).
