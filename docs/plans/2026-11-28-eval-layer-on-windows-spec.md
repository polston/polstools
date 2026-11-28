# The evaluation layer and its tests work on Windows

## What is wrong

The full test suite (`unittest discover` over `plugins/p/tests`) passes on
Ubuntu in CI. On Windows, on unchanged `main` at 1.22.5, it reports 25
failures and 199 errors out of 1451 tests. CI never sees this: its Windows job
runs a named subset of test modules, and none of the failing modules is in it.

Every failing test is in a `test_eval_workflow_*`, `test_investigation_*`, or
`test_result_observation_integration` module. The code under test is
`plugins/p/retro_eval/workflow/` and `plugins/p/retro_eval/investigation/`.
The failures are not only test problems: two of the causes are product code
that cannot run on Windows, so the workflow store and source capture do not
work there at all.

## Causes found so far

Counts are failing tests whose innermost product frame is the named line.

1. **Syncing a file opened for reading** (84).
   `Registry._prepare_investigations` in `workflow/registry.py` opens the
   migration backup with mode `rb` and calls `os.fsync` on it. Windows refuses
   to sync a handle that was not opened for writing and raises
   `OSError: [Errno 9] Bad file descriptor`. Every first investigation record
   written to a format-1 store fails.
2. **Source capture refuses the platform** (52). `_open_anchored` in
   `workflow/sources.py` walks a path one directory at a time with
   `os.open(..., dir_fd=...)`, `O_DIRECTORY`, and `O_NOFOLLOW`. Windows has
   none of the three, so `ANCHORED_OPEN_SUPPORTED` is false and every capture
   raises `PolicyDenied`.
3. **A test store directory name Windows cannot create** (16).
   `test_eval_workflow_readonly.py` names its store `store ?# space`. `?` is
   not allowed in a Windows file name.
4. **No product frame** (72), measured:

   | Count | Cause |
   |---|---|
   | 21 | `test_eval_workflow_followup` `setUp`: the capture inside it is refused (cause 2) |
   | 15 | `test_eval_workflow_pilot_integrity` `setUp`: `KeyError: 'pilot_ref'`, capture refused upstream (cause 2) |
   | 2 | CLI review tests: `KeyError: 'capture_complete'` (cause 2) |
   | about 20 | CLI tests that start a child process and check its state or exit code: causes 1 and 2 inside the child |
   | 9 | `PermissionError: [WinError 32]`: a test registers `store.close` with `addCleanup`, but its temporary directory is removed first, while `workflow.sqlite` is still open. Test-side: `run_automatic` and the investigation CLI close their `Registry` in `finally` |
   | 1 | `test_eval_workflow_planning`, link loop: our code reports errno 22 (what Windows returns for a loop) and the test expects `errno.ELOOP` |
   | 1 | A test asserts output file mode `0o600`; Windows reports `0o666` |
   | 1 | `test_eval_workflow_fragments` append and replace: Windows refuses to rename over or delete a file that another handle holds open |
   | 2 | Directory-swap tests; one of them (the CLI header-capture test) keys its hook on the POSIX call shape (`dir_fd` given), so it never fires on Windows |

   With causes 1 to 3 fixed on a throwaway copy, the `WinError 32` count grows
   to 16, because tests that failed earlier now reach their cleanup.

## What gets built

1. **Backup sync.** Open the migration backup for reading and writing
   (`r+b`) before `os.fsync`, so the sync is valid on both systems. The bytes
   read and the digest are unchanged.
