# Validating the `p` Package (`p-validate`)

`plugins/p/bin/p-validate` (wrapping `plugins/p/bin/p_validate.py`) verifies the `p` plugin package, both marketplaces, internal cross-references, executable git index modes, a relocated copy smoke test, and Antigravity's native validator (`agy plugin validate` when installed).

It is read-only with respect to your repository and host harness installations — every relocated smoke test and `agy` check runs inside an isolated temporary directory with a scratch `HOME`.

## When to use it

- Before opening a PR or committing changes under `plugins/p/`, `.claude-plugin/`, or `.agents/plugins/`.
- In CI on Linux and Windows to enforce packaging parity across **Claude Code**, **Codex**, and **Antigravity**.
- Manually with `--base <revision>` when verifying that changes under `plugins/p` carry a version bump (on `main`, `.github/workflows/release-bump.yml` handles manifest bumps and `CHANGELOG.md` automatically).

## How to run

```sh
sh plugins/p/bin/p-validate
sh plugins/p/bin/p-validate --base origin/main
```

| Flag | Purpose |
|---|---|
| `--base <revision>` | Also requires a semver version increase in `plugins/p` manifests whenever `plugins/p` differs from `<revision>`. Exits `2` if `<revision>` is not a commit in the local clone. |

## How it works

```mermaid
flowchart TD
    A["Run p-validate [--base rev]"] --> B["1. Source package & repository checks"]

    B --> B1["Manifests & marketplaces<br/>Claude, Codex, Antigravity plugin.json parity<br/>+ .claude-plugin & .agents marketplace checks<br/>+ no unrequested SessionStart hooks"]
    B --> B2["Skills, commands & activation<br/>Strict SKILL.md YAML frontmatter<br/>Command forwarding ($ARGUMENTS)<br/>100% skill-activation-v1.json coverage"]
    B --> B3["Complex skill contracts<br/>adequacy-review & sparring-skills<br/>adapter policy checks + helper self-check"]
    B --> B4["Markdown reference check<br/>Every plugin-root, skill-root, bin, scripts,<br/>and references path in skills & commands exists"]
    B --> B5["Git hygiene<br/>Index mode 100755 iff file starts with #!<br/>No untracked unignored files at repo root"]

    B1 & B2 & B3 & B4 & B5 --> C["2. Relocated copy smoke test<br/>Copies plugins/p into temp dir<br/>Re-runs package validation + p-setup check<br/>+ skill-profile-ctl validate with isolated HOME"]

    C --> D["3. Antigravity native validator<br/>Runs agy plugin validate on a relocated copy<br/>with scratch HOME (SKIP if agy not installed)"]

    D --> E{"--base passed?"}
    E -- "Yes" --> F["4. Version bump check<br/>Verifies plugins/p changes bumped semver"]
    E -- "No" --> G
    F --> G{"All checks PASS<br/>(or SKIP)?"}

    G -- "Yes" --> E0["Exit 0: PASS"]
    G -- "No" --> E1["Exit 1: FAIL (drift reported per check)"]
    A -. "Missing --base commit or<br/>unexpected runtime error" .-> E2["Exit 2: could not run"]
```

## What each check catches

| Check stage | Concrete failure modes caught |
|---|---|
| **Manifests & marketplaces** | `name`, `version`, `description`, and `keywords` parity across `plugins/p/.claude-plugin/plugin.json`, `plugins/p/.codex-plugin/plugin.json`, and `plugins/p/plugin.json` (plus `version`, `description`, and `keywords` in `.claude-plugin/marketplace.json`); `.agents/plugins/marketplace.json` `name`, `interface.displayName`, local `source`, `policy`, and `category`; non-semver versions; unsupported Codex manifest fields; hooks registered without explicit setup. |
| **Skills, commands & activation** | Missing/malformed YAML frontmatter or mismatched `name` in `SKILL.md`; a skill or command omitted from `profiles/skill-activation-v1.json`; a legacy Claude command adapter failing to forward `$ARGUMENTS` to its canonical `SKILL.md`. |
| **Contract skills (`adequacy-review`, `sparring-skills`)** | Missing harness adapters, policy tokens duplicated inside a thin adapter instead of `contract-v1.json`, or a failing helper `self-check`. |
| **Reference validation** | Broken `<plugin-root>`, `<skill-root>`, `${CLAUDE_PLUGIN_ROOT}`, or backticked `bin/...`, `scripts/...`, `references/...` links in any markdown file under `plugins/p/skills/` or `plugins/p/commands/`. |
| **Git index & root hygiene** | Scripts with `#!` missing executable bit (`100755`) in the Git index, non-shebang files mistakenly marked executable, or untracked stray files at the repository root. |
| **Relocated copy smoke test** | Hardcoded repository-checkout paths that break once `p` is installed elsewhere, or read-only `p-setup check` mutating profile state. |
| **Antigravity validator** | Schema or packaging issues rejected by `agy plugin validate` (runs against a scratch home and skips cleanly when `agy` is not installed). |
| **Optional `--base` bump check** | Content changes under `plugins/p/` without a corresponding semver increase (or a version downgrade). |

## Exit codes

- `0`: all checks passed (`SKIP` for absent `agy` counts as passing).
- `1`: one or more checks reported drift (`FAIL` lines explain each item).
- `2`: validation could not run (e.g., unknown `--base` commit or runtime error).
