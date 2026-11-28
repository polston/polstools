# Evaluation Layer on Windows Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The full `unittest discover` run over `plugins/p/tests` passes on Windows, the evaluation layer's product code runs there, and CI runs the full suite on Windows.

**Architecture:** Four small product changes in `plugins/p/retro_eval/workflow/` (backup sync, a checked open for source capture, like-for-like fragment metadata, one errno mapping), then test portability fixes, then one added CI step. POSIX behaviour is unchanged except where the spec says a report now reads the same on every system.

**Tech Stack:** Python standard library only (3.12 and 3.14), stdlib `unittest`, GitHub Actions.

**Spec:** `docs/plans/2026-11-28-eval-layer-on-windows-spec.md`. Read it before any task; this plan does not repeat its reasoning.

## Global Constraints

- Standard library only. No `ctypes`, no new dependency.
- The anchored (POSIX) walk in `_open_anchored` is not changed.
- Do not touch version manifests or `CHANGELOG.md`; the release workflow assigns the version.
- Every file written keeps LF line endings (`git ls-files --eol <file>` must show `w/lf`).
- In test files an address literal is never written whole; split it as `"name" + "@" + "example.invalid"`.
- A test is never skipped because it fails. A Windows skip uses `unittest.skipIf`/`skipUnless` with a reason naming the thing Windows lacks.
- Commit messages go through `git commit -F - <<'MSG'`, plain prose, no backticks, no names of people, machines, or other projects.
- Run one module: `PYTHONPATH=plugins/p/tests sh plugins/p/bin/python-launcher -B -m unittest <module>` from the repository root. Full run: `sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests`.
- All work happens on Windows with Python 3.12; that is where the failures reproduce.

## Parallel lanes

| Lane | Tasks | Files it owns |
|---|---|---|
| A | 1, 4 | `workflow/registry.py`, `workflow/planning.py`, `tests/test_eval_workflow_planning.py` |
| B | 2 then 3 | `workflow/sources.py`, `workflow/fragments.py`, `tests/test_eval_workflow_sources.py`, `tests/test_eval_workflow_fragments.py` |

Lanes A and B are file-disjoint and run at once, each in its own worktree and branch forked from `fix/eval-layer-on-windows`. Task 3 depends on Task 2 (fragment capture cannot run on Windows until the checked open exists). Tasks 5 and 6 run after both lanes are merged back: Task 5 needs every product fix in place to see which tests still fail, and Task 6's step only passes once Task 5 is done. Task 6 edits a file nothing else touches and may be written while Task 5 runs, but is verified after it.

## Review Focus

1. A source path that is a directory (discovery yields directories named `*.jsonl`): capture refuses it with `PolicyDenied('source capture requires a regular file')` on Windows, not a permission error. Test in Task 2.
2. A source reached through a junction in the middle of the path: refused with `ELOOP`. Test in Task 2 (skipped where a junction cannot be made; a symbolic-link directory component covers every system).
3. A just-written file captured as a fragment: reported unchanged, every time. Repeat-run check in Task 3.
4. A source root that is itself a looping link: planning reports `errno.ELOOP` on Windows. Test in Task 4.
5. Refusal still happens when neither open method is available: the two existing refusal tests keep their assertions. Task 2.

---

### Task 1: Backup sync works on Windows (lane A)

**Files:**
- Modify: `plugins/p/retro_eval/workflow/registry.py` (`Registry._prepare_investigations`, the `with open(name, 'rb')` block before `os.fsync`)
- Test: existing `plugins/p/tests/test_investigation_state.py`

- [ ] **Step 1: See it fail.** Run module `test_investigation_state`. Expected on Windows: errors with `OSError: [Errno 9] Bad file descriptor` at `registry.py` in `_prepare_investigations`.
- [ ] **Step 2: Change the open mode** of the migration backup from `'rb'` to `'r+b'`. Nothing else in the block changes; the digest is still computed from `handle.read()`.
- [ ] **Step 3: Run** `test_investigation_state` and `test_eval_workflow_registry`. Expected: no `Errno 9`. Other Windows failures in these modules (`WinError 32` on cleanup) belong to Task 5 and may remain.
- [ ] **Step 4: Commit** (`fix: the migration backup is synced through a writable handle`).

