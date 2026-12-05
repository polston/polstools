"""Resolve external state destinations before staging or publishing writes."""

import os
from pathlib import Path
import subprocess
from subprocess import run as run_git


class UnsafePath(ValueError):
    pass


def fixed_external(path):
    """Recheck an already resolved destination immediately before a write."""
    target = Path(path)
    if external_path(target) != target:
        raise UnsafePath("external destination moved")
    return target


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


def external_path(value):
    """Require a provably external path, including missing leaves and aliases."""
    path = Path(value)
    try:
        # Resolve the existing prefix strictly so inaccessible and dangling
        # links cannot masquerade as a new external state directory.
        missing = []
        ancestor = path.absolute()
        if any(part.lower() == ".git" for part in ancestor.parts):
            raise UnsafePath("state must be outside Git metadata")
        while True:
            try:
                ancestor.lstat()
                break
            except FileNotFoundError:
                if ancestor == ancestor.parent:
                    raise UnsafePath("state volume is unavailable")
                missing.append(ancestor.name)
                ancestor = ancestor.parent
        existing = ancestor.resolve(strict=True)
        target = existing.joinpath(*reversed(missing))
        if ".." in target.parts or ".git" in (p.lower() for p in target.parts):
            raise UnsafePath("state must be outside Git directories")
        if not existing.is_dir() and missing:
            raise UnsafePath("state parent must be a directory")
        directory = existing if existing.is_dir() else existing.parent
        for parent in (directory, *directory.parents):
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                pass
            else:
                raise UnsafePath("state must be outside repositories")
            # Git discovery from nested metadata varies by Git version.
            if (parent / "HEAD").is_file() and (
                (parent / "objects").is_dir() or (parent / "commondir").is_file()
            ):
                raise UnsafePath("state must be outside Git metadata")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_DISCOVERY_ACROSS_FILESYSTEM="1", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
        if os.name == "nt":
            import ctypes
            folder = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 38, None, 0, folder):
                raise UnsafePath("system Git location is unavailable")
            git = Path(folder.value) / "Git/cmd/git.exe"
        else:
            git = Path("/usr/bin/git")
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
