# ADR 0001: Universal single-plugin packaging across harnesses

- **Status:** Accepted
- **Date:** 2026-08-25 (updated 2026-09-07 for Antigravity)

## Context

`polstools` serves Claude Code, Codex, and Antigravity (`agy`). Each harness reads a different plugin manifest path, uses different invocation sigils (`/p:<skill>` vs `$p:<skill>`), and differs in how it handles plugin root variables and legacy slash commands. Maintaining separate plugin trees per harness would invite behavioral drift.

## Decision

Publish one plugin source tree (`plugins/p/`) consumed by all three harnesses:

1. **Tripartite manifests in lockstep.** Keep `.claude-plugin/marketplace.json`, `plugins/p/.claude-plugin/plugin.json`, `plugins/p/.codex-plugin/plugin.json`, and `plugins/p/plugin.json` synchronized at the same version, with `.agents/plugins/marketplace.json` pointing Codex at the same `./plugins/p` directory.
2. **Canonical skills under `plugins/p/skills/<name>/SKILL.md`.** Every invocable behavior is a canonical skill. Only the seven behaviors that originated as slash commands keep thin forwarding adapters in `plugins/p/commands/<name>.md`; new skills add no command adapter because Claude Code already lists every skill as `/p:<skill>`.
3. **Portable path resolution (`<plugin-root>`).** Because only Claude Code substitutes `${CLAUDE_PLUGIN_ROOT}`, `SKILL.md` files never use it. Instead they resolve `<plugin-root>` as two directories above `SKILL.md` and run Python tools via `sh <plugin-root>/bin/python-launcher`. Only Claude command adapters under `commands/` use `${CLAUDE_PLUGIN_ROOT}`.
4. **Stdlib-only runtime and explicit setup.** Runtime scripts under `plugins/p/bin/` use only POSIX `sh` or Python 3's standard library, with zero build step. Installing the plugin alone enables nothing. An operator selects each supported host integration after preview. Setup records ownership, original settings and pending operations outside Git before editing a host. A stable launcher and standalone teardown survive native uninstall so stale registrations return a neutral response and the operator can restore owned settings. Each installation has its own identity and recovery record. The plugin does not prescribe a response format.
5. **Relocated-copy validation.** `p-validate` verifies all manifests, adapters, executable bits (executable iff the file starts with a shebang), and runs checks against a relocated copy outside the checkout (plus `agy plugin validate` when `agy` is installed).

## Alternatives rejected

- **Separate per-harness plugins or build-time generation:** duplicates policy, adds a build step, and lets harness behavior silently diverge.
- **Using `${CLAUDE_PLUGIN_ROOT}` inside canonical skills:** breaks on Codex and Antigravity.
- **Implicit lifecycle hooks:** a registration requires explicit selection and proof of native parsing, bounded neutral failure and installation-specific uninstall recovery.

## Consequences

- Adding a new skill touches one directory (`plugins/p/skills/<name>/`) plus its activation manifest entry.
- Automated release bumping must keep all four versioned manifests in lockstep.
- `p-validate` catches manifest drift, broken `<plugin-root>` usage, and packaging regressions before release.
