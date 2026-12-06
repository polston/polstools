"""Shared activation-profile policy, state, and native adapter support."""

from __future__ import annotations

import codecs
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time


if __package__:
    from .external_state import UnsafePath, external_path, fixed_host_config, host_config_path, open_host_stage, temp_directory
    from .workflow_badge import HARNESS_SESSION_VARS, SESSION_ENV_VARS, legacy_badge, retro_nudge_path
else:
    from external_state import UnsafePath, external_path, fixed_host_config, host_config_path, open_host_stage, temp_directory
    from workflow_badge import HARNESS_SESSION_VARS, SESSION_ENV_VARS, legacy_badge, retro_nudge_path


def retro_nudge_badge(resolution, *, env=None, now=None):
    skill = "finding-friction-in-recent-sessions"
    try:
        if skill in resolution["manifest"]["components"] and component_state(resolution, skill) == "disabled":
            return ""
    except (KeyError, TypeError, AttributeError):
        return ""
    return legacy_badge(env=env, now=now)


SCHEMA_VERSION = 1
STALE_SECONDS = 14 * 24 * 3600
REFRESH_SECONDS = 24 * 3600
IDENTIFIER_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
NATIVE_BEGIN = "# p-skill-activation begin"
NATIVE_END = "# p-skill-activation end"


class PolicyError(ValueError):
    """A policy source could not be evaluated safely."""


class StateLocationError(PolicyError):
    """State could not be located/read; even core checks must not bypass it."""


def _read_json(path, label, strict_access=False):
    try:
        with Path(path).open(encoding="utf-8") as handle:
            value = json.load(handle)
    except OSError as error:
        error_type = StateLocationError if strict_access else PolicyError
        raise error_type(label + " is unreadable") from error
    except (json.JSONDecodeError, UnicodeError) as error:
        raise PolicyError(label + " is unreadable or malformed") from error
    if not isinstance(value, dict):
        raise PolicyError(label + " must contain a JSON object")
    return value


def load_manifest(path):
    value = _read_json(path, "activation manifest")
    validate_manifest(value)
    return value


def _identifier(value, label):
    if not isinstance(value, str) or not IDENTIFIER_RE.fullmatch(value):
        raise PolicyError(label + " is not a valid identifier")


def validate_manifest(manifest, plugin_root=None):
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise PolicyError("activation manifest has an unsupported schema version")
    capabilities = manifest.get("capabilities")
    profiles = manifest.get("profiles")
    components = manifest.get("components")
    if not isinstance(capabilities, dict) or not capabilities:
        raise PolicyError("activation manifest capabilities must be a non-empty object")
    if not isinstance(profiles, dict) or not profiles:
        raise PolicyError("activation manifest profiles must be a non-empty object")
    if not isinstance(components, dict) or not components:
        raise PolicyError("activation manifest components must be a non-empty object")
    for capability, details in capabilities.items():
        _identifier(capability, "capability")
        if not isinstance(details, dict):
            raise PolicyError("capability details must be objects")
    if "control-plane" not in capabilities:
        raise PolicyError("activation manifest is missing control-plane")
    for profile, details in profiles.items():
        _identifier(profile, "profile")
        if not isinstance(details, dict):
            raise PolicyError("profile details must be objects")
        enabled = details.get("capabilities")
        if enabled == "all":
            enabled_set = set(capabilities)
        elif isinstance(enabled, list) and all(isinstance(x, str) for x in enabled):
            enabled_set = set(enabled)
            unknown = enabled_set - set(capabilities)
            if unknown:
                raise PolicyError("profile references an unknown capability")
        else:
            raise PolicyError("profile capabilities must be 'all' or a string array")
        if "control-plane" not in enabled_set:
            raise PolicyError("every profile must include control-plane")
    default = manifest.get("default_profile")
    if default not in profiles:
        raise PolicyError("activation manifest default_profile is unknown")
    for component, details in components.items():
        _identifier(component, "component")
        if not isinstance(details, dict):
            raise PolicyError("component details must be objects")
        if details.get("source") not in {"skill", "command"}:
            raise PolicyError("component source must be skill or command")
        required = details.get("requires")
        conditional = details.get("conditional_capabilities", [])
        if not isinstance(required, list) or not required or not all(
            isinstance(x, str) for x in required
        ):
            raise PolicyError("every component requires at least one capability")
        if not isinstance(conditional, list) or not all(
            isinstance(x, str) for x in conditional
        ):
            raise PolicyError("conditional capabilities must be a string array")
        if (set(required) | set(conditional)) - set(capabilities):
            raise PolicyError("component references an unknown capability")
        if len(required) != len(set(required)) or len(conditional) != len(
            set(conditional)
        ):
            raise PolicyError("component capability lists contain duplicates")
    if plugin_root is not None:
        root = Path(plugin_root)
        skill_ids = {
            path.parent.name for path in (root / "skills").glob("*/SKILL.md")
        }
        command_ids = {path.stem for path in (root / "commands").glob("*.md")}
        sources = skill_ids | command_ids
        declared = set(components)
        if sources != declared:
            missing = sorted(sources - declared)
            stale = sorted(declared - sources)
            details = []
            if missing:
                details.append("unclassified: " + ", ".join(missing))
            if stale:
                details.append("missing source: " + ", ".join(stale))
            raise PolicyError("component coverage mismatch (" + "; ".join(details) + ")")
        for component, details in components.items():
            expected = "skill" if component in skill_ids else "command"
            if details["source"] != expected:
                raise PolicyError("component source kind does not match the repository")


