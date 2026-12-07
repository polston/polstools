"""Read installation identity from the specific harness root named at setup."""

import platform
import re
import sys
import subprocess
import json
import os
import stat
from pathlib import Path
import tomllib

LIMIT = 1024 * 1024


def bounded(path, cap=LIMIT):
    with path.open("rb") as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ValueError("configuration exceeds size limit")
    return data


def config_root(harness):
    if harness == "claude":
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    elif harness == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    elif harness == "antigravity":
        from p_harness.adapters.antigravity import agy_config_root
        root = agy_config_root()
    else:
        raise ValueError("unknown harness")
    if not root.is_absolute():
        raise ValueError("harness root must be absolute")
    from external_state import fixed_spelling
    return fixed_spelling(root, root.resolve())


def strict_json(data):
    def invalid_number(value):
        raise ValueError("invalid JSON number")
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate inventory keys")
        return result
    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid_number)


def document(path):
    return strict_json(bounded(path))


def linux_wrapper_targets(wrapper):
    lines = bounded(wrapper).decode("utf-8").splitlines()
    if not lines:
        return
    if lines[0] in ("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env sh", "#!/usr/bin/env bash"):
        commands = [line.strip() for line in lines[1:] if line.strip() and not line.lstrip().startswith("#")]
        if len(commands) == 1:
            match = re.fullmatch(r'exec "([^"$\\`]+)" "\$@"', commands[0])
            if match and Path(match[1]).is_absolute():
                yield Path(match[1])
                return
    elif lines[0] not in ("#!/usr/bin/env node", "#!/usr/bin/node"):
        return
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "aarch64": "arm64"}.get(machine)
    if not arch:
        return
    package = wrapper.parent.parent if wrapper.parent.name == "bin" else wrapper.parent
    platform_name = "codex-linux-" + arch
    roots = [package, package.parent / platform_name,
             package / "node_modules" / "@openai" / platform_name]
    for root in roots:
        for abi in ("musl", "gnu"):
            yield root / "vendor" / f"{machine}-unknown-linux-{abi}" / "codex/codex"
        if root != package:
            yield root / "bin/codex"


def windows_codex_roots(env):
    from external_state import windows_install_roots
    profile = env.get("USERPROFILE") or Path.home()
    releases = Path("packages/standalone/releases")
    roots = []
    for base, suffix in ((profile, Path(".codex") / releases), (env.get("CODEX_HOME"), releases),
                         (env.get("ProgramFiles"), ""), (env.get("ProgramFiles(x86)"), ""),
                         (env.get("LOCALAPPDATA"), "Programs"), (env.get("APPDATA"), "npm")):
        if base and Path(base).is_absolute():
            roots.append(Path(base) / suffix)
    return tuple(windows_install_roots(roots))


def _codex_install_roots():
    home = Path.home()
    roots = [home / name for name in (
        ".npm-global", ".local/bin", ".local/lib/node_modules", ".cargo/bin",
        ".nvm", ".volta", ".fnm", ".asdf", ".mise", ".local/share/mise",
        ".local/share/fnm", ".nix-profile",
    )]
    if os.name == "nt":
        from external_state import windows_install_roots
        return (*windows_install_roots(roots), *windows_codex_roots(os.environ))
    else:
        roots.extend(map(Path, ("/bin", "/usr/bin", "/usr/lib/node_modules",
                                "/usr/local/bin", "/usr/local/lib/node_modules",
                                "/opt/homebrew", "/usr/local/Cellar",
                                "/run/current-system/sw/bin", "/nix/store")))
    return roots


def checked_codex_executable(path, roots, cwd=None):
    from external_state import external_path, fixed_external
    spelling = Path(path)
    if not spelling.is_absolute() or ".." in spelling.parts:
        raise ValueError("invalid reader path")
    if os.name == "nt":
        # Check the directory controlling the first link independently of its target.
        prefix = spelling.parent
        for part in (*reversed(spelling.parents), spelling):
            if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                prefix = part.parent
                break
        spelling = fixed_external(prefix)
    resolved = external_path(path)
    for location in (spelling, resolved):
        if not any(location.is_relative_to(root) and
                   (cwd is None or not location.is_relative_to(cwd) or cwd in root.parents)
                   for root in roots):
            raise ValueError("reader outside installation roots")
    return resolved


def codex_inventory_reader():
    linux = sys.platform.startswith("linux")
    executable = "codex.exe" if os.name == "nt" and not linux else "codex"
    candidates = [os.environ.get("P_UPDATE_CODEX")]
    candidates.extend(Path(entry) / executable for entry in os.get_exec_path()
                      if entry and Path(entry).is_absolute())
    if os.name == "nt" and not linux:
        from p_harness.adapters.codex import windows_candidates
        candidates.extend(windows_candidates())
    cwd = Path.cwd().resolve()
    roots = _codex_install_roots()

    for path in candidates:
        if not path or not Path(path).is_absolute():
            continue
        try:
            candidate = checked_codex_executable(path, roots, cwd)
            if not candidate.is_file() or (linux and not os.access(candidate, os.X_OK)):
                continue
            with candidate.open("rb") as file:
                header = file.read(4)
            if header == b"\x7fELF" or (not linux and header.startswith(b"MZ")):
                return str(candidate)
            if linux and header.startswith(b"#!"):
                for target in linux_wrapper_targets(candidate):
                    try:
                        if not target.is_file():
                            continue
                        native = checked_codex_executable(target, roots, cwd)
                        if os.access(native, os.X_OK):
                            with native.open("rb") as handle:
                                if handle.read(4) == b"\x7fELF":
                                    return str(native)
                    except (OSError, ValueError, RuntimeError):
                        continue
        except (ValueError, OSError):
            continue
    raise ValueError("absolute native Codex inventory reader unavailable")


