"""Check the loaded plugin against the published main manifest once per spar."""

import json
import sys
from pathlib import Path
from urllib.request import urlopen


UPSTREAM = "https://api.github.com/repos/polston/polstools/contents/plugins/p/plugin.json?ref=main"


def version(manifest):
    value = manifest["version"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing plugin version")
    return value


def check(manifest, fetch=urlopen):
    from urllib.request import Request

    try:
        loaded = version(json.loads(manifest.read_text(encoding="utf-8")))
        request = Request(UPSTREAM, headers={"Accept": "application/vnd.github.raw+json"})
        with fetch(request, timeout=5) as response:
            published = version(json.load(response))
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Could not verify the current p version: {error}", file=sys.stderr)
        return 2
    if loaded != published:
        print(f"Loaded p {loaded}; published p {published}. Run p:update and start a fresh session.")
        return 1
    print(f"Loaded p {loaded} matches the published version.")
    return 0


if __name__ == "__main__":
    sys.exit(check(Path(__file__).resolve().parents[3] / "plugin.json"))
