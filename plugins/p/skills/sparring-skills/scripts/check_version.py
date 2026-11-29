"""Check the loaded plugin against the published manifest once per spar."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
_LIB_DIR = str(PLUGIN_ROOT / "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from p_harness.source import SourceError, read_defaults  # noqa: E402

SKIP_ENV = "P_SPAR_SKIP_VERSION_CHECK"


def version(manifest):
    value = manifest["version"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing plugin version")
    return value.strip()


def upstream_url(remote: str, ref: str) -> str:
    """Derive the GitHub Contents API URL for plugins/p/plugin.json from (remote, ref)."""
    ref_text = str(ref or "").strip()
    if not ref_text:
        raise ValueError("missing update ref")
    parsed = urlsplit(str(remote or "").strip())
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "github.com":
        raise ValueError(f"unsupported update remote: {remote!r}")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise ValueError(f"malformed GitHub remote path: {remote!r}")
    owner, repo = parts
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        raise ValueError(f"malformed GitHub remote: {remote!r}")
    return (
        f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/contents/plugins/p/plugin.json?ref={quote(ref_text, safe='/-._')}"
    )


def _skip_enabled(skip: bool, env: dict[str, str] | None) -> bool:
    if skip:
        return True
    source_env = os.environ if env is None else env
    return (source_env.get(SKIP_ENV) or "").strip() == "1"


def check(manifest: Path, fetch=urlopen, *, skip: bool = False, env: dict[str, str] | None = None) -> int:
    plugin_root = Path(manifest).resolve().parent
    try:
        loaded = version(json.loads(Path(manifest).read_text(encoding="utf-8")))
        remote, ref = read_defaults(plugin_root)
        url = upstream_url(remote, ref)
    except (OSError, ValueError, TypeError, KeyError, SourceError) as error:
        print(f"Could not verify the current p version: {error}", file=sys.stderr)
        return 2

    if _skip_enabled(skip, env):
        print("SKIP version check overridden (offline/dev mode).")
        return 0

    try:
        request = Request(
            url,
            headers={
                "Accept": "application/vnd.github.raw+json",
                "User-Agent": "polstools-p-version-check",
            },
        )
        with fetch(request, timeout=5) as response:
            published = version(json.load(response))
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Could not verify the current p version: {error}", file=sys.stderr)
        return 2
    if loaded != published:
        print(
            f"Loaded p {loaded}; published p {published}. "
            "Update p (via the update skill or bin/p-update) and start a fresh session."
        )
        return 1
    print(f"Loaded p {loaded} matches the published version.")
    return 0


def main(argv: list[str] | None = None, *, plugin_root: Path | None = None, fetch=urlopen, env=None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify the loaded p plugin version against the configured upstream manifest."
    )
    parser.add_argument(
        "--skip-version-check",
        action="store_true",
        help=f"Skip the network lookup (offline/dev mode; equivalent to {SKIP_ENV}=1). Local config is still validated.",
    )
    args = parser.parse_args(argv)
    root = PLUGIN_ROOT if plugin_root is None else Path(plugin_root)
    return check(root / "plugin.json", fetch=fetch, skip=args.skip_version_check, env=env)


if __name__ == "__main__":
    sys.exit(main())