### Task 4: Planning reports a link loop as ELOOP on every system (lane A)

**Files:**
- Modify: `plugins/p/retro_eval/workflow/planning.py` (`_error_sample(exc, root)`, the `'errno'` field)
- Test: `plugins/p/tests/test_eval_workflow_planning.py`

**Interfaces:**
- Produces: `_error_sample` returns `'errno': errno.ELOOP` when `getattr(exc, 'winerror', None) == 1921`; every other case is unchanged.

- [ ] **Step 1: Write the failing tests** in `test_eval_workflow_planning.py`:

```python
def test_error_sample_maps_the_windows_loop_error_to_eloop(self):
    exc = OSError(22, 'cannot resolve')
    exc.winerror = 1921
    self.assertEqual(planning._error_sample(exc, self.root)['errno'], errno.ELOOP)

def test_error_sample_leaves_other_invalid_argument_errors_alone(self):
    exc = OSError(22, 'invalid name')
    exc.winerror = 123
    self.assertEqual(planning._error_sample(exc, self.root)['errno'], 22)
```

Use the module's existing fixture for `root` (any directory path the other tests pass to planning); import `planning` the way the module already imports the workflow package.
- [ ] **Step 2: Run** `test_eval_workflow_planning`. Expected: the first new test fails (22 != ELOOP); the existing symlink-loop test fails on Windows with 22 vs `errno.ELOOP`.
- [ ] **Step 3: Implement** the mapping inside `_error_sample` only.
- [ ] **Step 4: Run** `test_eval_workflow_planning`. Expected: all pass on Windows.
- [ ] **Step 5: Commit** (`fix: planning reports a link loop with the same error number on every system`).

### Task 2: Checked open for source capture (lane B)

**Files:**
- Modify: `plugins/p/retro_eval/workflow/sources.py` (module flags, `_open_anchored`)
- Test: `plugins/p/tests/test_eval_workflow_sources.py`, `plugins/p/tests/test_eval_workflow_fragments.py`

**Interfaces:**
- Produces: module constant `CHECKED_OPEN_SUPPORTED = (os.name == 'nt')`; private `_open_checked(path) -> int` (file descriptor); `_open_anchored(path)` chooses: anchored walk if `ANCHORED_OPEN_SUPPORTED`, else `_open_checked` if `CHECKED_OPEN_SUPPORTED`, else the existing `PolicyDenied` with its existing message.
- `_open_checked(path)` contract (path is absolute and already resolved):
  1. For each prefix of `path.parts` after the anchor, `os.lstat` it. If `stat.S_ISLNK(st.st_mode)` or `getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT`: raise `OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))`.
  2. If the final component's `lstat` is not `stat.S_ISREG`: raise `PolicyDenied('source capture requires a regular file')` before any `os.open`.
  3. `fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))`.
  4. If `os.fstat(fd)` differs from the final `lstat` in `st_dev` or `st_ino`: close `fd`, raise the same `OSError(errno.ELOOP, ...)`.

- [ ] **Step 1: Update the two refusal tests** so they patch both flags false and keep their assertions: `SourceTests.test_capture_preserves_byte_budget_and_denies_unsupported_open` and `FragmentTests.test_unsupported_anchored_open_fails_closed`. Patch target: `retro_eval.workflow.sources.CHECKED_OPEN_SUPPORTED` (use `create=True` is not needed once Step 3 lands; write the patch plainly).
- [ ] **Step 2: Write the failing tests** in `test_eval_workflow_sources.py`, each inside `patch.object(sources, 'ANCHORED_OPEN_SUPPORTED', False)` and `patch.object(sources, 'CHECKED_OPEN_SUPPORTED', True)`, using a temporary directory resolved with `sources.resolve_source_path`:

