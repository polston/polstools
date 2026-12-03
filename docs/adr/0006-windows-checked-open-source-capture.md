# ADR 0006: Native Windows checked-open source capture

- **Status:** Accepted
- **Date:** 2026-11-28

## Context

`retro_eval/workflow/sources.py` captures source transcripts safely inside an authorized root using an anchored directory walk (`os.open(..., dir_fd=...)`, `O_DIRECTORY`, `O_NOFOLLOW`) to prevent symlink escapes and TOCTOU swaps. Windows provides none of those three POSIX primitives, which previously caused source capture and over 200 workflow tests to fail on Windows.

Meanwhile, `WORKFLOW.md` prohibits falling back to an unchecked pathname open because a directory could be swapped for a link between inspection and reading.

## Decision

Add a stdlib-only Windows checked-open path (`CHECKED_OPEN_SUPPORTED = (os.name == 'nt')`) alongside the unchanged POSIX anchored walk, plus two Windows portability fixes:

1. **Four-step checked open on Windows (`workflow/sources.py`):**
   - Walk every path component with `os.lstat`, rejecting any symlink or reparse point/junction (`stat.S_ISLNK` or `FILE_ATTRIBUTE_REPARSE_POINT`) with `OSError(errno.ELOOP, ...)` and requiring the target to be a regular file (`stat.S_ISREG`) before opening.
   - Open the file read-only in binary mode (`O_RDONLY | O_BINARY`).
   - Compare `os.fstat(fd)` (`st_dev`, `st_ino`) against the pre-open `os.lstat` and reject mismatches with `ELOOP`.
   - Query Windows for the opened handle's canonical path via `GetFinalPathNameByHandleW` (`ctypes` + `msvcrt`) and reject anything other than the checked path with `ELOOP`.
2. **Consistent Windows handle/errno behavior:**
   - Open migration backups with `r+b` before `os.fsync` (Windows rejects `fsync` on read-only handles).
   - Map Windows link-loop `winerror == 1921` to `errno.ELOOP` in planning error samples.
   - Take post-capture fragment metadata via an opened handle (`os.fstat`) on Windows so `ctime_ns` comparisons do not suffer path-stat lag against open-handle metadata.
3. **Full Windows CI coverage.** Run the full `unittest discover` suite on `windows-latest`, skipping tests only when the OS lacks the primitive under test (e.g., FIFOs or renaming over open handles).

## Alternatives rejected

- **Simple pre-open `os.lstat` without handle-path verification:** vulnerable to a directory-to-link swap between checking a parent directory and opening the file.
- **Disabling workflow capture on Windows or keeping Windows CI on a narrow smoke subset:** leaves Windows operators unable to use `retro-eval-workflow` and hides regressions.
- **Adding third-party Windows filesystem dependencies:** violates the stdlib-only core runtime rule.

## Consequences

- `retro-eval-workflow` runs natively on Windows with equivalent link-containment guarantees and zero external dependencies.
- Both POSIX and Windows open paths stay fail-closed when unsupported and are exercised in unit tests across platforms.