def session_id_from_env(env=None, required=False):
    """The current session id. A harness started inside another inherits the
    outer session's variable; when more than one harness is visible the
    caller must name its own with P_SKILL_HARNESS, because guessing would
    read or write the other session's state."""
    env = os.environ if env is None else env
    visible = []
    for harness, names in HARNESS_SESSION_VARS:
        for name in names:
            if env.get(name):
                visible.append((harness, env[name]))
                break
    named = env.get("P_SKILL_HARNESS")
    if named == "agy":
        named = "antigravity"
    if named in dict(HARNESS_SESSION_VARS):
        visible = [entry for entry in visible if entry[0] == named]
    if len(visible) > 1:
        raise PolicyError(
            "session ids for "
            + " and ".join(harness for harness, _ in visible)
            + " are all set; set P_SKILL_HARNESS to this session's harness"
        )
    if visible:
        return visible[0][1]
    if required:
        raise PolicyError("no supported harness session id is set")
    return None


def _state_dir(env=None):
    env = os.environ if env is None else env
    override = env.get("P_SKILL_STATE_DIR")
    if override:
        return Path(override)
    runtime = env.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "p-skill-activation"
    suffix = str(os.getuid()) if hasattr(os, "getuid") else (env.get("USERNAME") or "default")
    return temp_directory(env) / ("p-skill-activation-" + suffix)


def _temporary_root_candidates(env, platform, home, cwd):
    """Historical tempfile locations, without its write-to-test discovery.

    Keep platform inputs explicit so Windows ordering is testable on POSIX.
    These are lookup candidates, not a replacement for writer placement.
    """
    candidates = [env[name] for name in ("TMPDIR", "TEMP", "TMP") if env.get(name)]
    if platform == "nt":
        import ntpath
        candidates.append(ntpath.join(home, "AppData", "Local", "Temp"))
        if env.get("SYSTEMROOT"):
            candidates.append(ntpath.join(env["SYSTEMROOT"], "Temp"))
        candidates.extend((r"c:\temp", r"c:\tmp", r"\temp", r"\tmp"))
    else:
        candidates.extend(("/tmp", "/var/tmp", "/usr/tmp"))
    candidates.append(cwd)
    return candidates