```python
def test_checked_open_reads_a_plain_file(self):
    # file with b'abc' under root
    with sources.open_source(path, root) as handle:
        self.assertEqual(handle.read(), b'abc')

def test_checked_open_refuses_a_link_component(self):
    # root/real/f.jsonl exists; root/via -> root/real (directory symlink)
    with self.assertRaises(OSError) as caught:
        os.close(sources._open_checked(root / 'via' / 'f.jsonl'))
    self.assertEqual(caught.exception.errno, errno.ELOOP)

def test_checked_open_refuses_a_file_replaced_after_the_check(self):
    # patch sources.os.open so it opens a different file than the one lstat saw
    with self.assertRaises(OSError) as caught:
        os.close(sources._open_checked(path))
    self.assertEqual(caught.exception.errno, errno.ELOOP)

def test_checked_open_refuses_a_directory(self):
    with self.assertRaises(PolicyDenied) as caught:
        sources.open_source(root, root)
    self.assertIn('regular file', str(caught.exception))
```

The link test calls `_open_checked` directly because `open_source` resolves the path first. Guard symlink creation with the module's existing symlink-capability helper if it has one; otherwise `self.skipTest('symbolic links cannot be created here')` on `OSError` from `os.symlink`.
- [ ] **Step 3: Run** `test_eval_workflow_sources`. Expected: new tests fail (`_open_checked` missing / flag missing).
- [ ] **Step 4: Implement** the flag, `_open_checked`, and the three-way choice in `_open_anchored`.
- [ ] **Step 5: Run** `test_eval_workflow_sources` and `test_eval_workflow_fragments`. Expected on Windows: the four new tests and both refusal tests pass; `test_capture_links_preserve_containment_and_loop_errors` passes; no test prints the "directory-relative no-follow" refusal except the two refusal tests. Failures listed in the spec's table for Task 3 and Task 5 (changed-source flake, rename over an open file) may remain.
- [ ] **Step 6: Commit** (`feat: source capture works where directory-relative opens do not exist`).

### Task 3: Fragment capture compares like with like (lane B, after Task 2)

**Files:**
- Modify: `plugins/p/retro_eval/workflow/fragments.py` (`capture_fragment`, the `path_after = _metadata(path.stat())` line)
- Test: `plugins/p/tests/test_eval_workflow_fragments.py`

**Interfaces:**
- Produces: private `_path_metadata(path) -> dict` in `fragments.py`: on `os.name == 'nt'` it opens the path read-only (`os.O_RDONLY | getattr(os, 'O_BINARY', 0)`), returns `_metadata(os.fstat(fd))`, and closes the descriptor; otherwise `_metadata(path.stat())`. `capture_fragment` uses it for `path_after`; the surrounding `try`/`except` that records `source_path_error` keeps catching `OSError` from it.

- [ ] **Step 1: Write the test:**

```python
def test_a_just_written_file_is_reported_unchanged_every_time(self):
    for attempt in range(40):
        with self.subTest(attempt=attempt):
            path = self.root / ('fresh-%d.jsonl' % attempt)
            path.write_bytes(b'')
            receipt = capture_fragment(self.root, path.name, max_bytes=100)
            self.assertTrue(receipt['source_metadata_unchanged'])
```

Match the fixture names (`self.root`, how `capture_fragment` is imported and what it returns) to the module's existing tests.
- [ ] **Step 2: Run** `test_eval_workflow_fragments` on Windows. Expected: the new test fails on some attempts.
- [ ] **Step 3: Implement** `_path_metadata` and use it.
- [ ] **Step 4: Run** `test_eval_workflow_fragments` 20 times in a row (a shell loop that stops at the first non-zero exit). Expected: 20 passes, apart from the append/replace test that Task 5 owns.
- [ ] **Step 5: Commit** (`fix: fragment capture no longer reports a just-written file as changed on Windows`).

### Task 5: Tests are portable (after lanes A and B are merged)

**Files:**
- Modify: `plugins/p/tests/test_eval_workflow_readonly.py`, `test_eval_workflow_cli.py`, `test_eval_workflow_followup.py`, `test_eval_workflow_integration.py`, `test_eval_workflow_pilot_integrity.py`, `test_eval_workflow_selectors.py`, `test_eval_workflow_verification.py`, `test_eval_workflow_fragments.py`, `test_investigation_workflow.py`, `test_investigation_workflow_recovery.py`, and any other test module the full run still shows failing.
- Product code only if a remaining failure is product code that cannot run on Windows (spec rule 3.7).

