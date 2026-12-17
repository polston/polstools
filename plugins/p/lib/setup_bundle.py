"""Install a deterministic recovery archive and native entry points before host edits."""

import hashlib
import io
import json
import os
import re
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import zipfile

from external_state import external_path, fixed_external, system_utility, windows_install_roots
from setup_state import dispatch_records, load, publish_dispatch, read_bytes, replace


MODULES = ("external_state", "setup_state", "setup_edits", "setup_inventory",
           "setup_journal", "setup_runtime", "setup_supervisor", "terminal_settings",
           "codex_status", "workflow_badge", "status_widget")


WINDOWS_FLAGS = ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File")


def python_installations():
    def versions(base, pattern):
        if base and Path(base).is_absolute() and ".." not in Path(base).parts:
            yield from Path(base).glob(pattern)

    if os.name == "nt":
        import ctypes
        for name in ("APPDATA", "LOCALAPPDATA"):
            yield from versions(os.environ.get(name), "uv/python/*")
        yield from versions(os.environ.get("LOCALAPPDATA"), "Programs/Python/Python3*")
        for folder_id, pattern in ((28, "Programs/Python/Python3*"), (38, "Python3*")):
            folder = ctypes.create_unicode_buffer(32768)
            if not ctypes.windll.shell32.SHGetFolderPathW(None, folder_id, None, 0, folder):
                yield from versions(folder.value, pattern)
        yield from versions("C:/hostedtoolcache/windows/Python", "3.*/x64")
    else:
        yield from versions(Path.home(), ".local/share/uv/python/*")
        yield from versions(Path.home(), ".pyenv/versions/3.*")
        for arch in ("x64", "arm64"):
            yield from versions("/opt/hostedtoolcache/Python", f"3.*/{arch}")
        yield from versions("/Library/Frameworks/Python.framework/Versions", "3.*")
        yield from map(Path, ("/opt/homebrew", "/usr/local", "/usr", "/bin"))


def pin_python():
    cwd = Path.cwd().resolve()
    roots = python_installations()
    roots = tuple(windows_install_roots(roots) if os.name == "nt" else roots)
    candidates = [(sys.executable, False), (os.environ.get("POLSTOOLS_PYTHON"), False)]
    names = ("python.exe", "python3.exe") if os.name == "nt" else ("python3", "python")
    for entry in os.get_exec_path():
        if entry and Path(entry).is_absolute():
            candidates.extend((Path(entry) / name, True) for name in names)
    for candidate, require_installation in candidates:
        if not candidate or not Path(candidate).is_absolute():
            continue
        try:
            if not Path(candidate).is_file():
                continue
            pin = external_path(candidate)
            if (require_installation or pin.is_relative_to(cwd)) and not any(
                    pin.is_relative_to(root) for root in roots):
                continue
            result = subprocess.run([pin, "-I", "-S", "-B", "-c",
                                     "import sys; print(int(sys.version_info >= (3,12)))"],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=2)
            if result.returncode == 0 and result.stdout.strip() == b"1":
                return pin
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
    raise ValueError("an absolute external Python 3.12 or newer is required")


def archive(plugin):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name in MODULES:
            info = zipfile.ZipInfo(name + ".py")
            bundle.writestr(info, (plugin / "lib" / info.filename).read_bytes())
        bundle.writestr(zipfile.ZipInfo("__main__.py"),
                        "import sys\nfrom setup_runtime import entry\n"
                        "from setup_supervisor import supervise\n"
                        "if sys.argv[1:2] == ['supervise']:\n"
                        "    sys.exit(supervise(sys.argv[2:]))\nsys.exit(entry())\n")
    return buffer.getvalue()


def asset_digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def journal_has_hook(journal):
    return any("session-hook" in record["items"] or
               any(name == "session-hook" for name, _ in record.get("pending_selection", []))
               for record in journal["installations"].values())