2. **Source capture on Windows.** `workflow/sources.py` gains a second
   module flag, `CHECKED_OPEN_SUPPORTED = (os.name == 'nt')`. `_open_anchored`
   picks in this order: the anchored walk when `ANCHORED_OPEN_SUPPORTED`; the
   checked open below when `CHECKED_OPEN_SUPPORTED`; otherwise the existing
   refusal with its existing message. The checked open:
   1. Walk the already-resolved absolute path one component at a time with
      `os.lstat`. If any component is a symbolic link or a junction
      (`stat.S_ISLNK`, or
      `getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT`),
      raise `OSError(errno.ELOOP, ...)`. That is what the anchored walk raises
      for a link (`O_NOFOLLOW`), and what callers and
      `test_capture_links_preserve_containment_and_loop_errors` expect. Windows
      never reports `ELOOP` itself, so it is raised explicitly.
      The `lstat` of the final component must be a regular file
      (`stat.S_ISREG`); otherwise raise
      `PolicyDenied('source capture requires a regular file')` before any
      `os.open`. Windows refuses to open a directory with a permission error,
      so without this the caller would never see the regular-file refusal.
   2. Open the final file with
      `os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))`.
   3. Compare `os.fstat` of the opened descriptor with the `os.lstat` taken in
      step 1 (`st_dev`, `st_ino`). A mismatch raises `OSError(errno.ELOOP, ...)`
      too: the file was replaced between the check and the open.
   Two existing tests patch `ANCHORED_OPEN_SUPPORTED` to false and assert the
   refusal and that `os.open` is never called:
   `test_eval_workflow_sources.SourceTests.test_capture_preserves_byte_budget_and_denies_unsupported_open`
   and `test_eval_workflow_fragments.FragmentTests.test_unsupported_anchored_open_fails_closed`.
   Both now patch `CHECKED_OPEN_SUPPORTED` to false as well and keep their
   assertions, so the refusal stays covered on every system. New tests cover
   the checked open by patching `ANCHORED_OPEN_SUPPORTED` false and
   `CHECKED_OPEN_SUPPORTED` true: a plain file is read; a link component is
   refused with `ELOOP`; an identity mismatch is refused; a directory is
   refused with `PolicyDenied`. They run on every system, which is why the
   open flag and the attribute read use `getattr`.
   4. Ask Windows for the opened file's own location
      (`GetFinalPathNameByHandleW` on the descriptor's handle, through the
      standard library's `ctypes` and `msvcrt`). If it is not the checked
      path, raise `OSError(errno.ELOOP, ...)`.
   The POSIX path is not changed. `open_source` keeps its existing checks
   (inside the authorized root, regular file). The standard library is the
   only dependency.
   Step 4 was added after the build: `plugins/p/WORKFLOW.md` already ruled
   that capture must not fall back to a weaker pathname check. Without step 4
   a directory swapped for a link between its own check and the file's check
   redirected the read; with it the boundary matches the POSIX walk.
3. **Tests.**
   1. The store directory name in `test_eval_workflow_readonly.py` keeps the
      space and `#` and drops `?` when `os.name == 'nt'`. If the product code
      has a reason to need `?` covered (URI quoting of the store path), the
      POSIX run still covers it.
   2. Every test that leaves `workflow.sqlite` open when its temporary
      directory is removed closes it first: the close is registered so that it
      runs before the directory is removed (cleanups run last-in first-out, so
      the directory cleanup is registered before the store's close; a test
      using `with TemporaryDirectory()` closes the store inside the block).
   3. Where planning reports a link loop, it reports `errno.ELOOP` on every
      system. On Windows the loop surfaces as errno 22 with `winerror` 1921
      from the `stat` after resolving, at two catch sites in
      `workflow/planning.py` (per file and for the source root); both feed
      `_error_sample`. `_error_sample` maps exactly that case
      (`getattr(exc, 'winerror', None) == 1921`) to `errno.ELOOP`. Other
      errno 22 errors are left alone.
   4. The test that asserts mode `0o600` keeps every other assertion on
      Windows and makes only the mode assertion under `os.name != 'nt'`.
   5. One test keys its directory-swap hook on the POSIX call shape:
      `test_eval_workflow_cli` `test_header_capture_rejects_directory_swap_without_retaining_outside_bytes`.
      Its hook also fires on the checked open's single full-path `os.open` of
      the file. The swap tests in the sources and fragments modules fire on
      any `os.open` and need no change.
   6. A test is skipped on Windows only when what it sets up cannot exist
      there (for example renaming over a file that another handle holds open,
      or a FIFO). Each skip uses
      `unittest.skipIf` or `skipUnless` with a reason that names the missing
      thing. A test is never skipped because it fails.
   7. Whatever still fails after these is traced to its own cause and fixed
      in product code or test code by the same rule: product code that cannot
      run on Windows is made to run; a test that assumes POSIX is made
      portable or skipped under rule 3.6.
4. **Fragment capture compares like with like.** `workflow/fragments.py`
   decides whether a source changed by comparing metadata taken before, after,
   and from the path afterwards. On Windows the path query (`path.stat()`)
   lags the open-handle query (`os.fstat`) in `ctime_ns` by about half a
   millisecond for a file written just before, so a just-written file is
   reported as changed in roughly one run in four. On Windows the path-after
   metadata is taken from a handle (open the path read-only, `os.fstat`,
   close) so all three come from the same kind of query. POSIX is unchanged.
5. **CI.** `.github/workflows/validate.yml` gains the full `unittest discover`
   run on `windows-latest` with Python 3.14, in the existing `windows-smoke`
   job, after its current steps. The named-subset step stays. The
   `test_ci_contract` test is updated if it pins the job's steps.

## Done when

1. `sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests`
   exits 0 on Windows with Python 3.12, with zero failures and zero errors,
   three runs in a row. `test_eval_workflow_fragments` alone passes 20 runs in
   a row.
2. The same command exits 0 on Ubuntu in CI on Python 3.12 and 3.14, and the
   number of tests run there does not go down.
3. The count of tests skipped on Windows is reported, each with its reason.
   Before the change it is 41.
4. The new Windows full-suite step passes in CI on the pull request.
5. `sh plugins/p/bin/p-validate`, the privacy audit, and the whitespace check
   pass as they do on `main`.

## Out of scope

Version manifests and `CHANGELOG.md` (the release workflow assigns the
version). The updater work on its own branch. macOS.
