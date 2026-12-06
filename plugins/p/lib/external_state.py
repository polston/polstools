"""Resolve external state destinations before staging or publishing writes."""

import os
import stat
from pathlib import Path
import subprocess
from subprocess import run as run_git


class UnsafePath(ValueError):
    pass


def fixed_external(path):
    """Recheck an already resolved destination immediately before a write."""
    target = Path(path)
    return fixed_spelling(target, external_path(target))


def fixed_spelling(target, resolved):
    """Accept a Windows short name only when expansion crosses no reparse point."""
    if target == resolved:
        return resolved
    if os.name != "nt" or not target.is_absolute() or ".." in target.parts:
        raise UnsafePath("external destination moved")

    import ctypes
    try:
        prefix = existing_prefix(target)
        for component in (prefix, *prefix.parents):
            if component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or component.is_symlink():
                raise UnsafePath("external destination moved")
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetLongPathNameW(str(prefix), buffer, len(buffer))
        if 0 < size < len(buffer):
            expanded = Path(buffer.value) / target.relative_to(prefix)
            if os.path.normcase(expanded) == os.path.normcase(resolved):
                return resolved
    except OSError as error:
        raise UnsafePath("external destination moved") from error
    raise UnsafePath("external destination moved")


def windows_install_roots(roots):
    for root in roots:
        try:
            yield fixed_spelling(root, root.resolve(strict=True))
        except (OSError, RuntimeError, UnsafePath):
            continue


def temp_directory(env=None):
    """Choose an existing temp root without tempfile's trial file creation."""
    env = os.environ if env is None else env
    for name in ("TMPDIR", "TEMP", "TMP"):
        value = env.get(name)
        if value:
            path = Path(value)
            if not path.is_absolute():
                raise UnsafePath("temp directory must be absolute")
            if path.is_dir():
                return path
    if os.name == "nt":
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetTempPathW(len(buffer), buffer)
        if not 0 < length < len(buffer):
            raise UnsafePath("system temp directory unavailable")
        return Path(buffer.value)
    return Path("/tmp")


def windows_git_roots():
    import ctypes
    import winreg

    # Ask Windows for the real folders, independent of PATH and environment
    # overrides. Include the 32-bit installation directory.
    for identifier, suffix in ((38, "Git"), (42, "Git"), (28, "Programs/Git")):
        folder = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.shell32.SHGetFolderPathW(None, identifier, None, 0, folder):
            yield Path(folder.value) / suffix
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\GitForWindows",
                                access=winreg.KEY_READ | view) as key:
                value, kind = winreg.QueryValueEx(key, "InstallPath")
                if kind == winreg.REG_SZ and value:
                    yield Path(value)
        except OSError:
            continue


def windows_git():
    for root in windows_git_roots():
        if not root.is_absolute():
            continue
        for relative in ("cmd/git.exe", "bin/git.exe"):
            path = root / relative
            try:
                if path.is_file() and path.resolve(strict=True) == path:
                    outside_repository(path.parent)
                    with path.open("rb") as handle:
                        if handle.read(2) == b"MZ":
                            return path
            except (OSError, RuntimeError, UnsafePath):
                continue
    raise UnsafePath("trusted Git for Windows installation unavailable")


def outside_repository(directory):
    for parent in (directory, *directory.parents):
        if parent.name.lower() == ".git":
            raise UnsafePath("state must be outside Git metadata")
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            pass
        else:
            raise UnsafePath("state must be outside repositories")
        if (parent / "HEAD").is_file() and (
            (parent / "objects").is_dir() or (parent / "commondir").is_file()
        ):
            raise UnsafePath("state must be outside Git metadata")


SYSTEM_BIN_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/run/current-system/sw/bin",
                   "/nix/var/nix/profiles/default/bin", "/opt/homebrew/bin")


def system_utility(name):
    for directory in SYSTEM_BIN_DIRS:
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            resolved = candidate.resolve(strict=True)
            outside_repository(resolved.parent)
            return resolved
    raise UnsafePath("trusted system utility unavailable: " + name)


def existing_prefix(path):
    for ancestor in (path, *path.parents):
        try:
            ancestor.lstat()
            return ancestor
        except FileNotFoundError:
            continue
    raise UnsafePath("state volume is unavailable")


def external_path(value):
    """Require a provably external path, including missing leaves and aliases."""
    path = Path(value)
    try:
        # Resolve the existing prefix strictly so inaccessible and dangling
        # links cannot masquerade as a new external state directory.
        absolute = path.absolute()
        if any(part.lower() == ".git" for part in absolute.parts):
            raise UnsafePath("state must be outside Git metadata")
        ancestor = existing_prefix(absolute)
        existing = ancestor.resolve(strict=True)
        target = existing / absolute.relative_to(ancestor)
        if ".." in target.parts or ".git" in (p.lower() for p in target.parts):
            raise UnsafePath("state must be outside Git directories")
        if not existing.is_dir() and ancestor != absolute:
            raise UnsafePath("state parent must be a directory")
        directory = existing if existing.is_dir() else existing.parent
        outside_repository(directory)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_DISCOVERY_ACROSS_FILESYSTEM="1", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
        git = windows_git() if os.name == "nt" else system_utility("git")
        probe = run_git([git, "-C", str(directory), "rev-parse", "--git-dir"],
                        env=env, stdin=subprocess.DEVNULL, capture_output=True,
                        timeout=3, check=False)
        if probe.returncode != 128 or not probe.stderr.startswith(b"fatal: not a git repository"):
            raise UnsafePath("external state location could not be verified")
        return target
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise UnsafePath("external state location could not be verified") from error


if __name__ == "__main__":
    import sys
    try:
        if len(sys.argv) != 2:
            raise UnsafePath("one path is required")
        external_path(sys.argv[1])
    except UnsafePath:
        sys.exit(2)