def asset_names(include_hook):
    names = {"python.pin", "setup.pyz"}
    if os.name == "nt":
        names.update(("p-setup-teardown.ps1", "p-setup-teardown.cmd"))
    else:
        names.add("p-setup-teardown")
    if include_hook:
        names.add("session-start.ps1" if os.name == "nt" else "session-start.sh")
    return names


def valid_asset_name(name):
    reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
    return (re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name)
            and not reserved and not name.endswith(".")
            and name.lower() != "setup-assets.json")


def asset_record(root):
    raw = read_bytes(root / "setup-assets.json")
    record = json.loads(raw) if raw is not None else {"applied": {}, "pending": {}}
    if not isinstance(record, dict) or set(record) != {"applied", "pending"}:
        raise ValueError("unrecognized recovery bundle ownership")
    for hashes in record.values():
        if not isinstance(hashes, dict) or any(
                not valid_asset_name(name) or not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest) for name, digest in hashes.items()):
            raise ValueError("invalid recovery bundle inventory")
    return raw, record


POSIX_EXECUTABLES = {"session-start.sh", "p-setup-teardown"}


def executable(path):
    return bool(path.stat().st_mode & stat.S_IXUSR) and os.access(path, os.X_OK)


def verify_files(root, names):
    _, record = asset_record(root)
    if record["pending"] or not record["applied"] or set(record["applied"]) != set(names):
        raise ValueError("recovery bundle publication is incomplete")
    for name, signature in record["applied"].items():
        target = external_path(root / name)
        if asset_digest(read_bytes(target)) != signature:
            raise ValueError("recovery bundle content changed")
        if os.name != "nt" and name in POSIX_EXECUTABLES and not executable(target):
            raise ValueError("recovery bundle launcher is not executable: " + name)


def verify_assets(root, include_hook=True):
    hook = root / ("session-start.ps1" if os.name == "nt" else "session-start.sh")
    verify_files(root, asset_names(include_hook or os.path.lexists(hook)))
    pin = Path((root / "python.pin").read_text(encoding="utf-8"))
    if not pin.is_absolute() or not fixed_external(pin).is_file():
        raise ValueError("pinned interpreter is unavailable")


def publish_assets(root, files):
    path = external_path(root / "setup-assets.json")
    raw, record = asset_record(root)
    desired = {name: asset_digest(content) for name, content in files.items()}
    names = set(files) | record["applied"].keys() | record["pending"].keys()
    if not all(valid_asset_name(name) for name in names) or len({os.path.normcase(n) for n in names}) != len(names):
        raise ValueError("invalid recovery bundle names")
    observed = {name: read_bytes(external_path(root / name)) for name in names}
    for name, contents in observed.items():
        accepted = {record["applied"].get(name)}
        if record["pending"]:
            accepted.add(record["pending"].get(name))
        if asset_digest(contents) not in accepted:
            raise ValueError("existing recovery file has no matching ownership: " + name)
    if record["applied"] == desired and not record["pending"]:
        if os.name != "nt":
            for name in POSIX_EXECUTABLES.intersection(files):
                target = external_path(root / name)
                if not executable(target):
                    target.chmod(0o700)
        verify_files(root, files)
        return
    baseline = {name: asset_digest(data) for name, data in observed.items() if data is not None}
    pending = json.dumps({"applied": baseline, "pending": desired}, sort_keys=True).encode()
    replace(path, raw, pending)
    for name, content in files.items():
        target = root / name
        replace(target, observed[name], content)
        if os.name != "nt" and name in POSIX_EXECUTABLES:
            external_path(target).chmod(0o700)
    for name in names - files.keys():
        replace(root / name, observed[name], None)
    if any(asset_digest(read_bytes(root / name)) != signature for name, signature in desired.items()):
        raise ValueError("recovery bundle readback failed")
    replace(path, pending, json.dumps({"applied": desired, "pending": {}}, sort_keys=True).encode())


