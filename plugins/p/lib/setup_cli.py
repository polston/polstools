"""Explicit host setup using external, uninstall-independent ownership records."""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import uuid

from external_state import UnsafePath, external_path, fixed_external
import setup_bundle
from setup_edits import digest, restore_edit
from setup_inventory import config_root, document, enabled_install, recorded_install
import setup_journal
from setup_runtime import registered_roots, registry_lock, registry_path, setup_directory, teardown_owned, update_registry, verify_empty_dispatch
from setup_state import dispatch_records, load, read_bytes, save, setup_lock, setup_root as default_setup_root, windows_local_appdata
from workflow_badge import workflow_root

PLUGIN = Path(__file__).resolve().parents[1]
HARNESSES = ("claude", "codex", "antigravity")
# A bare LF must be observed in an isolated native Terminal tab before registration.
TERMINAL_VERIFIED = False
HOOKS = frozenset({("win32", "claude"), ("win32", "codex"), ("win32", "antigravity"), ("linux", "claude"), ("linux", "codex"), ("linux", "antigravity")})


def statusline():
    loader = importlib.machinery.SourceFileLoader("p_setup_statusline", str(PLUGIN / "bin/statusline-ctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def terminal_targets():
    if os.name != "nt":
        return {}
    base = windows_local_appdata()
    packages = base / "Packages"
    paths = {"store": packages / "Microsoft.WindowsTerminal_8wekyb3d8bbwe/LocalState/settings.json",
             "preview": packages / "Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe/LocalState/settings.json",
             "unpackaged": base / "Microsoft/Windows Terminal/settings.json"}
    return {k: external_path(p) for k, p in paths.items() if p.is_file()}


def agy_status():
    result = subprocess.run([sys.executable, "-I", "-S", "-B", str(PLUGIN / "bin/statusline-ctl"), "antigravity"],
                            capture_output=True, timeout=8)
    return result.returncode


def registration_issues(root, journal):
    issues = []
    launcher = root / ("session-start.ps1" if os.name == "nt" else "session-start.sh")
    roots = {(harness, config_root(harness)) for harness in HARNESSES}
    roots.update((record["harness"], Path(record["config_root"]))
                 for record in journal["installations"].values())
    for harness, config in sorted(roots):
        path = config / ("settings.json" if harness == "claude" else "hooks.json")
        if not path.exists():
            continue
        try:
            fixed_external(path)
        except UnsafePath as error:
            issues.append((f"unsafe {harness} hook configuration ({error})", str(path)))
            continue
        try:
            settings = document(path)
            if harness == "antigravity":
                entries = settings.get("polstools-session-start", {}).get("SessionStart", [])
            else:
                events = settings.get("hooks", {}).get("SessionStart", [])
                entries = [entry for group in events for entry in group.get("hooks", [])]
            for entry in entries:
                command = entry.get("command", "")
                match = re.search(r" --installation-key ([a-f0-9]{32})$", command)
                if not match or command != setup_bundle.command(launcher, harness, match[1]):
                    continue
                record = journal["installations"].get(match[1], {})
                if (record.get("harness") != harness or record.get("config_root") != str(config)
                        or "session-hook" not in record.get("items", {})):
                    issues.append(("unowned SessionStart registration", str(path)))
        except (AttributeError, ValueError, TypeError, OSError):
            issues.append(("could not verify SessionStart registrations", str(path)))
    return issues


def setup_root(override=None):
    explicit_root = override or os.environ.get("POLSTOOLS_STATE_DIR")
    if explicit_root and not Path(explicit_root).is_absolute():
        raise ValueError("setup state root must be absolute")
    return setup_directory(external_path(explicit_root) if explicit_root else default_setup_root())


def known_roots(selected):
    roots = registered_roots()[1] | {default_setup_root(), selected}
    if os.environ.get("POLSTOOLS_STATE_DIR"):
        roots.add(setup_root())
    return sorted(roots)


def profile_records(journal, harness, config):
    return [(key, record) for key, record in journal["installations"].items()
            if record["harness"] == harness and Path(record["config_root"]) == config]


def owner_for(root, harness, config, target=None):
    """Resolve journal claims while the caller holds the registry lock."""
    owners = set()
    for directory in known_roots(root):
        _, journal = load(directory)
        if profile_records(journal, harness, config):
            owners.add(directory)
        if target is not None and any(
            Path(item["target"]) == target
            for record in journal["installations"].values() for item in record["items"].values()
        ):
            owners.add(directory)
        if target is not None and any(
            Path(receipt["target"]) == target
            for receipts in journal.get("legacy_imports", {}).values() for receipt in receipts.values()
        ):
            owners.add(directory)
    if len(owners) > 1:
        raise ValueError("conflicting setup owners: " + ", ".join(map(str, sorted(owners))))
    return next(iter(owners), None)


def diagnostics(root, journal):
    issues = registration_issues(root, journal)
    path = root / "dispatch.json"
    try:
        expected = dispatch_records(journal)
        if document(path) != {"installations": expected}:
            issues.append(("dispatch records differ from ownership", str(path)))
    except FileNotFoundError:
        if expected:
            issues.append(("dispatch file missing", str(path)))
    except (OSError, KeyError, AttributeError, TypeError, ValueError, RecursionError):
        issues.append(("dispatch records could not be verified", str(path)))
    if journal["installations"]:
        try:
            setup_bundle.verify_assets(root, include_hook=setup_bundle.journal_has_hook(journal))
        except (OSError, TypeError, ValueError) as error:
            issues.append(("recovery files or interpreter pin could not be verified", str(error)))
    for key, record in journal["installations"].items():
        stage = "recorded workflow store is unsafe"
        try:
            if "store" in record:
                fixed_external(record["store"])
            stage = "enabled installation could not be verified"
            validate_profile(record["harness"], Path(record["config_root"]))
            if record.get("pending_selection") or record.get("teardown_requested"):
                issues.append(("unfinished setup selection or teardown", key))
            identity = recorded_install(record)
            if identity != record["identity"]:
                issues.append(("enabled installation changed", key))
            stage = "dispatch pointer or installed content could not be verified"
            pointer = Path(record["pointer"])
            if (not pointer.is_absolute() or pointer.resolve(strict=True) != pointer
                    or handler_digest(pointer) != record["handler_digest"]):
                issues.append(("dispatch content changed", key))
            if owns_status_bundle(record):
                status_bundle(root, key, statusline(), verify_only=True, store=record.get("store"))
            installed = Path(identity["root"])
            if pointer != installed:
                from p_harness.common import tree_digest
                if tree_digest(pointer) != tree_digest(installed):
                    issues.append(("installed files differ from the dispatch source", key))
            stage = "host setting ownership could not be verified"
            for item in record["items"].values():
                path = setup_journal.canonical_target(item)
                if item.get("operation"):
                    issues.append(("unfinished setup operation", key))
                data = read_bytes(path)
                if digest(data) == item["original"] and item["original"] != item["applied"]:
                    issues.append(("owned setting reverted", key))
                elif digest(data) != item["applied"] and restore_edit(data, item) == data:
                    issues.append(("owned entry was independently removed", key))
        except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            issues.append((stage, f"{key}: {error}"))
    return issues


def handler_digest(pointer):
    return hashlib.sha256((pointer / "lib/session_start.py").read_bytes()).hexdigest()


def record_for(journal, harness, config):
    matches = profile_records(journal, harness, config)
    if len(matches) > 1:
        raise ValueError("multiple setup identities match this harness root")
    return matches[0] if matches else (uuid.uuid4().hex, None)


def owns_status_bundle(record):
    return any(name in ("claude-status", "cc-widget") and not item.get("legacy")
               for name, item in record["items"].items())


def status_bundle(root, key, ctl, verify_only=False, store=None):
    directory = root / key / "statusline"
    target = {k: directory / Path(v).name for k, v in ctl.paths().items()
              if k in ("renderer", "renderer_py", "renderer_ps1", "profile_label",
                       "profile_lib", "badge_lib", "guard_lib", "profile_policy")}
    files = {path.name: data for path, data in ctl.profile_bundle_changes(target, include_renderer=True)}
    binding = directory / "workflow-store.txt"
    if store is not None:
        files[binding.name] = str(fixed_external(store)).encode("utf-8")
    if verify_only:
        setup_bundle.verify_files(directory, files)
        if store is not None and read_bytes(fixed_external(binding)) != files[binding.name]:
            raise ValueError("bundled workflow store differs from ownership")
    else:
        setup_bundle.publish_assets(directory, files)
    return target


def schedule(args, root, record, key, launcher):
    config = Path(record["config_root"])
    surfaces = []
    if args.hook:
        command = setup_bundle.command(launcher, args.harness, key)
        entry = {"type": "command", "command": command, "timeout": 4}
        if args.harness == "antigravity":
            surfaces.append(("session-hook", "antigravity-hook", config / "hooks.json", entry))
        else:
            filename = "settings.json" if args.harness == "claude" else "hooks.json"
            surfaces.append(("session-hook", "session-hook", config / filename, {"hooks": [entry]}))
    if args.statusline:
        ctl = statusline()
        if args.harness == "codex":
            surfaces.append(("codex-status", "codex-status", config / "config.toml", list(ctl.CODEX_STATUS_LINE)))
        elif args.harness == "claude":
            target = status_bundle(root, key, ctl, store=record.get("store"))
            settings = config / "settings.json"
            current = ctl.load_claude(settings).get("statusLine")
            desired = ctl.desired_claude(target["renderer"])
            provider = ctl.claude_provider(current, desired, ctl.owned_renderers(target))
            if provider == "ccstatusline":
                path = ctl.ccstatusline_config_path(current, ctl.paths())
                ctl.load_ccstatusline(path)
                surfaces.append(("cc-widget", "cc-widget", path, ctl.desired_profile_widget(target)))
            elif provider in ("bundled", "missing"):
                surfaces.append(("claude-status", "claude-status", settings, desired))
            else:
                raise ValueError("existing Claude status line is externally managed")
    if args.terminal:
        surfaces.append(("terminal-" + args.terminal, "terminal", terminal_targets()[args.terminal], None))
    return surfaces


def selected_store(override=None):
    if override is not None:
        return external_path(override)
    return external_path(external_path(workflow_root()) / "workflow")


def apply_store(args, config, journal):
    if args.store is None:
        for _, record in profile_records(journal, args.harness, config):
            if "store" in record:
                return fixed_external(record["store"])
    return selected_store(args.store)


def validate_profile(harness, config):
    fixed_external(config)
    files = {"claude": ("settings.json",), "codex": ("hooks.json", "config.toml"),
             "antigravity": ("hooks.json",)}
    for filename in files[harness]:
        external_path(config / filename)


def validate_destinations(args, root):
    registry = registry_path()
    for path in (registry, registry.with_suffix(".lock"), registry.with_name("legacy-imports.json"), root / "setup.lock"):
        fixed_external(path)
    config = config_root(args.harness) if args.harness else None
    if config is not None:
        validate_profile(args.harness, config)
    for entry in args.scope or ():
        validate_profile(entry["harness"], Path(entry["config_root"]))
    if args.operation == "apply" and args.statusline and args.harness == "claude":
        ctl = statusline()
        settings = external_path(config / "settings.json")
        current = ctl.load_claude(settings).get("statusLine")
        if ctl.claude_provider(current, {}) == "ccstatusline":
            external_path(ctl.ccstatusline_config_path(current, ctl.paths()))
    if args.terminal and args.terminal not in terminal_targets():
        raise ValueError("selected Windows Terminal installation is unavailable")
    for entry in args.legacy_target:
        name, separator, path = entry.partition("=")
        if not separator or name not in ("claude", "codex", "ccstatusline") or not Path(path).is_absolute():
            raise ValueError("invalid original legacy target")
        external_path(path)
    selections = args.statusline or args.hook or args.terminal
    legacy = args.operation == "reconcile" or (args.operation == "apply" and not selections)
    rollback = legacy and external_path(statusline().paths()["rollback"]).is_file()
    if args.operation == "apply" and selections:
        return config, apply_store(args, config, load(root)[1])
    if args.store is not None or rollback:
        return config, selected_store(args.store)
    return config, None


def load_for_mutation(root):
    raw, journal = load(root)
    if raw is None:
        verify_empty_dispatch(root)
    return raw, journal


def apply_selected(args, root, config, store):
    if not any((args.statusline, args.hook, args.terminal)):
        if args.store:
            raise ValueError("--store requires a selected setup feature")
        return import_legacy(root, args.legacy_target)
    if args.hook and (sys.platform, args.harness) not in HOOKS:
        raise ValueError("native SessionStart registration is unavailable on this host")
    if args.statusline and args.harness == "antigravity":
        raise ValueError("Antigravity manages its own status line")
    if args.terminal and not TERMINAL_VERIFIED:
        raise ValueError("Terminal registration is disabled pending an isolated native Shift+Enter check")
    owner = owner_for(root, args.harness, config)
    if owner is not None and owner != root:
        raise ValueError(f"{args.harness} profile already owned by setup root {owner}")
    identity = enabled_install(args.harness, config)
    with setup_lock(root):
        raw, journal = load_for_mutation(root)
        if apply_store(args, config, journal) != store:
            raise ValueError("workflow store moved during setup")
        key, record = record_for(journal, args.harness, config)
        pointer = Path(identity["root"])
        signature = handler_digest(pointer)
        if record is None:
            record = {"harness": args.harness, "config_root": str(config), "items": {},
                      "identity": identity, "pointer": str(pointer), "handler_digest": signature,
                      "store": str(store), "desired": []}
            journal["installations"][key] = record
        elif record.get("teardown_requested"):
            raise ValueError("finish the pending teardown before applying new selections")
        elif record["identity"] != identity:
            raise ValueError("installed copy changed; reconcile this installation first")
        elif args.store and Path(record["store"]) != store:
            raise ValueError("selected store differs from the existing installation")
        launcher = setup_bundle.install(root, PLUGIN, setup_bundle.pin_python(),
                                        include_hook=args.hook or setup_bundle.journal_has_hook(journal))
        surfaces = schedule(args, root, record, key, launcher)
        if enabled_install(args.harness, config) != identity:
            raise ValueError("installation changed during setup")
        if root != default_setup_root():
            update_registry(root, True)
        setup_journal.prepare(root, raw, journal, record, surfaces)
    print("Setup verified for", args.harness, key)
    print("Standalone teardown:", root / ("p-setup-teardown.cmd" if os.name == "nt" else "p-setup-teardown"))
    return 0


def import_legacy(root, identified=(), scope=None):
    from setup_migration import import_owned
    load_for_mutation(root)
    ctl = statusline()
    if external_path(ctl.paths()["rollback"]).is_file():
        selected_store()
        if root != default_setup_root():
            update_registry(root, True)
    return import_owned(root, ctl, dict(entry.split("=", 1) for entry in identified), scope=scope)


def validate_scope(scope):
    if scope is not None and (not isinstance(scope, list) or any(
        not isinstance(entry, dict) or entry.get("harness") not in HARNESSES
        or any(not isinstance(entry.get(field), str) for field in ("config_root", "root", "version"))
        for entry in scope
    )):
        raise ValueError("invalid verified update scope")


def reconcile(root, scope, legacy_targets=(), profile=None):
    validate_scope(scope)
    verified_update = scope is not None
    if profile is not None and scope is None:
        scope = [profile]
    if scope == []:
        return 0
    profiles = None if scope is None else {(entry["harness"], Path(entry["config_root"])) for entry in scope}
    # Legacy migration can install assets and publish dispatch before the
    # ordinary reconcile loop. Check existing registrations first.
    _, journal = load_for_mutation(root)
    for key, record in journal["installations"].items():
        if profiles is not None and (record["harness"], Path(record["config_root"])) not in profiles:
            continue
        if "store" in record:
            try:
                fixed_external(record["store"])
            except (OSError, TypeError, ValueError) as error:
                print(f"{key}: recorded workflow store is unsafe: {error}", file=sys.stderr)
                return 1
    try:
        result = import_legacy(root, legacy_targets, scope=scope)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print("Legacy ownership:", error, file=sys.stderr)
        result = 1
    if not (root / "ownership.json").exists():
        return result
    with setup_lock(root):
        raw, journal = load_for_mutation(root)
        for key in list(journal["installations"]):
            record = journal["installations"][key]
            try:
                if scope is not None:
                    eligible = [entry for entry in scope if entry["harness"] == record["harness"]
                                and Path(entry["config_root"]) == Path(record["config_root"])]
                    if not eligible:
                        continue
                config = Path(record["config_root"])
                validate_profile(record["harness"], config)
                for item in record["items"].values():
                    setup_journal.canonical_target(item)
                if record.get("teardown_requested"):
                    issues = setup_journal.restore_all(root, raw, journal, key)
                    if issues:
                        raise ValueError("; ".join(issues))
                    raw, journal = load_for_mutation(root)
                    continue
                identity = enabled_install(record["harness"], config)
                if verified_update and not any(
                    entry["root"] == identity["root"] and entry["version"] == identity["version"]
                    for entry in eligible
                ):
                    raise ValueError("verified update and active installation disagree")
                setup_bundle.install(root, PLUGIN, setup_bundle.pin_python(),
                                     include_hook=setup_bundle.journal_has_hook(journal))
                for name in list(record["items"]):
                    raw = setup_journal.settle(root, raw, journal, record, name)
                raw = setup_journal.finish_selection(root, raw, journal, record)
                pointer = PLUGIN if verified_update else Path(identity["root"])
                signature = handler_digest(pointer)
                if handler_digest(Path(identity["root"])) != signature:
                    raise ValueError("verified installation and pointer disagree")
                if owns_status_bundle(record):
                    status_bundle(root, key, statusline(), store=record.get("store"))
                if enabled_install(record["harness"], config) != identity or handler_digest(pointer) != signature:
                    raise ValueError("installation changed before pointer publication")
                record.update(identity=identity, pointer=str(pointer), handler_digest=signature)
                raw = save(root, raw, journal)
            except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
                print(f"{key}: {error}", file=sys.stderr)
                result = 1
                raw, journal = load_for_mutation(root)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("operation", nargs="?", choices=("check", "apply", "teardown", "reconcile"))
    parser.add_argument("--harness", choices=HARNESSES)
    parser.add_argument("--hook", action="store_true")
    parser.add_argument("--statusline", action="store_true")
    parser.add_argument("--terminal", choices=("store", "preview", "unpackaged"))
    parser.add_argument("--installation-key")
    parser.add_argument("--store", type=Path, help="workflow store for the selected features")
    parser.add_argument("--setup-root", help="external setup directory for this invocation")
    parser.add_argument("--legacy-target", action="append", default=[], metavar="NAME=PATH",
                        help="identify the original settings file for an ambiguous v1 rollback")
    parser.add_argument("--scope", type=json.loads, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    validate_scope(args.scope)
    if args.harness is None and args.operation in (None, "apply"):
        args.harness = "claude"
    root = setup_root(args.setup_root)
    if not args.operation:
        if not sys.stdin.isatty():
            parser.error("choose check, apply, reconcile or teardown")
        print("Setup preview for", args.harness, config_root(args.harness))
        print("Supported choices:", "statusline" if args.harness != "antigravity" else "",
              "hook" if (sys.platform, args.harness) in HOOKS else "", *(terminal_targets() if TERMINAL_VERIFIED else []))
        selections = input("Enter choices separated by spaces, or press Enter to exit: ").split()
        if not selections:
            return 0
        options = ["apply", "--harness", args.harness]
        if args.setup_root:
            options.extend(("--setup-root", args.setup_root))
        if args.store:
            options.extend(("--store", str(args.store)))
        for target in args.legacy_target:
            options.extend(("--legacy-target", target))
        for choice in selections:
            if choice in ("hook", "statusline"):
                options.append("--" + choice)
            elif TERMINAL_VERIFIED and choice in terminal_targets():
                options.extend(("--terminal", choice))
            else:
                raise ValueError("unknown setup selection")
        return main(options)
    if args.operation == "reconcile" and args.harness and args.scope is not None:
        config = config_root(args.harness)
        args.scope = [entry for entry in args.scope if entry["harness"] == args.harness
                      and Path(entry["config_root"]) == config]
        if not args.scope:
            raise ValueError("--scope does not include the selected harness profile")
    config, store = validate_destinations(args, root)
    if args.operation == "check":
        _, journal = load(root)
        issues = diagnostics(root, journal)
        print("Owned installations:", len(journal["installations"]))
        for key, record in journal["installations"].items():
            print(key, record["harness"], record["config_root"])
        print("Setup directory:", root)
        issue_paths = {detail for _, detail in issues}
        for harness in HARNESSES:
            profile = config_root(harness)
            if str(profile / ("settings.json" if harness == "claude" else "hooks.json")) in issue_paths:
                continue
            support = "available" if (sys.platform, harness) in HOOKS else "unavailable"
            print(f"{harness}: {profile} (SessionStart {support})")
        for name, target in terminal_targets().items():
            print(f"Windows Terminal {name}: {target} (registration " +
                  ("available)" if TERMINAL_VERIFIED else "awaiting native verification)"))
        code = agy_status()
        status = {0: "p renderer active", 1: "native settings"}.get(code, "unreadable")
        print(f"Antigravity status line: {status} (statusline-ctl exit {code})")
        if code not in (0, 1):
            issues.append(("Antigravity status line could not be read", "native settings"))
        for message, detail in issues:
            print(f"{message}: {detail}")
        return int(bool(issues))
    with registry_lock():
        if args.operation == "teardown" and args.harness is not None:
            args.installation_key = teardown_key(root, args.harness, config, args.installation_key)
        custom = root != default_setup_root()
        try:
            if args.operation == "apply":
                return apply_selected(args, root, config, store)
            if custom and args.operation == "reconcile":
                if load_for_mutation(root)[1]["installations"]:
                    update_registry(root, True)
                elif args.scope is not None:
                    return 0
            return mutate(args, root)
        finally:
            if custom and not load_for_mutation(root)[1]["installations"]:
                update_registry(root, False)


def teardown_key(root, harness, config, key):
    _, journal = load_for_mutation(root)
    if key is not None:
        record = journal["installations"].get(key)
        if record is None:
            raise ValueError("unknown installation key: " + key)
        if record["harness"] != harness:
            raise ValueError("installation key does not match selected harness: " + harness)
        return key
    matches = profile_records(journal, harness, config)
    if not matches:
        raise ValueError(f"no setup installation matches {harness} profile {config}")
    if len(matches) > 1:
        raise ValueError(f"multiple setup installations match {harness} profile {config}")
    return matches[0][0]


def mutate(args, root):
    if args.operation == "reconcile":
        profile = None
        if args.harness:
            profile = {"harness": args.harness, "config_root": str(config_root(args.harness))}
        return reconcile(root, args.scope, args.legacy_target, profile)
    if not root.exists():
        if args.installation_key is not None:
            raise ValueError("unknown installation key: " + args.installation_key)
        return 0
    with setup_lock(root):
        issues = teardown_owned(root, args.installation_key)
        for issue in issues:
            print(issue)
        return int(bool(issues))