def _session_state_for_read(session_id, env):
    """Find the exact session policy without requiring a writable temp root.

    A writer may have skipped an unwritable higher-priority temp directory.
    Search its possible locations and reject ambiguity instead of silently
    inheriting a more permissive global/default policy.
    """
    explicit_root = bool(env.get("P_SKILL_STATE_DIR") or env.get("XDG_RUNTIME_DIR"))
    if explicit_root:
        directories = [_state_dir(env)]
    else:
        try:
            cwd = os.getcwd()
        except OSError as error:
            raise StateLocationError("cannot determine session state lookup directory") from error
        roots = _temporary_root_candidates(env, os.name, str(Path.home()), cwd)
        if tempfile.tempdir is not None:
            roots.insert(0, os.fsdecode(tempfile.tempdir))
        suffix = str(os.getuid()) if hasattr(os, "getuid") else (env.get("USERNAME") or "default")
        directories = [Path(root).absolute() / ("p-skill-activation-" + suffix)
                       for root in roots]
    filename = hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json"
    found = []
    seen = set()
    for directory in directories:
        try:
            try:
                _private_dir(directory, create=False)
            except NotADirectoryError:
                # lstat of the activation directory only reports ENOTDIR for
                # an ancestor: this temp root cannot contain session policy.
                # An existing non-directory activation path is rejected by
                # _private_dir itself, and explicit configuration stays strict.
                if explicit_root:
                    raise
                continue
            path = directory / filename
            path.lstat()  # Only true absence may inherit global/default state.
            info = directory.stat()
        except FileNotFoundError:
            continue
        except (OSError, PolicyError) as error:
            raise StateLocationError("cannot safely locate session policy") from error
        identity = (info.st_dev, info.st_ino)
        if identity not in seen:
            seen.add(identity)
            found.append(path)
    if len(found) > 1:
        raise StateLocationError(
            "session policy exists in multiple temporary directories; "
            "set P_SKILL_STATE_DIR to the intended existing directory")
    return found[0] if found else None


def global_state_path(env=None):
    env = os.environ if env is None else env
    override = env.get("P_SKILL_CONFIG_FILE")
    if override:
        return Path(override)
    if env.get("LOCALAPPDATA"):
        return Path(env["LOCALAPPDATA"]) / "polstools" / "skill-activation.json"
    base = (
        Path(env["XDG_CONFIG_HOME"])
        if env.get("XDG_CONFIG_HOME")
        else Path.home() / ".config"
    )
    return base / "polstools" / "skill-activation.json"


def codex_config_path(env=None):
    env = os.environ if env is None else env
    override = env.get("P_CODEX_CONFIG_FILE")
    root = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        return host_config_path(override or root / "config.toml")
    except UnsafePath as error:
        raise PolicyError(str(error)) from error


def _private_dir(directory, create):
    """Refuse a session directory another user could have planted: it must
    be a real directory owned by this user. With create, make it (0700) or
    tighten a looser mode. A missing directory is fine when only reading."""
    if create:
        external_path(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        # Windows reports WinError 3 (FileNotFoundError) instead of ENOTDIR
        # when an ancestor path component is a regular file.
        for parent in directory.parents:
            try:
                parent_info = os.stat(parent)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(parent_info.st_mode):
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(directory)
                )
            break
        return
    if not stat.S_ISDIR(info.st_mode) or (
        hasattr(os, "getuid") and info.st_uid != os.getuid()
    ):
        raise PolicyError(
            "session state directory is not a private directory owned by this user"
        )
    if create and hasattr(os, "getuid") and stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(directory, 0o700)


def session_state_path(session_id, env=None, create=False):
    directory = _state_dir(env)
    _private_dir(directory, create)
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return directory / (digest + ".json")


def _refresh(path):
    # Reading session state is use: refresh it (at most daily) so pruning
    # removes only state no session has read for STALE_SECONDS.
    now = time.time()
    try:
        if now - path.stat().st_mtime > REFRESH_SECONDS:
            os.utime(path, (now, now))
    except OSError:
        pass


def prune_session_state(env=None, now=None):
    directory = _state_dir(env)
    cutoff = (time.time() if now is None else now) - STALE_SECONDS
    try:
        for entry in directory.iterdir():
            if (
                re.fullmatch(r"[0-9a-f]{64}\.json", entry.name)
                and entry.stat().st_mtime < cutoff
            ):
                entry.unlink()
    except OSError:
        pass