- [ ] **Step 1: Baseline.** Full run, output to a file outside the repository. Record counts of failures, errors, skips, and the list of failing tests.
- [ ] **Step 2: Store name.** `test_eval_workflow_readonly.py`: the store directory is `'store ?# space'` on POSIX and `'store # space'` when `os.name == 'nt'`.
- [ ] **Step 3: Cleanup order.** In every test that registers `<store>.close` with `addCleanup` (grep `addCleanup\([a-z_.]*close\)` in `test_eval_workflow_*.py` and `test_investigation_*.py`): the close must run before the temporary directory is removed. Where the directory comes from `setUp` via `addCleanup(self.temp.cleanup)`, the close is registered after it (cleanups run last-in first-out). Where the test uses `with tempfile.TemporaryDirectory()`, close the store inside the block (`try`/`finally` or `contextlib.closing`). Do not use `ignore_cleanup_errors`.
- [ ] **Step 4: Mode assertion.** `test_eval_workflow_cli.py`, the `assertEqual(output.stat().st_mode & 0o777, 0o600)` line: wrap only that assertion in `if os.name != 'nt':`.
- [ ] **Step 5: Directory-swap hook.** `test_eval_workflow_cli.py` `test_header_capture_rejects_directory_swap_without_retaining_outside_bytes`: `racing_open` also performs the swap on the checked open's call, which is a single `os.open` of the full path of the file under `nested` with no `dir_fd`. Condition: not yet swapped, and either the existing POSIX condition or (`kwargs.get('dir_fd') is None` and the path is inside `nested`). The assertions do not change.
- [ ] **Step 6: Rename over an open file.** `test_eval_workflow_fragments.py` append/replace test: on Windows the subtests that rename over or delete a file another handle holds open are skipped with reason `'Windows refuses to rename over or delete a file that is open'`. Skip the narrowest unit (the subtest or mode) that needs it.
- [ ] **Step 7: Full run again.** For each remaining failure, find its cause and fix it under spec rules 3.6 and 3.7. Repeat until the full run exits 0.
- [ ] **Step 8: Prove it.** Full run three times in a row: exit 0 each time, zero failures, zero errors. Record the skip count and the reason of every skip added by this plan (before the change the Windows run skipped 41). Also run `sh plugins/p/bin/p-validate` (3 passed, 0 failed) and `git diff --check origin/main HEAD` (no output).
- [ ] **Step 9: Commit** per kind of change (store name, cleanup order, the three single-test changes, residuals).

### Task 6: CI runs the full suite on Windows

**Files:**
- Modify: `.github/workflows/validate.yml` (job `windows-smoke`)
- Test: `plugins/p/tests/test_ci_contract.py`

- [ ] **Step 1: Write the failing test** in `test_ci_contract.py`, following how that module already reads the workflow: the `windows-smoke` job has a step whose `run` contains `unittest discover -s plugins/p/tests -t plugins/p/tests`.
- [ ] **Step 2: Run** `test_ci_contract`. Expected: the new test fails.
- [ ] **Step 3: Add the step** at the end of `windows-smoke`:

```yaml
      - name: Full unit tests
        shell: bash
        run: sh plugins/p/bin/python-launcher -B -m unittest discover -s plugins/p/tests -t plugins/p/tests
```

Raise the job's `timeout-minutes` from 15 to 25 (the full run takes about 4 minutes locally on top of the existing steps). Keep the existing subset step.
- [ ] **Step 4: Run** `test_ci_contract`. Expected: pass.
- [ ] **Step 5: Commit** (`ci: the Windows job runs the full test suite`).
- [ ] **Step 6: After the branch is pushed as a pull request,** the `windows smoke` job must pass including the new step. Python there is 3.14; a failure that appears only on 3.14 is fixed under the same rules as Task 5 Step 7.

## Done

The spec's "Done when" section, items 1 to 5, each checked by running the command it names.
