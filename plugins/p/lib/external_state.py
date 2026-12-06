"""Resolve external state destinations before staging or publishing writes."""

import os
import stat
import secrets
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


def resolved_location(value):
    """Resolve the existing prefix strictly even when several leaves are missing."""
    path = Path(value).absolute()
    if any(part.lower() == ".git" for part in path.parts):
        raise UnsafePath("state must be outside Git metadata")
    ancestor = existing_prefix(path)
    existing = ancestor.resolve(strict=True)
    target = existing / path.relative_to(ancestor)
    if ".." in target.parts or any(part.lower() == ".git" for part in target.parts):
        raise UnsafePath("state must be outside Git directories")
    if existing.is_dir():
        return target, existing
    if ancestor != path:
        raise UnsafePath("state parent must be a directory")
    return target, existing.parent


def git_query(directory):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_DISCOVERY_ACROSS_FILESYSTEM="1", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
    git = windows_git() if os.name == "nt" else system_utility("git")

    def query(*args):
        return run_git([git, "-C", str(directory), *args], env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=3, check=False)
    return query


def no_repository(probe):
    return probe.returncode == 128 and probe.stderr.startswith(b"fatal: not a git repository")


def external_path(value):
    """Require a provably external path, including missing leaves and aliases."""
    try:
        target, directory = resolved_location(value)
        outside_repository(directory)
        query = git_query(directory)
        if not no_repository(query("rev-parse", "--git-dir")):
            raise UnsafePath("external state location could not be verified")
        return target
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise UnsafePath("external state location could not be verified") from error


def staging_path(target, token):
    return target.with_name(f".{target.name}.{token}.tmp")


def validate_worktrees(directory, paths):
    roots = [parent for parent in (directory, *directory.parents)
             if os.path.lexists(parent / ".git")]
    if not roots:
        outside_repository(directory)
        query = git_query(directory)
        if not no_repository(query("rev-parse", "--is-inside-work-tree")):
            raise UnsafePath("host configuration working tree could not be verified")
        return
    options = ("-c", "core.fsmonitor=false", "-c", "core.excludesFile=" + os.devnull)
    for root in roots:
        query = git_query(root)
        probe = query("rev-parse", "--is-inside-work-tree", "--show-prefix")
        if probe.returncode != 0 or probe.stdout.splitlines() != [b"true", b""]:
            raise UnsafePath("host configuration working tree could not be verified")
        for path in paths:
            relative = "./" + path.relative_to(root).as_posix()
            tracked = query(*options, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative)
            if tracked.returncode != 1 or query(*options, "check-ignore", "-q", "--", relative).returncode != 0:
                raise UnsafePath("host configuration and staging file must be untracked and ignored")


def host_config_path(value):
    """Validate the host file and representative staging name before any changes."""
    return _host_config_path(value, staging_probe=True)


def reject_git_metadata(parents):
    for parent in parents:
        if (parent / "HEAD").is_file() and (
            (parent / "objects").is_dir() or (parent / "commondir").is_file()
        ):
            raise UnsafePath("configuration must be outside Git metadata")


def fixed_host_root_dir(value):
    """Validate the recorded directory independently of the files it contains."""
    path = Path(value)
    try:
        if not path.is_absolute() or ".." in path.parts:
            raise UnsafePath("harness root must have a fixed absolute path")
        target, directory = resolved_location(path)
        fixed_spelling(path, target)
        if target.exists() and not target.is_dir():
            raise UnsafePath("harness root must be a directory")
        reject_git_metadata((directory, *directory.parents))
        validate_worktrees(directory, ())
        return target
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise UnsafePath("harness root could not be verified") from error


def _host_config_path(value, *, staging_probe):
    try:
        path = Path(value).absolute()
        if ".." in path.parts:
            raise UnsafePath("host configuration must have a fixed path")
        fixed_spelling(path.parent, path.parent.resolve())
        target, directory = resolved_location(path)
        if target.exists() and not target.is_file():
            raise UnsafePath("host configuration must be a regular file")
        reject_git_metadata(set((*path.parents, directory, *directory.parents)))
        paths = (target, staging_path(target, "0000000000000000")) if staging_probe else (target,)
        validate_worktrees(directory, paths)
        return target
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise UnsafePath("host configuration location could not be verified") from error


def fixed_host_config(path):
    return fixed_spelling(Path(path), host_config_path(path))


def open_host_stage(target):
    """Check the exact random name before creation and before exposing the descriptor."""
    stage = staging_path(target, secrets.token_hex(8))

    def validate():
        fixed_spelling(stage, _host_config_path(stage, staging_probe=False))

    validate()
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        validate()
    except BaseException:
        os.close(fd)
        stage.unlink()
        raise
    return fd, stage


def fixed_host_config_root(harness, path):
    files = {"claude": ("settings.json",), "codex": ("hooks.json", "config.toml"),
             "antigravity": ("hooks.json",)}
    root = Path(path)
    for filename in files[harness]:
        fixed_host_config(root / filename)
    return fixed_spelling(root, root.resolve())


if __name__ == "__main__":
    import sys
    try:
        if len(sys.argv) != 2:
            raise UnsafePath("one path is required")
        external_path(sys.argv[1])
    except UnsafePath:
        sys.exit(2)
