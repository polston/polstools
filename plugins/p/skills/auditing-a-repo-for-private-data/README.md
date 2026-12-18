# Auditing a Repo for Private Data (`repo-privacy-audit`)

Read-only sweep of seven Git surfaces (commits, trees, patches, tags, identities, paths, and working files) for private data — personal paths, emails, LAN/machine identifiers, credentials, harvested session history, and account spend or billing metadata (plus custom `-p` patterns for real names or project names).

Uses `bin/repo-privacy-audit` (Python 3 stdlib only), which reports **counts and locations only** without printing matched values.

## When to use it

- Before a repository's first push or when adding a remote.
- Before making a private repository public.
- During CI or local pre-commit checks on public repositories.
- After rewriting history (`git filter-repo`) to verify every category reads zero everywhere.

## How to invoke

- **Claude Code / Antigravity:** `/p:auditing-a-repo-for-private-data [repo path or notes]`
- **Codex:** `$p:auditing-a-repo-for-private-data [repo path or notes]`
- **Directly from a checkout:**

```sh
sh plugins/p/bin/repo-privacy-audit -C <repo> [-v] [-k] [-p <pattern>]...
```

### Options

| Flag | Purpose |
|---|---|
| `-C <repo>` | Repository to audit (defaults to current working directory). Refuses shallow clones because pre-boundary history is absent (`git fetch --unshallow` first). |
| `-v` | List repository paths and commit IDs behind each hit. A path whose own name matches a category is printed as `<name withheld: ...>` so the log never leaks the value. |
| `-k` | Also sweep for secret-style key/value assignments (off by default because configuration code matches legitimately). |
| `-p <pattern>` | Repeatable extra regex (Python `re` syntax plus POSIX bracket classes) for custom identifiers like real names, hostnames, or other project names. Pass on the command line — never commit search patterns into tracked files. |

## How it works

Deleting a file from the working tree leaves it in Git history, and grepping only added patch lines misses removed secrets. `bin/repo-privacy-audit` sweeps seven distinct Git surfaces plus sensitive filenames and large blobs in one read-only pass:

```mermaid
flowchart TD
    A["Run repo-privacy-audit -C repo<br/>(refuses shallow clones)"] --> B["Sweep 7 Git places"]

    B --> P1["msgs: commit messages"]
    B --> P2["trees: every distinct blob<br/>across all commits"]
    B --> P3["patches: added AND removed<br/>hunk lines"]
    B --> P4["tags: tag messages"]
    B --> P5["idents: author/committer/<br/>tagger names"]
    B --> P6["names: every path ever in<br/>history, index, or worktree"]
    B --> P7["work: index + tracked &<br/>unignored worktree files"]

    P1 & P2 & P3 & P4 & P5 & P6 & P7 --> C["Match 10 default categories<br/>+ optional -k & -p patterns<br/>+ sensitive filenames & blobs > 256 KiB"]

    C --> ACC["Filter accepted Git authorship<br/>(author/committer/tagger emails &<br/>well-formed Co-authored-by trailers)<br/>reported separately on 'accepted' line"]

    ACC --> D{"Any category > 0<br/>or sensitive filename?"}
    D -- "No" --> OK["Exit 0: clean<br/>Report places swept, accepted counts,<br/>and any unscanned notes"]
    D -- "Yes" --> HIT["Exit 1: findings<br/>Report category/place counts<br/>(& safe locations with -v; never raw values)"]

    HIT --> FIX["Backup with git bundle,<br/>scrub via git filter-repo<br/>(--invert-paths / --replace-text /<br/>--replace-message)"]
    FIX --> A
```

## What is scanned (and what is not)

### Default mechanical categories (10)

1. `email` — email addresses outside accepted Git authorship metadata.
2. `credential` — common token formats, private-key blocks, authorization headers, and credentials embedded in URLs.
3. `windows_home_path` — Windows user/home paths (raw, JSON-escaped, or percent-encoded).
4. `unix_home_path` — Unix user/home/root paths.
5. `private_ip` — RFC 1918, link-local, CGNAT, and IPv6 ULA/link-local ranges.
6. `mac_address` — colon-, hyphen-, and dot-separated hardware addresses.
7. `internal_hostname` — dotted names under private-use TLDs.
8. `uuid` — non-nil UUIDs (session, account, or device IDs).
9. `money_amount` — four-figure or larger dollar totals (flags four-figure or larger dollar totals without matching small per-unit rates).
10. `account_billing_field` — harness billing, plan, rate-limit, and subscription tier fields.

Plus two structural reports below the table:
- **Sensitive filenames** ever present in history, renames, merges, or the working tree (environment files, key/certificate files, credential stores, shell histories, SQLite/JSONL dumps).
- **Largest blobs** (top 10 blobs `> 256 KiB`), because harvested corpora and logs are usually the biggest files in a repository.
- Binary/UTF-16 files containing NUL bytes have their text runs extracted and swept rather than silently skipped.

### Accepted metadata & unscanned boundaries

- **Accepted authorship line:** Author, committer, and tagger email addresses plus well-formed `Co-authored-by` trailers are counted on a separate `accepted` line rather than flagged. A commit's trailer paragraph qualifies when it contains at least one well-formed `Co-authored-by` line and any other lines in that paragraph are non-email git trailers (such as `Fixes: <sha>`); other email trailers remain flagged. If your repository should not publish author emails at all, treat a non-zero `accepted` count as a finding.
- **Unscanned boundaries (reported via `note:` lines when present):** Reflog-only commits, submodule contents (audit each submodule separately), embedded repositories, unreadable working-tree files (`OSError`), and bare repositories (no index or working tree). Ignored files are never read.
- **No allowlist:** There is intentionally no committed allowlist file, because allowlists become hiding places for real secrets and embed sensitive literals in tracked history.
- **What mechanical scans cannot recognize:** Real names, other project names, and bare passwords have no reliable regex shape — pass them with `-p` and review filenames/blobs manually.

## Exit codes

- `0`: every category read zero in every scanned place and no sensitive filename matched (check `note: NOT SCANNED:` lines in CI or pre-push checks so unreadable working-tree files do not pass silently).
- `1`: at least one category or sensitive filename hit.
- `2`: could not run (not a Git repo, shallow clone, invalid regex/argument, or Git failure).

## Removing leaks safely

1. **Back up first:** `git bundle create ../repo-backup.bundle --all` (rewriting tools can remove files from your working tree).
2. **Rewrite history** with `git filter-repo`:
   - Remove a file from all history: `--path <file> --invert-paths`
   - Scrub literal text in blobs: `--replace-text <replacements-file>`
   - Scrub commit messages separately: `--replace-message <replacements-file>` (`--replace-text` does not rewrite commit messages).
3. **Re-run `repo-privacy-audit`** until every place reads zero. If the leak already reached a remote, force-pushing does not erase remote caches or forks — rotate exposed credentials immediately.
