# Architecture Decision Records

Short records of enduring architectural decisions in `polstools`: why the plugin is shaped the way it is, what alternatives were rejected, and what invariants future changes must preserve.

One-off task checklists and implementation plans belong in pull request descriptions or local working notes, not tracked here.

## Index

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-universal-single-plugin-packaging.md) | Universal single-plugin packaging across Claude Code, Codex, and Antigravity | Accepted |
| [0002](0002-advisory-skill-activation-profiles.md) | Advisory skill-activation profiles with optional native Codex sync | Accepted |
| [0003](0003-one-source-updater-with-harness-adapters.md) | One-source updater with immutable snapshots and pluggable harness adapters | Accepted |
| [0004](0004-portable-blinded-adequacy-review.md) | Portable blinded adequacy review from one versioned contract | Accepted |
| [0005](0005-cross-harness-measurement-invariants.md) | Cross-harness session measurement, redaction, and evaluation invariants | Accepted |
| [0006](0006-windows-checked-open-source-capture.md) | Native Windows checked-open source capture | Accepted |

## Adding an ADR

Add a numbered ADR (`NNNN-short-kebab-title.md`) only when a change introduces or reverses an enduring design boundary whose rationale is not obvious from the code alone. Keep each record under ~80 lines with four sections: **Context**, **Decision**, **Alternatives rejected**, and **Consequences**.
