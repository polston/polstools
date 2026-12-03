# ADR 0002: Advisory skill-activation profiles with optional native Codex sync

- **Status:** Accepted
- **Date:** 2026-08-24

## Context

Operators want to keep personal repository-publication audits out of ordinary work sessions without forking the plugin, editing installed cache files, or relying on models to remember prose exceptions, while keeping per-capability and per-component controls available for local session-history workflows.

Native harness capabilities differ sharply:

- **Claude Code** manages plugin activation at whole-plugin granularity; its per-skill overrides explicitly exclude plugin skills.
- **Codex** supports `skills.config` entries matched by exact installed `SKILL.md` path, which removes a skill from a fresh Codex catalog — but exact paths live inside Codex's versioned cache and go stale on every plugin update.
- **Antigravity** exposes no native per-skill profile toggle.

## Decision

Keep one `p` plugin with a versioned activation manifest (`plugins/p/profiles/skill-activation-v1.json`) and a stdlib controller (`plugins/p/bin/skill-profile-ctl`):

1. **Two built-in profiles.** `home` (the compatibility default; every skill enabled) and `work` (ordinary development and local session-history skills enabled; repository-publication audits disabled). Operators who also want to disable individual local session-history skills can still do so with per-component overrides.
2. **Advisory per-skill gate as the canonical seam.** Every governed skill runs `skill-profile-ctl check <skill>` before acting and stops immediately if disabled. State is scoped per session when a harness session ID is exposed, or globally via `skill-profile-ctl use <profile> --global`.
3. **Opt-in Codex visibility adapter.** `skill-profile-ctl sync-native` manages a dedicated region of Codex's config to hide disabled skills from fresh catalogs. It is strictly opt-in: `p-update` refreshes it only if a `p`-owned region already exists, and it never replaces the runtime gate.
4. **No session or prompt hooks.** A controller error may only stop a governed skill, never break prompt submission or session startup.
5. **Honest status-line reporting.** Claude's and Antigravity's status-line renderers display `p:h` / `p:w` alongside the optional retro nudge badge (`[N due, M noisy]`). Codex's `tui.status_line` accepts only built-in identifiers (no custom command or text item), so `p` keeps Codex's native footer without writing unsupported identifiers.

## Alternatives rejected

- **Splitting `p` into separate home and work plugins:** doubles packaging, installation, and update friction and breaks mixed-purpose skills that only disable their history-reading branch.
- **Using Codex exact-path config as the source of truth:** silently goes stale whenever the plugin version changes.
- **Enforcing activation via `SessionStart` or `UserPromptSubmit` hooks:** couples unrelated turns to the controller and does not transfer uniformly across harnesses.

## Consequences

- Activation is explicitly advisory: it is an invocation policy, not an OS security boundary, because the model still holds general shell and file tools.
- Every new skill must declare its profile capabilities in `skill-activation-v1.json` (enforced by `p-validate`).