def posix_teardown(utility, root, python):
    script = """#!/bin/sh
set -eu
case $0 in
    /*) entry=$0 ;;
    *) physical=$(pwd -P) || exit 2
       [ "$physical" = "$(pwd -L)" ] || exit 2
       entry=$physical/$0 ;;
esac
dir=${entry%/*}
logical=$(__REALPATH__ -es -- "$dir") || exit 2
dir=$(__REALPATH__ -e -- "$dir") || exit 2
[ "$dir" = "$logical" ] && [ "$dir" = '__POLSTOOLS_ROOT__' ] || exit 2
expected='__POLSTOOLS_PIN__'
external_directory() {
    cursor=$(__REALPATH__ -e -- "$1") || return 1
    [ "$cursor" = "$1" ] || return 1
    while :; do
        case $cursor in */.[gG][iI][tT]) return 1 ;; esac
        [ ! -e "${cursor%/}/.git" ] && [ ! -L "${cursor%/}/.git" ] || return 1
        if [ -f "${cursor%/}/HEAD" ] && { [ -d "${cursor%/}/objects" ] || [ -f "${cursor%/}/commondir" ]; }; then
            return 1
        fi
        [ "$cursor" != / ] || break
        cursor=${cursor%/*}
        cursor=${cursor:-/}
    done
    status=0
    answer=$(__ENV__ -i LC_ALL=C GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
        GIT_OPTIONAL_LOCKS=0 GIT_DISCOVERY_ACROSS_FILESYSTEM=1 \
        __GIT__ -C "$1" rev-parse --git-dir 2>&1) || status=$?
    [ "$status" -eq 128 ] || return 1
    case $answer in "fatal: not a git repository (or any"*) return 0 ;; *) return 1 ;; esac
}
external_directory "$dir" && external_directory "${expected%/*}" || exit 2
for file in "$0" "$dir/python.pin" "$dir/setup.pyz" "$expected"; do
    [ -f "$file" ] && [ ! -L "$file" ] || exit 2
done
[ -x "$expected" ] && printf %s "$expected" | __CMP__ -s - "$dir/python.pin" || exit 2
exec "$expected" -I -S -B "$dir/setup.pyz" teardown "$@"
"""
    literals = {f"__{name.upper()}__": utility(name) for name in ("realpath", "git", "env", "cmp")}
    literals.update({"'__POLSTOOLS_ROOT__'": root, "'__POLSTOOLS_PIN__'": python})
    return re.sub("|".join(literals), lambda match: shlex.quote(str(literals[match[0]])), script)