def _validate_state(value, manifest, label):
    if value.get("schema_version") != SCHEMA_VERSION:
        raise PolicyError(label + " has an unsupported schema version")
    profile = value.get("profile")
    if profile not in manifest["profiles"]:
        raise PolicyError(label + " selects an unknown profile")
    overrides = value.get("overrides", {})
    if not isinstance(overrides, dict) or not all(
        isinstance(key, str) and isinstance(enabled, bool)
        for key, enabled in overrides.items()
    ):
        raise PolicyError(label + " overrides must map component IDs to booleans")
    unexpected = set(value) - {"schema_version", "profile", "overrides"}
    if unexpected:
        raise PolicyError(label + " contains unknown fields")
    stale = sorted(set(overrides) - set(manifest["components"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "profile": profile,
        "overrides": dict(overrides),
    }, stale


def _load_state(path, manifest, label, strict_access=False):
    return _validate_state(_read_json(path, label, strict_access), manifest, label)


def _profile_capabilities(manifest, profile):
    value = manifest["profiles"][profile]["capabilities"]
    return set(manifest["capabilities"]) if value == "all" else set(value)


def _resolution(manifest, profile, overrides, source, stale=None):
    return {
        "manifest": manifest,
        "profile": profile,
        "overrides": overrides,
        "source": source,
        "capabilities": _profile_capabilities(manifest, profile),
        "stale_overrides": list(stale or []),
    }


def resolve(manifest, session_id=None, env=None):
    env = os.environ if env is None else env
    locked = env.get("P_SKILL_PROFILE")
    if locked is not None:
        if locked not in manifest["profiles"]:
            raise PolicyError("P_SKILL_PROFILE selects an unknown profile")
        return _resolution(manifest, locked, {}, "environment")
    if session_id is None:
        session_id = session_id_from_env(env)
    if session_id:
        path = _session_state_for_read(session_id, env)
        if path is not None:
            state, stale = _load_state(path, manifest, "session policy", strict_access=True)
            _refresh(path)
            return _resolution(
                manifest, state["profile"], state["overrides"], "session", stale
            )
    path = global_state_path(env)
    if path.exists():
        state, stale = _load_state(path, manifest, "global policy")
        return _resolution(
            manifest, state["profile"], state["overrides"], "global", stale
        )
    return _resolution(manifest, manifest["default_profile"], {}, "default")


def resolve_global(manifest, env=None):
    path = global_state_path(env)
    if path.exists():
        state, stale = _load_state(path, manifest, "global policy")
        return _resolution(
            manifest, state["profile"], state["overrides"], "global", stale
        )
    return _resolution(manifest, manifest["default_profile"], {}, "default")


def capability_enabled(resolution, capability, component=None):
    manifest = resolution["manifest"]
    if capability not in manifest["capabilities"]:
        raise PolicyError("unknown capability")
    if component is not None:
        if component not in manifest["components"]:
            raise PolicyError("unknown component")
        override = resolution["overrides"].get(component)
        if override is not None:
            return override
    return capability in resolution["capabilities"]


def component_state(resolution, component):
    manifest = resolution["manifest"]
    if component not in manifest["components"]:
        raise PolicyError("unknown component")
    override = resolution["overrides"].get(component)
    if override is False:
        return "disabled"
    if override is True:
        return "enabled"
    details = manifest["components"][component]
    if any(
        not capability_enabled(resolution, capability, component)
        for capability in details["requires"]
    ):
        return "disabled"
    if any(
        not capability_enabled(resolution, capability, component)
        for capability in details.get("conditional_capabilities", [])
    ):
        return "limited"
    return "enabled"


def component_buckets(resolution):
    buckets = {"enabled": [], "disabled": [], "limited": []}
    for component in sorted(resolution["manifest"]["components"]):
        buckets[component_state(resolution, component)].append(component)
    return buckets


def label(resolution):
    return {"home": "p:h", "work": "p:w"}.get(resolution["profile"], "p:?")


def label_with_nudge(resolution, *, env=None, now=None):
    base = label(resolution)
    return base + retro_nudge_badge(resolution, env=env, now=now)


_ANY_CONTENT = object()


def _atomic_write(path, payload, expected=_ANY_CONTENT, *, validate=external_path):
    path = validate(path)
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    if validate is fixed_host_config:
        descriptor, temporary = open_host_stage(path)
    else:
        descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copymode(path, temporary)
        else:
            try:
                os.chmod(temporary, 0o600)
            except OSError:
                pass
        if expected is not _ANY_CONTENT and (path.read_bytes() if path.exists() else None) != expected:
            raise PolicyError("Codex config changed during synchronization")
        if validate(path) != path:
            raise PolicyError("configuration target moved during synchronization")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_state(path, profile, overrides):
    value = {
        "schema_version": SCHEMA_VERSION,
        "profile": profile,
        "overrides": dict(sorted(overrides.items())),
    }
    _atomic_write(
        path, (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )


def current_scope_state(manifest, scope, session_id=None, env=None):
    env = os.environ if env is None else env
    if scope == "session":
        session_id = session_id or session_id_from_env(env, required=True)
        path = session_state_path(session_id, env)
        if path.exists():
            return _load_state(path, manifest, "session policy")[0], path
        inherited = resolve_global(manifest, env)
        return {
            "schema_version": SCHEMA_VERSION,
            "profile": inherited["profile"],
            "overrides": {},
        }, path
    if scope == "global":
        path = global_state_path(env)
        if path.exists():
            return _load_state(path, manifest, "global policy")[0], path
        return {
            "schema_version": SCHEMA_VERSION,
            "profile": manifest["default_profile"],
            "overrides": {},
        }, path
    raise PolicyError("scope must be session or global")


def set_profile(manifest, profile, scope, session_id=None, env=None):
    if profile not in manifest["profiles"]:
        raise PolicyError("unknown profile")
    try:
        state, path = current_scope_state(manifest, scope, session_id, env)
    except PolicyError:
        if scope == "session":
            session_id = session_id or session_id_from_env(env, required=True)
            path = session_state_path(session_id, env)
        elif scope == "global":
            path = global_state_path(env)
        else:
            raise
        state = {
            "schema_version": SCHEMA_VERSION,
            "profile": manifest["default_profile"],
            "overrides": {},
        }
    if scope == "session":
        _private_dir(path.parent, create=True)
    write_state(path, profile, state["overrides"])
    if scope == "session":
        prune_session_state(env)


def set_override(manifest, component, enabled, scope, session_id=None, env=None):
    if component not in manifest["components"]:
        raise PolicyError("unknown component")
    if "control-plane" in manifest["components"][component]["requires"]:
        raise PolicyError("control-plane components cannot be overridden")
    state, path = current_scope_state(manifest, scope, session_id, env)
    state["overrides"][component] = bool(enabled)
    if scope == "session":
        _private_dir(path.parent, create=True)
    write_state(path, state["profile"], state["overrides"])
    if scope == "session":
        prune_session_state(env)


def reset_scope(manifest, scope, session_id=None, env=None):
    if scope == "session":
        session_id = session_id or session_id_from_env(env, required=True)
        path = session_state_path(session_id, env)
    elif scope == "global":
        path = global_state_path(env)
    else:
        raise PolicyError("scope must be session or global")
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _native_bounds(text):
    import tomllib
    try:
        tomllib.loads(text)
    except ValueError as error:
        raise PolicyError("Codex config has malformed TOML") from error

    def marker_lines(marker):
        return list(
            re.finditer(
                r"(?m)^" + re.escape(marker) + r"[ \t]*(?:\r?\n|$)", text
            )
        )

    begin = marker_lines(NATIVE_BEGIN)
    end = marker_lines(NATIVE_END)
    if not begin and not end:
        return None
    if len(begin) != 1 or len(end) != 1 or begin[0].start() >= end[0].start():
        raise PolicyError("Codex config has malformed p-owned skill entries")
    try:
        tomllib.loads(text[:begin[0].start()])
    except ValueError as error:
        raise PolicyError("Codex skill markers fall inside another value") from error
    return begin[0].start(), end[0].end()


def _native_region(plugin_root, resolution):
    disabled = []
    for component, details in resolution["manifest"]["components"].items():
        if details["source"] != "skill" or component_state(resolution, component) != "disabled":
            continue
        skill_path = Path(plugin_root) / "skills" / component / "SKILL.md"
        if skill_path.is_file():
            disabled.append((component, skill_path.resolve()))
    if not disabled:
        return ""
    lines = [NATIVE_BEGIN]
    for component, path in sorted(disabled):
        lines.extend(
            [
                "# component: " + component,
                "[[skills.config]]",
                "path = " + json.dumps(str(path)),
                "enabled = false",
                "",
            ]
        )
    while lines and not lines[-1]:
        lines.pop()
    lines.append(NATIVE_END)
    return "\n".join(lines) + "\n"


def _native_trailing_text(marked, components):
    """A native installer may insert its own tables before our closing comment."""
    import tomllib
    lines = marked.splitlines(keepends=True)[1:-1]
    table = re.compile(r"^\s*\[")
    start = next((i for i, line in enumerate(lines) if table.match(line)
                  and line.partition("#")[0].strip() != "[[skills.config]]"), len(lines))
    owned = "".join(lines[:start])
    trailing = "".join(lines[start:])
    try:
        data = tomllib.loads(owned)
    except ValueError as error:
        raise PolicyError("malformed Codex skill entries") from error
    # A hash is owned only in a component label or a quoted path value.
    quoted_path = re.compile(r"""path\s*=\s*(?:'[^']*'|"(?:\\.|[^"\\])*")""")
    for line in lines[:start]:
        if "#" in line and not (quoted_path.fullmatch(line.strip())
                                or re.fullmatch(r"# component: [a-z0-9-]+", line.strip())):
            raise PolicyError("unrecognized comment in owned Codex skill entries")
    entries = data.get("skills", {}).get("config", [])
    if (set(data) - {"skills"} or set(data.get("skills", {})) - {"config"}
            or not isinstance(entries, list) or any(
                not isinstance(entry, dict) or set(entry) != {"path", "enabled"}
                or entry["enabled"] is not False or not isinstance(entry["path"], str)
                for entry in entries)):
        raise PolicyError("unrecognized content in owned Codex skill entries")
    labels = re.findall(r"(?m)^# component: ([a-z0-9-]+)\r?$", owned)
    if len(labels) != len(entries) or len(set(labels)) != len(labels):
        raise PolicyError("Codex skill entries lack distinct ownership labels")
    for name, entry in zip(labels, entries):
        parts = entry["path"].replace("\\", "/").split("/")
        if components.get(name, {}).get("source") != "skill" or parts[-3:] != ["skills", name, "SKILL.md"]:
            raise PolicyError("Codex skill ownership and path disagree")
    if any(line.strip() == "[[skills.config]]" for line in lines[start:]):
        raise PolicyError("interleaved Codex tables have uncertain ownership")
    return trailing


def update_native_text(text, plugin_root, resolution):
    bounds = _native_bounds(text)
    region = _native_region(plugin_root, resolution)
    newline = "\r\n" if "\r\n" in text else "\n"
    region = region.replace("\n", newline)
    if bounds:
        trailing = _native_trailing_text(text[bounds[0]:bounds[1]], resolution["manifest"]["components"])
        return text[:bounds[0]] + region + trailing + text[bounds[1]:]
    if not region:
        return text
    if text and not text.endswith(("\n", "\r")):
        text += newline
    return text + region


def _read_native(env):
    """(target, text, bom). The target is the symlink-resolved file so a
    write replaces the real config, not the link. Bytes are decoded without
    newline translation so CRLF files round-trip unchanged."""
    target = codex_config_path(env)
    try:
        raw = target.read_bytes() if target.exists() else b""
        bom = raw.startswith(codecs.BOM_UTF8)
        return target, raw[len(codecs.BOM_UTF8) if bom else 0 :].decode("utf-8"), bom
    except (OSError, UnicodeError) as error:
        raise PolicyError("Codex config is unreadable") from error


def native_out_of_date(manifest, plugin_root, env=None):
    """True when sync-native has written p-owned entries that no longer
    match the global profile. Never raises: this only informs a notice."""
    try:
        _, text, _ = _read_native(env)
        if _native_bounds(text) is None:
            return False
        return update_native_text(text, plugin_root, resolve_global(manifest, env)) != text
    except PolicyError:
        return False


def sync_native(manifest, plugin_root, env=None):
    target, original, bom = _read_native(env)
    before = (codecs.BOM_UTF8 if bom else b"") + original.encode("utf-8") if target.exists() else None
    updated = update_native_text(original, plugin_root, resolve_global(manifest, env))
    if updated != original:
        try:
            _atomic_write(
                target, (codecs.BOM_UTF8 if bom else b"") + updated.encode("utf-8"), expected=before,
                validate=fixed_host_config,
            )
        except (OSError, UnsafePath) as error:
            raise PolicyError("Codex config could not be updated") from error
    return updated != original