def codex_install(root, reader):
    settings = tomllib.loads(bounded(root / "config.toml").decode("utf-8-sig"))
    if settings.get("plugins", {}).get("p@polstools", {}).get("enabled") is not True:
        raise ValueError("Codex plugin is disabled")
    if not reader or not Path(reader).is_absolute() or not Path(reader).is_file():
        raise ValueError("Codex inventory reader moved")
    env = dict(os.environ, CODEX_HOME=str(root))
    from external_state import fixed_external
    fixed_external(reader)
    result = subprocess.run([reader, "plugin", "list", "--marketplace", "polstools", "--json"],
                            cwd=root, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=1, check=False)
    if result.returncode or len(result.stdout) > LIMIT:
        raise ValueError("unreadable Codex inventory")
    rows = json.loads(result.stdout)["installed"]
    entries = [row for row in rows if row.get("pluginId") == "p@polstools"]
    if len(entries) != 1 or not all(entries[0].get(k) is True for k in ("installed", "enabled")):
        raise ValueError("Codex enabled installation is ambiguous")
    version = entries[0].get("version")
    if not isinstance(version, str) or not version or version in (".", "..") or Path(version).name != version:
        raise ValueError("invalid Codex installation version")
    location = root / "plugins/cache/polstools/p" / version
    if entries[0].get("installedPath") and Path(entries[0]["installedPath"]).resolve() != location.resolve():
        raise ValueError("unexpected native Codex installation path")
    return location, version


def enabled_install(harness, root, reader=None):
    if harness == "claude":
        settings = document(root / "settings.json")
        if settings.get("enabledPlugins", {}).get("p@polstools") is not True:
            raise ValueError("Claude plugin is disabled")
        data = document(root / "plugins" / "installed_plugins.json")
        records = data["plugins"].get("p@polstools", [])
        if data.get("version") != 2 or len(records) != 1 or records[0].get("scope") != "user":
            raise ValueError("Claude enabled installation is ambiguous")
        version = records[0]["version"]
        location = Path(records[0]["installPath"])
        if not isinstance(version, str) or not version or version in (".", "..") or Path(version).name != version:
            raise ValueError("invalid Claude plugin version")
        if not location.is_absolute() or location.resolve() != (
            root / "plugins/cache/polstools/p" / version
        ).resolve():
            raise ValueError("unrecognized Claude install path")
        marketplace = document(root / "plugins/known_marketplaces.json")["polstools"]
        if marketplace["source"]["source"] == "directory":
            market = Path(marketplace["installLocation"]).resolve(strict=True)
            if not Path(marketplace["source"]["path"]).is_absolute() or (
                Path(marketplace["source"]["path"]).resolve(strict=True) != market
            ):
                raise ValueError("Claude marketplace identity changed")
            catalog = document(market / ".claude-plugin/marketplace.json")
            entries = [row for row in catalog["plugins"] if row["name"] == "p"]
            if len(entries) != 1 or not isinstance(entries[0]["source"], str):
                raise ValueError("ambiguous Claude marketplace entry")
            location = (market / entries[0]["source"]).resolve(strict=True)
            if not location.is_relative_to(market):
                raise ValueError("plugin is outside its declared marketplace")
    elif harness == "codex":
        reader = reader or codex_inventory_reader()
        location, version = codex_install(root, reader)
    elif harness == "antigravity":
        imports = document(root / "import_manifest.json")["imports"]
        if not isinstance(imports, list):
            raise ValueError("invalid Antigravity import inventory")
        matches = [entry for entry in imports if entry.get("name") == "p"]
        if len(matches) != 1 or matches[0].get("source") != "antigravity":
            raise ValueError("Antigravity installation is missing or ambiguous")
        settings = root / "config.json"
        if settings.exists():
            entry = document(settings).get("plugins", {}).get("p", {})
            if not isinstance(entry, dict) or entry.get("enabled", True) is not True:
                raise ValueError("Antigravity plugin is disabled")
        location = root / "plugins" / "p"
        version = document(location / "plugin.json")["version"]
    else:
        raise ValueError("enabled-install proof unavailable for this harness")
    manifest = document(location / "plugin.json")
    if manifest.get("name") != "p" or manifest.get("version") != version:
        raise ValueError("plugin manifest does not match inventory")
    if harness in ("claude", "codex"):
        native = document(location / ("." + harness + "-plugin") / "plugin.json")
        if native.get("name") != "p" or native.get("version") != version:
            raise ValueError("native plugin manifest does not match inventory")
    identity = {"id": "p@polstools", "root": str(location.resolve(strict=True)), "version": version}
    if harness == "codex":
        identity["inventory_reader"] = reader
    return identity


def recorded_config_root(record):
    from external_state import fixed_host_config, fixed_host_root_dir
    from setup_journal import canonical_target
    root = fixed_host_root_dir(record["config_root"])
    if "items" in record:
        for item in record["items"].values():
            canonical_target(item)
    else:
        # The compact dispatch record represents only a SessionStart hook.
        filename = "settings.json" if record["harness"] == "claude" else "hooks.json"
        fixed_host_config(root / filename)
    return root


def recorded_install(record):
    from external_state import UnsafePath
    try:
        root = recorded_config_root(record)
    except UnsafePath:
        return None
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("recorded harness root moved")
    reader = record["identity"].get("inventory_reader")
    if record["harness"] == "codex" and not reader:
        raise ValueError("native Codex inventory reader needs explicit setup")
    try:
        return enabled_install(record["harness"], root, reader)
    except UnsafePath:
        return None