def install(root, plugin, python, include_hook=True):
    windows = os.name == "nt"
    ext = ".ps1" if windows else ".sh"
    launcher = "session-start" + ext
    literal = ("'" + str(python).replace("'", "''") + "'") if windows else shlex.quote(str(python))
    if windows:
        teardown = """$ErrorActionPreference = 'Stop'
$pinFile = Join-Path $PSScriptRoot 'python.pin'
$archive = Join-Path $PSScriptRoot 'setup.pyz'
$pin = '__POLSTOOLS_PIN__'
foreach ($file in $PSCommandPath, $pinFile, $archive, $pin) {
    if (-not [IO.File]::Exists($file) -or
        ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint)) { exit 2 }
}
foreach ($root in $PSScriptRoot, [IO.Path]::GetDirectoryName($pin)) {
    $dir = [IO.DirectoryInfo]::new($root)
    while ($null -ne $dir) {
        if (($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            $dir.Name -eq '.git' -or (Test-Path -LiteralPath (Join-Path $dir.FullName '.git'))) { exit 2 }
        if ([IO.File]::Exists((Join-Path $dir.FullName 'HEAD')) -and
            ([IO.Directory]::Exists((Join-Path $dir.FullName 'objects')) -or
             [IO.File]::Exists((Join-Path $dir.FullName 'commondir')))) { exit 2 }
        $dir = $dir.Parent
    }
}
if ([IO.File]::ReadAllText($pinFile) -cne $pin) { exit 2 }
& $pin -I -S -B $archive teardown @args
exit $LASTEXITCODE
""".replace("'__POLSTOOLS_PIN__'", literal)
    else:
        teardown = posix_teardown(system_utility, root, python)
    files = {"setup.pyz": archive(plugin), "python.pin": str(python).encode(),
             "p-setup-teardown" + (ext if windows else ""): teardown.encode(
                 "utf-8-sig" if windows else "utf-8")}
    if include_hook:
        template = (plugin / "renderer" / launcher).read_text(encoding="utf-8")
        native = template.replace("'__POLSTOOLS_PIN__'", literal)
        if not windows:
            for name in ("timeout", "realpath", "git", "env"):
                executable = external_path(system_utility(name))
                native = native.replace(f"'__POLSTOOLS_{name.upper()}__'", shlex.quote(str(executable)))
        files[launcher] = native.encode("utf-8-sig" if windows else "utf-8")
    if windows:
        files["p-setup-teardown.cmd"] = (
            '@echo off\r\nsetlocal DisableDelayedExpansion\r\nset "P_SETUP_SCRIPT=%~dp0p-setup-teardown.ps1"\r\n'
            f'"{windows_shell()}" -NoProfile -NonInteractive -Command '
            '"$ErrorActionPreference=\'Stop\'; $p=Get-Item -Force -LiteralPath $env:P_SETUP_SCRIPT; '
            'if ($p.Attributes -band 1024) {exit 2}; $d=$p.Directory; while ($d) {'
            'if (($d.Attributes -band 1024) -or $d.Name -eq \'.git\' -or '
            '(Test-Path -LiteralPath (Join-Path $d.FullName \'.git\'))) {exit 2}; $d=$d.Parent}"\r\n'
            'if errorlevel 1 exit /b 2\r\n'
            f'"{windows_shell()}" {" ".join(WINDOWS_FLAGS)} '
            '"%~dp0p-setup-teardown.ps1" %*\r\nexit /b %errorlevel%\r\n'
        ).encode("mbcs")
    # An upgraded archive must already be able to serve existing hooks.
    if not (root / "dispatch.json").exists():
        _, journal = load(root)
        publish_dispatch(root / "dispatch.json", None, dispatch_records(journal))
    publish_assets(root, files)
    subprocess.run([python, "-I", "-S", "-B", root / "setup.pyz", "verify"],
                   cwd=root, check=True, capture_output=True, timeout=5)
    shell = ([str(windows_shell()), *WINDOWS_FLAGS]
             if windows else [])
    teardown_path = root / ("p-setup-teardown.ps1" if windows else "p-setup-teardown")
    subprocess.run([*shell, teardown_path, "--verify"], cwd=root, check=True,
                   stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    if not include_hook:
        return None
    probe = subprocess.run([*shell, root / launcher, "--harness", "antigravity",
                            "--installation-key", "0" * 32], cwd=root, input=b"",
                           check=True, capture_output=True, timeout=4)
    if probe.stdout != b"{}":
        raise ValueError("native neutral launcher failed validation")
    return root / launcher


def windows_shell():
    import ctypes
    directory = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < length < len(directory):
        raise ValueError("native system directory unavailable")
    shell = Path(directory.value) / "WindowsPowerShell/v1.0/powershell.exe"
    if not shell.is_file():
        raise ValueError("native PowerShell missing")
    return shell


def command(launcher, harness, key):
    if os.name == "nt":
        shell = windows_shell()
        # The observed Claude parser invokes its shell. In double quotes,
        # shell interpolation would alter these Windows filename characters.
        if any(c in str(launcher) + str(shell) for c in '"$' + chr(96) + '\r\n'):
            raise ValueError("registration path cannot be quoted by this host")
        prefix = "& " if harness == "codex" else ""
        return (f'{prefix}"{shell.as_posix()}" {" ".join(WINDOWS_FLAGS)} "{launcher.as_posix()}"'
                f' --harness {harness} --installation-key {key}')
    shell = Path("/bin/sh").resolve(strict=True)
    return shlex.join([str(shell), str(launcher), "--harness", harness, "--installation-key", key])
