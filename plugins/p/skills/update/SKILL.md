---
name: update
description: Use only when the operator asks to update p across installed harnesses (Claude Code, Codex, Antigravity); it obtains p once and keeps versioned snapshots that active sessions still reference.
---

# Update p safely

Before any other action, run
`<python> <plugin-root>/bin/skill-profile-ctl check update`. If it exits 1 or
2, stop and report its output. `<plugin-root>` is the absolute path two
directories above this `SKILL.md`, whose directory is
`<plugin-root>/skills/update`; take it from this file's own path, never from
the working directory or an environment variable. `<python>` is `sh
<plugin-root>/bin/python-launcher`.
Quote both paths and write them with forward slashes, also on Windows. If the
check exits 2 because session variables of two harnesses are set, rerun it once
with `P_SKILL_HARNESS` set to this session's harness (`claude`, `codex`, or
`antigravity`).

Run the plugin-owned updater exactly once:

```sh
<python> <plugin-root>/bin/p-update
```

The updater obtains p once from the remote repository into a directory it
owns and prints `SOURCE`. Every installed harness that has p is then pointed at
that copy and updated through its own adapter. A harness that is missing or has
no p is skipped; one that cannot be read or fails gets a FAIL line and the
others still update. Each harness is then verified by file content against the
obtained copy, not only by version number. Adapters also refresh p's Claude
status indicator, regenerate Codex skill-activation entries when p owns a
region of the Codex config, and the updater runs the doctor from the obtained
copy. Antigravity alone needs nothing extra; `--agy-source` no longer exists.
Options: `--dry-run` prints the commit it would obtain and the planned commands
without changing anything; `--source <url-or-path>` and `--ref <branch-or-tag>`
obtain a development build instead of the published `main`.

Limitation: adapters are loaded from the copy of p that is running, so an
adapter newly published to the remote takes effect on the run after the
updater itself was updated.

Report every SOURCE, PASS, SKIP, FAIL, and PLAN line, the doctor result, and
the exit code. Exit 0 means every harness matches the obtained copy and existing
sessions retain their original skill paths; exit 1 means a harness failed or the
doctor or a follow-up flagged something; exit 2 means the source could not be
obtained, another update is running, or no harness has p. Start new sessions to
load the new version.

Do not replay individual update steps after an ambiguous interruption. Rerun
the updater: its operations are cache-preserving and final doctor verification
reconciles the installed state. If the Codex re-add fails, the updater prints a
FAIL line naming `codex plugin add p@polstools`; run that once the cause is
fixed.
