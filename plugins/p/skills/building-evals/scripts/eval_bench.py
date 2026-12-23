#!/usr/bin/env python3
"""Deterministic git-history miner, sanity gate, power planner, and statistical A/B scorer.

Stdlib-only Python 3. Follows the polstools exit-code convention:
  0 = ran clean and all gates passed / verdict supported
  1 = ran clean and flagged a gate failure, ceiling saturation, or inconclusive/underpowered verdict
  2 = invalid input or unable to run
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from fractions import Fraction
import itertools
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import stat
from statistics import NormalDist, median
import subprocess
import sys
import tempfile
import time

FIX_RE = re.compile(r"^fix(?:\([^)]*\))?!?:", re.I)
FEAT_RE = re.compile(r"^feat(?:\([^)]*\))?!?:", re.I)
RELEASE_RE = re.compile(r"^chore\(release\):", re.I)
REVERT_RE = re.compile(r"^revert(?:\b|\()", re.I)
STYLE_NOISE_RE = re.compile(r"^(?:style|docs|chore|ci|build|perf|refactor)(?:\([^)]*\))?!?:", re.I)
COSMETIC_NOISE_RE = re.compile(
    r"\b(?:fix\s+typos?|typos?\s+in|reformat|auto-?format|code\s+formatting|formatting\s+only|whitespace\s+only|lint\s+fix)\b",
    re.I,
)
BROAD_FIX_RE = re.compile(
    r"\b(?:fix(?:es|ed|ing)?|bug|bugfix|hotfix|crash|regression|panic|segfault|race\s+condition|deadlock|memory\s+leak|null\s+pointer|off[- ]by[- ]one|prevent\s+crash|resolve[ds]?\s+(?:bug|crash|issue|error)|repair(?:s|ed|ing)?)\b",
    re.I,
)
TRAILER_LINE_RE = re.compile(r"^\s*(?:Fixes|Introduced-by)\s*:\s*(\S+)", re.I | re.M)
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CODE_EXTS = frozenset({".py", ".sh", ".ps1", ".js", ".ts", ".tsx", ".go", ".rs", ".json"})

DEFAULT_MIN_REPLICATES = 6
DEFAULT_CEILING_MAX_WEAK_RECALL = 0.85
DEFAULT_MIN_COST_REDUCTION = 0.15
DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN = 0.0
MAX_GUARDRAIL_NON_INFERIORITY_MARGIN = 0.20
DEFAULT_VERIFY_LIMIT = 10
DEFAULT_VERIFY_TIMEOUT = 60
DEFAULT_E_LAMBDAS = (0.05, 0.15, 0.30, 0.50, 0.75)
SEVERITY_WEIGHTS = {"critical": 3.0, "important": 2.0, "suggestion": 1.0}
RELIABILITY_KS = (1, 2, 3, 4, 6)
_LINE_BOUNDARIES = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
DISALLOWED_MODEL_NAMES = frozenset({
    "auto",
    "default",
    "inherit",
    "inherited",
    "parent",
    "same",
    "none",
    "null",
    "unknown",
    "n/a",
    "na",
    "tbd",
    "claude",
    "claude-code",
    "codex",
    "antigravity",
    "agy",
    "openai",
    "anthropic",
    "google",
})
DISALLOWED_PROVIDER_NAMES = frozenset({
    "auto",
    "default",
    "inherit",
    "inherited",
    "parent",
    "same",
    "none",
    "null",
    "unknown",
    "n/a",
    "na",
    "tbd",
})
VALID_COMPARISON_TYPES = frozenset({"skill_or_prompt", "model_or_config"})
_MODEL_SPEC_KEYS = frozenset({"provider", "model_id", "reasoning_effort", "role", "count"})


def compute_pass_pow_k(hits: int, trials: int, k: int) -> float | None:
    """Exact unbiased estimator for pass^k (all k sampled trials succeed)."""
    _require_nonneg_int(hits, "hits")
    _require_nonneg_int(trials, "trials")
    _require_nonneg_int(k, "k")
    if trials < 1 or hits > trials:
        raise ValueError("hits/trials must satisfy trials >= 1 and 0 <= hits <= trials")
    if k < 1:
        raise ValueError("k must be >= 1")
    if k > trials:
        return None
    return math.comb(hits, k) / math.comb(trials, k)


def compute_pass_at_k(hits: int, trials: int, k: int) -> float | None:
    """Exact unbiased Chen et al. estimator for pass@k (at least one of k sampled trials succeeds)."""
    _require_nonneg_int(hits, "hits")
    _require_nonneg_int(trials, "trials")
    _require_nonneg_int(k, "k")
    if trials < 1 or hits > trials:
        raise ValueError("hits/trials must satisfy trials >= 1 and 0 <= hits <= trials")
    if k < 1:
        raise ValueError("k must be >= 1")
    if k > trials:
        return None
    return 1.0 - (math.comb(trials - hits, k) / math.comb(trials, k))


def _git(*args: str, cwd: Path) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_bytes(*args: str, cwd: Path) -> bytes:
    return subprocess.check_output(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
    )


def _git_rev_commit(repo_root: Path, rev: str) -> str | None:
    if not isinstance(rev, str) or not rev.strip() or rev.startswith("-"):
        return None
    proc = subprocess.run(
        ["git", "-c", "core.quotePath=false", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if FULL_SHA_RE.match(sha) else None


def _git_is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _is_safe_rel_path(path: str) -> bool:
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return False
    norm = path.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        return False
    parts = [p for p in norm.split("/") if p]
    return bool(parts) and not any(p in (".", "..") for p in parts)


def _is_fix_subject(subj: str, match_mode: str) -> bool:
    if (
        RELEASE_RE.match(subj)
        or REVERT_RE.match(subj)
        or FEAT_RE.match(subj)
        or STYLE_NOISE_RE.match(subj)
        or COSMETIC_NOISE_RE.search(subj)
        or subj.lstrip().lower().startswith("merge ")
    ):
        return False
    if match_mode == "conventional":
        return bool(FIX_RE.match(subj))
    return bool(FIX_RE.match(subj) or BROAD_FIX_RE.search(subj))


def _resolve_ignore_revs_file(repo_root: Path, warnings: list[str]) -> Path | None:
    ignore_path = repo_root / ".git-blame-ignore-revs"
    if not ignore_path.is_file():
        return None
    entries: list[str] = []
    for raw_line in ignore_path.read_text(encoding="utf-8", errors="replace").splitlines():
        cleaned = raw_line.split("#", 1)[0].strip()
        if cleaned:
            entries.append(cleaned)
    if not entries:
        return None
    for idx, entry in enumerate(entries, 1):
        if not FULL_SHA_RE.match(entry):
            warnings.append(
                f".git-blame-ignore-revs entry {idx} ({entry[:20]}) is not a valid 40-char commit SHA; "
                "falling back to git blame without --ignore-revs-file."
            )
            return None
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{entry}^{{commit}}"],
            cwd=repo_root,
            capture_output=True,
        )
        if proc.returncode != 0:
            warnings.append(
                f".git-blame-ignore-revs commit {entry[:12]} is missing from local history (e.g. shallow clone); "
                "falling back to git blame without --ignore-revs-file."
            )
            return None
    return ignore_path


def _resolve_pure_addition_range(
    repo_root: Path,
    parent: str,
    full: str,
    old_path: str,
    old_start: int,
    *,
    new_path: str | None = None,
) -> tuple[int, int] | None:
    """Resolve an enclosing function/class range for pure-addition hunks via Python AST or git diff -W."""
    try:
        raw_bytes = _git_bytes("show", f"{parent}:{old_path}", cwd=repo_root)
    except subprocess.CalledProcessError:
        return None
    if not raw_bytes:
        return None
    old_source = raw_bytes.decode("utf-8", errors="replace")
    line_count = len(old_source.splitlines())
    if line_count == 0:
        return None
    anchor = min(max(1, old_start), line_count)

    if Path(old_path).suffix.lower() == ".py":
        try:
            tree = ast.parse(old_source)
            best_span: tuple[int, int] | None = None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    lineno = getattr(node, "lineno", None)
                    end_lineno = getattr(node, "end_lineno", None)
                    if lineno is not None and end_lineno is not None and lineno <= anchor <= end_lineno:
                        if best_span is None or (end_lineno - lineno) < (best_span[1] - best_span[0]):
                            best_span = (lineno, min(end_lineno, line_count))
            if best_span is not None:
                return best_span
        except (SyntaxError, ValueError):
            pass

    diff_paths = [old_path]
    if new_path and new_path != old_path:
        diff_paths.append(new_path)
    try:
        w_diff = _git(
            "diff", "-W", "-M", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
            parent, full, "--", *diff_paths, cwd=repo_root,
        )
    except subprocess.CalledProcessError:
        return (anchor, anchor)
    cur_old: str | None = None
    in_header = False
    for wline in w_diff.splitlines():
        if wline.startswith("diff --git "):
            cur_old = None
            in_header = True
            continue
        if in_header:
            if wline.startswith("--- "):
                cur_old = _parse_diff_path(wline[4:], "a/")
                continue
            if wline.startswith("+++ "):
                in_header = False
                continue
        if wline.startswith("@@ "):
            in_header = False
            if cur_old != old_path:
                continue
        else:
            continue
        wm = HUNK_RE.match(wline)
        if wm:
            w_start = int(wm.group(1))
            w_count = int(wm.group(2)) if wm.group(2) is not None else 1
            if w_start >= 1 and w_count >= 1:
                w_end = min(w_start + w_count - 1, line_count)
                if w_start <= anchor <= w_end:
                    return (w_start, w_end)
    return (anchor, anchor)


def _merge_line_ranges(ranges: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    by_path: dict[str, list[tuple[int, int]]] = {}
    for fp, start, end in ranges:
        lo, hi = (start, end) if start <= end else (end, start)
        by_path.setdefault(fp, []).append((lo, hi))
    merged: list[tuple[str, int, int]] = []
    for fp in sorted(by_path):
        intervals = sorted(by_path[fp])
        cur_s, cur_e = intervals[0]
        for s, e in intervals[1:]:
            if s <= cur_e + 1:
                if e > cur_e:
                    cur_e = e
            else:
                merged.append((fp, cur_s, cur_e))
                cur_s, cur_e = s, e
        merged.append((fp, cur_s, cur_e))
    return merged


def _extract_verified_trailer_intro(repo_root: Path, body: str, fix_full: str, parent_full: str) -> str | None:
    for m in TRAILER_LINE_RE.finditer(body):
        tok = m.group(1).rstrip(".,;)")
        if not tok or tok.startswith("-") or tok.startswith("#") or not HEX_SHA_RE.match(tok):
            continue
        cand_full = _git_rev_commit(repo_root, tok)
        if cand_full is not None and cand_full != fix_full and _git_is_ancestor(repo_root, cand_full, parent_full):
            return cand_full
    return None


def _split_command_argv(cmd: str) -> list[str]:
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValueError("verify_test_cmd must be a non-empty command string")
    if os.name == "nt":
        # CommandLineToArgvW-compatible parser: preserves Windows backslashes while supporting mid-token and escaped quotes.
        argv: list[str] = []
        i = 0
        n = len(cmd)
        while i < n:
            while i < n and cmd[i] in " \t\r\n":
                i += 1
            if i >= n:
                break
            buf: list[str] = []
            in_quotes = False
            while i < n:
                ch = cmd[i]
                if not in_quotes and ch in " \t\r\n":
                    break
                if ch == "\\":
                    bs = 0
                    while i < n and cmd[i] == "\\":
                        bs += 1
                        i += 1
                    if i < n and cmd[i] == '"':
                        buf.append("\\" * (bs // 2))
                        if bs % 2 == 1:
                            buf.append('"')
                            i += 1
                        elif in_quotes and i + 1 < n and cmd[i + 1] == '"':
                            buf.append('"')
                            i += 2
                        else:
                            in_quotes = not in_quotes
                            i += 1
                    else:
                        buf.append("\\" * bs)
                elif ch == '"':
                    if in_quotes and i + 1 < n and cmd[i + 1] == '"':
                        buf.append('"')
                        i += 2
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    buf.append(ch)
                    i += 1
            if in_quotes:
                raise ValueError("unterminated quote in verify_test_cmd")
            argv.append("".join(buf))
    else:
        argv = shlex.split(cmd, posix=True)
    if not argv or not argv[0]:
        raise ValueError("verify_test_cmd must specify an executable")
    return argv


def _resolve_command_argv(argv: list[str], *, repo_root: Path | None = None) -> list[str]:
    if not argv or not argv[0]:
        raise ValueError("verify_test_cmd must specify an executable")
    exe = argv[0]
    has_sep = ("/" in exe) or ("\\" in exe)
    resolved: str | None = None
    if not has_sep or os.path.isabs(exe):
        resolved = shutil.which(exe)
        if resolved is None and os.name == "nt" and not has_sep and exe.lower() in ("sh", "sh.exe"):
            git_exe = shutil.which("git")
            candidates: list[Path] = []
            if git_exe:
                git_root = Path(git_exe).resolve().parent.parent
                candidates.extend([git_root / "bin" / "sh.exe", git_root / "usr" / "bin" / "sh.exe"])
            candidates.append(Path("C:/Program Files/Git/bin/sh.exe"))
            for cand in candidates:
                if cand.is_file():
                    resolved = str(cand)
                    break
        if resolved is None and os.path.isfile(exe):
            resolved = exe
    else:
        cwd_abs = os.path.abspath(str(Path.cwd()))
        bases: list[Path] = []
        if repo_root is not None:
            bases.append(Path(os.path.abspath(str(repo_root))))
        cwd_path = Path(cwd_abs)
        if not bases or os.path.abspath(str(bases[0])) != cwd_abs:
            bases.append(cwd_path)
        for base in bases:
            cand = os.path.abspath(os.path.join(str(base), exe))
            found = shutil.which(cand)
            if found is None and os.path.isfile(cand):
                found = cand
            if found is not None:
                resolved = found
                break
    if resolved is not None:
        # Use os.path.abspath (not Path.resolve) so virtualenv symlinks retain pyvenv.cfg.
        return [os.path.abspath(resolved), *argv[1:]]
    raise ValueError(f"verify_test_cmd executable not found: {exe}")


def _argv_for_worktree(resolved_argv: list[str], raw_exe: str | None, wt_dir: Path) -> list[str]:
    if not raw_exe or os.path.isabs(raw_exe) or ("/" not in raw_exe and "\\" not in raw_exe):
        return resolved_argv
    norm = raw_exe.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if _is_safe_rel_path(norm):
        wt_cand = os.path.abspath(os.path.join(str(wt_dir), norm))
        found = shutil.which(wt_cand)
        if found is None and os.path.isfile(wt_cand):
            found = wt_cand
        if found is not None:
            return [os.path.abspath(found), *resolved_argv[1:]]
    return resolved_argv


def _fix_test_file_changes(repo_root: Path, parent: str, full: str) -> list[tuple[str, str | None, str | None]]:
    raw = _git_bytes("diff-tree", "--no-commit-id", "-r", "-M", "--name-status", "-z", parent, full, cwd=repo_root)
    tokens = [t.decode("utf-8", errors="replace") for t in raw.split(b"\x00") if t]
    changes: list[tuple[str, str | None, str | None]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                break
            old_p, new_p = tokens[idx], tokens[idx + 1]
            idx += 2
            if _is_test_file(old_p) or _is_test_file(new_p):
                changes.append((status, old_p, new_p))
        else:
            if idx >= len(tokens):
                break
            p = tokens[idx]
            idx += 1
            if _is_test_file(p):
                if status == "D":
                    changes.append((status, p, None))
                else:
                    changes.append((status, None, p))
    return changes


def _chmod_and_retry(func, path: str) -> None:
    try:
        mode = stat.S_IRWXU if os.path.isdir(path) else (stat.S_IWRITE | stat.S_IREAD)
        os.chmod(path, mode)
    except OSError:
        pass
    func(path)


def _cleanup_worktree(repo_root: Path, tmp_parent: Path, wt_dir: Path) -> None:
    removed = False
    for attempt in range(3):
        proc = subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_dir)],
            cwd=repo_root,
            capture_output=True,
        )
        if proc.returncode == 0:
            removed = True
            break
        if not wt_dir.exists():
            break
        if attempt < 2:
            time.sleep(0.15)
    for attempt in range(3):
        if not tmp_parent.exists():
            break
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(tmp_parent, onexc=lambda f, p, _e: _chmod_and_retry(f, p))
            else:
                shutil.rmtree(tmp_parent, onerror=lambda f, p, _e: _chmod_and_retry(f, p))
            break
        except OSError:
            if attempt < 2:
                time.sleep(0.15)
    if not removed:
        subprocess.run(["git", "worktree", "prune"], cwd=repo_root, capture_output=True)


def _ls_tree_modes(repo_root: Path, rev: str, paths: list[str]) -> dict[str, str]:
    modes: dict[str, str] = {}
    if not paths:
        return modes
    ls_raw = _git_bytes("ls-tree", "-z", rev, "--", *paths, cwd=repo_root)
    for rec in ls_raw.split(b"\x00"):
        if not rec:
            continue
        meta_b, _, path_b = rec.partition(b"\t")
        mode_str = meta_b.split(b" ", 1)[0].decode("ascii", errors="ignore")
        modes[path_b.decode("utf-8", errors="replace")] = mode_str
    return modes


def _safe_worktree_leaf(wt_dir: Path, wt_resolved: Path, rel_path: str) -> Path:
    if not _is_safe_rel_path(rel_path):
        raise ValueError(f"unsafe relative test path in git diff: {rel_path}")
    leaf = wt_dir / rel_path
    if not leaf.parent.resolve().is_relative_to(wt_resolved):
        raise ValueError(f"test path escapes worktree: {rel_path}")
    return leaf


def _verify_pair_with_worktree(
    repo_root: Path,
    parent_full: str,
    fix_full: str,
    resolved_argv: list[str],
    *,
    timeout: int,
    raw_exe: str | None = None,
) -> dict:
    """Test fail-to-pass in an isolated worktree by overlaying <fix> test changes onto <fix>~1."""
    tmp_parent = Path(tempfile.mkdtemp(prefix="eval-bench-wt-"))
    wt_dir = tmp_parent / "wt"
    overlaid: list[str] = []
    try:
        _git("worktree", "add", "--detach", "--quiet", str(wt_dir), parent_full, cwd=repo_root)
        wt_resolved = wt_dir.resolve()
        test_changes = _fix_test_file_changes(repo_root, parent_full, fix_full)

        # Pass 1: unlink deleted and renamed-away paths before writing any overlaid files (swap-safe, symlink-safe).
        to_unlink: list[str] = []
        seen_unlink: set[str] = set()
        for status, old_p, new_p in test_changes:
            if old_p is None:
                continue
            if (
                (status == "D" or (status.startswith("R") and old_p != new_p))
                and _is_test_file(old_p)
                and old_p not in seen_unlink
            ):
                seen_unlink.add(old_p)
                to_unlink.append(old_p)
        parent_modes = _ls_tree_modes(repo_root, parent_full, to_unlink)
        for old_p in to_unlink:
            if parent_modes.get(old_p) == "160000":
                continue
            old_target = _safe_worktree_leaf(wt_dir, wt_resolved, old_p)
            if old_target.is_symlink() or (old_target.exists() and not old_target.is_dir()):
                old_target.unlink()

        # Pass 2: write added/modified/renamed test blobs and preserve 100755 executable bits & 120000 symlinks.
        to_write: list[str] = []
        seen_write: set[str] = set()
        for _, _, new_p in test_changes:
            if new_p is not None and _is_test_file(new_p) and new_p not in seen_write:
                if not _is_safe_rel_path(new_p):
                    raise ValueError(f"unsafe relative test path in git diff: {new_p}")
                seen_write.add(new_p)
                to_write.append(new_p)

        fix_modes = _ls_tree_modes(repo_root, fix_full, to_write)
        for new_p in to_write:
            mode_str = fix_modes.get(new_p, "")
            if mode_str == "160000":
                continue
            is_exec = mode_str == "100755"
            is_symlink = mode_str == "120000"
            new_target = _safe_worktree_leaf(wt_dir, wt_resolved, new_p)
            new_target.parent.mkdir(parents=True, exist_ok=True)
            if new_target.is_symlink() or (is_symlink and new_target.is_file()):
                new_target.unlink()
            content = _git_bytes("show", f"{fix_full}:{new_p}", cwd=repo_root)
            if is_symlink:
                try:
                    os.symlink(content.decode("utf-8", errors="surrogateescape"), new_target)
                except (OSError, NotImplementedError):
                    new_target.write_bytes(content)
            else:
                new_target.write_bytes(content)
                if is_exec:
                    try:
                        os.chmod(new_target, new_target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    except OSError:
                        pass
            overlaid.append(new_p)

        pre_argv = _argv_for_worktree(resolved_argv, raw_exe, wt_dir)
        pre_timeout = False
        try:
            pre_proc = subprocess.run(
                pre_argv,
                cwd=wt_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            pre_rc: int | None = pre_proc.returncode
        except subprocess.TimeoutExpired:
            pre_timeout = True
            pre_rc = None

        _git("reset", "--hard", "--quiet", cwd=wt_dir)
        _git("clean", "-fdxq", cwd=wt_dir)
        _git("checkout", "--detach", "--force", "--quiet", fix_full, cwd=wt_dir)

        post_argv = _argv_for_worktree(resolved_argv, raw_exe, wt_dir)
        post_timeout = False
        try:
            post_proc = subprocess.run(
                post_argv,
                cwd=wt_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            post_rc: int | None = post_proc.returncode
        except subprocess.TimeoutExpired:
            post_timeout = True
            post_rc = None

        if pre_timeout or post_timeout:
            status_lbl = "timeout"
        elif pre_rc != 0 and post_rc == 0:
            status_lbl = "fail_to_pass"
        elif pre_rc == 0 and post_rc == 0:
            status_lbl = "pass_on_both"
        else:
            status_lbl = "fail_on_fix"

        return {
            "status": status_lbl,
            "verified_fail_to_pass": status_lbl == "fail_to_pass",
            "pre_fix_exit": pre_rc,
            "post_fix_exit": post_rc,
            "overlaid_test_files": sorted(set(overlaid)),
        }
    finally:
        _cleanup_worktree(repo_root, tmp_parent, wt_dir)


def _is_test_file(path: str) -> bool:
    norm = path.replace("\\", "/")
    name = Path(norm).name
    stem = Path(norm).stem
    lower = name.lower()
    return (
        "/tests/" in f"/{norm}"
        or "/__tests__/" in f"/{norm}"
        or lower.startswith("test_")
        or stem.lower().endswith("_test")
        or ".test." in lower
        or ".spec." in lower
    )


def _is_code_file(path: str) -> bool:
    norm = path.replace("\\", "/")
    p = Path(norm)
    if _is_test_file(norm) or norm.startswith("docs/") or norm == "CHANGELOG.md":
        return False
    return p.suffix in CODE_EXTS or (p.parent.name == "bin" and p.suffix == "")


def _unquote_git_c_path(raw: str) -> str:
    """Decode a Git C-quoted header path into UTF-8 text."""
    inner = raw[1:-1]
    escapes = {
        "a": 0x07,
        "b": 0x08,
        "t": 0x09,
        "n": 0x0A,
        "v": 0x0B,
        "f": 0x0C,
        "r": 0x0D,
        '"': 0x22,
        "\\": 0x5C,
    }
    buf = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in escapes:
                buf.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < n and all("0" <= c <= "7" for c in inner[i + 1 : i + 4]):
                buf.append(int(inner[i + 1 : i + 4], 8))
                i += 4
                continue
            buf.extend(nxt.encode("utf-8"))
            i += 2
            continue
        buf.extend(ch.encode("utf-8"))
        i += 1
    return buf.decode("utf-8", errors="replace")


def _parse_diff_path(raw: str, prefix: str) -> str | None:
    cleaned = raw.rstrip("\r\n")
    if cleaned.endswith("\t"):
        cleaned = cleaned[:-1]
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = _unquote_git_c_path(cleaned)
    if cleaned == "/dev/null":
        return None
    if cleaned.startswith(prefix):
        return cleaned[len(prefix):]
    return cleaned


def mine_history(
    repo: Path,
    *,
    ref: str = "HEAD",
    limit: int = 120,
    match_mode: str = "conventional",
    verify_test_cmd: str | None = None,
    verify_limit: int = DEFAULT_VERIFY_LIMIT,
    verify_timeout: int = DEFAULT_VERIFY_TIMEOUT,
) -> dict:
    """Mine real (intro_commit -> later_fix_commit) pairs and untouched feat candidates with SZZ hardening."""
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if match_mode not in ("conventional", "broad"):
        raise ValueError("match_mode must be 'conventional' or 'broad'")
    if type(verify_limit) is not int or verify_limit < 1:
        raise ValueError("verify_limit must be a positive integer")
    if type(verify_timeout) is not int or verify_timeout < 1:
        raise ValueError("verify_timeout must be a positive integer")
    raw_verify_argv: list[str] | None = None
    raw_verify_exe: str | None = None
    if verify_test_cmd is not None:
        raw_verify_argv = _split_command_argv(verify_test_cmd)
        raw_verify_exe = raw_verify_argv[0]
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
        raise ValueError("ref must be a non-empty git revision not starting with '-'")
    if not repo.exists():
        raise ValueError(f"not a git repository: {repo}")
    try:
        top = _git("rev-parse", "--show-toplevel", cwd=repo).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"not a git repository: {repo}") from exc
    if not top:
        raise ValueError(f"not a git repository: {repo}")
    repo_root = Path(top)
    resolved_verify_argv: list[str] | None = (
        _resolve_command_argv(raw_verify_argv, repo_root=repo_root) if raw_verify_argv is not None else None
    )

    raw = _git(
        "log", "--no-merges", "-n", str(limit),
        "--format=%h%x1f%H%x1f%s%x1f%B%x1e", ref, cwd=repo_root,
    )
    commits: list[tuple[str, str, str, str]] = []
    subjects: dict[str, str] = {}
    shorts: dict[str, str] = {}
    for rec in raw.split("\x1e"):
        rec = rec.lstrip("\r\n")
        if "\x1f" not in rec:
            continue
        parts = rec.split("\x1f", 3)
        if len(parts) < 4:
            continue
        short, full, subj, body = parts
        body = body.rstrip("\r\n")
        if RELEASE_RE.match(subj):
            continue
        commits.append((short, full, subj, body))
        subjects[full] = subj
        shorts[full] = short

    warnings: list[str] = []
    ignore_revs_file = _resolve_ignore_revs_file(repo_root, warnings)
    shallow_ignore_warned = False
    use_no_ignore_flag = True
    abbrev_len = max((len(s) for s, _, _, _ in commits), default=7)

    pairs = []
    fixed_intros: set[str] = set()
    verified_attempted = 0
    for short, full, subj, body in commits:
        if not _is_fix_subject(subj, match_mode):
            continue
        parent_full = _git_rev_commit(repo_root, f"{full}~1")
        if parent_full is None:
            continue
        diff = _git(
            "show", "-M", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
            "--unified=0", "--format=", full, cwd=repo_root,
        )
        in_header = False
        in_hunk = False
        old_path: str | None = None
        new_path: str | None = None
        code_files: set[str] = set()
        test_files: set[str] = set()
        all_files: set[str] = set()
        ranges: list[tuple[str, int, int]] = []
        diff_lines = 0
        for line in diff.splitlines():
            if line.startswith("diff --git "):
                in_header = True
                in_hunk = False
                old_path = None
                new_path = None
                continue
            if in_header:
                if line.startswith("--- "):
                    old_path = _parse_diff_path(line[4:], "a/")
                    continue
                if line.startswith("+++ "):
                    new_path = _parse_diff_path(line[4:], "b/")
                    target_path = new_path or old_path
                    if target_path:
                        all_files.add(target_path)
                        if _is_code_file(target_path):
                            code_files.add(target_path)
                        elif _is_test_file(target_path):
                            test_files.add(target_path)
                    in_header = False
                    continue
            if line.startswith("@@ "):
                in_header = False
                in_hunk = True
                if old_path and _is_code_file(old_path):
                    match = HUNK_RE.match(line)
                    if match:
                        old_start = int(match.group(1))
                        old_count = int(match.group(2)) if match.group(2) is not None else 1
                        if old_count > 0:
                            ranges.append((old_path, old_start, old_start + old_count - 1))
                        else:
                            resolved_range = _resolve_pure_addition_range(
                                repo_root, parent_full, full, old_path, old_start, new_path=new_path
                            )
                            if resolved_range is not None:
                                ranges.append((old_path, resolved_range[0], resolved_range[1]))
            elif in_hunk and (line.startswith("+") or line.startswith("-")):
                diff_lines += 1

        trailer_intro = _extract_verified_trailer_intro(repo_root, body, full, parent_full)
        merged_ranges = _merge_line_ranges(ranges) if ranges else []
        if not code_files or (not merged_ranges and trailer_intro is None):
            continue

        blamed: Counter[str] = Counter()
        zero_sha = "0" * 40
        for filepath, start, end in merged_ranges:
            blame_cmd = ["blame", "-w", "-M", "-C", "--porcelain"]
            if use_no_ignore_flag:
                blame_cmd.append("--no-ignore-revs-file")
            if ignore_revs_file is not None:
                blame_cmd.extend(["--ignore-revs-file", str(ignore_revs_file)])
            blame_cmd.extend(["-L", f"{start},{end}", parent_full, "--", filepath])
            try:
                out = _git(*blame_cmd, cwd=repo_root)
            except subprocess.CalledProcessError as exc:
                if ignore_revs_file is not None and exc.returncode == 128:
                    retry_cmd = ["blame", "-w", "-M", "-C", "--porcelain"]
                    if use_no_ignore_flag:
                        retry_cmd.append("--no-ignore-revs-file")
                    retry_cmd.extend(["-L", f"{start},{end}", parent_full, "--", filepath])
                    try:
                        out = _git(*retry_cmd, cwd=repo_root)
                    except subprocess.CalledProcessError:
                        continue
                    ignore_revs_file = None
                    if not shallow_ignore_warned:
                        warnings.append(
                            "git blame --ignore-revs-file exited 128 (likely missing ignored revision in shallow history); "
                            "retrying blame without --ignore-revs-file."
                        )
                        shallow_ignore_warned = True
                elif use_no_ignore_flag and exc.returncode == 129:
                    try:
                        out = _git(
                            "blame", "-w", "-M", "-C", "--porcelain",
                            "-L", f"{start},{end}", parent_full, "--", filepath, cwd=repo_root,
                        )
                    except subprocess.CalledProcessError:
                        continue
                    use_no_ignore_flag = False
                    ignore_revs_file = None
                else:
                    continue
            for bline in out.splitlines():
                if bline.startswith("\t"):
                    continue
                parts = bline.split()
                if (
                    len(parts) >= 3
                    and len(parts[0]) == 40
                    and parts[0] != zero_sha
                    and parts[0] != full
                    and all(c in "0123456789abcdef" for c in parts[0])
                    and parts[1].isdigit()
                    and parts[2].isdigit()
                ):
                    blamed[parts[0]] += 1

        if trailer_intro is not None:
            intro_full = trailer_intro
            attribution_source = "trailer"
            blamed_lines = blamed.get(intro_full, 0)
        elif blamed:
            intro_full, blamed_lines = blamed.most_common(1)[0]
            attribution_source = "blame"
        else:
            continue

        if intro_full == full:
            continue
        fixed_intros.add(intro_full)
        intro_subj = subjects.get(intro_full, "")
        if not intro_subj:
            try:
                intro_subj = _git("show", "-s", "--format=%s", intro_full, cwd=repo_root).strip()
            except subprocess.CalledProcessError:
                intro_subj = ""
        intro_short = shorts.get(intro_full, intro_full[:abbrev_len])
        total_blamed = sum(blamed.values())
        top_blame_share = round(blamed_lines / total_blamed, 4) if total_blamed > 0 else 0.0

        pair_entry = {
            "intro_sha": intro_short,
            "intro_subject": intro_subj,
            "fix_sha": short,
            "fix_subject": subj,
            "attribution_source": attribution_source,
            "blamed_lines": blamed_lines,
            "top_blame_share": top_blame_share,
            "diff_lines": diff_lines,
            "files_touched": len(all_files),
            "code_files": sorted(code_files),
            "test_files": sorted(test_files),
            "has_regression_test": bool(test_files),
        }
        if resolved_verify_argv is not None:
            if verified_attempted < verify_limit:
                verified_attempted += 1
                pair_entry["verification"] = _verify_pair_with_worktree(
                    repo_root,
                    parent_full,
                    full,
                    resolved_verify_argv,
                    timeout=verify_timeout,
                    raw_exe=raw_verify_exe,
                )
            else:
                pair_entry["verification"] = {
                    "status": "skipped_limit",
                    "verified_fail_to_pass": False,
                }
        pairs.append(pair_entry)

    clean_candidates = []
    for short, full, subj, _body in commits:
        if _is_fix_subject(subj, match_mode) or full in fixed_intros or not FEAT_RE.match(subj):
            continue
        files = _git("diff-tree", "--root", "--no-commit-id", "--name-only", "-r", full, cwd=repo_root).splitlines()
        code_f = [f for f in files if _is_code_file(f)]
        test_f = [f for f in files if _is_test_file(f)]
        if code_f and test_f:
            clean_candidates.append({
                "sha": short,
                "subject": subj,
                "code_files": sorted(code_f),
                "test_files": sorted(test_f),
                "audit_warning": "Untouched in git history does not guarantee zero latent bugs; audit before using as a clean negative.",
            })

    return {
        "schema_version": 1,
        "match_mode": match_mode,
        "scanned_commits": len(commits),
        "ignore_revs_file": ignore_revs_file.name if ignore_revs_file is not None else None,
        "warnings": warnings,
        "pairs": pairs,
        "clean_candidates": clean_candidates,
    }


def _score_suite_predictions(cases: list[dict], predictions: dict[str, dict]) -> dict:
    total_true = total_confirmed = total_fp = 0
    clean_total = clean_ok = 0
    for case in cases:
        cid = case["id"].strip()
        pred = predictions[cid]
        oracle_keys = set(case.get("oracle_defects") or ())
        matched = set(pred.get("matched_defects") or ()) & oracle_keys
        fp = int(pred.get("false_positives", 0))
        total_true += len(oracle_keys)
        total_confirmed += len(matched)
        total_fp += fp
        if case["expected_verdict"] == "good":
            clean_total += 1
            if pred.get("verdict") == "good" and fp == 0:
                clean_ok += 1
    precision = total_confirmed / (total_confirmed + total_fp) if (total_confirmed + total_fp) else 1.0
    recall = total_confirmed / total_true if total_true else 1.0
    clean_spec = clean_ok / clean_total if clean_total else 1.0
    return {
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "clean_specificity": round(clean_spec, 4),
    }


def _require_unit_closed_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0.0 <= value <= 1.0)
    ):
        raise ValueError(f"{label} must be between 0.0 and 1.0")
    return float(value)


def _parse_suite_case_counts(case: dict, cid: str, prefix: str) -> tuple[int | None, int | None]:
    hk = f"{prefix}_hits"
    tk = f"{prefix}_trials"
    has_h = hk in case and case[hk] is not None
    has_t = tk in case and case[tk] is not None
    if has_h != has_t:
        raise ValueError(f"case {cid} must provide both {hk} and {tk} together")
    if not has_h:
        return None, None
    h = _require_nonneg_int(case[hk], f"case {cid} {hk}")
    n = _require_nonneg_int(case[tk], f"case {cid} {tk}")
    if n == 0 or h > n:
        raise ValueError(f"case {cid} has invalid {prefix} hits/trials ({h}/{n})")
    return h, n


def run_sanity_gate(
    suite: dict,
    *,
    min_clean: int = 2,
    min_heldout: int = 2,
    weak_recall: float | None = None,
    max_weak_recall: float = DEFAULT_CEILING_MAX_WEAK_RECALL,
    pilot_results: dict | None = None,
) -> dict:
    """Validate suite balance, splits, dummy discrimination, ceiling saturation, and item difficulty."""
    if not isinstance(suite, dict):
        raise ValueError("suite must be a JSON object")
    _require_nonneg_int(min_clean, "min_clean")
    _require_nonneg_int(min_heldout, "min_heldout")
    if (
        isinstance(max_weak_recall, bool)
        or not isinstance(max_weak_recall, (int, float))
        or not math.isfinite(max_weak_recall)
        or not (0.0 < max_weak_recall <= 1.0)
    ):
        raise ValueError("max_weak_recall must be in (0.0, 1.0]")
    max_weak_recall = float(max_weak_recall)

    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("suite.cases must be a non-empty list")

    pilot_case_stats: dict[str, dict] = {}
    has_item_signal = False
    if pilot_results is not None:
        score_ab(pilot_results, min_replicates=1)
        has_item_signal = True
        for row in pilot_results["defects"]:
            pcid = row["case"].strip()
            slot = pilot_case_stats.setdefault(
                pcid,
                {"ah": 0, "an": 0, "bh": 0, "bn": 0, "max_an": 0, "max_bn": 0, "ctx_values": []},
            )
            slot["ah"] += int(row["arm_a_hits"])
            slot["an"] += int(row["arm_a_trials"])
            slot["bh"] += int(row["arm_b_hits"])
            slot["bn"] += int(row["arm_b_trials"])
            slot["max_an"] = max(slot["max_an"], int(row["arm_a_trials"]))
            slot["max_bn"] = max(slot["max_bn"], int(row["arm_b_trials"]))
            if "context_sufficient" in row and row["context_sufficient"] is not None:
                slot["ctx_values"].append(row["context_sufficient"])

    ids = set()
    pos_count = clean_count = dev_count = heldout_count = heldout_pos_count = 0
    pilot_matched_pos = 0
    explicit_weak_pos_cases = 0
    explicit_weak_h = 0
    explicit_weak_n = 0
    hard_items: list[dict] = []
    impossible_floor_items: list[dict] = []

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ValueError(f"case {idx} must be an object")
        cid_raw = case.get("id")
        if not isinstance(cid_raw, str) or not cid_raw.strip():
            raise ValueError(f"case {idx} has missing or duplicate id")
        cid = cid_raw.strip()
        if cid in ids:
            raise ValueError(f"case {idx} has missing or duplicate id")
        ids.add(cid)
        split = case.get("split")
        if split not in ("dev", "heldout"):
            raise ValueError(f"case {cid} split must be 'dev' or 'heldout'")
        if split == "dev":
            dev_count += 1
        else:
            heldout_count += 1
        verdict = case.get("expected_verdict")
        if verdict not in ("good", "has-issues"):
            raise ValueError(f"case {cid} expected_verdict must be 'good' or 'has-issues'")
        defects = case.get("oracle_defects")
        if not isinstance(defects, list) or not all(isinstance(d, str) and d.strip() for d in defects):
            raise ValueError(f"case {cid} oracle_defects must be a list of non-empty strings")

        case_ctx = case.get("context_sufficient")
        if case_ctx is not None:
            if type(case_ctx) is not bool:
                raise ValueError(f"case {cid} context_sufficient must be a boolean")
            has_item_signal = True
        w_h, w_n = _parse_suite_case_counts(case, cid, "weak")
        s_h, s_n = _parse_suite_case_counts(case, cid, "strong")
        if w_n is not None or s_n is not None:
            has_item_signal = True

        if verdict == "good":
            if defects:
                raise ValueError(f"clean case {cid} cannot declare non-empty oracle_defects")
            clean_count += 1
        else:
            if not defects:
                raise ValueError(f"positive case {cid} must declare at least one oracle defect")
            pos_count += 1
            if split == "heldout":
                heldout_pos_count += 1
            if w_n is not None:
                explicit_weak_pos_cases += 1
                explicit_weak_h += w_h
                explicit_weak_n += w_n

            p_slot = pilot_case_stats.get(cid)
            if p_slot is not None:
                pilot_matched_pos += 1
            eff_ctx = case_ctx
            if eff_ctx is None and p_slot and p_slot["ctx_values"]:
                eff_ctx = False if any(v is False for v in p_slot["ctx_values"]) else True
            eff_wh, eff_wn = (w_h, w_n) if w_n is not None else ((p_slot["ah"], p_slot["an"]) if p_slot else (None, None))
            eff_sh, eff_sn = (s_h, s_n) if s_n is not None else ((p_slot["bh"], p_slot["bn"]) if p_slot else (None, None))
            eff_distinct_wn = w_n if w_n is not None else (p_slot["max_an"] if p_slot else None)
            eff_distinct_sn = s_n if s_n is not None else (p_slot["max_bn"] if p_slot else None)

            if eff_ctx is False:
                impossible_floor_items.append({"id": cid, "split": split, "reason": "context_sufficient=false"})
            elif (
                eff_distinct_wn is not None
                and eff_distinct_sn is not None
                and eff_distinct_wn >= 4
                and eff_distinct_sn >= 4
                and eff_wh == 0
                and eff_sh == 0
            ):
                impossible_floor_items.append({
                    "id": cid,
                    "split": split,
                    "reason": f"zero detections across both weak ({eff_wh}/{eff_wn}) and strong ({eff_sh}/{eff_sn}) arms",
                })
            elif eff_wn is not None and eff_wn > 0 and eff_wh == 0:
                item_entry = {"id": cid, "split": split, "weak": f"{eff_wh}/{eff_wn}"}
                if eff_sn is not None:
                    item_entry["strong"] = f"{eff_sh}/{eff_sn}"
                hard_items.append(item_entry)

    if pilot_results is not None and pilot_matched_pos == 0:
        raise ValueError("pilot_results matched zero positive cases in suite.cases; check case IDs")

    if weak_recall is None and pos_count > 0 and explicit_weak_pos_cases == pos_count and explicit_weak_n > 0:
        weak_recall = round(explicit_weak_h / explicit_weak_n, 4)

    always_good = {
        c["id"].strip(): {"verdict": "good", "matched_defects": [], "false_positives": 0}
        for c in cases
    }
    always_complain = {
        c["id"].strip(): {
            "verdict": "has-issues",
            "matched_defects": list(c["oracle_defects"]),
            "false_positives": max(2, len(c["oracle_defects"]) + 1),
        }
        for c in cases
    }
    gold = {
        c["id"].strip(): {"verdict": c["expected_verdict"], "matched_defects": list(c["oracle_defects"]), "false_positives": 0}
        for c in cases
    }
    s_good = _score_suite_predictions(cases, always_good)
    s_bad = _score_suite_predictions(cases, always_complain)
    s_gold = _score_suite_predictions(cases, gold)

    checks = {
        "has_positives": pos_count > 0,
        "has_min_clean_negatives": clean_count >= min_clean,
        "has_dev_split": dev_count > 0,
        "has_min_heldout_split": heldout_count >= min_heldout,
        "has_heldout_positives": heldout_pos_count > 0,
        "always_good_fails_recall": s_good["recall"] == 0.0,
        "always_complain_fails_clean_specificity": s_bad["clean_specificity"] == 0.0 and s_bad["precision"] < 0.75,
        "gold_reaches_ceiling": s_gold["recall"] == 1.0 and s_gold["precision"] == 1.0 and s_gold["clean_specificity"] == 1.0,
    }
    if weak_recall is not None:
        weak_recall = _require_unit_closed_float(weak_recall, "weak_recall")
        checks["not_ceiling_saturated"] = weak_recall < max_weak_recall
    if has_item_signal:
        checks["no_impossible_floor_items"] = len(impossible_floor_items) == 0

    out = {
        "schema_version": 1,
        "passed": all(checks.values()),
        "checks": checks,
        "counts": {
            "cases": len(cases),
            "positive": pos_count,
            "clean_negative": clean_count,
            "dev": dev_count,
            "heldout": heldout_count,
            "oracle_defects": sum(len(c["oracle_defects"]) for c in cases),
        },
        "baselines": {
            "always_good": s_good,
            "always_complain": s_bad,
            "gold": s_gold,
            **({"weak_recall": weak_recall, "max_weak_recall": max_weak_recall} if weak_recall is not None else {}),
        },
    }
    if has_item_signal:
        out["item_difficulty"] = {
            "hard_items": hard_items,
            "impossible_floor_items": impossible_floor_items,
            "weak_baseline_coverage": {
                "annotated_positive_cases": explicit_weak_pos_cases,
                "total_positive_cases": pos_count,
                "complete": pos_count > 0 and explicit_weak_pos_cases == pos_count,
            },
        }
    return out


def _betacf(a: float, b: float, x: float) -> float:
    """Evaluate continued fraction for incomplete beta via modified Lentz's method."""
    max_iter = 200
    eps = 3e-15
    fpmin = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= eps:
            break
    return h


def _betainc_pair(a: float, b: float, x: float, one_minus_x: float) -> float:
    """Regularized incomplete beta I_x(a, b) with explicit (1 - x) to avoid cancellation."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0 or one_minus_x <= 0.0:
        return 1.0
    if x > (a + 1.0) / (a + b + 2.0):
        return 1.0 - _betainc_pair(b, a, one_minus_x, x)
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(one_minus_x)
    )
    bt = 0.0 if log_bt < -745.0 else math.exp(log_bt)
    return min(1.0, max(0.0, bt * _betacf(a, b, x) / a))


def _student_t_two_sided_p(t_stat: float, df: int) -> float:
    """Exact two-sided Student-t p-value for statistic t_stat and degrees of freedom df >= 1."""
    if type(df) is not int or df < 1:
        raise ValueError("df must be a positive integer")
    if isinstance(t_stat, bool) or not isinstance(t_stat, (int, float)) or math.isnan(t_stat):
        raise ValueError("t_stat must be a non-NaN number")
    t_abs = abs(float(t_stat))
    if t_abs == 0.0:
        return 1.0
    if math.isinf(t_abs):
        return 0.0
    if t_abs > 1e150:
        ratio = math.sqrt(df) / t_abs
        r2 = ratio * ratio
        x = r2 / (1.0 + r2)
        y = 1.0 / (1.0 + r2)
    else:
        t2 = t_abs * t_abs
        denom = df + t2
        x = df / denom
        y = t2 / denom
    return min(1.0, max(0.0, _betainc_pair(0.5 * df, 0.5, x, y)))


def _student_t_quantile(q: float, df: int) -> float:
    """Upper or lower Student-t quantile at probability q in (0, 1) with df >= 1."""
    q = _require_open_unit_float(q, "q")
    if type(df) is not int or df < 1:
        raise ValueError("df must be a positive integer")
    if q == 0.5:
        return 0.0
    if q < 0.5:
        return -_student_t_quantile(1.0 - q, df)
    if df == 1:
        return math.tan(math.pi * (q - 0.5))
    if df == 2:
        return (2.0 * q - 1.0) / math.sqrt(2.0 * q * (1.0 - q))
    target_p = 2.0 * (1.0 - q)
    lo = 0.0
    hi = max(1.0, NormalDist().inv_cdf(q))
    while _student_t_two_sided_p(hi, df) > target_p:
        lo = hi
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _student_t_two_sided_p(mid, df) > target_p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _compute_paired_delta_icc_rows(rows: list[dict]) -> dict:
    """Compute Bessel-unbiased ANOVA random-effects ICC of per-case paired A/B deltas."""
    if not rows:
        return {
            "status": "abstained",
            "icc": None,
            "between_case_var": None,
            "within_case_replicate_var": None,
            "mean_sampling_var": None,
            "observed_case_delta_var": None,
            "n_cases": 0,
            "min_trials": 0,
            "reason": "no defect rows available",
        }
    by_case: dict[str, list[dict]] = {}
    min_trials: int | None = None
    for r in rows:
        cid = r["case"]
        n_a = r["arm_a_trials"]
        n_b = r["arm_b_trials"]
        row_min = min(n_a, n_b)
        min_trials = row_min if min_trials is None else min(min_trials, row_min)
        by_case.setdefault(cid, []).append(r)

    n_cases = len(by_case)
    if n_cases < 2:
        return {
            "status": "abstained",
            "icc": None,
            "between_case_var": None,
            "within_case_replicate_var": None,
            "mean_sampling_var": None,
            "observed_case_delta_var": None,
            "n_cases": n_cases,
            "min_trials": min_trials,
            "reason": "requires at least 2 cases to estimate between-case variance",
        }
    if (min_trials or 0) < 2:
        return {
            "status": "abstained",
            "icc": None,
            "between_case_var": None,
            "within_case_replicate_var": None,
            "mean_sampling_var": None,
            "observed_case_delta_var": None,
            "n_cases": n_cases,
            "min_trials": min_trials,
            "reason": "requires at least 2 trials per arm on every defect row for unbiased within-case variance",
        }

    case_deltas: list[float] = []
    case_v_w: list[float] = []
    case_sig_w: list[float] = []
    for c_rows in by_case.values():
        d_c = len(c_rows)
        sum_d = 0.0
        sum_v = 0.0
        sum_sig = 0.0
        for r in c_rows:
            n_a = r["arm_a_trials"]
            n_b = r["arm_b_trials"]
            pa = r["arm_a_hits"] / n_a
            pb = r["arm_b_hits"] / n_b
            sum_d += pb - pa
            va_sq = pa * (1.0 - pa)
            vb_sq = pb * (1.0 - pb)
            sum_v += va_sq / (n_a - 1) + vb_sq / (n_b - 1)
            sum_sig += (n_a / (n_a - 1)) * va_sq + (n_b / (n_b - 1)) * vb_sq
        case_deltas.append(sum_d / d_c)
        case_v_w.append(sum_v / d_c)
        case_sig_w.append(sum_sig / d_c)

    mean_d = sum(case_deltas) / n_cases
    s_between_sq = sum((d - mean_d) ** 2 for d in case_deltas) / (n_cases - 1)
    v_w_bar = sum(case_v_w) / n_cases
    sigma_w_sq = sum(case_sig_w) / n_cases
    tau_sq = max(0.0, s_between_sq - v_w_bar)
    denom = tau_sq + sigma_w_sq
    icc = 0.0 if denom <= 0.0 else min(1.0, max(0.0, tau_sq / denom))
    return {
        "status": "ok",
        "icc": round(icc, 4),
        "between_case_var": round(tau_sq, 6),
        "within_case_replicate_var": round(sigma_w_sq, 6),
        "mean_sampling_var": round(v_w_bar, 6),
        "observed_case_delta_var": round(s_between_sq, 6),
        "n_cases": n_cases,
        "min_trials": min_trials,
        "reason": None,
    }


def compute_paired_delta_icc(results: dict) -> dict:
    """Validate a results object and compute Bessel-unbiased paired-delta ICC across cases."""
    if not isinstance(results, dict):
        raise ValueError("results must be a JSON object")
    defects = results.get("defects")
    if not isinstance(defects, list) or not defects:
        raise ValueError("results.defects must be a non-empty list")
    raw_rows: list[dict] = []
    for idx, row in enumerate(defects):
        if not isinstance(row, dict):
            raise ValueError(f"defect row {idx} must be an object")
        cid = row.get("case")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"defect row {idx} must provide a non-empty string 'case'")
        h_a, n_a = row.get("arm_a_hits"), row.get("arm_a_trials")
        h_b, n_b = row.get("arm_b_hits"), row.get("arm_b_trials")
        for label, val in (("arm_a_hits", h_a), ("arm_a_trials", n_a), ("arm_b_hits", h_b), ("arm_b_trials", n_b)):
            _require_nonneg_int(val, f"defect {cid} {label}")
        if n_a == 0 or n_b == 0 or h_a > n_a or h_b > n_b:
            raise ValueError(f"defect {cid} has invalid hits/trials counts")
        raw_rows.append({
            "case": cid.strip(),
            "arm_a_hits": h_a,
            "arm_a_trials": n_a,
            "arm_b_hits": h_b,
            "arm_b_trials": n_b,
        })
    return _compute_paired_delta_icc_rows(raw_rows)


def _quantile_linear(sorted_vals: list[float], prob: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = prob * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def cluster_robust_paired_inference(
    case_deltas: list[float],
    *,
    pooled_hits_a: int,
    pooled_trials_a: int,
    pooled_hits_b: int,
    pooled_trials_b: int,
    alpha: float = 0.05,
    n_bootstrap: int = 2000,
    seed: int = 0,
) -> dict:
    """Cluster-robust case-level Student-t inference floored with pooled Jeffreys SE + seeded cluster bootstrap CI."""
    if not isinstance(case_deltas, list):
        raise ValueError("case_deltas must be a list of numbers")
    cleaned: list[float] = []
    for val in case_deltas:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("case_deltas entries must be finite numbers")
        cleaned.append(float(val))
    for label, val in (
        ("pooled_hits_a", pooled_hits_a),
        ("pooled_trials_a", pooled_trials_a),
        ("pooled_hits_b", pooled_hits_b),
        ("pooled_trials_b", pooled_trials_b),
    ):
        _require_nonneg_int(val, label)
    if pooled_trials_a == 0 or pooled_trials_b == 0 or pooled_hits_a > pooled_trials_a or pooled_hits_b > pooled_trials_b:
        raise ValueError("invalid pooled hits/trials counts for cluster_robust_paired_inference")
    alpha = _require_open_unit_float(alpha, "alpha")
    if type(n_bootstrap) is not int or n_bootstrap < 100:
        raise ValueError("n_bootstrap must be an int >= 100")
    if type(seed) is not int:
        raise ValueError("seed must be an int")

    n_cases = len(cleaned)
    if n_cases < 2:
        return {
            "status": "abstained",
            "reason": "requires at least 2 independent cases (df = C - 1 >= 1)",
            "n_cases": n_cases,
            "df": 0,
            "mean_delta": round(cleaned[0], 4) if n_cases == 1 else None,
            "se_cluster": None,
            "se_jeffreys_floor": None,
            "se_used": None,
            "t_stat": None,
            "p_two_sided": None,
            "p_positive": None,
            "t_ci_lower": None,
            "t_ci_upper": None,
            "bootstrap_ci_lower": None,
            "bootstrap_ci_upper": None,
            "alpha": alpha,
            "method": "cluster_robust_t_jeffreys_floor",
        }

    df = n_cases - 1
    mean_d = sum(cleaned) / n_cases
    var_d = sum((d - mean_d) ** 2 for d in cleaned) / df
    se_cluster = math.sqrt(var_d / n_cases)
    pa_j = (pooled_hits_a + 0.5) / (pooled_trials_a + 1.0)
    pb_j = (pooled_hits_b + 0.5) / (pooled_trials_b + 1.0)
    se_jeffreys = math.sqrt(
        (pa_j * (1.0 - pa_j)) / (pooled_trials_a + 1.0)
        + (pb_j * (1.0 - pb_j)) / (pooled_trials_b + 1.0)
    )
    se_used = max(se_cluster, se_jeffreys)
    t_stat = mean_d / se_used
    p_two = _student_t_two_sided_p(t_stat, df)
    p_pos = (0.5 * p_two) if t_stat >= 0.0 else (1.0 - 0.5 * p_two)
    t_crit = _student_t_quantile(1.0 - alpha / 2.0, df)
    t_lo = max(-1.0, mean_d - t_crit * se_used)
    t_hi = min(1.0, mean_d + t_crit * se_used)

    rng = random.Random(seed)
    boots = sorted(
        sum(rng.choices(cleaned, k=n_cases)) / n_cases
        for _ in range(n_bootstrap)
    )
    boot_lo = max(-1.0, min(1.0, _quantile_linear(boots, alpha / 2.0)))
    boot_hi = max(-1.0, min(1.0, _quantile_linear(boots, 1.0 - alpha / 2.0)))

    return {
        "status": "ok",
        "reason": None,
        "n_cases": n_cases,
        "df": df,
        "mean_delta": round(mean_d, 4),
        "se_cluster": round(se_cluster, 6),
        "se_jeffreys_floor": round(se_jeffreys, 6),
        "se_used": round(se_used, 6),
        "t_stat": round(t_stat, 4),
        "p_two_sided": round(min(1.0, max(0.0, p_two)), 6),
        "p_positive": round(min(1.0, max(0.0, p_pos)), 6),
        "t_ci_lower": round(t_lo, 4),
        "t_ci_upper": round(t_hi, 4),
        "bootstrap_ci_lower": round(boot_lo, 4),
        "bootstrap_ci_upper": round(boot_hi, 4),
        "alpha": alpha,
        "method": "cluster_robust_t_jeffreys_floor",
    }


def _require_open_unit_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0.0 < value < 1.0)
    ):
        raise ValueError(f"{label} must be strictly between 0 and 1")
    return float(value)


def _require_nonneg_int(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative int")
    return value


def _require_nonneg_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError(f"{label} must be a finite non-negative number")
    return float(value)


def _require_guardrail_margin(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not (0.0 <= float(value) <= MAX_GUARDRAIL_NON_INFERIORITY_MARGIN)
    ):
        raise ValueError(
            f"guardrail_non_inferiority_margin must lie in [0.0, {MAX_GUARDRAIL_NON_INFERIORITY_MARGIN}]"
        )
    return float(value)


def plan_replicates(
    *,
    cases: int,
    baseline_rate: float,
    target_lift: float,
    min_replicates: int = DEFAULT_MIN_REPLICATES,
    alpha: float = 0.05,
    power: float = 0.80,
    icc: float = 0.0,
    paired_corr: float = 0.0,
) -> dict:
    """Estimate independent agent replicates per arm per case, accounting for ICC and optional pairing."""
    if type(cases) is not int or cases < 1:
        raise ValueError("cases must be a positive integer")
    baseline_rate = _require_open_unit_float(baseline_rate, "baseline_rate")
    if isinstance(target_lift, bool) or not isinstance(target_lift, (int, float)) or not math.isfinite(target_lift):
        raise ValueError("target_lift must be a finite non-zero number")
    target_lift = float(target_lift)
    p2 = baseline_rate + target_lift
    if not (0.0 < p2 <= 1.0) or target_lift == 0.0:
        raise ValueError("baseline_rate + target_lift must lie in (0, 1] with non-zero lift")
    if type(min_replicates) is not int or min_replicates < 1:
        raise ValueError("min_replicates must be >= 1")
    alpha = _require_open_unit_float(alpha, "alpha")
    power = _require_open_unit_float(power, "power")
    if power <= alpha / 2.0:
        raise ValueError("power must be strictly greater than alpha / 2")
    if isinstance(icc, bool) or not isinstance(icc, (int, float)) or not math.isfinite(icc) or not (0.0 <= icc < 1.0):
        raise ValueError("icc must be in [0.0, 1.0)")
    icc = float(icc)
    if (
        isinstance(paired_corr, bool)
        or not isinstance(paired_corr, (int, float))
        or not math.isfinite(paired_corr)
        or not (0.0 <= paired_corr < 1.0)
    ):
        raise ValueError("paired_corr must be in [0.0, 1.0)")
    paired_corr = float(paired_corr)

    nd = NormalDist()
    z_alpha = nd.inv_cdf(1.0 - alpha / 2.0)
    z_beta = nd.inv_cdf(power)
    p_bar = (baseline_rate + p2) / 2.0
    var_a = baseline_rate * (1.0 - baseline_rate)
    var_b = p2 * (1.0 - p2)
    v0 = 2.0 * p_bar * (1.0 - p_bar) * (1.0 - paired_corr)
    v1 = max(1e-15, var_a + var_b - 2.0 * paired_corr * math.sqrt(var_a * var_b))
    z_sum = z_alpha * math.sqrt(v0) + z_beta * math.sqrt(v1)
    if z_sum <= 0.0:
        raise ValueError("power is too low relative to alpha for a two-sided power calculation")
    num = z_sum ** 2
    total_obs_per_arm = math.ceil(num / (target_lift ** 2))
    icc_frac = Fraction(str(icc))
    prod_frac = total_obs_per_arm * icc_frac
    min_cases_at_icc = (prod_frac.numerator // prod_frac.denominator) + 1 if icc_frac > 0 else 1

    if icc_frac == 0:
        reachable = True
        reps_for_power: int | None = math.ceil(total_obs_per_arm / cases)
        recommended_replicates = max(min_replicates, reps_for_power)
        icc_warning = None
    elif Fraction(cases) <= prod_frac:
        reachable = False
        reps_for_power = None
        recommended_replicates = min_replicates
        icc_warning = (
            f"At ICC={icc}, {cases} cases cannot reach {int(power * 100)}% power regardless of replicate count "
            f"(design effect asymptote); increase independent cases to at least {min_cases_at_icc}."
        )
    else:
        reachable = True
        exact_reps = (total_obs_per_arm * (1 - icc_frac)) / (Fraction(cases) - prod_frac)
        reps_for_power = math.ceil(exact_reps)
        recommended_replicates = max(min_replicates, reps_for_power)
        icc_warning = None

    deff = 1.0 + (recommended_replicates - 1) * icc
    eff_obs = (cases * recommended_replicates) / deff
    out = {
        "schema_version": 1,
        "cases": cases,
        "baseline_rate": baseline_rate,
        "target_rate": round(p2, 4),
        "target_lift": target_lift,
        "alpha": alpha,
        "power": power,
        "icc": icc,
        "paired_corr": paired_corr,
        "min_replicates_floor": min_replicates,
        "total_observations_per_arm_for_power": total_obs_per_arm,
        "min_cases_required_at_icc": min_cases_at_icc,
        "replicates_reachable_at_icc": reachable,
        "replicates_per_case_for_power": reps_for_power,
        "recommended_replicates_per_arm_per_case": recommended_replicates,
        "design_effect_at_recommended": round(deff, 4),
        "effective_observations_per_arm": round(eff_obs, 2),
        "total_agent_runs_both_arms": recommended_replicates * cases * 2,
    }
    if icc_warning:
        out["icc_warning"] = icc_warning
    return out


def plan_replicates_from_pilot(
    pilot_results: dict,
    *,
    target_lift: float,
    cases: int | None = None,
    baseline_rate: float | None = None,
    min_replicates: int = DEFAULT_MIN_REPLICATES,
    alpha: float = 0.05,
    power: float = 0.80,
    icc: float | None = None,
    paired_corr: float | None = None,
) -> dict:
    """Plan replicates directly from a raw pilot results.json using Bessel paired-delta ICC."""
    alpha_val = _require_open_unit_float(alpha, "alpha")
    if paired_corr is not None and (
        isinstance(paired_corr, bool)
        or not isinstance(paired_corr, (int, float))
        or not math.isfinite(paired_corr)
        or not (0.0 <= paired_corr < 1.0)
    ):
        raise ValueError("paired_corr must be in [0.0, 1.0)")
    scored = score_ab(pilot_results, min_replicates=1, alpha=alpha_val)
    all_split = scored["splits"]["all"]
    tot_ha, tot_na = (int(part) for part in all_split["arm_a_pooled"].split("/"))
    cases_used = all_split["n_cases"] if cases is None else cases

    if baseline_rate is not None:
        baseline_used = baseline_rate
        baseline_source = "explicit_override"
        baseline_smoothed = False
    else:
        baseline_source = "pilot_arm_a"
        if 0 < tot_ha < tot_na:
            baseline_used = tot_ha / tot_na
            baseline_smoothed = False
        else:
            baseline_used = (tot_ha + 0.5) / (tot_na + 1.0)
            baseline_smoothed = True

    icc_info = all_split["paired_delta_icc"]
    if icc is not None:
        icc_used = icc
        icc_source = "explicit_override"
        icc_clamped = False
        paired_corr_used = 0.0 if paired_corr is None else paired_corr
    else:
        if icc_info["icc"] is None:
            raise ValueError(
                f"cannot infer ICC from pilot ({icc_info['reason']}); pass --icc explicitly to override"
            )
        if paired_corr is not None and paired_corr > 0.0:
            raise ValueError(
                "cannot combine pilot paired-delta ICC with non-zero paired_corr "
                "(would double-count cross-arm pairing); pass --icc explicitly for a marginal arm ICC or omit --paired-corr"
            )
        raw_icc = float(icc_info["icc"])
        if raw_icc >= 1.0:
            icc_used = 0.9999
            icc_clamped = True
        else:
            icc_used = raw_icc
            icc_clamped = False
        icc_source = "pilot_paired_delta_icc"
        paired_corr_used = 0.0

    plan = plan_replicates(
        cases=cases_used,
        baseline_rate=baseline_used,
        target_lift=target_lift,
        min_replicates=min_replicates,
        alpha=alpha_val,
        power=power,
        icc=icc_used,
        paired_corr=paired_corr_used,
    )
    plan["pilot"] = {
        "n_cases": all_split["n_cases"],
        "arm_a_pooled": all_split["arm_a_pooled"],
        "paired_delta_icc": icc_info,
        "icc_source": icc_source,
        "baseline_rate_source": baseline_source,
        "baseline_rate_jeffreys_smoothed": baseline_smoothed,
        "pilot_icc_clamped": icc_clamped,
    }
    return plan


def _wilson_bounds(hits: int, total: int, z: float) -> tuple[float, float]:
    """Unrounded Wilson score interval bounds for a binomial proportion."""
    if total == 0:
        return (0.0, 1.0)
    p = hits / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    return (max(0.0, center - margin), min(1.0, center + margin))


def wilson_ci(hits: int, total: int, z: float = 1.959964) -> tuple[float, float]:
    """Wilson score 95% confidence interval for a binomial proportion."""
    _require_nonneg_int(hits, "hits")
    _require_nonneg_int(total, "total")
    if hits > total:
        raise ValueError("hits cannot exceed total")
    lo, hi = _wilson_bounds(hits, total, z)
    return (round(lo, 4), round(hi, 4))


def _newcombe_one_sided_lower(
    hits_a: int,
    total_a: int,
    hits_b: int,
    total_b: int,
    alpha: float,
) -> float:
    """Unrounded one-sided (1 - alpha) Newcombe-Wilson lower bound on (p_B - p_A)."""
    z_one = NormalDist().inv_cdf(1.0 - alpha)
    pa = hits_a / total_a
    pb = hits_b / total_b
    delta = pb - pa
    _, ua1 = _wilson_bounds(hits_a, total_a, z_one)
    lb1, _ = _wilson_bounds(hits_b, total_b, z_one)
    return max(-1.0, delta - math.sqrt((pb - lb1) ** 2 + (ua1 - pa) ** 2))


def newcombe_score_ci(
    hits_a: int,
    total_a: int,
    hits_b: int,
    total_b: int,
    *,
    alpha: float = 0.05,
) -> dict:
    """Newcombe (1998) Method 10 Wilson-score CI for difference in proportions (p_B - p_A)."""
    _require_nonneg_int(hits_a, "hits_a")
    _require_nonneg_int(total_a, "total_a")
    _require_nonneg_int(hits_b, "hits_b")
    _require_nonneg_int(total_b, "total_b")
    if total_a == 0 or total_b == 0 or hits_a > total_a or hits_b > total_b:
        raise ValueError("invalid hits/total counts for newcombe_score_ci")
    alpha = _require_open_unit_float(alpha, "alpha")

    z_two = NormalDist().inv_cdf(1.0 - alpha / 2.0)
    pa = hits_a / total_a
    pb = hits_b / total_b
    delta = pb - pa

    la2, ua2 = _wilson_bounds(hits_a, total_a, z_two)
    lb2, ub2 = _wilson_bounds(hits_b, total_b, z_two)
    ci_lo = max(-1.0, delta - math.sqrt((pb - lb2) ** 2 + (ua2 - pa) ** 2))
    ci_hi = min(1.0, delta + math.sqrt((ub2 - pb) ** 2 + (pa - la2) ** 2))
    one_sided_lo = _newcombe_one_sided_lower(hits_a, total_a, hits_b, total_b, alpha)

    return {
        "delta": round(delta, 4),
        "ci_lower": round(ci_lo, 4),
        "ci_upper": round(ci_hi, 4),
        "one_sided_lower": round(one_sided_lo, 4),
        "alpha": alpha,
        "method": "newcombe_wilson_score",
    }


def _tango_score_z(n11: int, n10: int, n01: int, n00: int, delta0: float) -> float:
    """Tango (1998) exact paired score statistic for H0: p_B - p_A = delta0."""
    n = n11 + n10 + n01 + n00
    a = 2.0 * n
    b = delta0 * (2.0 * n + n10 - n01) - (n10 + n01)
    c = -n10 * delta0 * (1.0 - delta0)
    disc = max(0.0, b * b - 4.0 * a * c)
    q = (-b + math.sqrt(disc)) / (2.0 * a)
    var_term = 2.0 * q + delta0 * (1.0 - delta0)
    numer = (n01 - n10) - n * delta0
    if var_term <= 0.0:
        if abs(numer) <= 1e-12:
            return 0.0
        return math.copysign(float("inf"), numer)
    return numer / math.sqrt(n * var_term)


def tango_paired_noninferiority(
    n11: int,
    n10: int,
    n01: int,
    n00: int,
    *,
    margin: float = 0.05,
    alpha: float = 0.05,
) -> dict:
    """Tango (1998) paired binary non-inferiority score test & inverted score CI (H0: p_B - p_A <= -margin)."""
    for label, val in (("n11", n11), ("n10", n10), ("n01", n01), ("n00", n00)):
        _require_nonneg_int(val, label)
    n = n11 + n10 + n01 + n00
    if n == 0:
        raise ValueError("total paired count N must be positive")
    margin = _require_open_unit_float(margin, "margin")
    alpha = _require_open_unit_float(alpha, "alpha")

    nd = NormalDist()
    z_stat = _tango_score_z(n11, n10, n01, n00, -margin)
    if math.isinf(z_stat):
        p_noninf = 0.0 if z_stat > 0 else 1.0
    else:
        p_noninf = 1.0 - nd.cdf(z_stat)

    # Invert Tango score equation via monotone bisection for exact score CI bounds
    def _invert_bound(z_target: float) -> float:
        lo, hi = -1.0 + 1e-12, 1.0 - 1e-12
        for _ in range(64):
            mid = 0.5 * (lo + hi)
            if _tango_score_z(n11, n10, n01, n00, mid) > z_target:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    z_two = nd.inv_cdf(1.0 - alpha / 2.0)
    z_one = nd.inv_cdf(1.0 - alpha)
    ci_lo = _invert_bound(z_two)
    ci_hi = _invert_bound(-z_two)
    one_sided_lo = _invert_bound(z_one)
    obs_delta = (n01 - n10) / n

    return {
        "n_pairs": n,
        "obs_delta": round(obs_delta, 4),
        "margin": margin,
        "alpha": alpha,
        "z_stat": round(z_stat, 4) if math.isfinite(z_stat) else None,
        "p_noninferiority": round(min(1.0, max(0.0, p_noninf)), 6),
        "non_inferior": p_noninf < alpha,
        "one_sided_lower": round(one_sided_lo, 4),
        "ci_lower": round(ci_lo, 4),
        "ci_upper": round(ci_hi, 4),
        "method": "tango_paired_score",
    }


def _gammainc_pq(a: float, x: float) -> tuple[float, float]:
    """Regularized incomplete gamma pair (P(a, x), Q(a, x)) for a > 0, x >= 0."""
    if x <= 0.0:
        return (0.0, 1.0)
    log_pref = -x + a * math.log(x) - math.lgamma(a)
    pref = 0.0 if log_pref < -745.0 else math.exp(log_pref)
    max_iter = max(1000, int(12.0 * math.sqrt(a)) + 200)
    if x < a + 1.0:
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(max_iter):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) <= abs(total) * 1e-15:
                break
        p = min(1.0, max(0.0, pref * total))
        return (p, 1.0 - p)
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / (b if abs(b) >= tiny else tiny)
    h = d
    for i in range(1, max_iter + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-15:
            break
    q = min(1.0, max(0.0, pref * h))
    return (1.0 - q, q)


def _poisson_mean_lower(events: int, tail_p: float) -> float:
    """Exact Garwood Poisson lower mean limit at lower tail probability tail_p."""
    if events == 0:
        return 0.0
    if events == 1:
        return -math.log(1.0 - tail_p)
    lo = 0.0
    hi = float(events)
    while _gammainc_pq(float(events), hi)[0] < tail_p:
        lo = hi
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _gammainc_pq(float(events), mid)[0] < tail_p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _poisson_mean_upper(events: int, tail_p: float) -> float:
    """Exact Garwood Poisson upper mean limit at upper tail probability tail_p."""
    if events == 0:
        return -math.log(tail_p)
    lo = 0.0
    hi = float(events + 1)
    a = float(events + 1)
    while _gammainc_pq(a, hi)[1] > tail_p:
        lo = hi
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _gammainc_pq(a, mid)[1] > tail_p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def poisson_rate_ci(events: int, exposure: int, *, alpha: float = 0.05) -> dict:
    """Exact Garwood Poisson rate confidence interval for events over exposure."""
    _require_nonneg_int(events, "events")
    _require_nonneg_int(exposure, "exposure")
    if exposure < 1:
        raise ValueError("exposure must be >= 1")
    alpha = _require_open_unit_float(alpha, "alpha")
    rate = events / exposure
    ci_lo = _poisson_mean_lower(events, alpha / 2.0) / exposure
    ci_hi = _poisson_mean_upper(events, alpha / 2.0) / exposure
    one_lo = _poisson_mean_lower(events, alpha) / exposure
    one_hi = _poisson_mean_upper(events, alpha) / exposure
    return {
        "events": events,
        "exposure": exposure,
        "rate": round(rate, 6),
        "ci_lower": round(ci_lo, 6),
        "ci_upper": round(ci_hi, 6),
        "one_sided_lower": round(one_lo, 6),
        "one_sided_upper": round(one_hi, 6),
        "alpha": alpha,
        "method": "garwood_exact_poisson",
    }


def _poisson_rate_diff_bounds(
    events_a: int,
    exposure_a: int,
    events_b: int,
    exposure_b: int,
    alpha: float,
) -> tuple[float, float, float, float, float, float]:
    """Unrounded Garwood MOVER bounds for Poisson rate difference (rate_B - rate_A)."""
    rate_a = events_a / exposure_a
    rate_b = events_b / exposure_b
    delta = rate_b - rate_a
    l_a1 = _poisson_mean_lower(events_a, alpha) / exposure_a
    u_b1 = _poisson_mean_upper(events_b, alpha) / exposure_b
    one_sided_upper = delta + math.sqrt((u_b1 - rate_b) ** 2 + (rate_a - l_a1) ** 2)
    l_a2 = _poisson_mean_lower(events_a, alpha / 2.0) / exposure_a
    u_a2 = _poisson_mean_upper(events_a, alpha / 2.0) / exposure_a
    l_b2 = _poisson_mean_lower(events_b, alpha / 2.0) / exposure_b
    u_b2 = _poisson_mean_upper(events_b, alpha / 2.0) / exposure_b
    ci_lower = delta - math.sqrt((rate_b - l_b2) ** 2 + (u_a2 - rate_a) ** 2)
    ci_upper = delta + math.sqrt((u_b2 - rate_b) ** 2 + (rate_a - l_a2) ** 2)
    return (rate_a, rate_b, delta, ci_lower, ci_upper, one_sided_upper)


def poisson_rate_diff_upper(
    events_a: int,
    exposure_a: int,
    events_b: int,
    exposure_b: int,
    *,
    alpha: float = 0.05,
) -> dict:
    """Newcombe-Garwood MOVER confidence bounds for difference in Poisson event rates (rate_B - rate_A)."""
    _require_nonneg_int(events_a, "events_a")
    _require_nonneg_int(exposure_a, "exposure_a")
    _require_nonneg_int(events_b, "events_b")
    _require_nonneg_int(exposure_b, "exposure_b")
    if exposure_a < 1 or exposure_b < 1:
        raise ValueError("exposure_a and exposure_b must be >= 1")
    alpha = _require_open_unit_float(alpha, "alpha")
    rate_a, rate_b, delta, ci_lo, ci_hi, one_upper = _poisson_rate_diff_bounds(
        events_a, exposure_a, events_b, exposure_b, alpha
    )
    return {
        "arm_a_rate": round(rate_a, 6),
        "arm_b_rate": round(rate_b, 6),
        "delta": round(delta, 6),
        "ci_lower": round(ci_lo, 6),
        "ci_upper": round(ci_hi, 6),
        "one_sided_upper": round(one_upper, 6),
        "alpha": alpha,
        "method": "garwood_mover_poisson",
    }


def _clean_cluster_one_sided_lower(
    case_rate_diffs: list[float],
    ok_a: int,
    n_a: int,
    ok_b: int,
    n_b: int,
    alpha: float,
) -> tuple[dict, float | None]:
    """One-sided (1 - alpha) cluster-t lower bound on clean specificity diff with Jeffreys floor SE."""
    n_cases = len(case_rate_diffs)
    if n_cases < 2:
        return (
            {
                "status": "abstained",
                "n_cases": n_cases,
                "one_sided_lower": None,
                "reason": "requires >= 2 independent clean cases",
            },
            None,
        )
    df = n_cases - 1
    mean_d = sum(case_rate_diffs) / n_cases
    var_d = sum((d - mean_d) ** 2 for d in case_rate_diffs) / df
    se_cluster = math.sqrt(var_d / n_cases)
    pa_j = (ok_a + 0.5) / (n_a + 1.0)
    pb_j = (ok_b + 0.5) / (n_b + 1.0)
    se_j = math.sqrt((pa_j * (1.0 - pa_j)) / (n_a + 1.0) + (pb_j * (1.0 - pb_j)) / (n_b + 1.0))
    se_used = max(se_cluster, se_j)
    t_crit_1s = _student_t_quantile(1.0 - alpha, df)
    lo = max(-1.0, mean_d - t_crit_1s * se_used)
    return (
        {
            "status": "ok",
            "n_cases": n_cases,
            "df": df,
            "mean_delta": round(mean_d, 6),
            "se_used": round(se_used, 6),
            "one_sided_lower": round(lo, 6),
        },
        lo,
    )


def _fp_cluster_one_sided_upper(
    case_inc_deltas: list[float],
    k_a: int,
    n_a: int,
    k_b: int,
    n_b: int,
    alpha: float,
) -> tuple[dict, float | None]:
    """One-sided (1 - alpha) cluster-t upper bound on per-case FP increase with Poisson Jeffreys floor SE."""
    n_cases = len(case_inc_deltas)
    if n_cases < 2:
        return (
            {
                "status": "abstained",
                "n_cases": n_cases,
                "one_sided_upper": None,
                "reason": "requires >= 2 independent FP-annotated cases",
            },
            None,
        )
    df = n_cases - 1
    mean_d = sum(case_inc_deltas) / n_cases
    var_d = sum((d - mean_d) ** 2 for d in case_inc_deltas) / df
    se_cluster = math.sqrt(var_d / n_cases)
    se_poisson_floor = math.sqrt((k_a + 0.5) / (n_a ** 2) + (k_b + 0.5) / (n_b ** 2))
    se_used = max(se_cluster, se_poisson_floor)
    t_crit_1s = _student_t_quantile(1.0 - alpha, df)
    hi = mean_d + t_crit_1s * se_used
    return (
        {
            "status": "ok",
            "n_cases": n_cases,
            "df": df,
            "mean_delta": round(mean_d, 6),
            "se_used": round(se_used, 6),
            "one_sided_upper": round(hi, 6),
        },
        hi,
    )


def _eval_clean_guardrail_ni(
    label: str,
    ok_a: int,
    n_a: int,
    ok_b: int,
    n_b: int,
    case_diffs: list[float],
    has_case_diffs: bool,
    margin: float,
    alpha: float,
    suite_role: str,
) -> tuple[bool, dict, str | None]:
    """Evaluate one-sided Newcombe (+ release_gate cluster-t) non-inferiority for clean specificity."""
    rate_a = ok_a / n_a
    rate_b = ok_b / n_b
    delta = rate_b - rate_a
    nc_lo = _newcombe_one_sided_lower(ok_a, n_a, ok_b, n_b, alpha)
    cl_summary, cl_lo = (
        _clean_cluster_one_sided_lower(case_diffs, ok_a, n_a, ok_b, n_b, alpha)
        if has_case_diffs
        else (None, None)
    )
    point_ok = delta >= -margin - 1e-12
    pooled_ok = nc_lo >= -margin - 1e-12
    if suite_role == "release_gate":
        cluster_ok = has_case_diffs and cl_summary is not None and cl_summary["status"] == "ok" and cl_lo is not None and cl_lo >= -margin - 1e-12
    else:
        cluster_ok = True
    passed = point_ok and pooled_ok and cluster_ok
    cluster_abstained_only = (
        not passed
        and suite_role == "release_gate"
        and point_ok
        and pooled_ok
        and has_case_diffs
        and cl_summary is not None
        and cl_summary.get("status") == "abstained"
    )
    detail: dict = {
        "arm_a": f"{ok_a}/{n_a}",
        "arm_b": f"{ok_b}/{n_b}",
        "arm_a_rate": round(rate_a, 6),
        "arm_b_rate": round(rate_b, 6),
        "delta": round(delta, 6),
        "newcombe_one_sided_lower": round(nc_lo, 6),
        "passed": passed,
    }
    if cluster_abstained_only:
        detail["cluster_abstained_only"] = True
    if cl_summary is not None:
        detail["cluster_robust"] = cl_summary
    issue = None
    if not passed:
        parts = [f"{ok_a}/{n_a}={round(rate_a, 4)} -> {ok_b}/{n_b}={round(rate_b, 4)}", f"Newcombe 1-sided lower={round(nc_lo, 4)}"]
        if cl_summary is not None:
            parts.append(f"cluster lower={round(cl_lo, 4) if cl_lo is not None else cl_summary.get('reason')}")
        elif suite_role == "release_gate":
            parts.append("missing split clean_cases for release_gate cluster check")
        issue = f"{label} exceeded non-inferiority margin -{margin} ({', '.join(parts)})"
    return passed, detail, issue


def _eval_fp_guardrail_ni(
    label: str,
    fp_a: int,
    n_a: int,
    fp_b: int,
    n_b: int,
    case_inc_deltas: list[float] | None,
    margin: float,
    alpha: float,
    suite_role: str,
) -> tuple[bool, dict, str | None]:
    """Evaluate one-sided Garwood-MOVER (+ release_gate cluster-t) non-inferiority for FP rates."""
    _, _, delta, ci_lo, ci_hi, one_upper = _poisson_rate_diff_bounds(fp_a, n_a, fp_b, n_b, alpha)
    cl_summary, cl_upper = (
        _fp_cluster_one_sided_upper(case_inc_deltas, fp_a, n_a, fp_b, n_b, alpha)
        if case_inc_deltas is not None
        else (None, None)
    )
    point_ok = delta <= margin + 1e-12
    pooled_ok = one_upper <= margin + 1e-12
    if suite_role == "release_gate":
        cluster_ok = case_inc_deltas is not None and cl_summary is not None and cl_summary["status"] == "ok" and cl_upper is not None and cl_upper <= margin + 1e-12
    else:
        cluster_ok = True

    passed = point_ok and pooled_ok and cluster_ok
    cluster_abstained_only = (
        not passed
        and suite_role == "release_gate"
        and point_ok
        and pooled_ok
        and case_inc_deltas is not None
        and cl_summary is not None
        and cl_summary.get("status") == "abstained"
    )
    detail: dict = {
        "arm_a": f"{fp_a}/{n_a}",
        "arm_b": f"{fp_b}/{n_b}",
        "arm_a_rate": round(fp_a / n_a, 6),
        "arm_b_rate": round(fp_b / n_b, 6),
        "delta": round(delta, 6),
        "mover_ci": [round(ci_lo, 6), round(ci_hi, 6)],
        "mover_one_sided_upper": round(one_upper, 6),
        "passed": passed,
    }
    if cluster_abstained_only:
        detail["cluster_abstained_only"] = True
    if cl_summary is not None:
        detail["cluster_robust"] = cl_summary

    issue = None
    if not passed:
        parts = [
            f"{fp_a}/{n_a}={round(fp_a / n_a, 4)} -> {fp_b}/{n_b}={round(fp_b / n_b, 4)}",
            f"MOVER 1-sided upper={round(one_upper, 4):+}",
        ]
        if cl_summary is not None:
            parts.append(f"cluster upper={f'{round(cl_upper, 4):+}' if cl_upper is not None else cl_summary.get('reason')}")
        elif suite_role == "release_gate":
            parts.append("missing complete per-case FP annotations for release_gate cluster check")
        issue = f"{label} exceeded non-inferiority margin +{margin} ({', '.join(parts)})"
    return passed, detail, issue


def _log_mean_exp(vals: list[float]) -> float:
    m = max(vals)
    return m + math.log(sum(math.exp(v - m) for v in vals) / len(vals))


def _cs_point_peak_log(
    xs: list[float],
    mu_hats: list[float],
    sig2_hats: list[float],
    m: float,
    *,
    betting: str,
    clean_lams: list[float],
    alpha: float,
    stop_at: float | None = None,
    cap: float = 0.75,
) -> float:
    """Evaluate peak log-wealth of a betting martingale at null mean m (early-exits if stop_at is hit)."""
    if not xs:
        return 0.0
    peak = float("-inf")
    if betting == "mixture":
        lp = [0.0] * len(clean_lams)
        ln = [0.0] * len(clean_lams)
        s_pos = m
        s_neg = 1.0 - m
        for x in xs:
            yp = max(-1.0, (x - m) / s_pos)
            yn = max(-1.0, (m - x) / s_neg)
            for k, lam in enumerate(clean_lams):
                lp[k] += math.log(1.0 + lam * yp)
                ln[k] += math.log(1.0 + lam * yn)
            cur_log = _log_mean_exp(lp + ln)
            if cur_log > peak:
                peak = cur_log
            if stop_at is not None and cur_log >= stop_at:
                return cur_log
        return peak
    if betting == "agrapa":
        log_k = 0.0
        lo_lam = -cap / (1.0 - m)
        hi_lam = cap / m
        for x, mu_hat, s2 in zip(xs, mu_hats, sig2_hats):
            diff = mu_hat - m
            lam_raw = diff / (s2 + diff * diff)
            lam = lo_lam if lam_raw < lo_lam else (hi_lam if lam_raw > hi_lam else lam_raw)
            log_k += math.log(1.0 + lam * (x - m))
            if log_k > peak:
                peak = log_k
            if stop_at is not None and log_k >= stop_at:
                return log_k
        return peak
    log_kp = 0.0
    log_km = 0.0
    c_log = 2.0 * math.log(2.0 / alpha)
    hi_p = cap / m
    hi_m = cap / (1.0 - m)
    for step, (x, s2) in enumerate(zip(xs, sig2_hats), 1):
        v_t = math.sqrt(c_log / (step * s2))
        lam_p = hi_p if v_t > hi_p else v_t
        lam_m = -(hi_m if v_t > hi_m else v_t)
        log_kp += math.log(1.0 + lam_p * (x - m))
        log_km += math.log(1.0 + lam_m * (x - m))
        top = log_kp if log_kp > log_km else log_km
        cur_log = top + math.log(0.5 * (math.exp(log_kp - top) + math.exp(log_km - top)))
        if cur_log > peak:
            peak = cur_log
        if stop_at is not None and cur_log >= stop_at:
            return cur_log
    return peak


def _cs_point_rejected(
    xs: list[float],
    mu_hats: list[float],
    sig2_hats: list[float],
    m: float,
    *,
    betting: str,
    clean_lams: list[float],
    alpha: float,
    log_thresh: float,
    cap: float = 0.75,
) -> bool:
    return (
        _cs_point_peak_log(
            xs,
            mu_hats,
            sig2_hats,
            m,
            betting=betting,
            clean_lams=clean_lams,
            alpha=alpha,
            stop_at=log_thresh,
            cap=cap,
        )
        >= log_thresh
    )


def _invert_confidence_sequence(
    xs: list[float],
    mu_hats: list[float],
    sig2_hats: list[float],
    *,
    betting: str,
    clean_lams: list[float],
    alpha: float,
) -> dict:
    log_thresh = math.log(1.0 / alpha)
    x_bar = sum(xs) / len(xs)
    x_clamped = max(1e-4, min(1.0 - 1e-4, x_bar))
    grid = sorted({1e-4, 1.0 - 1e-4, x_clamped, *(i / 50.0 for i in range(1, 50))})

    def is_rej(m: float) -> bool:
        return _cs_point_rejected(
            xs,
            mu_hats,
            sig2_hats,
            m,
            betting=betting,
            clean_lams=clean_lams,
            alpha=alpha,
            log_thresh=log_thresh,
        )

    rej_flags = [is_rej(m) for m in grid]
    accepted_idx = [i for i, rej in enumerate(rej_flags) if not rej]
    if accepted_idx:
        lo_grid = grid[accepted_idx[0] - 1] if accepted_idx[0] > 0 else None
        hi_acc = grid[accepted_idx[0]]
        lo_acc = grid[accepted_idx[-1]]
        hi_grid = grid[accepted_idx[-1] + 1] if accepted_idx[-1] < len(grid) - 1 else None
    else:
        # Coarse grid may straddle a sub-0.02 confidence interval on low-variance streams; refine local minima first.
        peaks = [
            _cs_point_peak_log(
                xs,
                mu_hats,
                sig2_hats,
                m,
                betting=betting,
                clean_lams=clean_lams,
                alpha=alpha,
            )
            for m in grid
        ]
        ranked_idx = sorted(range(len(grid)), key=lambda i: peaks[i])
        cand_idx = list(ranked_idx[:2])
        x_idx = grid.index(x_clamped)
        if x_idx not in cand_idx:
            cand_idx.append(x_idx)

        best_m = grid[cand_idx[0]]
        best_peak = peaks[cand_idx[0]]
        phi = (math.sqrt(5.0) - 1.0) / 2.0
        for idx in cand_idx:
            a = grid[max(0, idx - 1)]
            b = grid[min(len(grid) - 1, idx + 1)]
            if b <= a:
                continue
            c = b - phi * (b - a)
            d = a + phi * (b - a)
            fc = _cs_point_peak_log(xs, mu_hats, sig2_hats, c, betting=betting, clean_lams=clean_lams, alpha=alpha)
            fd = _cs_point_peak_log(xs, mu_hats, sig2_hats, d, betting=betting, clean_lams=clean_lams, alpha=alpha)
            for m_try, f_try in ((c, fc), (d, fd)):
                if f_try < best_peak:
                    best_peak, best_m = f_try, m_try
                if best_peak < log_thresh:
                    break
            if best_peak < log_thresh:
                break
            for _ in range(25):
                if fc < fd:
                    b = d
                    d = c
                    fd = fc
                    c = b - phi * (b - a)
                    fc = _cs_point_peak_log(xs, mu_hats, sig2_hats, c, betting=betting, clean_lams=clean_lams, alpha=alpha)
                    if fc < best_peak:
                        best_peak, best_m = fc, c
                else:
                    a = c
                    c = d
                    fc = fd
                    d = a + phi * (b - a)
                    fd = _cs_point_peak_log(xs, mu_hats, sig2_hats, d, betting=betting, clean_lams=clean_lams, alpha=alpha)
                    if fd < best_peak:
                        best_peak, best_m = fd, d
                if best_peak < log_thresh:
                    break
            if best_peak < log_thresh:
                break

        if best_peak >= log_thresh or is_rej(best_m):
            return {"lower": None, "upper": None, "empty": True, "alpha": alpha, "betting": betting}
        lo_grid = max((g for g in grid if g < best_m), default=None)
        hi_acc = best_m
        lo_acc = best_m
        hi_grid = min((g for g in grid if g > best_m), default=None)

    if lo_grid is None:
        lo_m = 0.0
    else:
        lo_rej = lo_grid
        for _ in range(20):
            mid = 0.5 * (lo_rej + hi_acc)
            if is_rej(mid):
                lo_rej = mid
            else:
                hi_acc = mid
        lo_m = hi_acc

    if hi_grid is None:
        hi_m = 1.0
    else:
        hi_rej = hi_grid
        for _ in range(20):
            mid = 0.5 * (lo_acc + hi_rej)
            if is_rej(mid):
                hi_rej = mid
            else:
                lo_acc = mid
        hi_m = lo_acc

    return {
        "lower": round(max(-1.0, min(1.0, 2.0 * lo_m - 1.0)), 4),
        "upper": round(max(-1.0, min(1.0, 2.0 * hi_m - 1.0)), 4),
        "empty": False,
        "alpha": alpha,
        "betting": betting,
    }


def anytime_e_process(
    diffs: list[float],
    *,
    null_mean: float = 0.0,
    alpha: float = 0.05,
    lambdas: tuple[float, ...] = DEFAULT_E_LAMBDAS,
    betting: str = "mixture",
    compute_cs: bool = True,
) -> dict:
    """Anytime-valid nonnegative betting e-process and CS (Ville's inequality, finite-sample exact).

    Tests H0+: E[d_t] <= null_mean (positive evidence E+) and H0-: E[d_t] >= null_mean (harm E-)
    simultaneously for paired case-level differences d_t in [-1, 1] using fixed-grid mixture betting
    ('mixture', permutation-invariant on final e-values), predictable 'agrapa', or predictable
    'hedged_capital', plus optional two-sided anytime-valid confidence sequence inversion.
    """
    if not isinstance(diffs, list):
        raise ValueError("diffs must be a list of numbers")
    if isinstance(null_mean, bool) or not isinstance(null_mean, (int, float)) or not math.isfinite(null_mean):
        raise ValueError("null_mean must be a finite number in (-1, 1)")
    null_mean = float(null_mean)
    if not (-1.0 < null_mean < 1.0):
        raise ValueError("null_mean must lie strictly in (-1, 1)")
    alpha = _require_open_unit_float(alpha, "alpha")
    if betting not in ("mixture", "agrapa", "hedged_capital"):
        raise ValueError("betting must be 'mixture', 'agrapa', or 'hedged_capital'")
    if type(compute_cs) is not bool:
        raise ValueError("compute_cs must be a boolean")
    if not lambdas:
        raise ValueError("lambdas must be non-empty")
    clean_lams = []
    for lam in lambdas:
        if isinstance(lam, bool) or not isinstance(lam, (int, float)) or not math.isfinite(lam) or not (0.0 < lam < 1.0):
            raise ValueError("every lambda must lie strictly in (0, 1)")
        clean_lams.append(float(lam))

    cleaned: list[float] = []
    for val in diffs:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("diffs entries must be finite numbers")
        fv = float(val)
        if fv < -1.0 - 1e-9 or fv > 1.0 + 1e-9:
            raise ValueError(f"diff entry {fv} outside [-1, 1]")
        cleaned.append(max(-1.0, min(1.0, fv)))

    one_sided_thresh = 1.0 / alpha
    two_sided_thresh = 2.0 / alpha
    log_thresh_two = math.log(two_sided_thresh)
    method_map = {
        "mixture": "mixture_betting_e_process",
        "agrapa": "agrapa_betting_e_process",
        "hedged_capital": "hedged_capital_e_process",
    }

    if not cleaned:
        return {
            "n_steps": 0,
            "null_mean": null_mean,
            "alpha": alpha,
            "betting": betting,
            "one_sided_threshold": round(one_sided_thresh, 4),
            "two_sided_threshold": round(two_sided_thresh, 4),
            "e_pos": 1.0,
            "e_neg": 1.0,
            "max_e_pos": 1.0,
            "max_e_neg": 1.0,
            "anytime_p_pos": 1.0,
            "anytime_p_neg": 1.0,
            "anytime_p_two_sided": 1.0,
            "stop_decision": "continue",
            "first_stop_step": None,
            "first_stop_decision": None,
            "confidence_sequence": {"lower": -1.0, "upper": 1.0, "empty": False, "alpha": alpha, "betting": betting} if compute_cs else None,
            "trajectory": [],
            "method": method_map[betting],
        }

    xs = [0.5 * (d + 1.0) for d in cleaned]
    m_0 = 0.5 * (null_mean + 1.0)
    cap = 0.75

    # Precompute strictly predictable prior moments before observing each step X_t
    mu_hats: list[float] = []
    sig2_hats: list[float] = []
    sum_x = 0.0
    sum_x2 = 0.0
    for k, x in enumerate(xs):
        mu_hat = (0.5 + sum_x) / (1.0 + k)
        ss_res = max(0.0, sum_x2 - 2.0 * mu_hat * sum_x + k * mu_hat * mu_hat)
        s2_hat = max(1e-6, (0.25 + ss_res) / (1.0 + k))
        mu_hats.append(mu_hat)
        sig2_hats.append(s2_hat)
        sum_x += x
        sum_x2 += x * x

    max_log_pos = 0.0
    max_log_neg = 0.0
    first_stop_step: int | None = None
    stop_decision = "continue"
    cum_sum = 0.0
    trajectory = []

    if betting == "mixture":
        log_pos = [0.0 for _ in clean_lams]
        log_neg = [0.0 for _ in clean_lams]
        scale_pos = 1.0 + null_mean
        scale_neg = 1.0 - null_mean
        for step, d in enumerate(cleaned, 1):
            cum_sum += d
            y_pos = max(-1.0, (d - null_mean) / scale_pos)
            y_neg = max(-1.0, (null_mean - d) / scale_neg)
            for k, lam in enumerate(clean_lams):
                log_pos[k] += math.log(1.0 + lam * y_pos)
                log_neg[k] += math.log(1.0 + lam * y_neg)
            cur_log_pos = _log_mean_exp(log_pos)
            cur_log_neg = _log_mean_exp(log_neg)
            if cur_log_pos > max_log_pos:
                max_log_pos = cur_log_pos
            if cur_log_neg > max_log_neg:
                max_log_neg = cur_log_neg
            if first_stop_step is None:
                if cur_log_pos >= log_thresh_two:
                    first_stop_step = step
                    stop_decision = "stop_supported"
                elif cur_log_neg >= log_thresh_two:
                    first_stop_step = step
                    stop_decision = "stop_regression"
            trajectory.append({
                "step": step,
                "e_pos": round(math.exp(min(cur_log_pos, 50.0)), 4),
                "e_neg": round(math.exp(min(cur_log_neg, 50.0)), 4),
                "cum_mean": round(cum_sum / step, 4),
            })
        final_log_pos = _log_mean_exp(log_pos)
        final_log_neg = _log_mean_exp(log_neg)
    else:
        cur_log_pos = 0.0
        cur_log_neg = 0.0
        hi_pos = cap / m_0
        lo_neg = -cap / (1.0 - m_0)
        c_log = 2.0 * math.log(2.0 / alpha)
        for step, (d, x, mu_hat, s2) in enumerate(zip(cleaned, xs, mu_hats, sig2_hats), 1):
            cum_sum += d
            if betting == "agrapa":
                diff = mu_hat - m_0
                lam_raw = diff / (s2 + diff * diff)
                lam_pos = min(hi_pos, max(0.0, lam_raw))
                lam_neg = max(lo_neg, min(0.0, lam_raw))
            else:
                v_t = math.sqrt(c_log / (step * s2))
                lam_pos = min(hi_pos, max(0.0, v_t))
                lam_neg = -min(-lo_neg, max(0.0, v_t))
            cur_log_pos += math.log(1.0 + lam_pos * (x - m_0))
            cur_log_neg += math.log(1.0 + lam_neg * (x - m_0))
            if cur_log_pos > max_log_pos:
                max_log_pos = cur_log_pos
            if cur_log_neg > max_log_neg:
                max_log_neg = cur_log_neg
            if first_stop_step is None:
                if cur_log_pos >= log_thresh_two:
                    first_stop_step = step
                    stop_decision = "stop_supported"
                elif cur_log_neg >= log_thresh_two:
                    first_stop_step = step
                    stop_decision = "stop_regression"
            trajectory.append({
                "step": step,
                "e_pos": round(math.exp(min(cur_log_pos, 50.0)), 4),
                "e_neg": round(math.exp(min(cur_log_neg, 50.0)), 4),
                "cum_mean": round(cum_sum / step, 4),
            })
        final_log_pos = cur_log_pos
        final_log_neg = cur_log_neg

    anytime_p_pos = min(1.0, math.exp(-max_log_pos))
    anytime_p_neg = min(1.0, math.exp(-max_log_neg))
    anytime_p_two = min(1.0, 2.0 * min(anytime_p_pos, anytime_p_neg))

    if final_log_neg >= log_thresh_two:
        current_decision = "stop_regression"
    elif final_log_pos >= log_thresh_two:
        current_decision = "stop_supported"
    else:
        current_decision = "continue"

    cs_out = (
        _invert_confidence_sequence(
            xs,
            mu_hats,
            sig2_hats,
            betting=betting,
            clean_lams=clean_lams,
            alpha=alpha,
        )
        if compute_cs
        else None
    )

    return {
        "n_steps": len(cleaned),
        "null_mean": null_mean,
        "alpha": alpha,
        "betting": betting,
        "one_sided_threshold": round(one_sided_thresh, 4),
        "two_sided_threshold": round(two_sided_thresh, 4),
        "e_pos": round(math.exp(min(final_log_pos, 50.0)), 4),
        "e_neg": round(math.exp(min(final_log_neg, 50.0)), 4),
        "max_e_pos": round(math.exp(min(max_log_pos, 50.0)), 4),
        "max_e_neg": round(math.exp(min(max_log_neg, 50.0)), 4),
        "anytime_p_pos": round(anytime_p_pos, 6),
        "anytime_p_neg": round(anytime_p_neg, 6),
        "anytime_p_two_sided": round(anytime_p_two, 6),
        "stop_decision": current_decision,
        "first_stop_step": first_stop_step,
        "first_stop_decision": stop_decision if first_stop_step is not None else None,
        "confidence_sequence": cs_out,
        "trajectory": trajectory,
        "method": method_map[betting],
    }


def benjamini_hochberg(p_values: dict[str, float], *, alpha: float = 0.05) -> dict:
    """Apply Benjamini-Hochberg step-up FDR control across named hypothesis tests."""
    if not isinstance(p_values, dict):
        raise ValueError("p_values must be a dict mapping metric name -> p-value")
    alpha = _require_open_unit_float(alpha, "alpha")
    cleaned: list[tuple[str, float]] = []
    for key, val in p_values.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("p_values keys must be non-empty strings")
        cleaned.append((key, _require_unit_closed_float(val, f"p_values[{key!r}]")))

    m = len(cleaned)
    if m == 0:
        return {"alpha": alpha, "m": 0, "rejected": [], "adjusted_p": {}, "method": "benjamini_hochberg"}

    ordered = sorted(cleaned, key=lambda kv: (kv[1], kv[0]))
    raw_adj = [min(1.0, p * m / (idx + 1)) for idx, (_, p) in enumerate(ordered)]
    mono = [0.0] * m
    running = 1.0
    for idx in range(m - 1, -1, -1):
        running = min(running, raw_adj[idx])
        mono[idx] = running

    adj_map_raw = {ordered[idx][0]: mono[idx] for idx in range(m)}
    rejected = [name for name, _ in cleaned if adj_map_raw[name] <= alpha + 1e-12]
    return {
        "alpha": alpha,
        "m": m,
        "rejected": rejected,
        "adjusted_p": {name: round(adj_map_raw[name], 6) for name, _ in cleaned},
        "method": "benjamini_hochberg",
    }


def e_benjamini_hochberg(e_values: dict[str, float], *, alpha: float = 0.05) -> dict:
    """Apply Wang & Ramdas (2022) e-BH step-up FDR control over nonnegative e-values."""
    if not isinstance(e_values, dict):
        raise ValueError("e_values must be a dict mapping metric name -> e-value")
    alpha = _require_open_unit_float(alpha, "alpha")
    cleaned: list[tuple[str, float]] = []
    for key, val in e_values.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("e_values keys must be non-empty strings")
        cleaned.append((key, _require_nonneg_float(val, f"e_values[{key!r}]")))

    m = len(cleaned)
    if m == 0:
        return {"alpha": alpha, "m": 0, "k_rejected": 0, "rejected": [], "adjusted_e_p": {}, "method": "e_benjamini_hochberg"}

    ordered_desc = sorted(cleaned, key=lambda kv: (-kv[1], kv[0]))
    k_star = 0
    for rank, (_, ev) in enumerate(ordered_desc, 1):
        if ev >= (m / (alpha * rank)) - 1e-12:
            k_star = rank

    raw_ep = [
        1.0 if ev <= 0.0 else min(1.0, m / (rank * ev))
        for rank, (_, ev) in enumerate(ordered_desc, 1)
    ]
    mono_ep = [1.0] * m
    running = 1.0
    for idx in range(m - 1, -1, -1):
        running = min(running, raw_ep[idx])
        mono_ep[idx] = running

    adj_ep_map = {ordered_desc[idx][0]: mono_ep[idx] for idx in range(m)}
    rejected_set = {name for name, _ in ordered_desc[:k_star]}
    rejected = [name for name, _ in cleaned if name in rejected_set]
    return {
        "alpha": alpha,
        "m": m,
        "k_rejected": k_star,
        "rejected": rejected,
        "adjusted_e_p": {name: round(adj_ep_map[name], 6) for name, _ in cleaned},
        "method": "e_benjamini_hochberg",
    }


def sign_symmetric_e_value(
    diffs: list[float],
    *,
    alpha: float = 0.05,
    lambdas: tuple[float, ...] = DEFAULT_E_LAMBDAS,
) -> dict:
    """Scale-invariant sign-symmetric test martingale over arbitrary paired differences z_t.

    Uses predictable normalization s_t = sqrt(sum_{j<t} z_j^2 / (t - 1)) so y_t = z_t / max(|z_t|, s_t)
    lies in [-1, 1], stays strictly conditional sign-symmetric under paired exchangeability, and
    remains invariant to positive unit rescaling.
    """
    if not isinstance(diffs, list):
        raise ValueError("diffs must be a list of finite numbers")
    alpha = _require_open_unit_float(alpha, "alpha")
    if not lambdas:
        raise ValueError("lambdas must be non-empty")
    clean_lams = []
    for lam in lambdas:
        if isinstance(lam, bool) or not isinstance(lam, (int, float)) or not math.isfinite(lam) or not (0.0 < lam < 1.0):
            raise ValueError("every lambda must lie strictly in (0, 1)")
        clean_lams.append(float(lam))

    cleaned: list[float] = []
    for val in diffs:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("diffs entries must be finite numbers")
        cleaned.append(float(val))

    if not cleaned:
        return {
            "n_steps": 0,
            "alpha": alpha,
            "e_pos": 1.0,
            "e_neg": 1.0,
            "e_two_sided": 1.0,
            "max_e_two_sided": 1.0,
            "anytime_p_two_sided": 1.0,
            "method": "sign_symmetric_e_value",
        }

    log_pos = [0.0 for _ in clean_lams]
    log_neg = [0.0 for _ in clean_lams]
    sum_z2 = 0.0
    max_log_two = 0.0
    for step, z in enumerate(cleaned, 1):
        s_t = math.sqrt(sum_z2 / (step - 1)) if (step > 1 and sum_z2 > 0.0) else 0.0
        y_t = 0.0 if z == 0.0 else z / max(abs(z), s_t)
        for k, lam in enumerate(clean_lams):
            log_pos[k] += math.log(1.0 + lam * y_t)
            log_neg[k] += math.log(1.0 - lam * y_t)
        cur_log_two = _log_mean_exp(log_pos + log_neg)
        if cur_log_two > max_log_two:
            max_log_two = cur_log_two
        sum_z2 += z * z

    final_log_pos = _log_mean_exp(log_pos)
    final_log_neg = _log_mean_exp(log_neg)
    final_log_two = _log_mean_exp(log_pos + log_neg)
    anytime_p_two = min(1.0, math.exp(-max_log_two))
    return {
        "n_steps": len(cleaned),
        "alpha": alpha,
        "e_pos": round(math.exp(min(final_log_pos, 50.0)), 4),
        "e_neg": round(math.exp(min(final_log_neg, 50.0)), 4),
        "e_two_sided": round(math.exp(min(final_log_two, 50.0)), 4),
        "max_e_two_sided": round(math.exp(min(max_log_two, 50.0)), 4),
        "anytime_p_two_sided": round(anytime_p_two, 6),
        "method": "sign_symmetric_e_value",
    }


def fisher_exact_distribution(a: int, b: int, c: int, d: int, *, max_bins: int = 41) -> dict:
    """Exact discrete hypergeometric probability support for 2x2 table [[a, b], [c, d]]."""
    for label, val in (("a", a), ("b", b), ("c", c), ("d", d)):
        _require_nonneg_int(val, label)
    row1 = a + b
    row2 = c + d
    col1 = a + c
    total = row1 + row2
    if total == 0:
        return {"observed_x": 0, "p_two_sided": 1.0, "bins": [{"x": 0, "prob": 1.0, "in_tail": True, "is_observed": True}]}
    denom = math.comb(total, col1)
    log_denom = math.log(denom)

    def numer(x: int) -> int:
        return math.comb(row1, x) * math.comb(row2, col1 - x)

    obs_num = numer(a)
    lo = max(0, col1 - row2)
    hi = min(row1, col1)
    tail_num = 0
    all_bins = []
    for x in range(lo, hi + 1):
        nx = numer(x)
        in_tail = nx <= obs_num
        if in_tail:
            tail_num += nx
        prob = math.exp(math.log(nx) - log_denom) if nx > 0 else 0.0
        all_bins.append({"x": x, "prob": round(prob, 6), "in_tail": in_tail, "is_observed": x == a})

    window_clipped = len(all_bins) > max_bins
    if window_clipped:
        # Keep a strictly contiguous window anchored around the null mode (including obs if within span)
        mode_idx = max(range(len(all_bins)), key=lambda i: all_bins[i]["prob"])
        obs_idx = next(i for i, b_item in enumerate(all_bins) if b_item["is_observed"])
        half = max_bins // 2
        if abs(obs_idx - mode_idx) < max_bins:
            center = (mode_idx + obs_idx) // 2
        else:
            center = mode_idx
        start = max(0, min(len(all_bins) - max_bins, center - half))
        display_bins = all_bins[start : start + max_bins]
    else:
        display_bins = all_bins

    p_val = 0.0 if tail_num <= 0 else (1.0 if tail_num >= denom else math.exp(math.log(tail_num) - log_denom))
    return {
        "observed_x": a,
        "expected_x": round((row1 * col1) / total, 2),
        "p_two_sided": round(min(1.0, p_val), 6),
        "support_range": [lo, hi],
        "window_clipped": window_clipped,
        "observed_in_window": any(b_item["is_observed"] for b_item in display_bins),
        "bins": display_bins,
    }


def paired_sign_flip_p(
    diffs: list[float],
    *,
    max_exact_n: int = 16,
    mc_resamples: int = 20000,
    seed: int = 0,
) -> dict:
    """Exact (or seeded Monte Carlo) paired sign-flip permutation test on independent units."""
    if not isinstance(diffs, list):
        raise ValueError("diffs must be a list of numbers")
    cleaned = []
    for val in diffs:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ValueError("diffs entries must be finite numbers")
        cleaned.append(float(val))
    n = len(cleaned)
    if n == 0:
        return {"n_units": 0, "mean_diff": None, "p_positive": 1.0, "p_two_sided": 1.0, "method": "exact"}
    obs = sum(cleaned) / n
    if n <= max_exact_n:
        method = "exact"
        ge = two = 0
        total = 1 << n
        for signs in itertools.product((-1.0, 1.0), repeat=n):
            mean_val = sum(s * d for s, d in zip(signs, cleaned)) / n
            if mean_val >= obs - 1e-12:
                ge += 1
            if abs(mean_val) >= abs(obs) - 1e-12:
                two += 1
        p_pos = ge / total
        p_two = two / total
    else:
        method = "monte_carlo"
        rng = random.Random(seed)
        ge = two = 0
        for _ in range(mc_resamples):
            mean_val = sum((1.0 if rng.getrandbits(1) else -1.0) * d for d in cleaned) / n
            if mean_val >= obs - 1e-12:
                ge += 1
            if abs(mean_val) >= abs(obs) - 1e-12:
                two += 1
        p_pos = (ge + 1) / (mc_resamples + 1)
        p_two = (two + 1) / (mc_resamples + 1)
    return {
        "n_units": n,
        "mean_diff": round(obs, 4),
        "p_positive": round(min(1.0, p_pos), 6),
        "p_two_sided": round(min(1.0, p_two), 6),
        "method": method,
    }


def fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Exact two-sided Fisher test p-value for a 2x2 table [[a, b], [c, d]]."""
    for label, val in (("a", a), ("b", b), ("c", c), ("d", d)):
        _require_nonneg_int(val, label)
    row1 = a + b
    row2 = c + d
    col1 = a + c
    total = row1 + row2
    if total == 0:
        return 1.0
    denom = math.comb(total, col1)

    def numer(x: int) -> int:
        return math.comb(row1, x) * math.comb(row2, col1 - x)

    obs_num = numer(a)
    lo = max(0, col1 - row2)
    hi = min(row1, col1)
    tail_num = sum(n for x in range(lo, hi + 1) if (n := numer(x)) <= obs_num)
    if tail_num <= 0:
        return 0.0
    if tail_num >= denom:
        return 1.0
    p_val = math.exp(math.log(tail_num) - math.log(denom))
    return round(min(1.0, p_val), 6)


def exact_ensemble_probs(
    hits_a: int,
    n_a: int,
    hits_b: int,
    n_b: int,
    *,
    draw: int = 4,
    mode: str = "pure",
) -> dict:
    """Exact hypergeometric catch probabilities for Arm A vs. Arm B (pure) or 50/50 A+B (hybrid)."""
    for label, val in (("hits_a", hits_a), ("n_a", n_a), ("hits_b", hits_b), ("n_b", n_b)):
        _require_nonneg_int(val, label)
    if hits_a > n_a or hits_b > n_b:
        raise ValueError("hits cannot exceed trials in exact_ensemble_probs")
    if mode not in ("pure", "hybrid"):
        raise ValueError("ensemble mode must be 'pure' or 'hybrid'")
    if type(draw) is not int or draw < 1:
        raise ValueError("ensemble draw must be a positive integer")
    if mode == "hybrid":
        if draw < 2 or draw % 2 != 0:
            raise ValueError("hybrid ensemble draw must be an even integer >= 2")
        half = draw // 2
        if n_a < draw or n_b < half:
            raise ValueError(
                f"insufficient trials for hybrid ensemble draw={draw}: arm_a={n_a} (need >= {draw}), arm_b={n_b} (need >= {half})"
            )
    else:
        if n_a < draw or n_b < draw:
            raise ValueError(
                f"insufficient trials for pure ensemble draw={draw}: arm_a={n_a}, arm_b={n_b} (need >= {draw})"
            )

    def _ratio(num: int, denom: int) -> float:
        if denom <= 0 or num <= 0:
            return 0.0
        if num >= denom:
            return 1.0
        return math.exp(math.log(num) - math.log(denom))

    def p_one(hits: int, total: int, k_draw: int, min_hits: int) -> float:
        denom = math.comb(total, k_draw)
        num = sum(
            math.comb(hits, i) * math.comb(total - hits, k_draw - i)
            for i in range(min_hits, min(hits, k_draw) + 1)
            if 0 <= k_draw - i <= total - hits
        )
        return _ratio(num, denom)

    def p_two(h1: int, n1: int, d1: int, h2: int, n2: int, d2: int, min_hits: int) -> float:
        denom = math.comb(n1, d1) * math.comb(n2, d2)
        num = 0
        for i in range(0, min(h1, d1) + 1):
            if not (0 <= d1 - i <= n1 - h1):
                continue
            w1 = math.comb(h1, i) * math.comb(n1 - h1, d1 - i)
            for j in range(0, min(h2, d2) + 1):
                if i + j < min_hits or not (0 <= d2 - j <= n2 - h2):
                    continue
                num += w1 * math.comb(h2, j) * math.comb(n2 - h2, d2 - j)
        return _ratio(num, denom)

    if mode == "hybrid":
        half = draw // 2
        return {
            "arm_a_p_any": round(p_one(hits_a, n_a, draw, 1), 4),
            "arm_a_p_2plus": round(p_one(hits_a, n_a, draw, 2), 4),
            "hybrid_ab_p_any": round(p_two(hits_a, n_a, half, hits_b, n_b, half, 1), 4),
            "hybrid_ab_p_2plus": round(p_two(hits_a, n_a, half, hits_b, n_b, half, 2), 4),
        }
    return {
        "arm_a_p_any": round(p_one(hits_a, n_a, draw, 1), 4),
        "arm_a_p_2plus": round(p_one(hits_a, n_a, draw, 2), 4),
        "arm_b_p_any": round(p_one(hits_b, n_b, draw, 1), 4),
        "arm_b_p_2plus": round(p_one(hits_b, n_b, draw, 2), 4),
    }


def _round_cost(val: float) -> float:
    if val == 0.0:
        return 0.0
    if abs(val) < 1e-3:
        return float(f"{val:.6g}")
    return round(val, 4)


COST_PRICING_KEYS = frozenset({
    "input_per_1m",
    "cached_input_per_1m",
    "cache_write_per_1m",
    "output_per_1m",
    "reasoning_per_1m",
})
COST_COMPONENT_KEYS = frozenset({
    "usd",
    "input_tokens",
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
})
_TOKEN_COMPONENT_FIELDS = (
    "input_tokens",
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)


def _parse_cost_pricing(raw: object) -> dict[str, dict[str, float]]:
    """Validate optional per-provider token pricing map (USD per 1M tokens)."""
    if not isinstance(raw, dict):
        raise ValueError("cost.pricing must be an object mapping provider names to rate objects")
    pricing: dict[str, dict[str, float]] = {}
    for raw_provider, raw_rates in raw.items():
        if not isinstance(raw_provider, str) or not raw_provider.strip():
            raise ValueError("cost.pricing keys must be non-empty provider names")
        provider = raw_provider.strip()
        if provider in pricing:
            raise ValueError(f"duplicate provider in cost.pricing after stripping: {provider!r}")
        if not isinstance(raw_rates, dict) or not raw_rates:
            raise ValueError(f"cost.pricing[{provider!r}] must be a non-empty object")
        unknown = set(raw_rates) - COST_PRICING_KEYS
        if unknown:
            raise ValueError(f"cost.pricing[{provider!r}] has unknown rate key(s): {sorted(unknown)}")
        pricing[provider] = {
            k: _require_nonneg_float(v, f"cost.pricing[{provider!r}].{k}")
            for k, v in raw_rates.items()
        }
    return pricing


def _parse_provider_breakdown(
    raw: object,
    pricing: dict[str, dict[str, float]],
    label: str,
) -> dict[str, dict]:
    """Normalize per-provider cost & token usage and resolve USD where possible."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{label} must be a non-empty object mapping provider names to usage objects")
    normalized: dict[str, dict] = {}
    for raw_provider, comp in raw.items():
        if not isinstance(raw_provider, str) or not raw_provider.strip():
            raise ValueError(f"{label} provider keys must be non-empty strings")
        provider = raw_provider.strip()
        if provider in normalized:
            raise ValueError(f"{label} has duplicate provider after stripping: {provider!r}")
        if not isinstance(comp, dict) or not comp:
            raise ValueError(f"{label}[{provider!r}] must be a non-empty object")
        unknown = set(comp) - COST_COMPONENT_KEYS
        if unknown:
            raise ValueError(f"{label}[{provider!r}] has unknown field(s): {sorted(unknown)}")

        parsed_usd = (
            _require_nonneg_float(comp["usd"], f"{label}[{provider!r}].usd")
            if "usd" in comp and comp["usd"] is not None
            else None
        )
        tokens = {
            field: (
                _require_nonneg_int(comp[field], f"{label}[{provider!r}].{field}")
                if field in comp and comp[field] is not None
                else None
            )
            for field in _TOKEN_COMPONENT_FIELDS
        }
        cached = tokens["cached_input_tokens"] or 0
        if tokens["uncached_input_tokens"] is not None:
            uncached = tokens["uncached_input_tokens"]
            total_input = uncached + cached
            if tokens["input_tokens"] is not None and tokens["input_tokens"] != total_input:
                raise ValueError(
                    f"{label}[{provider!r}] input_tokens ({tokens['input_tokens']}) != "
                    f"uncached_input_tokens + cached_input_tokens ({total_input})"
                )
        elif tokens["input_tokens"] is not None:
            total_input = tokens["input_tokens"]
            if cached > total_input:
                raise ValueError(
                    f"{label}[{provider!r}] cached_input_tokens ({cached}) exceeds input_tokens ({total_input})"
                )
            uncached = total_input - cached
        else:
            uncached = 0
            total_input = cached

        cache_write = tokens["cache_write_tokens"] or 0
        output_tok = tokens["output_tokens"] or 0
        reasoning_tok = tokens["reasoning_tokens"] or 0
        total_tokens = total_input + cache_write + output_tok + reasoning_tok

        if parsed_usd is not None:
            usd: float | None = parsed_usd
            priced = True
            source = "direct_usd"
        elif total_tokens == 0:
            usd = 0.0
            priced = True
            source = "zero_usage"
        elif provider in pricing:
            rates = pricing[provider]
            required_rates = (
                ("input_per_1m", uncached),
                ("cached_input_per_1m", cached),
                ("cache_write_per_1m", cache_write),
                ("output_per_1m", output_tok),
                ("reasoning_per_1m", reasoning_tok),
            )
            for rate_key, count in required_rates:
                if count > 0 and rate_key not in rates:
                    raise ValueError(
                        f"{label}[{provider!r}] has {rate_key.replace('_per_1m', '')} tokens ({count}) "
                        f"but cost.pricing[{provider!r}] omits '{rate_key}'"
                    )
            usd = (
                uncached * rates.get("input_per_1m", 0.0)
                + cached * rates.get("cached_input_per_1m", 0.0)
                + cache_write * rates.get("cache_write_per_1m", 0.0)
                + output_tok * rates.get("output_per_1m", 0.0)
                + reasoning_tok * rates.get("reasoning_per_1m", 0.0)
            ) / 1_000_000.0
            priced = True
            source = "token_pricing"
        else:
            usd = None
            priced = False
            source = "unpriced"

        normalized[provider] = {
            "usd": usd,
            "priced": priced,
            "source": source,
            "input_tokens": total_input,
            "uncached_input_tokens": uncached,
            "cached_input_tokens": cached,
            "cache_write_tokens": cache_write,
            "output_tokens": output_tok,
            "reasoning_tokens": reasoning_tok,
        }
    return normalized


def _require_single_line_text(value: object, label: str, *, allow_leading_dash: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if any(ch in value for ch in _LINE_BOUNDARIES):
        raise ValueError(f"{label} must be a single line")
    cleaned = value.strip()
    if not allow_leading_dash and cleaned.startswith("-"):
        raise ValueError(f"{label} must not start with '-'")
    return cleaned


def _validate_explicit_model(value: object, label: str) -> str:
    cleaned = _require_single_line_text(value, label)
    low = cleaned.lower()
    if low.startswith("inherit:"):
        suffix = cleaned.split(":", 1)[1].strip()
        if (
            not suffix
            or suffix.startswith("-")
            or suffix.lower().startswith("inherit:")
            or suffix.lower() in DISALLOWED_MODEL_NAMES
        ):
            raise ValueError(
                f"{label} must identify an explicit model ID after 'inherit:', got {cleaned!r}"
            )
        return "inherit:" + suffix
    if low in DISALLOWED_MODEL_NAMES:
        raise ValueError(
            f"{label} must specify an explicit model ID rather than a bare harness or placeholder ({cleaned!r})"
        )
    return cleaned


def _parse_model_spec_entry(entry: object, label: str) -> dict:
    if not isinstance(entry, dict) or not entry:
        raise ValueError(f"{label} entries must be non-empty objects")
    unknown = set(entry) - _MODEL_SPEC_KEYS
    if unknown:
        raise ValueError(f"{label} has unknown key(s): {sorted(unknown)}")
    provider = _require_single_line_text(entry.get("provider"), f"{label}.provider")
    if provider.lower() in DISALLOWED_PROVIDER_NAMES:
        raise ValueError(f"{label}.provider must identify a concrete provider, got {provider!r}")
    model_id = _validate_explicit_model(entry.get("model_id"), f"{label}.model_id")
    out: dict = {
        "provider": provider,
        "model_id": model_id,
    }
    raw_effort = entry.get("reasoning_effort")
    if raw_effort is not None:
        effort = _require_single_line_text(raw_effort, f"{label}.reasoning_effort")
        out["reasoning_effort"] = effort.lower()
    raw_role = entry.get("role")
    if raw_role is not None:
        role = _require_single_line_text(raw_role, f"{label}.role")
        out["role"] = role.lower()
    raw_count = entry.get("count")
    if raw_count is not None:
        if type(raw_count) is not int or raw_count < 1:
            raise ValueError(f"{label}.count must be a positive integer")
        out["count"] = raw_count
    else:
        out["count"] = 1
    return out


def _parse_arm_model_spec(raw: object, label: str) -> list[dict]:
    if isinstance(raw, dict):
        return [_parse_model_spec_entry(raw, label)]
    if isinstance(raw, list) and raw:
        return [_parse_model_spec_entry(item, f"{label}[{idx}]") for idx, item in enumerate(raw)]
    raise ValueError(f"{label} must be a model object or a non-empty list of model objects")


PREFLIGHT_REQUIRED_KEYS = frozenset({
    "arm_a_search_denials",
    "arm_b_search_denials",
    "snapshot_mutated",
    "unexpected_mcp_calls",
    "unexpected_hooks",
})
PREFLIGHT_KEYS = PREFLIGHT_REQUIRED_KEYS | frozenset({
    "harness",
    "tool_asymmetry",
})


def _parse_preflight_metadata(raw: object) -> dict:
    """Validate optional clean-room harness parity preflight telemetry."""
    if raw is None:
        return {
            "present": False,
            "passed": None,
            "arm_a_search_denials": None,
            "arm_b_search_denials": None,
            "snapshot_mutated": None,
            "unexpected_mcp_calls": None,
            "unexpected_hooks": None,
            "harness": None,
            "tool_asymmetry": None,
            "release_gate_issues": [],
        }
    if not isinstance(raw, dict):
        raise ValueError("results.preflight must be an object")
    unknown = sorted(set(raw) - PREFLIGHT_KEYS)
    if unknown:
        raise ValueError(f"results.preflight contains unknown key(s): {', '.join(unknown)}")
    missing = sorted(PREFLIGHT_REQUIRED_KEYS - set(raw))
    if missing:
        raise ValueError(f"results.preflight is missing required key(s): {', '.join(missing)}")
    counts: dict[str, int] = {}
    for key in ("arm_a_search_denials", "arm_b_search_denials", "unexpected_mcp_calls", "unexpected_hooks"):
        val = raw[key]
        _require_nonneg_int(val, f"results.preflight.{key}")
        counts[key] = int(val)
    snap = raw["snapshot_mutated"]
    if type(snap) is not bool:
        raise ValueError("results.preflight.snapshot_mutated must be a boolean")
    harness = raw.get("harness")
    if harness is not None:
        harness = _require_single_line_text(harness, "results.preflight.harness")
    tool_asymmetry = raw.get("tool_asymmetry")
    if tool_asymmetry is not None:
        if not isinstance(tool_asymmetry, str):
            raise ValueError("results.preflight.tool_asymmetry must be a string")
        tool_asymmetry = tool_asymmetry.strip() or None
    rg_issues: list[str] = []
    if counts["arm_a_search_denials"] > 0:
        rg_issues.append(
            f"preflight recorded {counts['arm_a_search_denials']} unintended Arm A search denial(s); "
            "fix read-only baseline tool parity before gating"
        )
    if counts["arm_b_search_denials"] > 0:
        rg_issues.append(
            f"preflight recorded {counts['arm_b_search_denials']} unintended Arm B search denial(s); "
            "fix read-only candidate tool parity before gating"
        )
    if snap:
        rg_issues.append(
            "preflight detected target snapshot mutation; isolate read-only benchmark runs before gating"
        )
    if counts["unexpected_mcp_calls"] > 0:
        rg_issues.append(
            f"preflight recorded {counts['unexpected_mcp_calls']} unexpected MCP tool call(s); "
            "disable external MCP servers before gating"
        )
    if counts["unexpected_hooks"] > 0:
        rg_issues.append(
            f"preflight recorded {counts['unexpected_hooks']} unexpected hook execution(s); "
            "isolate hooks before gating"
        )
    return {
        "present": True,
        "passed": not rg_issues,
        "arm_a_search_denials": counts["arm_a_search_denials"],
        "arm_b_search_denials": counts["arm_b_search_denials"],
        "snapshot_mutated": snap,
        "unexpected_mcp_calls": counts["unexpected_mcp_calls"],
        "unexpected_hooks": counts["unexpected_hooks"],
        "harness": harness,
        "tool_asymmetry": tool_asymmetry,
        "release_gate_issues": rg_issues,
    }


def _canonical_model_signature(entries: list[dict]) -> list[tuple[tuple[str, str, str, str], int]]:
    counts: dict[tuple[str, str, str, str], int] = {}
    for entry in entries:
        key = (
            str(entry.get("role") or ""),
            str(entry["provider"]).lower(),
            str(entry["model_id"]).lower(),
            str(entry.get("reasoning_effort") or "").lower(),
        )
        counts[key] = counts.get(key, 0) + int(entry.get("count", 1))
    return sorted(counts.items())


def _breakdowns_equal(left: dict[str, dict], right: dict[str, dict]) -> bool:
    if set(left) != set(right):
        return False
    for provider in left:
        la, rb = left[provider], right[provider]
        if la["priced"] != rb["priced"] or la["source"] != rb["source"]:
            return False
        if (la["usd"] is None) != (rb["usd"] is None):
            return False
        if la["usd"] is not None and not math.isclose(la["usd"], rb["usd"], rel_tol=1e-9, abs_tol=1e-9):
            return False
        for field in _TOKEN_COMPONENT_FIELDS:
            if la[field] != rb[field]:
                return False
    return True


def _extract_row_breakdown(
    row: dict,
    pricing: dict[str, dict[str, float]],
    row_label: str,
) -> tuple[dict[str, dict], dict[str, dict]] | None:
    raw_a = row.get("arm_a_cost_breakdown")
    raw_b = row.get("arm_b_cost_breakdown")
    if (raw_a is None) != (raw_b is None):
        raise ValueError(f"{row_label} must provide both arm_a_cost_breakdown and arm_b_cost_breakdown together")
    if raw_a is None:
        return None
    return (
        _parse_provider_breakdown(raw_a, pricing, f"{row_label} arm_a_cost_breakdown"),
        _parse_provider_breakdown(raw_b, pricing, f"{row_label} arm_b_cost_breakdown"),
    )


def _summarize_provider_breakdowns(
    entries: list[tuple[str, dict[str, dict], dict[str, dict]]],
) -> dict:
    """Summarize per-provider USD spend, token means, and pricing completeness across cases."""
    n = len(entries)
    if n == 0:
        return {"n_cases": 0, "providers": {}}

    providers_seen: list[str] = sorted(
        {prov for (_, bd_a, bd_b) in entries for prov in (*bd_a, *bd_b)}
    )
    providers_out: dict[str, dict] = {}
    priced_total_a = 0.0
    priced_total_b = 0.0
    arm_a_complete = True
    arm_b_complete = True

    for prov in providers_seen:
        arm_data: dict[str, dict] = {}
        for arm_idx, arm_key in ((1, "arm_a"), (2, "arm_b")):
            rows = [entry[arm_idx][prov] for entry in entries if prov in entry[arm_idx]]
            priced_ok = all(r["priced"] for r in rows)
            usd_vals = [float(r["usd"]) for r in rows if r["priced"] and r["usd"] is not None]
            sources = sorted({r["source"] for r in rows if r["source"] != "zero_usage"})
            if not priced_ok:
                if arm_key == "arm_a":
                    arm_a_complete = False
                else:
                    arm_b_complete = False
                usd_total = None
                usd_mean = None
            else:
                usd_total = sum(usd_vals)
                usd_mean = usd_total / n
                if arm_key == "arm_a":
                    priced_total_a += usd_total
                else:
                    priced_total_b += usd_total
            arm_data[arm_key] = {
                "priced": priced_ok,
                "pricing_sources": sources,
                "usd_total": _round_cost(usd_total) if usd_total is not None else None,
                "usd_mean": _round_cost(usd_mean) if usd_mean is not None else None,
                "tokens_mean": {
                    field: round(sum(r[field] for r in rows) / n, 1)
                    for field in _TOKEN_COMPONENT_FIELDS
                },
            }
        providers_out[prov] = {
            "arm_a_priced": arm_data["arm_a"]["priced"],
            "arm_b_priced": arm_data["arm_b"]["priced"],
            "arm_a_pricing_sources": arm_data["arm_a"]["pricing_sources"],
            "arm_b_pricing_sources": arm_data["arm_b"]["pricing_sources"],
            "arm_a_usd_mean": arm_data["arm_a"]["usd_mean"],
            "arm_b_usd_mean": arm_data["arm_b"]["usd_mean"],
            "arm_a_usd_total": arm_data["arm_a"]["usd_total"],
            "arm_b_usd_total": arm_data["arm_b"]["usd_total"],
            "arm_a_input_tokens_mean": arm_data["arm_a"]["tokens_mean"]["input_tokens"],
            "arm_b_input_tokens_mean": arm_data["arm_b"]["tokens_mean"]["input_tokens"],
            "arm_a_uncached_input_tokens_mean": arm_data["arm_a"]["tokens_mean"]["uncached_input_tokens"],
            "arm_b_uncached_input_tokens_mean": arm_data["arm_b"]["tokens_mean"]["uncached_input_tokens"],
            "arm_a_cached_input_tokens_mean": arm_data["arm_a"]["tokens_mean"]["cached_input_tokens"],
            "arm_b_cached_input_tokens_mean": arm_data["arm_b"]["tokens_mean"]["cached_input_tokens"],
            "arm_a_cache_write_tokens_mean": arm_data["arm_a"]["tokens_mean"]["cache_write_tokens"],
            "arm_b_cache_write_tokens_mean": arm_data["arm_b"]["tokens_mean"]["cache_write_tokens"],
            "arm_a_output_tokens_mean": arm_data["arm_a"]["tokens_mean"]["output_tokens"],
            "arm_b_output_tokens_mean": arm_data["arm_b"]["tokens_mean"]["output_tokens"],
            "arm_a_reasoning_tokens_mean": arm_data["arm_a"]["tokens_mean"]["reasoning_tokens"],
            "arm_b_reasoning_tokens_mean": arm_data["arm_b"]["tokens_mean"]["reasoning_tokens"],
        }

    return {
        "n_cases": n,
        "arm_a_complete": arm_a_complete,
        "arm_b_complete": arm_b_complete,
        "arm_a_priced_usd_mean": _round_cost(priced_total_a / n),
        "arm_b_priced_usd_mean": _round_cost(priced_total_b / n),
        "arm_a_priced_usd_total": _round_cost(priced_total_a),
        "arm_b_priced_usd_total": _round_cost(priced_total_b),
        "providers": providers_out,
    }


def _summarize_per_case_cost(items: list[tuple[str, float, float]]) -> tuple[dict, dict]:
    """Return (serialized_summary, raw_unrounded_stats) using scale-invariant symmetric relative diffs."""
    if not items:
        return {"n_cases": 0}, {"n_cases": 0}
    a_vals = [a for (_, a, _) in items]
    b_vals = [b for (_, _, b) in items]
    raw_diffs = [a - b for (_, a, b) in items]
    # Scale-invariant antisymmetric per-case reduction in [-1, 1] so every case gets an equal vote
    # and exact sign-flip symmetry holds under H0: A == B regardless of baseline scale.
    scaled_diffs = [((a - b) / max(a, b)) if max(a, b) > 0.0 else 0.0 for (_, a, b) in items]
    a_mean = sum(a_vals) / len(a_vals)
    b_mean = sum(b_vals) / len(b_vals)
    mean_red = a_mean - b_mean
    mean_red_pct = (mean_red / a_mean) if a_mean > 0.0 else None
    rel_reds = [(a - b) / a for (_, a, b) in items if a > 0.0]
    med_red_pct = float(median(rel_reds)) if rel_reds else None
    med_scaled = float(median(scaled_diffs))
    sf = paired_sign_flip_p(scaled_diffs)
    tol = 1e-12 * max(max(a, b) for (_, a, b) in items)
    serialized = {
        "n_cases": len(items),
        "arm_a_mean": _round_cost(a_mean),
        "arm_b_mean": _round_cost(b_mean),
        "arm_a_median": _round_cost(float(median(a_vals))),
        "arm_b_median": _round_cost(float(median(b_vals))),
        "mean_reduction": _round_cost(mean_red),
        "mean_reduction_pct": round(mean_red_pct, 4) if mean_red_pct is not None else None,
        "median_reduction_pct": round(med_red_pct, 4) if med_red_pct is not None else None,
        "sign_flip": sf,
        "improved": sum(1 for d in raw_diffs if d > tol),
        "regressed": sum(1 for d in raw_diffs if d < -tol),
        "tied": sum(1 for d in raw_diffs if abs(d) <= tol),
    }
    raw = {
        "n_cases": len(items),
        "arm_a_mean": a_mean,
        "arm_b_mean": b_mean,
        "mean_reduction": mean_red,
        "mean_reduction_pct": mean_red_pct,
        "median_reduction_pct": med_red_pct,
        "median_scaled_diff": med_scaled,
        "scaled_diffs": scaled_diffs,
        "sign_flip": sf,
    }
    return serialized, raw


def score_ab(
    results: dict,
    *,
    min_replicates: int = DEFAULT_MIN_REPLICATES,
    ensemble_draw: int | None = None,
    ensemble_mode: str = "pure",
    non_inferiority_margin: float | None = None,
    min_cost_reduction: float = DEFAULT_MIN_COST_REDUCTION,
    alpha: float = 0.05,
    suite_role: str | None = None,
    betting: str = "mixture",
    f_beta: float = 1.0,
    guardrail_non_inferiority_margin: float = DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN,
) -> dict:
    """Score multi-replicate A vs. B results with exact statistics, power, non-inferiority, and e-values."""
    if not isinstance(results, dict):
        raise ValueError("results must be a JSON object")
    if type(min_replicates) is not int or min_replicates < 1:
        raise ValueError("min_replicates must be >= 1")
    alpha = _require_open_unit_float(alpha, "alpha")
    if isinstance(f_beta, bool) or not isinstance(f_beta, (int, float)) or not math.isfinite(f_beta) or float(f_beta) <= 0.0:
        raise ValueError("f_beta must be a positive finite number")
    f_beta = float(f_beta)
    if betting not in ("mixture", "agrapa", "hedged_capital"):
        raise ValueError("betting must be 'mixture', 'agrapa', or 'hedged_capital'")
    raw_suite_role = results.get("suite_role")
    if raw_suite_role is not None and raw_suite_role not in ("dev_diagnostic", "release_gate"):
        raise ValueError("results.suite_role must be 'dev_diagnostic' or 'release_gate'")
    if suite_role is not None and suite_role not in ("dev_diagnostic", "release_gate"):
        raise ValueError("suite_role must be 'dev_diagnostic' or 'release_gate'")
    resolved_suite_role = suite_role if suite_role is not None else (raw_suite_role or "dev_diagnostic")
    if non_inferiority_margin is not None:
        if (
            isinstance(non_inferiority_margin, bool)
            or not isinstance(non_inferiority_margin, (int, float))
            or not math.isfinite(non_inferiority_margin)
            or not (0.0 < float(non_inferiority_margin) <= 0.5)
        ):
            raise ValueError("non_inferiority_margin must lie in (0.0, 0.5]")
        non_inferiority_margin = float(non_inferiority_margin)
    min_cost_reduction = _require_open_unit_float(min_cost_reduction, "min_cost_reduction")
    guardrail_margin = _require_guardrail_margin(guardrail_non_inferiority_margin)
    defects = results.get("defects")
    if not isinstance(defects, list) or not defects:
        raise ValueError("results.defects must be a non-empty list")

    guardrails_raw = results.get("guardrails")
    if guardrails_raw is None:
        guardrails: dict = {}
    elif isinstance(guardrails_raw, dict):
        guardrails = guardrails_raw
    else:
        raise ValueError("results.guardrails must be an object")

    raw_comparison_type = results.get("comparison_type")
    if raw_comparison_type is not None:
        if not isinstance(raw_comparison_type, str) or raw_comparison_type not in VALID_COMPARISON_TYPES:
            raise ValueError(
                f"results.comparison_type must be one of {sorted(VALID_COMPARISON_TYPES)}, got {raw_comparison_type!r}"
            )
    raw_arm_a_model = results.get("arm_a_model")
    raw_arm_b_model = results.get("arm_b_model")
    if (raw_arm_a_model is None) != (raw_arm_b_model is None):
        raise ValueError("results must provide both arm_a_model and arm_b_model together")
    arm_a_models = _parse_arm_model_spec(raw_arm_a_model, "results.arm_a_model") if raw_arm_a_model is not None else None
    arm_b_models = _parse_arm_model_spec(raw_arm_b_model, "results.arm_b_model") if raw_arm_b_model is not None else None
    models_present = arm_a_models is not None and arm_b_models is not None
    models_match = (
        _canonical_model_signature(arm_a_models) == _canonical_model_signature(arm_b_models)
        if models_present
        else None
    )
    model_rg_issues: list[str] = []
    if not models_present:
        model_rg_issues.append(
            "release_gate requires explicit arm_a_model and arm_b_model metadata (provider, model_id, optional reasoning_effort)"
        )
    if raw_comparison_type is None:
        model_rg_issues.append(
            "release_gate requires comparison_type ('skill_or_prompt' or 'model_or_config')"
        )
    if models_present and raw_comparison_type == "skill_or_prompt" and models_match is False:
        model_rg_issues.append(
            "release_gate forbids comparison_type='skill_or_prompt' when arm_a_model and arm_b_model differ; "
            "use matched arms or set comparison_type='model_or_config'"
        )
    model_provenance = {
        "present": models_present,
        "comparison_type": raw_comparison_type,
        "arm_a_model": arm_a_models,
        "arm_b_model": arm_b_models,
        "models_match": models_match,
        "release_gate_issues": model_rg_issues,
    }
    preflight_audit = _parse_preflight_metadata(results.get("preflight"))

    cost_raw = results.get("cost")
    cost_a = cost_b = cost_reduction_pct = raw_cost_reduction_pct = None
    cost_metric = "cost"
    cost_unit = ""
    cost_metric_explicit = False
    cost_unit_explicit = False
    cost_pricing: dict[str, dict[str, float]] = {}
    agg_providers: tuple[dict[str, dict], dict[str, dict]] | None = None
    if cost_raw is not None:
        if not isinstance(cost_raw, dict):
            raise ValueError("results.cost must be an object")
        if cost_raw.get("pricing") is not None:
            cost_pricing = _parse_cost_pricing(cost_raw["pricing"])
        raw_ca = cost_raw.get("arm_a_cost")
        raw_cb = cost_raw.get("arm_b_cost")
        if (raw_ca is None) != (raw_cb is None):
            raise ValueError("results.cost must provide both arm_a_cost and arm_b_cost")
        if raw_ca is not None:
            for lbl, v in (("cost.arm_a_cost", raw_ca), ("cost.arm_b_cost", raw_cb)):
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or float(v) <= 0.0:
                    raise ValueError(f"{lbl} must be a positive finite number")
            cost_a = float(raw_ca)
            cost_b = float(raw_cb)
            raw_cost_reduction_pct = (cost_a - cost_b) / cost_a
            cost_reduction_pct = round(raw_cost_reduction_pct, 4)
        raw_pa = cost_raw.get("arm_a_providers")
        raw_pb = cost_raw.get("arm_b_providers")
        if (raw_pa is None) != (raw_pb is None):
            raise ValueError("results.cost must provide both arm_a_providers and arm_b_providers together")
        if raw_pa is not None:
            agg_providers = (
                _parse_provider_breakdown(raw_pa, cost_pricing, "cost.arm_a_providers"),
                _parse_provider_breakdown(raw_pb, cost_pricing, "cost.arm_b_providers"),
            )
        if cost_raw.get("metric") is not None:
            if not isinstance(cost_raw["metric"], str) or not cost_raw["metric"].strip():
                raise ValueError("cost.metric must be a non-empty string")
            cost_metric = cost_raw["metric"].strip()
            cost_metric_explicit = True
        if cost_raw.get("unit") is not None:
            if not isinstance(cost_raw["unit"], str):
                raise ValueError("cost.unit must be a string")
            cost_unit = cost_raw["unit"].strip()
            cost_unit_explicit = True

    per_defect = []
    raw_defect_rows = []
    min_n_a = min_n_b = None
    seen_case_splits: dict[str, str] = {}
    seen_pairs: set[tuple[str, str]] = set()
    case_runs_a: dict[str, int] = {}
    case_runs_b: dict[str, int] = {}
    case_fps: dict[str, tuple[str, int, int]] = {}
    case_costs: dict[str, tuple[str, float, float]] = {}
    case_breakdowns: dict[str, tuple[str, dict[str, dict], dict[str, dict]]] = {}
    clean_case_breakdowns: dict[str, tuple[str, dict[str, dict], dict[str, dict]]] = {}
    cost_from_breakdown = False
    unpriced_a: set[str] = set()
    unpriced_b: set[str] = set()
    has_ctx_flag = False
    has_custom_weights = False
    item_diag_items: list[dict] = []
    item_status_counts: Counter[str] = Counter()
    for idx, row in enumerate(defects):
        if not isinstance(row, dict):
            raise ValueError(f"defect row {idx} must be an object")
        cid = row.get("case")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"defect row {idx} must provide a non-empty string 'case'")
        cid = cid.strip()
        dk = row.get("defect")
        if not isinstance(dk, str) or not dk.strip():
            raise ValueError(f"defect row {idx} must provide a non-empty string 'defect'")
        dk = dk.strip()
        split = row.get("split")
        if split not in ("dev", "heldout"):
            raise ValueError(f"defect {cid}/{dk} split must be 'dev' or 'heldout'")
        if cid in seen_case_splits and seen_case_splits[cid] != split:
            raise ValueError(f"case {cid!r} appears in both '{seen_case_splits[cid]}' and '{split}' splits")
        seen_case_splits[cid] = split
        if (cid, dk) in seen_pairs:
            raise ValueError(f"duplicate (case, defect) row: ({cid!r}, {dk!r})")
        seen_pairs.add((cid, dk))
        h_a, n_a = row.get("arm_a_hits"), row.get("arm_a_trials")
        h_b, n_b = row.get("arm_b_hits"), row.get("arm_b_trials")
        for label, val in (("arm_a_hits", h_a), ("arm_a_trials", n_a), ("arm_b_hits", h_b), ("arm_b_trials", n_b)):
            _require_nonneg_int(val, f"defect {cid}/{dk} {label}")
        if n_a == 0 or n_b == 0 or h_a > n_a or h_b > n_b:
            raise ValueError(f"defect {cid}/{dk} has invalid hits/trials counts")
        min_n_a = n_a if min_n_a is None else min(min_n_a, n_a)
        min_n_b = n_b if min_n_b is None else min(min_n_b, n_b)
        case_runs_a[cid] = max(case_runs_a.get(cid, 0), n_a)
        case_runs_b[cid] = max(case_runs_b.get(cid, 0), n_b)

        ctx_ok = row.get("context_sufficient")
        if ctx_ok is not None:
            if type(ctx_ok) is not bool:
                raise ValueError(f"defect {cid}/{dk} context_sufficient must be a boolean")
            has_ctx_flag = True
        lang = row.get("lang")
        if lang is not None:
            if not isinstance(lang, str) or not lang.strip():
                raise ValueError(f"defect {cid}/{dk} lang must be a non-empty string")
            lang = lang.strip()
        category = row.get("category")
        if category is not None:
            if not isinstance(category, str) or not category.strip():
                raise ValueError(f"defect {cid}/{dk} category must be a non-empty string")
            category = category.strip()
        severity = row.get("severity")
        if severity is not None:
            if not isinstance(severity, str) or severity not in SEVERITY_WEIGHTS:
                raise ValueError(f"defect {cid}/{dk} severity must be one of {tuple(SEVERITY_WEIGHTS)}")
        raw_weight = row.get("weight")
        if raw_weight is not None:
            if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)) or not math.isfinite(raw_weight) or float(raw_weight) <= 0.0:
                raise ValueError(f"defect {cid}/{dk} weight must be a positive finite number")
            row_weight = float(raw_weight)
            has_custom_weights = True
        elif severity is not None:
            row_weight = SEVERITY_WEIGHTS[severity]
            has_custom_weights = True
        else:
            row_weight = 1.0
        row_fp_a = row.get("arm_a_fp")
        row_fp_b = row.get("arm_b_fp")
        if (row_fp_a is None) != (row_fp_b is None):
            raise ValueError(f"defect {cid}/{dk} must provide both arm_a_fp and arm_b_fp together")
        if row_fp_a is not None:
            _require_nonneg_int(row_fp_a, f"defect {cid}/{dk} arm_a_fp")
            _require_nonneg_int(row_fp_b, f"defect {cid}/{dk} arm_b_fp")
            if cid in case_fps and (case_fps[cid][1], case_fps[cid][2]) != (row_fp_a, row_fp_b):
                raise ValueError(f"case {cid!r} has conflicting per-case arm_a_fp/arm_b_fp counts across defects")
            case_fps[cid] = (split, row_fp_a, row_fp_b)
        row_cost_a = row.get("arm_a_cost")
        row_cost_b = row.get("arm_b_cost")
        if (row_cost_a is None) != (row_cost_b is None):
            raise ValueError(f"defect {cid}/{dk} must provide both arm_a_cost and arm_b_cost together")
        if row_cost_a is not None:
            ca = _require_nonneg_float(row_cost_a, f"defect {cid}/{dk} arm_a_cost")
            cb = _require_nonneg_float(row_cost_b, f"defect {cid}/{dk} arm_b_cost")
            row_cost_a, row_cost_b = ca, cb
        row_bd = _extract_row_breakdown(row, cost_pricing, f"defect {cid}/{dk}")
        if row_bd is not None:
            bd_a, bd_b = row_bd
            if cid in case_breakdowns and (
                not _breakdowns_equal(case_breakdowns[cid][1], bd_a)
                or not _breakdowns_equal(case_breakdowns[cid][2], bd_b)
            ):
                raise ValueError(
                    f"case {cid!r} has conflicting per-case arm_a_cost_breakdown/arm_b_cost_breakdown across defects"
                )
            case_breakdowns[cid] = (split, bd_a, bd_b)
            for prov, info in bd_a.items():
                if not info["priced"]:
                    unpriced_a.add(prov)
            for prov, info in bd_b.items():
                if not info["priced"]:
                    unpriced_b.add(prov)
            if all(v["priced"] for v in bd_a.values()) and all(v["priced"] for v in bd_b.values()):
                bd_usd_a = sum(float(v["usd"]) for v in bd_a.values())
                bd_usd_b = sum(float(v["usd"]) for v in bd_b.values())
                if row_cost_a is None:
                    row_cost_a, row_cost_b = bd_usd_a, bd_usd_b
                    cost_from_breakdown = True
                elif not (
                    math.isclose(row_cost_a, bd_usd_a, rel_tol=1e-2, abs_tol=1e-6)
                    and math.isclose(row_cost_b, bd_usd_b, rel_tol=1e-2, abs_tol=1e-6)
                ):
                    raise ValueError(
                        f"defect {cid}/{dk} scalar cost ({row_cost_a} -> {row_cost_b}) conflicts with "
                        f"priced provider breakdown sums ({bd_usd_a} -> {bd_usd_b})"
                    )
        if row_cost_a is not None:
            if cid in case_costs and (
                not math.isclose(case_costs[cid][1], row_cost_a, rel_tol=1e-9, abs_tol=1e-9)
                or not math.isclose(case_costs[cid][2], row_cost_b, rel_tol=1e-9, abs_tol=1e-9)
            ):
                raise ValueError(f"case {cid!r} has conflicting per-case arm_a_cost/arm_b_cost values across defects")
            case_costs[cid] = (split, row_cost_a, row_cost_b)

        rate_a = h_a / n_a
        rate_b = h_b / n_b
        p_val = fisher_exact_two_sided(h_a, n_a - h_a, h_b, n_b - h_b)
        direction = "improved" if rate_b > rate_a else ("regressed" if rate_b < rate_a else "tied")
        ci_a = wilson_ci(h_a, n_a)
        ci_b = wilson_ci(h_b, n_b)
        mean_jitter = 0.5 * (rate_a * (1.0 - rate_a) + rate_b * (1.0 - rate_b))
        item_delta = rate_b - rate_a
        if p_val < alpha and item_delta > 0.0:
            item_status = "discriminating_improved"
        elif p_val < alpha and item_delta < 0.0:
            item_status = "discriminating_regressed"
        elif (h_a == n_a and h_b == n_b and n_a >= 4 and n_b >= 4) or (ci_a[0] >= 0.70 and ci_b[0] >= 0.70):
            item_status = "ceiling_item"
        elif (h_a == 0 and h_b == 0 and n_a >= 4 and n_b >= 4) or (ci_a[1] <= 0.30 and ci_b[1] <= 0.30):
            item_status = "floor_item"
        elif mean_jitter >= 0.15 and abs(item_delta) < 0.25:
            item_status = "noisy_tie"
        else:
            item_status = "informative"
        item_status_counts[item_status] += 1
        item_diag_items.append({
            "case": cid,
            "defect": dk,
            "split": split,
            "difficulty": round(1.0 - 0.5 * (rate_a + rate_b), 4),
            "delta": round(item_delta, 4),
            "mean_jitter": round(mean_jitter, 4),
            "fisher_p": p_val,
            "status": item_status,
        })
        entry = {
            "case": cid,
            "defect": dk,
            "split": split,
            "arm_a": f"{h_a}/{n_a}",
            "arm_b": f"{h_b}/{n_b}",
            "arm_a_rate": round(rate_a, 4),
            "arm_b_rate": round(rate_b, 4),
            "delta": round(rate_b - rate_a, 4),
            "fisher_p": p_val,
            "direction": direction,
        }
        if severity is not None:
            entry["severity"] = severity
        if severity is not None or raw_weight is not None:
            entry["weight"] = round(row_weight, 4)
        if ctx_ok is not None:
            entry["context_sufficient"] = ctx_ok
        if lang is not None:
            entry["lang"] = lang
        if category is not None:
            entry["category"] = category
        if row_fp_a is not None:
            entry["arm_a_fp"] = row_fp_a
            entry["arm_b_fp"] = row_fp_b
        if row_cost_a is not None:
            entry["arm_a_cost"] = _round_cost(row_cost_a)
            entry["arm_b_cost"] = _round_cost(row_cost_b)
        if ensemble_draw is not None:
            entry.update(
                exact_ensemble_probs(h_a, n_a, h_b, n_b, draw=ensemble_draw, mode=ensemble_mode)
            )
        per_defect.append(entry)
        raw_defect_rows.append({
            "case": cid,
            "defect": dk,
            "split": split,
            "arm_a_hits": h_a,
            "arm_a_trials": n_a,
            "arm_b_hits": h_b,
            "arm_b_trials": n_b,
            "weight": row_weight,
            "direction": direction,
            "context_sufficient": ctx_ok,
            "lang": lang,
            "ensemble": (
                {k: entry[k] for k in ("arm_a_p_any", "arm_a_p_2plus", "hybrid_ab_p_any", "hybrid_ab_p_2plus", "arm_b_p_any", "arm_b_p_2plus") if k in entry}
                if ensemble_draw is not None
                else None
            ),
        })

    clean_cases_raw = results.get("clean_cases")
    parsed_clean_cases: list[dict] = []
    if clean_cases_raw is not None:
        if not isinstance(clean_cases_raw, list):
            raise ValueError("results.clean_cases must be a list")
        seen_clean_ids: set[str] = set()
        for idx, crow in enumerate(clean_cases_raw):
            if not isinstance(crow, dict):
                raise ValueError(f"clean case row {idx} must be an object")
            cid = crow.get("case")
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError(f"clean case row {idx} must provide a non-empty string 'case'")
            cid = cid.strip()
            if cid in seen_clean_ids:
                raise ValueError(f"duplicate clean_cases case id: {cid!r}")
            if cid in seen_case_splits:
                raise ValueError(f"clean case {cid!r} overlaps with a case in results.defects")
            seen_clean_ids.add(cid)
            split = crow.get("split")
            if split not in ("dev", "heldout"):
                raise ValueError(f"clean case {cid} split must be 'dev' or 'heldout'")
            c_ok_a, c_n_a = crow.get("arm_a_ok"), crow.get("arm_a_trials")
            c_ok_b, c_n_b = crow.get("arm_b_ok"), crow.get("arm_b_trials")
            for label, val in (("arm_a_ok", c_ok_a), ("arm_a_trials", c_n_a), ("arm_b_ok", c_ok_b), ("arm_b_trials", c_n_b)):
                _require_nonneg_int(val, f"clean case {cid} {label}")
            if c_n_a == 0 or c_n_b == 0 or c_ok_a > c_n_a or c_ok_b > c_n_b:
                raise ValueError(f"clean case {cid} has invalid ok/trials counts")
            min_n_a = c_n_a if min_n_a is None else min(min_n_a, c_n_a)
            min_n_b = c_n_b if min_n_b is None else min(min_n_b, c_n_b)
            c_fp_a = crow.get("arm_a_fp")
            c_fp_b = crow.get("arm_b_fp")
            if (c_fp_a is None) != (c_fp_b is None):
                raise ValueError(f"clean case {cid} must provide both arm_a_fp and arm_b_fp together")
            has_c_fp = c_fp_a is not None
            if has_c_fp:
                _require_nonneg_int(c_fp_a, f"clean case {cid} arm_a_fp")
                _require_nonneg_int(c_fp_b, f"clean case {cid} arm_b_fp")
                if c_fp_a < c_n_a - c_ok_a or c_fp_b < c_n_b - c_ok_b:
                    raise ValueError(f"clean case {cid} false-positive count cannot be less than failed clean trials")
            clean_bd = _extract_row_breakdown(crow, cost_pricing, f"clean case {cid}")
            if clean_bd is not None:
                cbd_a, cbd_b = clean_bd
                clean_case_breakdowns[cid] = (split, cbd_a, cbd_b)
                for prov, info in cbd_a.items():
                    if not info["priced"]:
                        unpriced_a.add(prov)
                for prov, info in cbd_b.items():
                    if not info["priced"]:
                        unpriced_b.add(prov)
            parsed_clean_cases.append({
                "case": cid,
                "split": split,
                "arm_a_ok": c_ok_a,
                "arm_a_trials": c_n_a,
                "arm_b_ok": c_ok_b,
                "arm_b_trials": c_n_b,
                "arm_a_fp": c_fp_a if has_c_fp else 0,
                "arm_b_fp": c_fp_b if has_c_fp else 0,
                "has_explicit_fp": has_c_fp,
            })

    def summarize(rows: list[dict]) -> dict:
        if not rows:
            return {"n_defects": 0, "n_cases": 0}
        tot_ha = sum(r["arm_a_hits"] for r in rows)
        tot_na = sum(r["arm_a_trials"] for r in rows)
        tot_hb = sum(r["arm_b_hits"] for r in rows)
        tot_nb = sum(r["arm_b_trials"] for r in rows)
        rate_a = tot_ha / tot_na
        rate_b = tot_hb / tot_nb

        # Case-level paired aggregation (independent sampling unit = case, immune to replicate ICC)
        by_case_rows: dict[str, list[dict]] = {}
        for r in rows:
            by_case_rows.setdefault(r["case"], []).append(r)
        raw_case_deltas = [
            sum((r["arm_b_hits"] / r["arm_b_trials"]) - (r["arm_a_hits"] / r["arm_a_trials"]) for r in c_rows) / len(c_rows)
            for c_rows in by_case_rows.values()
        ]
        # Collapse multi-defect rows to distinct per-case trial counts so shared-run Jeffreys floor SE is invariant to defect splitting
        eff_na = 0
        eff_ha = 0
        eff_nb = 0
        eff_hb = 0
        for c_rows in by_case_rows.values():
            c_na = max(r["arm_a_trials"] for r in c_rows)
            c_nb = max(r["arm_b_trials"] for r in c_rows)
            c_rate_a = sum(r["arm_a_hits"] / r["arm_a_trials"] for r in c_rows) / len(c_rows)
            c_rate_b = sum(r["arm_b_hits"] / r["arm_b_trials"] for r in c_rows) / len(c_rows)
            eff_na += c_na
            eff_nb += c_nb
            eff_ha += round(c_rate_a * c_na)
            eff_hb += round(c_rate_b * c_nb)
        per_case_deltas = [
            {"case": cid, "mean_delta": round(md, 4)}
            for cid, md in zip(by_case_rows, raw_case_deltas)
        ]
        case_sign_flip = paired_sign_flip_p(raw_case_deltas)
        e_proc = anytime_e_process(raw_case_deltas, null_mean=0.0, alpha=alpha, betting=betting)
        nc_ci = newcombe_score_ci(tot_ha, tot_na, tot_hb, tot_nb, alpha=alpha)
        icc_summary = _compute_paired_delta_icc_rows(rows)
        cluster_inf = cluster_robust_paired_inference(
            raw_case_deltas,
            pooled_hits_a=eff_ha,
            pooled_trials_a=eff_na,
            pooled_hits_b=eff_hb,
            pooled_trials_b=eff_nb,
            alpha=alpha,
        )

        w_sum = sum(r["weight"] for r in rows)
        w_rate_a = sum(r["weight"] * (r["arm_a_hits"] / r["arm_a_trials"]) for r in rows) / w_sum
        w_rate_b = sum(r["weight"] * (r["arm_b_hits"] / r["arm_b_trials"]) for r in rows) / w_sum
        min_row_na = min(r["arm_a_trials"] for r in rows)
        min_row_nb = min(r["arm_b_trials"] for r in rows)
        ks_a = [k for k in RELIABILITY_KS if k <= min_row_na]
        ks_b = [k for k in RELIABILITY_KS if k <= min_row_nb]
        reliability = {
            "k_values": [k for k in RELIABILITY_KS if k <= min(min_row_na, min_row_nb)],
            "arm_a_pass_pow_k": {
                str(k): round(sum(compute_pass_pow_k(r["arm_a_hits"], r["arm_a_trials"], k) for r in rows) / len(rows), 4)
                for k in ks_a
            },
            "arm_b_pass_pow_k": {
                str(k): round(sum(compute_pass_pow_k(r["arm_b_hits"], r["arm_b_trials"], k) for r in rows) / len(rows), 4)
                for k in ks_b
            },
            "arm_a_pass_at_k": {
                str(k): round(sum(compute_pass_at_k(r["arm_a_hits"], r["arm_a_trials"], k) for r in rows) / len(rows), 4)
                for k in ks_a
            },
            "arm_b_pass_at_k": {
                str(k): round(sum(compute_pass_at_k(r["arm_b_hits"], r["arm_b_trials"], k) for r in rows) / len(rows), 4)
                for k in ks_b
            },
        }

        out = {
            "n_defects": len(rows),
            "n_cases": len(by_case_rows),
            "arm_a_pooled": f"{tot_ha}/{tot_na}",
            "arm_b_pooled": f"{tot_hb}/{tot_nb}",
            "arm_a_rate": round(rate_a, 4),
            "arm_b_rate": round(rate_b, 4),
            "weighted_arm_a_rate": round(w_rate_a, 4),
            "weighted_arm_b_rate": round(w_rate_b, 4),
            "weighted_delta": round(w_rate_b - w_rate_a, 4),
            "arm_a_wilson_95ci": list(wilson_ci(tot_ha, tot_na)),
            "arm_b_wilson_95ci": list(wilson_ci(tot_hb, tot_nb)),
            "delta": round(rate_b - rate_a, 4),
            "newcombe_ci": nc_ci,
            "pooled_fisher_p": fisher_exact_two_sided(tot_ha, tot_na - tot_ha, tot_hb, tot_nb - tot_hb),
            "case_level_sign_flip": case_sign_flip,
            "e_process": e_proc,
            "reliability": reliability,
            "paired_delta_icc": icc_summary,
            "cluster_robust_paired_inference": cluster_inf,
            "per_case_deltas": per_case_deltas,
            "improved": sum(1 for r in rows if r["direction"] == "improved"),
            "regressed": sum(1 for r in rows if r["direction"] == "regressed"),
            "tied": sum(1 for r in rows if r["direction"] == "tied"),
            "improved_cases": sum(1 for d in raw_case_deltas if d > 1e-12),
            "regressed_cases": sum(1 for d in raw_case_deltas if d < -1e-12),
            "tied_cases": sum(1 for d in raw_case_deltas if abs(d) <= 1e-12),
        }
        if ensemble_draw is not None:
            out["expected_ensemble_a_any"] = round(sum(r["ensemble"]["arm_a_p_any"] for r in rows) / len(rows), 4)
            out["expected_ensemble_a_2plus"] = round(sum(r["ensemble"]["arm_a_p_2plus"] for r in rows) / len(rows), 4)
            if ensemble_mode == "hybrid":
                out["expected_ensemble_hybrid_ab_any"] = round(sum(r["ensemble"]["hybrid_ab_p_any"] for r in rows) / len(rows), 4)
                out["expected_ensemble_hybrid_ab_2plus"] = round(sum(r["ensemble"]["hybrid_ab_p_2plus"] for r in rows) / len(rows), 4)
            else:
                out["expected_ensemble_b_any"] = round(sum(r["ensemble"]["arm_b_p_any"] for r in rows) / len(rows), 4)
                out["expected_ensemble_b_2plus"] = round(sum(r["ensemble"]["arm_b_p_2plus"] for r in rows) / len(rows), 4)
        return out

    splits = {
        "all": summarize(raw_defect_rows),
        "dev": summarize([r for r in raw_defect_rows if r["split"] == "dev"]),
        "heldout": summarize([r for r in raw_defect_rows if r["split"] == "heldout"]),
    }
    if has_ctx_flag:
        obs_rows = [r for r in raw_defect_rows if r.get("context_sufficient") is True]
        splits["observable"] = summarize(obs_rows)
        splits["observable_heldout"] = summarize([r for r in obs_rows if r["split"] == "heldout"])

    by_lang: dict[str, dict] = {}
    lang_rows_map: dict[str, list[dict]] = {}
    for r in raw_defect_rows:
        if r.get("lang") is not None:
            lang_rows_map.setdefault(r["lang"], []).append(r)
    for lang_key in sorted(lang_rows_map):
        lrows = lang_rows_map[lang_key]
        l_ha = sum(r["arm_a_hits"] for r in lrows)
        l_na = sum(r["arm_a_trials"] for r in lrows)
        l_hb = sum(r["arm_b_hits"] for r in lrows)
        l_nb = sum(r["arm_b_trials"] for r in lrows)
        l_rate_a = l_ha / l_na
        l_rate_b = l_hb / l_nb
        l_cases = {r["case"] for r in lrows}
        has_l_fp = any(c in case_fps for c in l_cases)
        l_fp_a = sum(case_fps[c][1] for c in l_cases if c in case_fps)
        l_fp_b = sum(case_fps[c][2] for c in l_cases if c in case_fps)
        by_lang[lang_key] = {
            "n_defects": len(lrows),
            "n_cases": len(l_cases),
            "arm_a_rate": round(l_rate_a, 4),
            "arm_b_rate": round(l_rate_b, 4),
            "delta": round(l_rate_b - l_rate_a, 4),
            "arm_a_pooled": f"{l_ha}/{l_na}",
            "arm_b_pooled": f"{l_hb}/{l_nb}",
            "arm_a_fp": l_fp_a if has_l_fp else None,
            "arm_b_fp": l_fp_b if has_l_fp else None,
        }

    has_fp_a = "arm_a_false_positives" in guardrails
    has_fp_b = "arm_b_false_positives" in guardrails
    if has_fp_a != has_fp_b:
        raise ValueError("results.guardrails must provide both arm_a_false_positives and arm_b_false_positives together")
    has_explicit_fp_guardrails = has_fp_a and has_fp_b
    has_explicit_clean_guardrails = any(
        k in guardrails for k in ("arm_a_clean_ok", "arm_a_clean_trials", "arm_b_clean_ok", "arm_b_clean_trials")
    )
    fp_a = _require_nonneg_int(guardrails.get("arm_a_false_positives", 0), "guardrails.arm_a_false_positives")
    fp_b = _require_nonneg_int(guardrails.get("arm_b_false_positives", 0), "guardrails.arm_b_false_positives")
    harm_a = _require_nonneg_int(guardrails.get("arm_a_harmful_fixes", 0), "guardrails.arm_a_harmful_fixes")
    harm_b = _require_nonneg_int(guardrails.get("arm_b_harmful_fixes", 0), "guardrails.arm_b_harmful_fixes")
    clean_a_ok = _require_nonneg_int(guardrails.get("arm_a_clean_ok", 0), "guardrails.arm_a_clean_ok")
    clean_a_n = _require_nonneg_int(guardrails.get("arm_a_clean_trials", 0), "guardrails.arm_a_clean_trials")
    clean_b_ok = _require_nonneg_int(guardrails.get("arm_b_clean_ok", 0), "guardrails.arm_b_clean_ok")
    clean_b_n = _require_nonneg_int(guardrails.get("arm_b_clean_trials", 0), "guardrails.arm_b_clean_trials")
    if clean_a_ok > clean_a_n:
        raise ValueError("guardrails.arm_a_clean_ok cannot exceed arm_a_clean_trials")
    if clean_b_ok > clean_b_n:
        raise ValueError("guardrails.arm_b_clean_ok cannot exceed arm_b_clean_trials")

    if parsed_clean_cases:
        cc_a_ok = sum(c["arm_a_ok"] for c in parsed_clean_cases)
        cc_a_n = sum(c["arm_a_trials"] for c in parsed_clean_cases)
        cc_b_ok = sum(c["arm_b_ok"] for c in parsed_clean_cases)
        cc_b_n = sum(c["arm_b_trials"] for c in parsed_clean_cases)
        if has_explicit_clean_guardrails and (clean_a_ok, clean_a_n, clean_b_ok, clean_b_n) != (cc_a_ok, cc_a_n, cc_b_ok, cc_b_n):
            raise ValueError("results.guardrails clean counts conflict with results.clean_cases")
        clean_a_ok, clean_a_n, clean_b_ok, clean_b_n = cc_a_ok, cc_a_n, cc_b_ok, cc_b_n

    defect_fp_a = sum(a_fp for (_, a_fp, _) in case_fps.values())
    defect_fp_b = sum(b_fp for (_, _, b_fp) in case_fps.values())
    all_defect_cases_have_fp = bool(case_fps) and (len(case_fps) == len(seen_case_splits))
    if parsed_clean_cases:
        clean_fp_complete = all(
            c["has_explicit_fp"] or (c["arm_a_ok"] == c["arm_a_trials"] and c["arm_b_ok"] == c["arm_b_trials"])
            for c in parsed_clean_cases
        )
        clean_fp_a = sum(c["arm_a_fp"] for c in parsed_clean_cases)
        clean_fp_b = sum(c["arm_b_fp"] for c in parsed_clean_cases)
        min_clean_fp_a = sum(
            c["arm_a_fp"] if c["has_explicit_fp"] else (c["arm_a_trials"] - c["arm_a_ok"])
            for c in parsed_clean_cases
        )
        min_clean_fp_b = sum(
            c["arm_b_fp"] if c["has_explicit_fp"] else (c["arm_b_trials"] - c["arm_b_ok"])
            for c in parsed_clean_cases
        )
    else:
        clean_fp_complete = not (clean_a_ok < clean_a_n or clean_b_ok < clean_b_n)
        clean_fp_a = 0
        clean_fp_b = 0
        min_clean_fp_a = 0
        min_clean_fp_b = 0

    if has_explicit_fp_guardrails:
        if fp_a < defect_fp_a + min_clean_fp_a or fp_b < defect_fp_b + min_clean_fp_b:
            raise ValueError(
                f"results.guardrails false positives ({fp_a}, {fp_b}) are below annotated per-case totals "
                f"({defect_fp_a + min_clean_fp_a}, {defect_fp_b + min_clean_fp_b})"
            )
        if all_defect_cases_have_fp and clean_fp_complete and (fp_a != defect_fp_a + clean_fp_a or fp_b != defect_fp_b + clean_fp_b):
            raise ValueError(
                f"results.guardrails false positives ({fp_a}, {fp_b}) conflict with complete per-case totals "
                f"({defect_fp_a + clean_fp_a}, {defect_fp_b + clean_fp_b})"
            )
        fp_totals_known = True
    elif case_fps and all_defect_cases_have_fp and clean_fp_complete:
        fp_a = defect_fp_a + clean_fp_a
        fp_b = defect_fp_b + clean_fp_b
        fp_totals_known = True
    else:
        fp_a = 0
        fp_b = 0
        fp_totals_known = False

    agent_runs_a = sum(case_runs_a.values()) + clean_a_n
    agent_runs_b = sum(case_runs_b.values()) + clean_b_n
    fp_rate_a = fp_a / agent_runs_a
    fp_rate_b = fp_b / agent_runs_b
    harm_rate_a = harm_a / agent_runs_a
    harm_rate_b = harm_b / agent_runs_b
    clean_rate_a = (clean_a_ok / clean_a_n) if clean_a_n > 0 else None
    clean_rate_b = (clean_b_ok / clean_b_n) if clean_b_n > 0 else None

    clean_fisher_p = (
        fisher_exact_two_sided(clean_a_ok, clean_a_n - clean_a_ok, clean_b_ok, clean_b_n - clean_b_ok)
        if clean_a_n > 0 and clean_b_n > 0
        else None
    )
    clean_delta = round(clean_rate_b - clean_rate_a, 4) if (clean_rate_a is not None and clean_rate_b is not None) else None

    ho_clean_cases = [c for c in parsed_clean_cases if c["split"] == "heldout"]
    ho_clean_a_ok = sum(c["arm_a_ok"] for c in ho_clean_cases)
    ho_clean_a_n = sum(c["arm_a_trials"] for c in ho_clean_cases)
    ho_clean_b_ok = sum(c["arm_b_ok"] for c in ho_clean_cases)
    ho_clean_b_n = sum(c["arm_b_trials"] for c in ho_clean_cases)
    ho_clean_rate_a = (ho_clean_a_ok / ho_clean_a_n) if ho_clean_a_n > 0 else None
    ho_clean_rate_b = (ho_clean_b_ok / ho_clean_b_n) if ho_clean_b_n > 0 else None
    ho_clean_delta = (
        round(ho_clean_rate_b - ho_clean_rate_a, 4)
        if (ho_clean_rate_a is not None and ho_clean_rate_b is not None)
        else None
    )
    ho_clean_fisher_p = (
        fisher_exact_two_sided(ho_clean_a_ok, ho_clean_a_n - ho_clean_a_ok, ho_clean_b_ok, ho_clean_b_n - ho_clean_b_ok)
        if ho_clean_a_n > 0 and ho_clean_b_n > 0
        else None
    )
    clean_case_rate_diffs = [
        (c["arm_b_ok"] / c["arm_b_trials"]) - (c["arm_a_ok"] / c["arm_a_trials"])
        for c in parsed_clean_cases
    ]
    ho_clean_case_rate_diffs = [
        (c["arm_b_ok"] / c["arm_b_trials"]) - (c["arm_a_ok"] / c["arm_a_trials"])
        for c in ho_clean_cases
    ]
    improved_clean_cases = sum(1 for d in clean_case_rate_diffs if d > 1e-12)
    ho_improved_clean_cases = sum(
        1
        for c in ho_clean_cases
        if ((c["arm_b_ok"] / c["arm_b_trials"]) - (c["arm_a_ok"] / c["arm_a_trials"])) > 1e-12
    )
    clean_case_sign_flip = paired_sign_flip_p(clean_case_rate_diffs) if parsed_clean_cases else None
    clean_cluster_inf = (
        cluster_robust_paired_inference(
            clean_case_rate_diffs,
            pooled_hits_a=clean_a_ok,
            pooled_trials_a=clean_a_n,
            pooled_hits_b=clean_b_ok,
            pooled_trials_b=clean_b_n,
            alpha=alpha,
        )
        if parsed_clean_cases
        else None
    )
    ho_clean_cluster_inf = (
        cluster_robust_paired_inference(
            ho_clean_case_rate_diffs,
            pooled_hits_a=ho_clean_a_ok,
            pooled_trials_a=ho_clean_a_n,
            pooled_hits_b=ho_clean_b_ok,
            pooled_trials_b=ho_clean_b_n,
            alpha=alpha,
        )
        if ho_clean_cases and ho_clean_a_n > 0 and ho_clean_b_n > 0
        else None
    )
    ho_defect_cases = {cid for cid, sp in seen_case_splits.items() if sp == "heldout"}
    ho_defect_fp_complete = bool(ho_defect_cases) and all(cid in case_fps for cid in ho_defect_cases)
    ho_clean_fp_complete = (
        all(
            c["has_explicit_fp"] or (c["arm_a_ok"] == c["arm_a_trials"] and c["arm_b_ok"] == c["arm_b_trials"])
            for c in ho_clean_cases
        )
        if parsed_clean_cases
        else clean_fp_complete
    )
    fp_ho_complete = fp_totals_known and ho_defect_fp_complete and ho_clean_fp_complete

    has_any_per_case_fp = bool(case_fps) or any(c["has_explicit_fp"] for c in parsed_clean_cases)
    all_fp_cases: list[tuple[str, str, int, int, int, int]] = [
        (cid, sp, a_fp, case_runs_a[cid], b_fp, case_runs_b[cid])
        for cid, (sp, a_fp, b_fp) in case_fps.items()
    ]
    if has_any_per_case_fp:
        for c in parsed_clean_cases:
            if c["has_explicit_fp"] or (c["arm_a_ok"] == c["arm_a_trials"] and c["arm_b_ok"] == c["arm_b_trials"]):
                all_fp_cases.append(
                    (c["case"], c["split"], c["arm_a_fp"], c["arm_a_trials"], c["arm_b_fp"], c["arm_b_trials"])
                )

    fp_all_diffs = [(a_fp / n_a) - (b_fp / n_b) for (_, _, a_fp, n_a, b_fp, n_b) in all_fp_cases]
    fp_ho_diffs = [(a_fp / n_a) - (b_fp / n_b) for (_, sp, a_fp, n_a, b_fp, n_b) in all_fp_cases if sp == "heldout"]
    fp_sf_all = paired_sign_flip_p(fp_all_diffs) if fp_all_diffs else None
    fp_sf_ho = paired_sign_flip_p(fp_ho_diffs) if fp_ho_diffs else None
    fp_reduction_pct = round((fp_a - fp_b) / fp_a, 4) if (fp_totals_known and fp_a > 0) else None

    if fp_totals_known:
        all_w_sum = sum(r["weight"] for r in raw_defect_rows)
        rec_a = (
            (sum(r["weight"] * (r["arm_a_hits"] / r["arm_a_trials"]) for r in raw_defect_rows) / all_w_sum)
            if has_custom_weights
            else (sum(r["arm_a_hits"] for r in raw_defect_rows) / sum(r["arm_a_trials"] for r in raw_defect_rows))
        )
        rec_b = (
            (sum(r["weight"] * (r["arm_b_hits"] / r["arm_b_trials"]) for r in raw_defect_rows) / all_w_sum)
            if has_custom_weights
            else (sum(r["arm_b_hits"] for r in raw_defect_rows) / sum(r["arm_b_trials"] for r in raw_defect_rows))
        )
        tp_per_run_a = sum(r["arm_a_hits"] for r in raw_defect_rows) / agent_runs_a
        tp_per_run_b = sum(r["arm_b_hits"] for r in raw_defect_rows) / agent_runs_b
        prec_a_val = 0.0 if tp_per_run_a <= 0.0 else tp_per_run_a / (tp_per_run_a + fp_rate_a)
        prec_b_val = 0.0 if tp_per_run_b <= 0.0 else tp_per_run_b / (tp_per_run_b + fp_rate_b)
        beta2 = f_beta * f_beta
        fb_a_val = 0.0 if (prec_a_val <= 0.0 or rec_a <= 0.0) else ((1.0 + beta2) * prec_a_val * rec_a) / (beta2 * prec_a_val + rec_a)
        fb_b_val = 0.0 if (prec_b_val <= 0.0 or rec_b <= 0.0) else ((1.0 + beta2) * prec_b_val * rec_b) / (beta2 * prec_b_val + rec_b)
    else:
        prec_a_val = prec_b_val = fb_a_val = fb_b_val = None

    precision_stats = {
        "fp_totals_known": fp_totals_known,
        "f_beta_beta": round(f_beta, 4),
        "arm_a_precision": round(prec_a_val, 4) if prec_a_val is not None else None,
        "arm_b_precision": round(prec_b_val, 4) if prec_b_val is not None else None,
        "arm_a_f_beta": round(fb_a_val, 4) if fb_a_val is not None else None,
        "arm_b_f_beta": round(fb_b_val, 4) if fb_b_val is not None else None,
        "clean_cases": len(parsed_clean_cases),
        "heldout_clean_n_cases": len(ho_clean_cases),
        "arm_a_clean_rate": round(clean_rate_a, 4) if clean_rate_a is not None else None,
        "arm_b_clean_rate": round(clean_rate_b, 4) if clean_rate_b is not None else None,
        "arm_a_clean_wilson_95ci": list(wilson_ci(clean_a_ok, clean_a_n)) if clean_a_n > 0 else None,
        "arm_b_clean_wilson_95ci": list(wilson_ci(clean_b_ok, clean_b_n)) if clean_b_n > 0 else None,
        "clean_delta": clean_delta,
        "clean_fisher_p": clean_fisher_p,
        "heldout_clean_rate_a": round(ho_clean_rate_a, 4) if ho_clean_rate_a is not None else None,
        "heldout_clean_rate_b": round(ho_clean_rate_b, 4) if ho_clean_rate_b is not None else None,
        "heldout_clean_delta": ho_clean_delta,
        "heldout_clean_fisher_p": ho_clean_fisher_p,
        "improved_clean_cases": improved_clean_cases,
        "heldout_improved_clean_cases": ho_improved_clean_cases,
        "clean_cluster_robust": clean_cluster_inf,
        "heldout_clean_cluster_robust": ho_clean_cluster_inf,
        "clean_case_sign_flip": clean_case_sign_flip,
        "fp_heldout_complete": fp_ho_complete,
        "fp_reduction_pct": fp_reduction_pct,
        "fp_sign_flip_all": fp_sf_all,
        "fp_sign_flip_heldout": fp_sf_ho,
        "per_case_fp_diffs": [
            {
                "case": cid,
                "split": sp,
                "arm_a_fp": a_fp,
                "arm_b_fp": b_fp,
                "fp_reduction": a_fp - b_fp,
                "arm_a_fp_per_trial": round(a_fp / n_a, 4),
                "arm_b_fp_per_trial": round(b_fp / n_b, 4),
                "fp_rate_reduction": round((a_fp / n_a) - (b_fp / n_b), 4),
            }
            for cid, sp, a_fp, n_a, b_fp, n_b in all_fp_cases
        ],
    }

    guardrail_issues = []
    ni_checks: dict[str, dict] = {}
    ni_tolerated: list[str] = []

    if harm_rate_b > harm_rate_a + 1e-12:
        guardrail_issues.append(
            f"harmful-fix rate increased ({harm_a}/{agent_runs_a}={round(harm_rate_a, 4)} -> {harm_b}/{agent_runs_b}={round(harm_rate_b, 4)})"
        )
    if clean_rate_a is not None and clean_rate_b is None:
        guardrail_issues.append(
            f"arm B missing clean-negative trials (arm A ran {clean_a_n} clean trials)"
        )

    def_fp_a = sum(a_fp for (_, a_fp, _) in case_fps.values()) if case_fps else 0
    def_fp_b = sum(b_fp for (_, _, b_fp) in case_fps.values()) if case_fps else 0
    def_n_a = sum(case_runs_a[cid] for cid in case_fps) if case_fps else 0
    def_n_b = sum(case_runs_b[cid] for cid in case_fps) if case_fps else 0
    cc_explicit_fp = [c for c in parsed_clean_cases if c["has_explicit_fp"]]
    cc_known_fp = (
        [
            c for c in parsed_clean_cases
            if c["has_explicit_fp"] or (c["arm_a_ok"] == c["arm_a_trials"] and c["arm_b_ok"] == c["arm_b_trials"])
        ]
        if cc_explicit_fp
        else []
    )
    cc_fp_a = sum(c["arm_a_fp"] for c in cc_known_fp) if cc_known_fp else 0
    cc_fp_b = sum(c["arm_b_fp"] for c in cc_known_fp) if cc_known_fp else 0
    cc_n_a = sum(c["arm_a_trials"] for c in cc_known_fp) if cc_known_fp else 0
    cc_n_b = sum(c["arm_b_trials"] for c in cc_known_fp) if cc_known_fp else 0
    fp_all_complete = all_defect_cases_have_fp and clean_fp_complete

    if guardrail_margin == 0.0:
        if fp_totals_known and fp_rate_b > fp_rate_a + 1e-12:
            guardrail_issues.append(
                f"false-positive rate increased ({fp_a}/{agent_runs_a}={round(fp_rate_a, 4)} -> {fp_b}/{agent_runs_b}={round(fp_rate_b, 4)})"
            )
        if case_fps and def_fp_b / def_n_b > def_fp_a / def_n_a + 1e-12:
            guardrail_issues.append(
                f"defect-case false-positive rate increased ({def_fp_a}/{def_n_a}={round(def_fp_a / def_n_a, 4)} -> {def_fp_b}/{def_n_b}={round(def_fp_b / def_n_b, 4)})"
            )
        if cc_known_fp and cc_fp_b / cc_n_b > cc_fp_a / cc_n_a + 1e-12:
            guardrail_issues.append(
                f"clean-case false-positive rate increased ({cc_fp_a}/{cc_n_a}={round(cc_fp_a / cc_n_a, 4)} -> {cc_fp_b}/{cc_n_b}={round(cc_fp_b / cc_n_b, 4)})"
            )
        if clean_rate_a is not None and clean_rate_b is not None and clean_rate_b + 1e-9 < clean_rate_a:
            guardrail_issues.append(f"clean specificity regressed ({round(clean_rate_a, 4)} -> {round(clean_rate_b, 4)})")
        if ho_clean_rate_a is not None and ho_clean_rate_b is not None and ho_clean_rate_b + 1e-9 < ho_clean_rate_a:
            guardrail_issues.append(f"held-out clean specificity regressed ({round(ho_clean_rate_a, 4)} -> {round(ho_clean_rate_b, 4)})")
    else:
        def _record_ni(key: str, ok: bool, detail: dict, issue: str | None) -> None:
            ni_checks[key] = detail
            if ok:
                ni_tolerated.append(key)
            elif issue is not None:
                guardrail_issues.append(issue)

        def _check_fp_slice(
            key: str,
            label: str,
            items: list[tuple[int, int, int, int]],
            complete: bool,
        ) -> None:
            if not items:
                return
            fa = sum(x[0] for x in items)
            na = sum(x[1] for x in items)
            fb = sum(x[2] for x in items)
            nb = sum(x[3] for x in items)
            if na > 0 and nb > 0 and fb / nb > fa / na + 1e-12:
                deltas = [(b / rb) - (a / ra) for a, ra, b, rb in items] if complete else None
                _record_ni(
                    key,
                    *_eval_fp_guardrail_ni(
                        label, fa, na, fb, nb, deltas, guardrail_margin, alpha, resolved_suite_role
                    ),
                )

        has_unsplit_clean = (not parsed_clean_cases) and (clean_a_n > 0 or clean_b_n > 0)
        fp_cluster_all_complete = fp_all_complete and not has_unsplit_clean
        fp_cluster_ho_complete = fp_ho_complete and not has_unsplit_clean

        if fp_totals_known and fp_rate_b > fp_rate_a + 1e-12:
            fp_case_inc_all = (
                [(b_fp / n_b) - (a_fp / n_a) for (_, _, a_fp, n_a, b_fp, n_b) in all_fp_cases]
                if fp_cluster_all_complete
                else None
            )
            _record_ni(
                "overall_fp",
                *_eval_fp_guardrail_ni(
                    "false-positive rate",
                    fp_a,
                    agent_runs_a,
                    fp_b,
                    agent_runs_b,
                    fp_case_inc_all,
                    guardrail_margin,
                    alpha,
                    resolved_suite_role,
                ),
            )

        if fp_ho_complete:
            _check_fp_slice(
                "heldout_fp",
                "held-out false-positive rate",
                [(a_fp, n_a, b_fp, n_b) for (_, sp, a_fp, n_a, b_fp, n_b) in all_fp_cases if sp == "heldout"],
                fp_cluster_ho_complete,
            )
        if case_fps:
            _check_fp_slice(
                "defect_fp",
                "defect-case false-positive rate",
                [(a_fp, case_runs_a[cid], b_fp, case_runs_b[cid]) for cid, (_, a_fp, b_fp) in case_fps.items()],
                all_defect_cases_have_fp,
            )
            _check_fp_slice(
                "heldout_defect_fp",
                "held-out defect-case false-positive rate",
                [
                    (a_fp, case_runs_a[cid], b_fp, case_runs_b[cid])
                    for cid, (sp, a_fp, b_fp) in case_fps.items()
                    if sp == "heldout"
                ],
                ho_defect_fp_complete,
            )
        if cc_known_fp:
            _check_fp_slice(
                "clean_case_fp",
                "clean-case false-positive rate",
                [(c["arm_a_fp"], c["arm_a_trials"], c["arm_b_fp"], c["arm_b_trials"]) for c in cc_known_fp],
                clean_fp_complete,
            )
            _check_fp_slice(
                "heldout_clean_case_fp",
                "held-out clean-case false-positive rate",
                [
                    (c["arm_a_fp"], c["arm_a_trials"], c["arm_b_fp"], c["arm_b_trials"])
                    for c in cc_known_fp
                    if c["split"] == "heldout"
                ],
                ho_clean_fp_complete,
            )

        if resolved_suite_role == "release_gate":
            if case_fps and not all_defect_cases_have_fp and ("defect_fp" not in ni_checks or ni_checks["defect_fp"].get("passed")):
                ni_checks["defect_fp_coverage"] = {
                    "passed": False,
                    "annotated_cases": len(case_fps),
                    "total_cases": len(seen_case_splits),
                }
                guardrail_issues.append(
                    f"incomplete defect-case FP annotations ({len(case_fps)}/{len(seen_case_splits)} cases) "
                    "cannot pass release_gate with guardrail non-inferiority"
                )
            unannotated_arm_b_clean_fail = any(
                (not c["has_explicit_fp"]) and c["arm_b_ok"] < c["arm_b_trials"]
                for c in parsed_clean_cases
            )
            if (cc_explicit_fp or case_fps) and unannotated_arm_b_clean_fail and ("clean_case_fp" not in ni_checks or ni_checks["clean_case_fp"].get("passed")):
                cc_known_cnt = sum(
                    1 for c in parsed_clean_cases
                    if c["has_explicit_fp"] or (c["arm_a_ok"] == c["arm_a_trials"] and c["arm_b_ok"] == c["arm_b_trials"])
                )
                ni_checks["clean_case_fp_coverage"] = {
                    "passed": False,
                    "annotated_cases": cc_known_cnt,
                    "total_cases": len(parsed_clean_cases),
                }
                guardrail_issues.append(
                    f"incomplete clean-case FP annotations ({cc_known_cnt}/{len(parsed_clean_cases)} cases) "
                    "cannot pass release_gate with guardrail non-inferiority"
                )
            if (
                has_explicit_fp_guardrails
                and fp_b > 0
                and not fp_cluster_all_complete
                and ("overall_fp" not in ni_checks or ni_checks["overall_fp"].get("passed"))
            ):
                ni_checks["overall_fp_coverage"] = {
                    "passed": False,
                    "all_defect_cases_have_fp": all_defect_cases_have_fp,
                    "clean_fp_complete": clean_fp_complete,
                    "has_unsplit_clean": has_unsplit_clean,
                }
                guardrail_issues.append(
                    "non-zero arm B aggregate guardrails false positives require complete split-tagged per-case FP annotations "
                    "in release_gate with guardrail non-inferiority"
                )
        if clean_rate_a is not None and clean_rate_b is not None and clean_rate_b + 1e-9 < clean_rate_a:
            _record_ni(
                "clean_specificity",
                *_eval_clean_guardrail_ni(
                    "clean specificity",
                    clean_a_ok,
                    clean_a_n,
                    clean_b_ok,
                    clean_b_n,
                    clean_case_rate_diffs,
                    bool(parsed_clean_cases),
                    guardrail_margin,
                    alpha,
                    resolved_suite_role,
                ),
            )
        if ho_clean_rate_a is not None and ho_clean_rate_b is not None and ho_clean_rate_b + 1e-9 < ho_clean_rate_a:
            _record_ni(
                "heldout_clean_specificity",
                *_eval_clean_guardrail_ni(
                    "held-out clean specificity",
                    ho_clean_a_ok,
                    ho_clean_a_n,
                    ho_clean_b_ok,
                    ho_clean_b_n,
                    ho_clean_case_rate_diffs,
                    bool(ho_clean_cases),
                    guardrail_margin,
                    alpha,
                    resolved_suite_role,
                ),
            )

    underpowered = (min_n_a or 0) < min_replicates or (min_n_b or 0) < min_replicates
    has_heldout = splits["heldout"]["n_defects"] > 0
    all_delta = splits["all"]["delta"]
    heldout_delta = splits["heldout"]["delta"] if has_heldout else 0.0
    p_all = splits["all"]["pooled_fisher_p"]

    if parsed_clean_cases:
        min_ho_clean = 2 if resolved_suite_role == "release_gate" else 1
        clean_sig_win = (
            clean_delta is not None
            and clean_delta > 0
            and clean_fisher_p is not None
            and clean_fisher_p < alpha
            and improved_clean_cases >= 2
            and len(ho_clean_cases) >= min_ho_clean
            and ho_clean_delta is not None
            and ho_clean_delta > 0
            and (
                resolved_suite_role != "release_gate"
                or (
                    ho_improved_clean_cases >= 2
                    and clean_cluster_inf is not None
                    and clean_cluster_inf["status"] == "ok"
                    and clean_cluster_inf["t_stat"] > 0.0
                    and clean_cluster_inf["p_two_sided"] < alpha
                    and ho_clean_fisher_p is not None
                    and ho_clean_fisher_p < alpha
                    and ho_clean_cluster_inf is not None
                    and ho_clean_cluster_inf["status"] == "ok"
                    and ho_clean_cluster_inf["t_stat"] > 0.0
                    and ho_clean_cluster_inf["p_two_sided"] < alpha
                )
            )
        )
    else:
        clean_sig_win = (
            resolved_suite_role != "release_gate"
            and clean_delta is not None
            and clean_delta > 0
            and clean_fisher_p is not None
            and clean_fisher_p < alpha
        )
    fp_net_reduced = fp_totals_known and (fp_rate_b < fp_rate_a - 1e-12)
    fp_all_positive = (not fp_all_complete) or (fp_sf_all is not None and fp_sf_all["mean_diff"] > 0)
    fp_ho_sig_win = (
        fp_ho_complete
        and fp_net_reduced
        and fp_all_positive
        and fp_sf_ho is not None
        and fp_sf_ho["mean_diff"] > 0
        and fp_sf_ho["p_two_sided"] < alpha
        and (resolved_suite_role != "release_gate" or fp_sf_ho["n_units"] >= 2)
    )

    if agg_providers is not None:
        for prov, info in agg_providers[0].items():
            if not info["priced"]:
                unpriced_a.add(prov)
        for prov, info in agg_providers[1].items():
            if not info["priced"]:
                unpriced_b.add(prov)

    cost_breakdown_stats: dict | None = None
    cost_complete = True
    all_bd_entries: list[tuple[str, dict[str, dict], dict[str, dict]]] = []
    ho_bd_entries: list[tuple[str, dict[str, dict], dict[str, dict]]] = []
    if case_breakdowns or clean_case_breakdowns or agg_providers is not None:
        cost_complete = not unpriced_a and not unpriced_b
        if case_breakdowns or clean_case_breakdowns:
            all_bd_entries = [
                (cid, a, b)
                for cid, (_, a, b) in (*case_breakdowns.items(), *clean_case_breakdowns.items())
            ]
            dev_bd_entries = [
                (cid, a, b)
                for cid, (sp, a, b) in (*case_breakdowns.items(), *clean_case_breakdowns.items())
                if sp == "dev"
            ]
            ho_bd_entries = [
                (cid, a, b)
                for cid, (sp, a, b) in (*case_breakdowns.items(), *clean_case_breakdowns.items())
                if sp == "heldout"
            ]
            all_bd_sum = _summarize_provider_breakdowns(all_bd_entries)
            dev_bd_sum = _summarize_provider_breakdowns(dev_bd_entries)
            ho_bd_sum = _summarize_provider_breakdowns(ho_bd_entries)
            if agg_providers is not None:
                agg_sum = _summarize_provider_breakdowns([("__aggregate__", agg_providers[0], agg_providers[1])])
                defect_all_sum = _summarize_provider_breakdowns([(cid, a, b) for cid, (_, a, b) in case_breakdowns.items()])
                ref_sum = defect_all_sum if case_breakdowns and not clean_case_breakdowns else all_bd_sum
                if cost_complete and ref_sum["n_cases"] > 0 and agg_sum["arm_a_complete"] and agg_sum["arm_b_complete"]:
                    if not (
                        math.isclose(agg_sum["arm_a_priced_usd_mean"], ref_sum["arm_a_priced_usd_mean"], rel_tol=1e-2, abs_tol=1e-6)
                        and math.isclose(agg_sum["arm_b_priced_usd_mean"], ref_sum["arm_b_priced_usd_mean"], rel_tol=1e-2, abs_tol=1e-6)
                    ):
                        raise ValueError(
                            f"results.cost aggregate providers ({agg_sum['arm_a_priced_usd_mean']} -> {agg_sum['arm_b_priced_usd_mean']}) "
                            f"conflict with per-case provider means ({ref_sum['arm_a_priced_usd_mean']} -> {ref_sum['arm_b_priced_usd_mean']})"
                        )
            cost_breakdown_stats = {
                "n_cases": len(all_bd_entries),
                "complete": cost_complete,
                "unpriced_providers": {"arm_a": sorted(unpriced_a), "arm_b": sorted(unpriced_b)},
                "all": all_bd_sum,
                "dev": dev_bd_sum,
                "heldout": ho_bd_sum,
            }
            if clean_case_breakdowns:
                cost_breakdown_stats["clean_cases"] = _summarize_provider_breakdowns(
                    [(cid, a, b) for cid, (_, a, b) in clean_case_breakdowns.items()]
                )
        else:
            assert agg_providers is not None
            agg_all_sum = _summarize_provider_breakdowns([("__aggregate__", agg_providers[0], agg_providers[1])])
            if cost_complete:
                agg_usd_a = sum(float(v["usd"]) for v in agg_providers[0].values())
                agg_usd_b = sum(float(v["usd"]) for v in agg_providers[1].values())
                if cost_a is not None:
                    if not (
                        math.isclose(cost_a, agg_usd_a, rel_tol=1e-2, abs_tol=1e-6)
                        and math.isclose(cost_b, agg_usd_b, rel_tol=1e-2, abs_tol=1e-6)
                    ):
                        raise ValueError(
                            f"results.cost ({cost_a} -> {cost_b}) conflicts with cost.arm_a_providers/arm_b_providers "
                            f"sums ({agg_usd_a} -> {agg_usd_b})"
                        )
                elif agg_usd_a > 0.0:
                    cost_a = agg_usd_a
                    cost_b = agg_usd_b
                    raw_cost_reduction_pct = (cost_a - cost_b) / cost_a
                    cost_reduction_pct = round(raw_cost_reduction_pct, 4)
                    cost_from_breakdown = True
            cost_breakdown_stats = {
                "n_cases": 0,
                "aggregate_only": True,
                "complete": cost_complete,
                "unpriced_providers": {"arm_a": sorted(unpriced_a), "arm_b": sorted(unpriced_b)},
                "all": agg_all_sum,
                "dev": {"n_cases": 0, "providers": {}},
                "heldout": {"n_cases": 0, "providers": {}},
            }
        if cost_pricing:
            cost_breakdown_stats["pricing_used"] = cost_pricing
        if cost_complete and cost_from_breakdown:
            if not cost_metric_explicit:
                cost_metric = "combined_cost"
            if not cost_unit_explicit:
                cost_unit = "USD"

    per_case_cost_stats: dict | None = None
    pcc_raw: dict[str, dict] = {}
    if case_costs:
        all_cost_items = [(cid, a, b) for cid, (_, a, b) in case_costs.items()]
        dev_cost_items = [(cid, a, b) for cid, (sp, a, b) in case_costs.items() if sp == "dev"]
        ho_cost_items = [(cid, a, b) for cid, (sp, a, b) in case_costs.items() if sp == "heldout"]
        all_ser, all_raw = _summarize_per_case_cost(all_cost_items)
        dev_ser, dev_raw = _summarize_per_case_cost(dev_cost_items)
        ho_ser, ho_raw = _summarize_per_case_cost(ho_cost_items)
        pcc_raw = {"all": all_raw, "dev": dev_raw, "heldout": ho_raw}
        per_case_cost_stats = {
            "metric": cost_metric,
            "unit": cost_unit,
            "all": all_ser,
            "dev": dev_ser,
            "heldout": ho_ser,
            "per_case": [
                {
                    "case": cid,
                    "split": sp,
                    "arm_a_cost": _round_cost(a),
                    "arm_b_cost": _round_cost(b),
                    "reduction": _round_cost(a - b),
                    "reduction_pct": round((a - b) / a, 4) if a > 0.0 else None,
                }
                for cid, (sp, a, b) in case_costs.items()
            ],
        }
        if cost_a is not None:
            # Reconcile aggregate results.cost with per-case means so stale/different-unit aggregates cannot fail open.
            if not (
                math.isclose(cost_a, all_raw["arm_a_mean"], rel_tol=1e-2, abs_tol=1e-12)
                and math.isclose(cost_b, all_raw["arm_b_mean"], rel_tol=1e-2, abs_tol=1e-12)
            ):
                raise ValueError(
                    f"results.cost ({cost_a} -> {cost_b}) conflicts with per-case cost means "
                    f"({all_raw['arm_a_mean']} -> {all_raw['arm_b_mean']}); omit aggregate arm_a_cost/arm_b_cost or align units"
                )
        elif all_raw["arm_a_mean"] > 0.0:
            cost_a = all_ser["arm_a_mean"]
            cost_b = all_ser["arm_b_mean"]
            raw_cost_reduction_pct = all_raw["mean_reduction_pct"]
            cost_reduction_pct = round(raw_cost_reduction_pct, 4) if raw_cost_reduction_pct is not None else None

    efficiency_stats: dict | None = None
    efficiency_win = False
    ho_cost_complete = False
    ho_cost_n_cases = 0
    if non_inferiority_margin is not None:
        all_case_diffs = [item["mean_delta"] for item in splits["all"]["per_case_deltas"]]
        ho_case_diffs = [item["mean_delta"] for item in splits["heldout"]["per_case_deltas"]] if has_heldout else []
        all_shift_sf = paired_sign_flip_p([d + non_inferiority_margin for d in all_case_diffs])
        ho_shift_sf = paired_sign_flip_p([d + non_inferiority_margin for d in ho_case_diffs]) if ho_case_diffs else None
        all_nc = splits["all"]["newcombe_ci"]
        ho_nc = splits["heldout"]["newcombe_ci"] if has_heldout else None
        e_noninf = anytime_e_process(all_case_diffs, null_mean=-non_inferiority_margin, alpha=alpha, betting=betting)

        non_inferior_all = (
            all_delta >= -non_inferiority_margin - 1e-12
            and all_nc["one_sided_lower"] >= -non_inferiority_margin - 1e-12
            and all_shift_sf["p_positive"] < alpha
        )
        non_inferior_ho = (
            has_heldout
            and heldout_delta >= -non_inferiority_margin - 1e-12
            and ho_nc is not None
            and ho_nc["one_sided_lower"] >= -non_inferiority_margin - 1e-12
        )
        tango_res = None
        paired_raw = results.get("paired_counts")
        if paired_raw is not None:
            if not isinstance(paired_raw, dict):
                raise ValueError("results.paired_counts must be an object")
            tango_res = tango_paired_noninferiority(
                paired_raw.get("n11"),
                paired_raw.get("n10"),
                paired_raw.get("n01"),
                paired_raw.get("n00"),
                margin=non_inferiority_margin,
                alpha=alpha,
            )
            if not tango_res["non_inferior"]:
                non_inferior_all = False
        cost_met = raw_cost_reduction_pct is not None and raw_cost_reduction_pct >= min_cost_reduction - 1e-12
        per_case_cost_sig = True
        heldout_cost_met = True
        ho_cost_complete = (
            per_case_cost_stats is not None
            and bool(ho_defect_cases)
            and all(cid in case_costs for cid in ho_defect_cases)
        )
        ho_cost_n_cases = pcc_raw["heldout"]["n_cases"] if per_case_cost_stats is not None else 0
        if per_case_cost_stats is not None:
            raw_all = pcc_raw["all"]
            raw_ho = pcc_raw["heldout"]
            all_pct = raw_all["mean_reduction_pct"]
            ho_pct = raw_ho.get("mean_reduction_pct")
            all_med_pct = raw_all["median_reduction_pct"]
            ho_med_pct = raw_ho.get("median_reduction_pct")
            per_case_cost_sig = (
                raw_all["mean_reduction"] > 0.0
                and all_pct is not None
                and all_pct >= min_cost_reduction - 1e-12
                and (all_med_pct is None or all_med_pct > 0.0)
                and raw_all["median_scaled_diff"] > 0.0
                and raw_all["sign_flip"]["p_positive"] < alpha
            )
            heldout_cost_met = (
                raw_ho["n_cases"] > 0
                and raw_ho["mean_reduction"] > 0.0
                and ho_pct is not None
                and ho_pct >= min_cost_reduction - 1e-12
                and (ho_med_pct is None or ho_med_pct > 0.0)
                and raw_ho["median_scaled_diff"] > 0.0
            )
            cost_met = cost_met and per_case_cost_sig and heldout_cost_met
        if not cost_complete:
            cost_met = False
            per_case_cost_sig = False
            heldout_cost_met = False
        clean_cost_offset_blocked = False
        overall_bd_red_pct: float | None = None
        ho_bd_red_pct: float | None = None
        if cost_complete and clean_case_breakdowns and all_bd_entries:
            bd_a_mean = sum(float(v["usd"]) for (_, a, _) in all_bd_entries for v in a.values()) / len(all_bd_entries)
            bd_b_mean = sum(float(v["usd"]) for (_, _, b) in all_bd_entries for v in b.values()) / len(all_bd_entries)
            overall_bd_red_pct = ((bd_a_mean - bd_b_mean) / bd_a_mean) if bd_a_mean > 0.0 else None
            if ho_bd_entries:
                ho_bd_a = sum(float(v["usd"]) for (_, a, _) in ho_bd_entries for v in a.values()) / len(ho_bd_entries)
                ho_bd_b = sum(float(v["usd"]) for (_, _, b) in ho_bd_entries for v in b.values()) / len(ho_bd_entries)
                ho_bd_red_pct = ((ho_bd_a - ho_bd_b) / ho_bd_a) if ho_bd_a > 0.0 else None
            if overall_bd_red_pct is None or overall_bd_red_pct < min_cost_reduction - 1e-12 or (
                ho_bd_red_pct is not None and ho_bd_red_pct < min_cost_reduction - 1e-12
            ):
                clean_cost_offset_blocked = True
                cost_met = False
        efficiency_win = non_inferior_all and non_inferior_ho and cost_met and cost_complete

        efficiency_stats = {
            "margin": non_inferiority_margin,
            "min_cost_reduction": min_cost_reduction,
            "alpha": alpha,
            "all_newcombe_one_sided_lower": all_nc["one_sided_lower"],
            "heldout_newcombe_one_sided_lower": ho_nc["one_sided_lower"] if ho_nc else None,
            "all_shifted_sign_flip": all_shift_sf,
            "heldout_shifted_sign_flip": ho_shift_sf,
            "e_process_noninferiority": e_noninf,
            "cost_metric": cost_metric,
            "cost_unit": cost_unit,
            "arm_a_cost": cost_a,
            "arm_b_cost": cost_b,
            "cost_reduction_pct": cost_reduction_pct,
            "non_inferior_all": non_inferior_all,
            "non_inferior_heldout": non_inferior_ho,
            "cost_reduction_met": cost_met,
            "cost_complete": cost_complete,
            "heldout_cost_complete": ho_cost_complete,
        }
        if cost_breakdown_stats is not None:
            efficiency_stats["unpriced_providers"] = cost_breakdown_stats["unpriced_providers"]
        if per_case_cost_stats is not None:
            efficiency_stats["per_case_cost_sign_flip_all"] = per_case_cost_stats["all"]["sign_flip"]
            if per_case_cost_stats["heldout"].get("n_cases", 0) > 0:
                efficiency_stats["per_case_cost_sign_flip_heldout"] = per_case_cost_stats["heldout"]["sign_flip"]
            efficiency_stats["per_case_cost_significant"] = per_case_cost_sig
            efficiency_stats["heldout_cost_reduction_met"] = heldout_cost_met
        if tango_res is not None:
            efficiency_stats["tango_paired"] = tango_res

    release_gate_failures: list[str] = []
    raw_supported = (
        all_delta > 0
        and heldout_delta > 0
        and p_all < alpha
        and splits["all"]["n_cases"] >= 2
        and splits["all"]["improved_cases"] >= 2
    )
    cr_all = splits["all"].get("cluster_robust_paired_inference") or {}
    single_case_blocked = (
        all_delta > 0
        and heldout_delta > 0
        and p_all < alpha
        and not raw_supported
    )

    if resolved_suite_role == "release_gate":
        common_gate_issues: list[str] = list(model_rg_issues) + list(preflight_audit["release_gate_issues"])
        if splits["heldout"]["n_cases"] < 2:
            common_gate_issues.append(
                f"release_gate requires >= 2 held-out independent cases (observed {splits['heldout']['n_cases']})"
            )
        if clean_a_n == 0 or clean_b_n == 0:
            common_gate_issues.append(
                "release_gate requires clean-negative trials in both arms"
            )
        def _append_cluster_t_issues(issues: list[str], cr: dict, label_prefix: str) -> None:
            if cr.get("status") != "ok" or cr.get("t_stat") is None or cr.get("p_two_sided") is None:
                issues.append(
                    f"{label_prefix}cluster-robust paired Student-t unavailable (status={cr.get('status')}, df={cr.get('df')})"
                )
            elif cr["t_stat"] <= 0.0:
                issues.append(
                    f"{label_prefix}cluster-robust paired Student-t is non-positive (mean_delta={cr.get('mean_delta')}, t={cr.get('t_stat')}, df={cr.get('df')})"
                )
            elif cr["p_two_sided"] >= alpha:
                issues.append(
                    f"{label_prefix}cluster-robust paired Student-t p={cr.get('p_two_sided')} (df={cr.get('df')}) >= {alpha}"
                )

        def _append_clean_cluster_issue(issues: list[str], inf: dict | None, scope_label: str) -> None:
            if inf is None or inf["status"] != "ok" or inf["t_stat"] <= 0.0 or inf["p_two_sided"] >= alpha:
                p_txt = inf.get("p_two_sided") if inf else None
                t_txt = inf.get("t_stat") if inf else None
                st_txt = inf.get("status") if inf else "none"
                issues.append(
                    f"release_gate requires {scope_label} case-cluster t-test t>0 & p<{alpha} "
                    f"(status={st_txt}, t={t_txt}, p={p_txt})"
                )

        supported_gate_issues = list(common_gate_issues)
        if raw_supported:
            _append_cluster_t_issues(supported_gate_issues, cr_all, "")
            if splits["dev"]["n_cases"] > 0:
                ho_split = splits["heldout"]
                p_ho = ho_split["pooled_fisher_p"]
                ho_improved = ho_split["improved_cases"]
                cr_ho = ho_split.get("cluster_robust_paired_inference") or {}
                if ho_improved < 2:
                    supported_gate_issues.append(
                        f"release_gate requires >= 2 improved held-out independent cases (observed {ho_improved})"
                    )
                if p_ho >= alpha:
                    supported_gate_issues.append(
                        f"release_gate requires held-out pooled Fisher p < {alpha} (observed {p_ho})"
                    )
                _append_cluster_t_issues(supported_gate_issues, cr_ho, "held-out ")
        supported_ready = raw_supported and not supported_gate_issues
        precision_candidate = all_delta >= 0 and heldout_delta >= 0 and (
            clean_sig_win
            or fp_ho_sig_win
            or (
                clean_delta is not None
                and clean_delta > 0
                and clean_fisher_p is not None
                and clean_fisher_p < alpha
            )
            or (
                fp_sf_ho is not None
                and fp_sf_ho["mean_diff"] > 0
                and fp_sf_ho["p_two_sided"] < alpha
            )
        )
        precision_gate_issues = list(common_gate_issues)
        if precision_candidate and not (clean_sig_win or fp_ho_sig_win):
            if not parsed_clean_cases and clean_delta is not None and clean_delta > 0 and clean_fisher_p is not None and clean_fisher_p < alpha:
                precision_gate_issues.append(
                    "release_gate forbids unsplit clean guardrails for precision_supported; provide split-tagged clean_cases with >= 2 held-out clean cases"
                )
            elif parsed_clean_cases and clean_delta is not None and clean_delta > 0 and clean_fisher_p is not None and clean_fisher_p < alpha:
                if improved_clean_cases < 2 or ho_improved_clean_cases < 2 or len(ho_clean_cases) < 2 or ho_clean_delta is None or ho_clean_delta <= 0:
                    precision_gate_issues.append(
                        f"release_gate requires >= 2 improved held-out clean_cases with positive delta "
                        f"(improved={improved_clean_cases}, heldout_improved={ho_improved_clean_cases}, heldout clean cases={len(ho_clean_cases)}, delta={ho_clean_delta})"
                    )
                _append_clean_cluster_issue(precision_gate_issues, clean_cluster_inf, "clean_cases")
                if len(ho_clean_cases) < len(parsed_clean_cases):
                    if ho_clean_fisher_p is None or ho_clean_fisher_p >= alpha:
                        precision_gate_issues.append(
                            f"release_gate requires held-out clean_cases Fisher p < {alpha} (observed {ho_clean_fisher_p})"
                        )
                    _append_clean_cluster_issue(precision_gate_issues, ho_clean_cluster_inf, "held-out clean_cases")
            if fp_sf_ho is not None and fp_sf_ho["mean_diff"] > 0 and fp_sf_ho["p_two_sided"] < alpha:
                if not fp_ho_complete:
                    precision_gate_issues.append(
                        "release_gate requires complete false-positive annotations across all held-out cases and guardrails totals"
                    )
                if fp_sf_ho["n_units"] < 2:
                    precision_gate_issues.append(
                        f"release_gate requires >= 2 held-out cases for FP sign-flip (observed {fp_sf_ho['n_units']})"
                    )
                if fp_totals_known and not fp_net_reduced:
                    precision_gate_issues.append(
                        f"aggregate false-positive rate did not decrease ({fp_a}/{agent_runs_a}={round(fp_rate_a, 4)} -> {fp_b}/{agent_runs_b}={round(fp_rate_b, 4)})"
                    )
                if not fp_all_positive:
                    precision_gate_issues.append(
                        "all-split per-case false-positive rate mean difference is non-positive"
                    )
        efficiency_gate_issues = list(common_gate_issues)
        unpriced_blocked = (
            non_inferiority_margin is not None
            and cost_breakdown_stats is not None
            and not cost_complete
            and non_inferior_all
            and non_inferior_ho
            and raw_cost_reduction_pct is not None
            and raw_cost_reduction_pct >= min_cost_reduction - 1e-12
        )
        clean_offset_gate_blocked = (
            non_inferiority_margin is not None
            and clean_cost_offset_blocked
            and non_inferior_all
            and non_inferior_ho
        )
        if efficiency_win or unpriced_blocked or clean_offset_gate_blocked:
            if ho_shift_sf is None or ho_shift_sf["p_positive"] >= alpha:
                efficiency_gate_issues.append(
                    f"release_gate requires held-out shifted sign-flip non-inferiority p < {alpha} "
                    f"(observed {ho_shift_sf['p_positive'] if ho_shift_sf else None})"
                )
            if unpriced_blocked:
                parts = [
                    f"{arm}: {', '.join(provs)}"
                    for arm, provs in cost_breakdown_stats["unpriced_providers"].items()
                    if provs
                ]
                efficiency_gate_issues.append(
                    f"release_gate forbids efficiency_supported while cost breakdown has unpriced provider spend ({'; '.join(parts)})"
                )
            if clean_offset_gate_blocked:
                efficiency_gate_issues.append(
                    "release_gate forbids efficiency_supported because combined cost across defect and clean cases did not meet min_cost_reduction"
                )
            if per_case_cost_stats is None:
                efficiency_gate_issues.append(
                    "release_gate forbids unsplit aggregate results.cost for efficiency_supported; provide per-case arm_a_cost/arm_b_cost across all held-out defect cases"
                )
            else:
                if not ho_cost_complete:
                    efficiency_gate_issues.append(
                        f"release_gate requires per-case arm_a_cost/arm_b_cost across all held-out defect cases (observed {ho_cost_n_cases}/{len(ho_defect_cases)})"
                    )
                if ho_cost_n_cases < 2:
                    efficiency_gate_issues.append(
                        f"release_gate requires >= 2 held-out costed cases for efficiency_supported (observed {ho_cost_n_cases})"
                    )
                if ho_cost_n_cases >= 2 and pcc_raw["heldout"]["sign_flip"]["p_positive"] >= alpha:
                    efficiency_gate_issues.append(
                        f"release_gate requires held-out per-case cost sign-flip p < {alpha} "
                        f"(observed {pcc_raw['heldout']['sign_flip']['p_positive']})"
                    )
        precision_ready = all_delta >= 0 and heldout_delta >= 0 and (clean_sig_win or fp_ho_sig_win) and not common_gate_issues and not ni_tolerated
        if precision_candidate and ni_tolerated:
            precision_gate_issues.append(
                f"precision_supported requires zero tolerated guardrail degradations (tolerated under margin {guardrail_margin}: {', '.join(ni_tolerated)})"
            )
        efficiency_ready = efficiency_win and efficiency_stats is not None and not efficiency_gate_issues
    else:
        supported_gate_issues = []
        precision_gate_issues = []
        supported_ready = raw_supported
        precision_ready = all_delta >= 0 and heldout_delta >= 0 and (clean_sig_win or fp_ho_sig_win) and not ni_tolerated
        efficiency_ready = efficiency_win and efficiency_stats is not None

    if underpowered:
        verdict = "underpowered"
        reason = f"minimum replicates per arm ({min(min_n_a or 0, min_n_b or 0)}) is below required floor ({min_replicates})"
    elif guardrail_issues:
        verdict = "regression"
        reason = "; ".join(guardrail_issues)
    elif non_inferiority_margin is None and (all_delta < 0 or (has_heldout and heldout_delta < 0)):
        verdict = "regression"
        reason = f"recall regressed (all delta={all_delta}, heldout delta={heldout_delta})"
    elif non_inferiority_margin is not None and (
        all_delta < -non_inferiority_margin - 1e-12
        or (has_heldout and heldout_delta < -non_inferiority_margin - 1e-12)
        or (
            (all_delta < 0 or (has_heldout and heldout_delta < 0))
            and not (efficiency_stats and efficiency_stats["cost_reduction_met"])
        )
    ):
        verdict = "regression"
        reason = f"recall regressed beyond non-inferiority/cost criteria (all delta={all_delta}, heldout delta={heldout_delta}, margin=-{non_inferiority_margin})"
    elif not has_heldout:
        verdict = "inconclusive"
        reason = "no heldout split present; cannot rule out dev overfitting"
    elif supported_ready:
        verdict = "supported"
        guardrail_note = (
            f"with guardrails non-inferior within {round(guardrail_margin * 100, 1)} pts"
            if ni_tolerated
            else "with clean guardrails"
        )
        reason = f"statistically significant lift (all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}) {guardrail_note}"
    elif precision_ready:
        verdict = "precision_supported"
        parts = []
        if fp_ho_sig_win:
            parts.append(
                f"held-out per-case FP rate reduction sign-flip p={fp_sf_ho['p_two_sided']} (mean -{fp_sf_ho['mean_diff']}/trial)"
            )
        if clean_sig_win:
            parts.append(
                f"clean specificity +{round(clean_delta * 100, 1)} pts ({clean_a_ok}/{clean_a_n} -> {clean_b_ok}/{clean_b_n}, Fisher p={clean_fisher_p})"
            )
        reason = f"statistically significant precision improvement ({'; '.join(parts)}) with non-inferior recall (all delta={all_delta}, heldout delta={heldout_delta})"
    elif efficiency_ready and efficiency_stats is not None:
        verdict = "efficiency_supported"
        guardrail_note = (
            f"and guardrails non-inferior within {round(guardrail_margin * 100, 1)} pts"
            if ni_tolerated
            else "and clean guardrails"
        )
        reason = (
            f"non-inferior within -{round(non_inferiority_margin * 100, 1)} pts margin "
            f"(all Newcombe lower={efficiency_stats['all_newcombe_one_sided_lower']}, "
            f"heldout lower={efficiency_stats['heldout_newcombe_one_sided_lower']}, "
            f"shifted sign-flip p={efficiency_stats['all_shifted_sign_flip']['p_positive']}) "
            f"with -{round(efficiency_stats['cost_reduction_pct'] * 100, 1)}% {cost_metric} reduction {guardrail_note}"
        )
    else:
        if resolved_suite_role == "release_gate":
            if raw_supported and supported_gate_issues:
                release_gate_failures = supported_gate_issues
            elif precision_candidate and precision_gate_issues:
                release_gate_failures = precision_gate_issues
            elif (efficiency_win or unpriced_blocked or clean_offset_gate_blocked) and efficiency_gate_issues:
                release_gate_failures = efficiency_gate_issues
        if all_delta > 0 and heldout_delta > 0 and splits["all"]["regressed"] == 0:
            verdict = "directional_positive"
            if release_gate_failures:
                reason = (
                    f"consistent zero-regression lift across splits (all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}), "
                    f"blocked by release_gate: {'; '.join(release_gate_failures)}"
                )
            elif single_case_blocked:
                reason = (
                    f"lift observed in {splits['all']['improved_cases']} of {splits['all']['n_cases']} case(s) "
                    f"(all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}); >= 2 independent improved cases required for supported"
                )
            else:
                reason = f"consistent zero-regression lift across splits (all delta=+{all_delta}, heldout delta=+{heldout_delta}, Fisher p={p_all}); more cases or replicates needed for p < {alpha}"
        else:
            verdict = "inconclusive"
            if release_gate_failures:
                reason = (
                    f"blocked by release_gate ({'; '.join(release_gate_failures)}); "
                    f"all delta={all_delta}, heldout delta={heldout_delta}, Fisher p={p_all}"
                )
            else:
                reason = f"no clear lift over noise (all delta={all_delta}, heldout delta={heldout_delta}, Fisher p={p_all})"

    presumption_warnings: list[str] = []
    if not models_present and resolved_suite_role != "release_gate":
        presumption_warnings.append(
            "arm_a_model/arm_b_model provenance metadata is absent; cross-model or reasoning-effort confounds are unverified."
        )
    elif models_present and models_match is False:
        if raw_comparison_type == "model_or_config":
            presumption_warnings.append(
                "Arm A and Arm B use different models, seat counts, or reasoning effort (comparison_type='model_or_config')."
            )
        else:
            presumption_warnings.append(
                "Arm A and Arm B use different models, seat counts, or reasoning effort; do not attribute gains solely to prompts or skills."
            )
    if not preflight_audit["present"]:
        presumption_warnings.append(
            "Clean-room preflight telemetry is absent; read-only tool parity, snapshot immutability, and MCP/hook isolation are unattested."
        )
    else:
        if preflight_audit["tool_asymmetry"]:
            presumption_warnings.append(
                f"Preflight recorded harness tool asymmetry: {preflight_audit['tool_asymmetry']}."
            )
        if resolved_suite_role != "release_gate" and preflight_audit["release_gate_issues"]:
            presumption_warnings.extend(preflight_audit["release_gate_issues"])
    if ni_tolerated:
        presumption_warnings.append(
            f"Guardrail non-inferiority margin ({guardrail_margin}) tolerated point degradation(s) on: "
            f"{', '.join(ni_tolerated)} (all one-sided bounds cleared margin at alpha={alpha}); "
            "inspect guardrails.non_inferiority bounds before shipping."
        )
    if not fp_totals_known and (case_fps or cc_explicit_fp or clean_a_ok < clean_a_n or clean_b_ok < clean_b_n):
        presumption_warnings.append(
            "Incomplete per-case false-positive reporting (missing defect arm_a_fp/arm_b_fp coverage or clean-case failure FP counts); "
            "aggregate false-positive totals were not auto-derived."
        )
    if single_case_blocked:
        presumption_warnings.append(
            f"Pooled Fisher p={p_all} reflects only {splits['all']['improved_cases']} improved case(s) out of {splits['all']['n_cases']}; "
            f"at least 2 independent improved cases are required for supported."
        )
    if release_gate_failures:
        presumption_warnings.append(
            "Release-gate criteria not met: " + "; ".join(release_gate_failures)
        )
    case_sf_all = splits["all"]["case_level_sign_flip"]
    if p_all < alpha and case_sf_all["p_two_sided"] >= alpha:
        presumption_warnings.append(
            f"Pooled Fisher p={p_all} assumes independent trials across replicates, but case-level paired sign-flip "
            f"p={case_sf_all['p_two_sided']} across n={case_sf_all['n_units']} cases (mean delta={case_sf_all['mean_diff']}); "
            f"lift may be concentrated in a subset of cases — add independent cases to confirm cross-case generality."
        )
    if has_heldout and splits["heldout"]["n_cases"] < 2:
        presumption_warnings.append(
            f"Held-out split has only {splits['heldout']['n_cases']} independent case(s); add >= 2 held-out cases for reliable generalization."
        )
    if has_heldout and splits["dev"]["n_defects"] > 0:
        dev_gap = splits["dev"]["delta"] - heldout_delta
        if dev_gap >= 0.15:
            presumption_warnings.append(
                f"Dev lift (+{splits['dev']['delta']}) exceeds held-out lift (+{heldout_delta}) by {round(dev_gap, 4)}; inspect for dev overfitting."
            )
    if clean_a_n == 0 and clean_b_n == 0:
        presumption_warnings.append(
            "No clean-negative trials recorded; false-positive restraint on clean inputs is unverified."
        )
    if agent_runs_a != agent_runs_b:
        presumption_warnings.append(
            f"Unequal arm agent-run totals ({agent_runs_a} vs {agent_runs_b}); false-positive and harmful-fix guardrails are compared as per-run rates."
        )
    if has_ctx_flag:
        unobs = sum(1 for r in per_defect if r.get("context_sufficient") is False)
        if unobs / len(per_defect) >= 0.30:
            presumption_warnings.append(
                f"{unobs}/{len(per_defect)} ({round(unobs / len(per_defect) * 100, 1)}%) defects lacked sufficient context in the frozen packet "
                f"(context_sufficient=false); raw recall mixes unobservable bugs with observable ones — inspect the Observable split too."
            )
    if (
        efficiency_stats is not None
        and efficiency_stats["non_inferior_heldout"]
        and efficiency_stats["heldout_shifted_sign_flip"] is not None
        and efficiency_stats["heldout_shifted_sign_flip"]["p_positive"] >= alpha
    ):
        ho_sf = efficiency_stats["heldout_shifted_sign_flip"]
        presumption_warnings.append(
            f"Held-out pooled Newcombe lower bound cleared -{non_inferiority_margin}, but case-level shifted sign-flip on held-out "
            f"(n={ho_sf['n_units']} cases) is p={ho_sf['p_positive']} >= {alpha}; add independent held-out cases to confirm case-level non-inferiority."
        )
    if cost_breakdown_stats is not None:
        if not cost_breakdown_stats["complete"]:
            parts = [
                f"{arm}={', '.join(provs)}"
                for arm, provs in cost_breakdown_stats["unpriced_providers"].items()
                if provs
            ]
            presumption_warnings.append(
                f"Incomplete multi-provider cost accounting: unpriced token spend in {'; '.join(parts)}. "
                "Aggregate USD totals omit unpriced providers and efficiency_supported is blocked until "
                "results.cost.pricing or direct per-provider usd is supplied."
            )
        total_distinct_cases = len(seen_case_splits) + len(parsed_clean_cases)
        if case_breakdowns and len(case_breakdowns) < len(seen_case_splits):
            presumption_warnings.append(
                f"Partial provider cost breakdown coverage: {len(case_breakdowns)}/{len(seen_case_splits)} "
                f"defect cases reported arm_a_cost_breakdown/arm_b_cost_breakdown (total cases={total_distinct_cases})."
            )
        if non_inferiority_margin is not None and clean_cost_offset_blocked and overall_bd_red_pct is not None:
            presumption_warnings.append(
                f"Clean-case cost spend offset defect-case savings: combined mean cost across defects + clean_cases "
                f"changed by {-overall_bd_red_pct * 100:+.1f}% (below -{min_cost_reduction * 100:.0f}% target), blocking efficiency_supported."
            )
    if per_case_cost_stats is not None:
        if len(case_costs) < len(seen_case_splits):
            presumption_warnings.append(
                f"Partial {cost_metric} coverage: only {len(case_costs)}/{len(seen_case_splits)} cases reported per-case arm_a_cost/arm_b_cost."
            )
        pcc_all = per_case_cost_stats["all"]
        raw_all = pcc_raw["all"]
        raw_dev = pcc_raw["dev"]
        raw_ho = pcc_raw["heldout"]
        unit_s = f" {cost_unit}" if cost_unit else ""
        if raw_all["mean_reduction"] < 0.0 and raw_all["sign_flip"]["p_two_sided"] < alpha:
            inc_pct = (
                f" (+{round(-raw_all['mean_reduction_pct'] * 100, 1)}%)"
                if raw_all["mean_reduction_pct"] is not None
                else ""
            )
            presumption_warnings.append(
                f"Arm B significantly increased {cost_metric} by {_round_cost(-raw_all['mean_reduction'])}{unit_s}/case{inc_pct} "
                f"(case-level sign-flip p={raw_all['sign_flip']['p_two_sided']}); verify the efficiency tradeoff is acceptable."
            )
        if (
            raw_all["mean_reduction_pct"] is not None
            and raw_all["mean_reduction_pct"] >= min_cost_reduction - 1e-12
            and (
                raw_all["sign_flip"]["p_positive"] >= alpha
                or (raw_all["median_reduction_pct"] is not None and raw_all["median_reduction_pct"] <= 0.0)
            )
        ):
            presumption_warnings.append(
                f"Mean {cost_metric} dropped {round(raw_all['mean_reduction_pct'] * 100, 1)}%, but scale-invariant case-level sign-flip "
                f"one-sided p={raw_all['sign_flip']['p_positive']} (median change {round(-(raw_all['median_reduction_pct'] or 0.0) * 100, 1):+.1f}%) "
                f"across n={pcc_all['n_cases']} cases (improved={pcc_all['improved']}, regressed={pcc_all['regressed']}); savings may be driven by outliers."
            )
        if (
            raw_dev["n_cases"] > 0
            and raw_ho["n_cases"] > 0
            and raw_dev["mean_reduction_pct"] is not None
            and raw_ho["mean_reduction_pct"] is not None
            and (raw_dev["mean_reduction_pct"] - raw_ho["mean_reduction_pct"]) >= 0.15
        ):
            presumption_warnings.append(
                f"Dev {cost_metric} reduction ({round(raw_dev['mean_reduction_pct'] * 100, 1)}%) exceeds held-out "
                f"({round(raw_ho['mean_reduction_pct'] * 100, 1)}%) by >= 15 pts; inspect for dev cost overfitting."
            )

    mt_p_values: dict[str, float] = {
        "recall": splits["all"]["case_level_sign_flip"]["p_two_sided"],
    }
    all_e = splits["all"]["e_process"]
    mt_e_values: dict[str, float] = {
        "recall": round(0.5 * (all_e["e_pos"] + all_e["e_neg"]), 4),
    }
    if parsed_clean_cases and clean_case_sign_flip is not None:
        mt_p_values["clean_specificity"] = clean_case_sign_flip["p_two_sided"]
        clean_e = sign_symmetric_e_value(clean_case_rate_diffs, alpha=alpha)
        mt_e_values["clean_specificity"] = clean_e["e_two_sided"]
    elif clean_fisher_p is not None:
        mt_p_values["clean_specificity"] = clean_fisher_p
    if fp_all_diffs and fp_sf_all is not None:
        mt_p_values["fp"] = fp_sf_all["p_two_sided"]
        fp_e = sign_symmetric_e_value(fp_all_diffs, alpha=alpha)
        mt_e_values["fp"] = fp_e["e_two_sided"]
    if case_costs:
        mt_p_values["cost"] = pcc_raw["all"]["sign_flip"]["p_two_sided"]
        cost_e = sign_symmetric_e_value(pcc_raw["all"]["scaled_diffs"], alpha=alpha)
        mt_e_values["cost"] = cost_e["e_two_sided"]

    bh_res = benjamini_hochberg(mt_p_values, alpha=alpha)
    ebh_res = e_benjamini_hochberg(mt_e_values, alpha=alpha)
    multiple_testing_stats = {
        "p_values": mt_p_values,
        "e_values": mt_e_values,
        "bh": bh_res,
        "e_bh": ebh_res,
    }
    if bh_res["m"] >= 2:
        bh_rej = set(bh_res["rejected"])
        suppressed = [k for k, p in mt_p_values.items() if p < alpha and k not in bh_rej]
        if suppressed:
            presumption_warnings.append(
                f"Benjamini-Hochberg FDR adjustment across {bh_res['m']} tested metric families "
                f"({', '.join(mt_p_values)}) suppressed nominal significance on: {', '.join(suppressed)}."
            )
    if ebh_res["m"] >= 2:
        ebh_rej = set(ebh_res["rejected"])
        e_thresh = 1.0 / alpha
        suppressed_e = [k for k, ev in mt_e_values.items() if ev >= e_thresh - 1e-12 and k not in ebh_rej]
        if suppressed_e:
            presumption_warnings.append(
                f"e-BH FDR adjustment across {ebh_res['m']} e-value families rejected only k={ebh_res['k_rejected']} "
                f"(suppressed e >= {round(e_thresh, 2)}: {', '.join(suppressed_e)})."
            )

    item_diagnostics = {
        "n_items": len(item_diag_items),
        "mean_jitter": round(sum(it["mean_jitter"] for it in item_diag_items) / len(item_diag_items), 4),
        "summary": {
            st: item_status_counts.get(st, 0)
            for st in ("ceiling_item", "floor_item", "discriminating_improved", "discriminating_regressed", "noisy_tie", "informative")
        },
        "items": item_diag_items,
    }

    output = {
        "schema_version": 1,
        "suite_role": resolved_suite_role,
        "verdict": verdict,
        "reason": reason,
        "min_replicates_required": min_replicates,
        "observed_min_replicates": {"arm_a": min_n_a, "arm_b": min_n_b},
        "splits": splits,
        "precision": precision_stats,
        "multiple_testing": multiple_testing_stats,
        "item_diagnostics": item_diagnostics,
        "model_provenance": model_provenance,
        "preflight": preflight_audit,
        "guardrails": {
            "arm_a_false_positives": fp_a,
            "arm_b_false_positives": fp_b,
            "arm_a_fp_per_trial": round(fp_rate_a, 4),
            "arm_b_fp_per_trial": round(fp_rate_b, 4),
            "arm_a_harmful_fixes": harm_a,
            "arm_b_harmful_fixes": harm_b,
            "arm_a_harm_per_trial": round(harm_rate_a, 4),
            "arm_b_harm_per_trial": round(harm_rate_b, 4),
            "arm_a_clean_specificity": f"{clean_a_ok}/{clean_a_n}" if clean_a_n else "n/a",
            "arm_b_clean_specificity": f"{clean_b_ok}/{clean_b_n}" if clean_b_n else "n/a",
            "issues": guardrail_issues,
            **(
                {
                    "non_inferiority": {
                        "margin": guardrail_margin,
                        "alpha": alpha,
                        "passed": all(c.get("passed", True) for c in ni_checks.values()),
                        "tolerated": ni_tolerated,
                        "checks": ni_checks,
                    }
                }
                if guardrail_margin > 0.0
                else {}
            ),
        },
        "presumption_warnings": presumption_warnings,
        "per_defect": per_defect,
    }
    if resolved_suite_role == "release_gate" and release_gate_failures:
        output["release_gate_failures"] = release_gate_failures
    if efficiency_stats is not None:
        output["efficiency"] = efficiency_stats
    if per_case_cost_stats is not None:
        output["per_case_cost"] = per_case_cost_stats
    if cost_breakdown_stats is not None:
        output["cost_breakdown"] = cost_breakdown_stats
    if by_lang:
        output["by_lang"] = by_lang
    if ensemble_draw is not None:
        output["ensemble_draw"] = ensemble_draw
        output["ensemble_mode"] = ensemble_mode
    return output


def sequential_check(
    results: dict,
    *,
    split: str = "all",
    margin: float = 0.0,
    alpha: float = 0.05,
    suite_role: str | None = None,
    betting: str = "mixture",
    guardrail_non_inferiority_margin: float = DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN,
) -> dict:
    """Anytime-valid sequential stopping check over streaming case-level A/B differences."""
    if split not in ("all", "dev", "heldout"):
        raise ValueError("split must be 'all', 'dev', or 'heldout'")
    if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not math.isfinite(margin):
        raise ValueError("margin must be a finite number in [0.0, 0.5]")
    margin = float(margin)
    if not (0.0 <= margin <= 0.5):
        raise ValueError("margin must lie in [0.0, 0.5]")
    alpha = _require_open_unit_float(alpha, "alpha")
    if betting not in ("mixture", "agrapa", "hedged_capital"):
        raise ValueError("betting must be 'mixture', 'agrapa', or 'hedged_capital'")
    guardrail_margin = _require_guardrail_margin(guardrail_non_inferiority_margin)

    scored = score_ab(
        results,
        min_replicates=1,
        alpha=alpha,
        suite_role=suite_role,
        betting=betting,
        guardrail_non_inferiority_margin=guardrail_margin,
    )
    sp = scored["splits"][split]
    diffs = [item["mean_delta"] for item in sp.get("per_case_deltas", [])]
    e_proc = anytime_e_process(diffs, null_mean=-margin, alpha=alpha, betting=betting)
    guardrail_issues = list(scored["guardrails"]["issues"])
    ho_split = scored["splits"]["heldout"]
    has_ho = ho_split.get("n_defects", 0) > 0
    ho_regressed = has_ho and ho_split["delta"] < -margin - 1e-12

    ni_info = scored["guardrails"].get("non_inferiority")
    ni_failed = (
        [c for c in ni_info.get("checks", {}).values() if not c.get("passed", True)]
        if ni_info is not None
        else []
    )
    only_cluster_abstained = (
        bool(guardrail_issues)
        and ni_info is not None
        and len(guardrail_issues) == len(ni_failed)
        and all(c.get("cluster_abstained_only", False) for c in ni_failed)
    )
    hard_guardrail_issues = bool(guardrail_issues) and not only_cluster_abstained

    action = e_proc["stop_decision"]
    stop_reason = None
    if hard_guardrail_issues:
        action = "stop_regression"
        stop_reason = "guardrail regression: " + "; ".join(guardrail_issues)
    elif action == "stop_supported":
        if split == "all" and not has_ho:
            action = "continue"
            stop_reason = "no heldout split present; refusing stop_supported on dev-only data"
        elif (split == "all" or scored["suite_role"] == "release_gate") and ho_regressed:
            action = "stop_regression"
            stop_reason = f"heldout regressed (delta={ho_split['delta']} < -{margin})"
        elif only_cluster_abstained:
            action = "continue"
            stop_reason = "release_gate guardrail cluster check needs >= 2 independent cases: " + "; ".join(guardrail_issues)
        elif scored["suite_role"] == "release_gate":
            rg_issues: list[str] = []
            if split == "dev":
                rg_issues.append(
                    "release_gate requires split='all' or 'heldout'; refusing stop_supported on dev-only split"
                )
            if ho_split.get("n_cases", 0) < 2:
                rg_issues.append(
                    f"release_gate requires >= 2 held-out independent cases (observed {ho_split.get('n_cases', 0)})"
                )
            prec = scored["precision"]
            if prec.get("arm_a_clean_rate") is None or prec.get("arm_b_clean_rate") is None:
                rg_issues.append("release_gate requires clean-negative trials in both arms")
            rg_issues.extend((scored.get("model_provenance") or {}).get("release_gate_issues") or ())
            rg_issues.extend((scored.get("preflight") or {}).get("release_gate_issues") or ())
            if rg_issues:
                action = "continue"
                stop_reason = "release_gate criteria not yet met: " + "; ".join(rg_issues)
    elif action == "continue" and only_cluster_abstained:
        stop_reason = "release_gate guardrail cluster check needs >= 2 independent cases: " + "; ".join(guardrail_issues)

    out = {
        "schema_version": 1,
        "suite_role": scored["suite_role"],
        "split": split,
        "margin": margin,
        "null_mean": -margin,
        "alpha": alpha,
        "n_cases": len(diffs),
        "recommended_action": action,
        "guardrail_issues": guardrail_issues,
        "e_process": e_proc,
    }
    if guardrail_margin > 0.0:
        out["guardrail_non_inferiority_margin"] = guardrail_margin
        if ni_info is not None:
            out["guardrail_non_inferiority"] = ni_info
    if stop_reason is not None:
        out["reason"] = stop_reason
    return out


def audit_sample(
    results: dict,
    *,
    sample_size: int = 10,
    seed: int = 0,
    strata: str = "split_and_outcome",
) -> dict:
    """Draw a deterministic stratified sample across splits, outcomes, or languages for manual audit."""
    if not isinstance(results, dict):
        raise ValueError("results must be a JSON object")
    if type(sample_size) is not int or sample_size < 1:
        raise ValueError("sample_size must be a positive integer")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if strata not in ("split_and_outcome", "split", "lang"):
        raise ValueError("strata must be 'split_and_outcome', 'split', or 'lang'")

    scored = score_ab(results, min_replicates=1)
    units: list[dict] = []
    for entry in scored["per_defect"]:
        if entry["arm_a_rate"] == 0.0 and entry["arm_b_rate"] == 0.0:
            outcome = "both_zero"
        else:
            outcome = entry["direction"]
        units.append({
            "kind": "defect",
            "case": entry["case"],
            "defect": entry["defect"],
            "split": entry["split"],
            "lang": entry.get("lang"),
            "outcome": outcome,
            "delta": entry["delta"],
        })
    for crow in results.get("clean_cases") or []:
        cid = crow["case"].strip()
        outcome = "clean_failed" if (crow["arm_a_ok"] < crow["arm_a_trials"] or crow["arm_b_ok"] < crow["arm_b_trials"]) else "clean_ok"
        units.append({
            "kind": "clean_case",
            "case": cid,
            "defect": None,
            "split": crow["split"],
            "lang": crow["lang"].strip() if isinstance(crow.get("lang"), str) and crow["lang"].strip() else None,
            "outcome": outcome,
            "delta": round((crow["arm_b_ok"] / crow["arm_b_trials"]) - (crow["arm_a_ok"] / crow["arm_a_trials"]), 4),
        })

    buckets: dict[str, list[dict]] = {}
    for u in units:
        if strata == "split_and_outcome":
            key = f"{u['split']}:{u['outcome']}"
        elif strata == "split":
            key = u["split"]
        else:
            key = f"{u['split']}:{u['lang'] or 'unknown'}"
        u["stratum"] = key
        buckets.setdefault(key, []).append(u)

    rng = random.Random(seed)
    for key in sorted(buckets):
        buckets[key].sort(key=lambda u: (u["kind"], u["case"], u["defect"] or ""))
        rng.shuffle(buckets[key])

    outcome_rank = {"regressed": 4, "clean_failed": 4, "both_zero": 3, "improved": 2, "tied": 1, "clean_ok": 1}

    def _stratum_priority(key: str) -> tuple[int, int, str]:
        sp_part, _, out_part = key.partition(":")
        return (-outcome_rank.get(out_part, 0), 0 if sp_part == "heldout" else 1, key)

    target = min(sample_size, len(units))
    alloc: dict[str, int] = {key: 0 for key in buckets}
    # Pass 1: guarantee stratum representation prioritizing regressions, clean failures, and heldout
    for key in sorted(buckets, key=_stratum_priority):
        if sum(alloc.values()) >= target:
            break
        alloc[key] = 1

    # Pass 2: proportional largest-remainder allocation for remaining capacity
    remaining = target - sum(alloc.values())
    if remaining > 0:
        cap = {key: len(buckets[key]) - alloc[key] for key in buckets}
        tot_cap = sum(cap.values())
        if tot_cap > 0:
            raw_shares = {key: remaining * (cap[key] / tot_cap) for key in buckets}
            for key in buckets:
                add = min(cap[key], int(math.floor(raw_shares[key])))
                alloc[key] += add
                cap[key] -= add
            leftover = target - sum(alloc.values())
            for key in sorted(buckets, key=lambda k: (-(raw_shares[k] - math.floor(raw_shares[k])), _stratum_priority(k))):
                if leftover <= 0:
                    break
                if cap[key] > 0:
                    alloc[key] += 1
                    cap[key] -= 1
                    leftover -= 1

    selected: list[dict] = []
    for key in sorted(buckets):
        selected.extend(buckets[key][:alloc[key]])

    return {
        "schema_version": 1,
        "strata": strata,
        "seed": seed,
        "requested_size": sample_size,
        "total_units": len(units),
        "selected_count": len(selected),
        "stratum_counts": {key: alloc[key] for key in sorted(buckets) if alloc[key] > 0},
        "available_strata": {key: len(buckets[key]) for key in sorted(buckets)},
        "selected": selected,
    }


def _parse_cal_binary(val: object, label: str) -> int:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float)) and math.isfinite(val) and val in (0, 1):
        return int(val)
    raise ValueError(f"{label} must be 0, 1, or boolean")


def _parse_cal_prob(val: object, label: str) -> float:
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float)) and math.isfinite(val) and 0.0 <= float(val) <= 1.0:
        return float(val)
    raise ValueError(f"{label} must be boolean or in [0.0, 1.0]")


def calibrate_grader(data: dict, *, alpha: float = 0.05) -> dict:
    """Estimate calibrated prevalence via Rogan-Gladen (summary/binary) and unbiased PPI++ (paired + unlabeled)."""
    if not isinstance(data, dict):
        raise ValueError("calibration payload must be a JSON object")
    alpha = _require_open_unit_float(alpha, "alpha")

    cal_raw = data.get("calibration")
    y_cal: list[int] = []
    f_cal: list[float] = []
    if cal_raw is not None:
        if not isinstance(cal_raw, list):
            raise ValueError("calibration must be a list of {'human', 'grader'} objects")
        for idx, row in enumerate(cal_raw):
            if not isinstance(row, dict):
                raise ValueError(f"calibration row {idx} must be an object")
            y_cal.append(_parse_cal_binary(row.get("human"), f"calibration[{idx}].human"))
            f_cal.append(_parse_cal_prob(row.get("grader"), f"calibration[{idx}].grader"))

    has_summary_conf = any(k in data for k in ("tp", "fn", "tn", "fp"))
    if has_summary_conf:
        if not all(k in data for k in ("tp", "fn", "tn", "fp")):
            raise ValueError("summary calibration counts require all of tp, fn, tn, fp")
        tp = _require_nonneg_int(data["tp"], "tp")
        fn = _require_nonneg_int(data["fn"], "fn")
        tn = _require_nonneg_int(data["tn"], "tn")
        fp = _require_nonneg_int(data["fp"], "fp")
        if cal_raw is not None:
            row_tp = sum(1 for y, f in zip(y_cal, f_cal) if y == 1 and f >= 0.5)
            row_fn = sum(1 for y, f in zip(y_cal, f_cal) if y == 1 and f < 0.5)
            row_tn = sum(1 for y, f in zip(y_cal, f_cal) if y == 0 and f < 0.5)
            row_fp = sum(1 for y, f in zip(y_cal, f_cal) if y == 0 and f >= 0.5)
            if (tp, fn, tn, fp) != (row_tp, row_fn, row_tn, row_fp):
                raise ValueError("summary tp/fn/tn/fp conflict with row-level calibration counts")
    elif cal_raw is not None:
        tp = sum(1 for y, f in zip(y_cal, f_cal) if y == 1 and f >= 0.5)
        fn = sum(1 for y, f in zip(y_cal, f_cal) if y == 1 and f < 0.5)
        tn = sum(1 for y, f in zip(y_cal, f_cal) if y == 0 and f < 0.5)
        fp = sum(1 for y, f in zip(y_cal, f_cal) if y == 0 and f >= 0.5)
    else:
        raise ValueError("must provide 'calibration' rows or summary tp/fn/tn/fp")

    unlab_raw = data.get("unlabeled_grader")
    has_obs_counts = ("observed_positive" in data) or ("observed_total" in data)
    if has_obs_counts and not ("observed_positive" in data and "observed_total" in data):
        raise ValueError("observed_positive and observed_total must be provided together")

    if unlab_raw is not None:
        if not isinstance(unlab_raw, list) or not unlab_raw:
            raise ValueError("unlabeled_grader must be a non-empty list")
        f_unlab = [_parse_cal_prob(v, f"unlabeled_grader[{idx}]") for idx, v in enumerate(unlab_raw)]
        obs_n = len(f_unlab)
        obs_pos = sum(1 for v in f_unlab if v >= 0.5)
        f_unlab_bar = sum(f_unlab) / obs_n
        var_f_unlab = sum((v - f_unlab_bar) ** 2 for v in f_unlab) / (obs_n - 1) if obs_n >= 2 else 0.0
        if has_obs_counts:
            exp_pos = _require_nonneg_int(data["observed_positive"], "observed_positive")
            exp_n = _require_nonneg_int(data["observed_total"], "observed_total")
            if exp_n != obs_n or exp_pos != obs_pos:
                raise ValueError("observed_positive/observed_total conflict with unlabeled_grader list")
    elif has_obs_counts:
        obs_pos = _require_nonneg_int(data["observed_positive"], "observed_positive")
        obs_n = _require_nonneg_int(data["observed_total"], "observed_total")
        if obs_n < 1 or obs_pos > obs_n:
            raise ValueError("observed_total must be >= 1 and observed_positive <= observed_total")
        f_unlab_bar = obs_pos / obs_n
        var_f_unlab = (obs_pos * (obs_n - obs_pos) / (obs_n * (obs_n - 1))) if obs_n >= 2 else 0.0
    else:
        raise ValueError("must provide unlabeled_grader or observed_positive/observed_total")

    n_pos = tp + fn
    n_neg = tn + fp
    p_obs = obs_pos / obs_n
    z_crit = NormalDist().inv_cdf(1.0 - alpha / 2.0)

    if n_pos == 0 or n_neg == 0:
        rogan_gladen = {
            "status": "insufficient_calibration",
            "n_pos": n_pos,
            "n_neg": n_neg,
            "observed_prevalence": round(p_obs, 4),
            "adjusted_prevalence": None,
            "reason": "calibration set requires at least one human-positive and one human-negative item",
        }
    else:
        q1 = tp / n_pos
        q0 = tn / n_neg
        youden_j = q0 + q1 - 1.0
        if youden_j <= 1e-12:
            rogan_gladen = {
                "status": "uninformative_grader",
                "n_pos": n_pos,
                "n_neg": n_neg,
                "observed_prevalence": round(p_obs, 4),
                "sensitivity": round(q1, 4),
                "specificity": round(q0, 4),
                "youden_j": round(youden_j, 4),
                "adjusted_prevalence": None,
                "reason": "Youden J = sensitivity + specificity - 1 <= 0; Rogan-Gladen correction is undefined/uninformative",
            }
        else:
            p_adj_unclamped = (p_obs + q0 - 1.0) / youden_j
            p_adj = max(0.0, min(1.0, p_adj_unclamped))
            p_v = (obs_pos + 0.5) / (obs_n + 1.0)
            q1_v = (tp + 0.5) / (n_pos + 1.0)
            q0_v = (tn + 0.5) / (n_neg + 1.0)
            j_v = q0_v + q1_v - 1.0
            pi_v = max(0.0, min(1.0, (p_v + q0_v - 1.0) / j_v)) if j_v > 0.0 else p_adj
            var_rg = (
                p_v * (1.0 - p_v) / obs_n
                + (pi_v ** 2) * q1_v * (1.0 - q1_v) / n_pos
                + ((1.0 - pi_v) ** 2) * q0_v * (1.0 - q0_v) / n_neg
            ) / (youden_j ** 2)
            se_rg = math.sqrt(max(0.0, var_rg))
            rogan_gladen = {
                "status": "ok",
                "n_pos": n_pos,
                "n_neg": n_neg,
                "observed_prevalence": round(p_obs, 4),
                "sensitivity": round(q1, 4),
                "specificity": round(q0, 4),
                "youden_j": round(youden_j, 4),
                "unclamped_prevalence": round(p_adj_unclamped, 4),
                "adjusted_prevalence": round(p_adj, 4),
                "se": round(se_rg, 4),
                "ci_lower": round(max(0.0, min(1.0, p_adj_unclamped - z_crit * se_rg)), 4),
                "ci_upper": round(max(0.0, min(1.0, p_adj_unclamped + z_crit * se_rg)), 4),
                "alpha": alpha,
            }

    n_cal = len(y_cal)
    if n_cal < 2 or obs_n < 2:
        ppi_pp = {
            "status": "insufficient_calibration",
            "n_cal": n_cal,
            "n_unlabeled": obs_n,
            "reason": "PPI++ requires >= 2 row-level calibration pairs and >= 2 unlabeled observations",
        }
    elif n_pos == 0 or n_neg == 0:
        ppi_pp = {
            "status": "insufficient_calibration",
            "n_cal": n_cal,
            "n_pos": n_pos,
            "n_neg": n_neg,
            "n_unlabeled": obs_n,
            "reason": "PPI++ calibration set requires at least one human-positive and one human-negative item",
        }
    else:
        f_cal_eff = f_cal if unlab_raw is not None else [1.0 if f >= 0.5 else 0.0 for f in f_cal]
        y_bar = sum(y_cal) / n_cal
        f_bar = sum(f_cal_eff) / n_cal
        cov_yf = sum((y - y_bar) * (f - f_bar) for y, f in zip(y_cal, f_cal_eff)) / (n_cal - 1)
        var_f_cal = sum((f - f_bar) ** 2 for f in f_cal_eff) / (n_cal - 1)
        denom = var_f_cal + (n_cal / obs_n) * var_f_unlab
        lam_ppi = 0.0 if denom <= 1e-12 else cov_yf / denom
        est_raw = y_bar + lam_ppi * (f_unlab_bar - f_bar)
        est = max(0.0, min(1.0, est_raw))
        r_bar = y_bar - lam_ppi * f_bar
        var_rect = sum(((y - lam_ppi * f) - r_bar) ** 2 for y, f in zip(y_cal, f_cal_eff)) / (n_cal - 1)
        se_ppi = math.sqrt(max(0.0, var_rect / n_cal + (lam_ppi ** 2) * var_f_unlab / obs_n))
        t_crit = _student_t_quantile(1.0 - alpha / 2.0, n_cal - 1)
        var_y = sum((y - y_bar) ** 2 for y in y_cal) / (n_cal - 1)
        se_class = math.sqrt(max(0.0, var_y / n_cal))
        var_red_pct = round((1.0 - (se_ppi ** 2) / (se_class ** 2)) * 100.0, 2) if se_class > 0.0 else 0.0
        ppi_pp = {
            "status": "ok",
            "n_cal": n_cal,
            "n_unlabeled": obs_n,
            "lambda_ppi": round(lam_ppi, 6),
            "unclamped_estimate": round(est_raw, 4),
            "estimate": round(est, 4),
            "se": round(se_ppi, 6),
            "df": n_cal - 1,
            "ci_lower": round(max(0.0, min(1.0, est_raw - t_crit * se_ppi)), 4),
            "ci_upper": round(max(0.0, min(1.0, est_raw + t_crit * se_ppi)), 4),
            "classical_human_only": {
                "estimate": round(y_bar, 4),
                "se": round(se_class, 6),
                "ci_lower": round(max(0.0, y_bar - t_crit * se_class), 4),
                "ci_upper": round(min(1.0, y_bar + t_crit * se_class), 4),
            },
            "variance_reduction_pct": var_red_pct,
            "alpha": alpha,
            "method": "ppi_plus_plus",
        }

    return {
        "schema_version": 1,
        "alpha": alpha,
        "calibration_total": n_pos + n_neg,
        "unlabeled_total": obs_n,
        "rogan_gladen": rogan_gladen,
        "ppi_pp": ppi_pp,
    }


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    mine = sub.add_parser("mine-history", help="Mine real (intro -> fix) pairs from git history")
    mine.add_argument("--repo", type=Path, default=Path("."))
    mine.add_argument("--ref", default="HEAD")
    mine.add_argument("--limit", type=int, default=120)
    mine.add_argument("--match-mode", choices=("conventional", "broad"), default="conventional")
    mine.add_argument("--verify-test-cmd", default=None, help="Optional test command to verify fail-to-pass across fix~1 and fix in isolated worktrees")
    mine.add_argument("--verify-limit", type=int, default=DEFAULT_VERIFY_LIMIT)
    mine.add_argument("--verify-timeout", type=int, default=DEFAULT_VERIFY_TIMEOUT)

    gate = sub.add_parser("sanity-gate", help="Validate benchmark suite balance, dummies, ceiling saturation, and item difficulty")
    gate.add_argument("--suite", type=Path, required=True)
    gate.add_argument("--min-clean", type=int, default=2)
    gate.add_argument("--min-heldout", type=int, default=2)
    gate.add_argument("--weak-recall", type=float)
    gate.add_argument("--max-weak-recall", type=float, default=DEFAULT_CEILING_MAX_WEAK_RECALL)
    gate.add_argument("--pilot-results", type=Path, help="Optional pilot results.json to separate hard items from impossible floor items")

    audit = sub.add_parser("audit-sample", help="Draw a stratified deterministic sample across splits, outcomes, or languages for manual audit")
    audit.add_argument("--results", type=Path, required=True)
    audit.add_argument("--size", type=int, default=10)
    audit.add_argument("--seed", type=int, default=0)
    audit.add_argument("--strata", choices=("split_and_outcome", "split", "lang"), default="split_and_outcome")

    cal = sub.add_parser("calibrate-grader", help="Calibrate noisy automated grader prevalence with Rogan-Gladen and PPI++")
    cal.add_argument("--input", type=Path, required=True)
    cal.add_argument("--alpha", type=float, default=0.05)

    plan = sub.add_parser("plan-replicates", help="Compute independent agent replicates needed for statistical power")
    plan.add_argument("--from-pilot", type=Path, help="Optional pilot results.json to infer baseline rate, case count, and Bessel paired-delta ICC")
    plan.add_argument("--cases", type=int, default=None)
    plan.add_argument("--baseline-rate", type=float, default=None)
    plan.add_argument("--target-lift", type=float, required=True)
    plan.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    plan.add_argument("--alpha", type=float, default=0.05, help="Two-sided significance level in (0, 1) (default: 0.05)")
    plan.add_argument("--power", type=float, default=0.80, help="Target statistical power in (0, 1) (default: 0.80)")
    plan.add_argument("--icc", type=float, default=None, help="Assumed intra-case correlation in [0.0, 1.0) (defaults to 0.0, or pilot paired-delta ICC with --from-pilot)")
    plan.add_argument("--paired-corr", type=float, default=None, help="Assumed within-case cross-arm correlation in [0.0, 1.0) when using a marginal ICC (default: 0.0)")

    score = sub.add_parser("score-ab", help="Score multi-replicate A/B eval results with CIs, Fisher p-value, case-level sign-flip, e-values, and non-inferiority gate")
    score.add_argument("--results", type=Path, required=True)
    score.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    score.add_argument(
        "--ensemble-draw",
        type=int,
        help="Optional ensemble draw size for exact hypergeometric catch probabilities",
    )
    score.add_argument(
        "--ensemble-mode",
        choices=("pure", "hybrid"),
        default="pure",
        help="Ensemble comparison mode: 'pure' (draw of A vs draw of B) or 'hybrid' (draw of A vs draw/2 A + draw/2 B)",
    )
    score.add_argument(
        "--non-inferiority-margin",
        type=float,
        help="Optional non-inferiority margin in (0, 0.5] to enable efficiency_supported verdict when paired with cost reduction",
    )
    score.add_argument(
        "--min-cost-reduction",
        type=float,
        default=DEFAULT_MIN_COST_REDUCTION,
        help="Minimum fractional cost reduction in (0, 1) required for efficiency_supported (default: 0.15)",
    )
    score.add_argument("--alpha", type=float, default=0.05, help="Significance level in (0, 1) (default: 0.05)")
    score.add_argument(
        "--suite-role",
        choices=("dev_diagnostic", "release_gate"),
        default=None,
        help="Suite strictness tier overriding results.suite_role (default: results.suite_role or dev_diagnostic)",
    )
    score.add_argument(
        "--betting",
        choices=("mixture", "agrapa", "hedged_capital"),
        default="mixture",
        help="Anytime-valid e-process betting strategy (default: mixture)",
    )
    score.add_argument(
        "--f-beta",
        type=float,
        default=1.0,
        help="Positive beta parameter for rate-normalized weighted F_beta inside precision output (default: 1.0)",
    )
    score.add_argument(
        "--guardrail-non-inferiority-margin",
        type=float,
        default=DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN,
        help=(
            "Opt-in one-sided non-inferiority margin in [0.0, 0.2] for FP rate and clean specificity guardrails "
            "(default: 0.0 strict zero-tolerance; harmful fixes and missing clean trials are never relaxed)"
        ),
    )

    seq = sub.add_parser("sequential-check", help="Anytime-valid sequential e-value stopping check over streaming case-level A/B differences")
    seq.add_argument("--results", type=Path, required=True)
    seq.add_argument("--split", choices=("all", "dev", "heldout"), default="all")
    seq.add_argument("--margin", type=float, default=0.0, help="Non-inferiority margin in [0.0, 0.5] (0.0 = superiority test)")
    seq.add_argument("--alpha", type=float, default=0.05, help="Two-sided anytime Type I error bound in (0, 1)")
    seq.add_argument(
        "--suite-role",
        choices=("dev_diagnostic", "release_gate"),
        default=None,
        help="Suite strictness tier overriding results.suite_role (default: results.suite_role or dev_diagnostic)",
    )
    seq.add_argument("--betting", choices=("mixture", "agrapa", "hedged_capital"), default="mixture")
    seq.add_argument(
        "--guardrail-non-inferiority-margin",
        type=float,
        default=DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN,
        help="Opt-in one-sided non-inferiority margin in [0.0, 0.2] for FP/clean guardrails (default: 0.0)",
    )

    rep = sub.add_parser("report", help="Generate a self-contained interactive HTML report explaining stats, power, and presumptions")
    rep.add_argument("--results", type=Path, required=True)
    rep.add_argument("--out", type=Path, required=True, help="Output path for self-contained HTML report")
    rep.add_argument("--title", default="Evaluation Report", help="Report heading")
    rep.add_argument("--suite", type=Path, help="Optional suite JSON to include three-tier discrimination & ceiling gauge")
    rep.add_argument("--weak-recall", type=float, help="Optional weak-baseline recall for ceiling-saturation gauge")
    rep.add_argument("--min-replicates", type=int, default=DEFAULT_MIN_REPLICATES)
    rep.add_argument("--ensemble-draw", type=int)
    rep.add_argument("--ensemble-mode", choices=("pure", "hybrid"), default="pure")
    rep.add_argument("--non-inferiority-margin", type=float)
    rep.add_argument("--min-cost-reduction", type=float, default=DEFAULT_MIN_COST_REDUCTION)
    rep.add_argument("--alpha", type=float, default=0.05)
    rep.add_argument("--suite-role", choices=("dev_diagnostic", "release_gate"), default=None)
    rep.add_argument("--betting", choices=("mixture", "agrapa", "hedged_capital"), default="mixture")
    rep.add_argument("--f-beta", type=float, default=1.0)
    rep.add_argument(
        "--guardrail-non-inferiority-margin",
        type=float,
        default=DEFAULT_GUARDRAIL_NON_INFERIORITY_MARGIN,
        help="Opt-in one-sided non-inferiority margin in [0.0, 0.2] for FP/clean guardrails (default: 0.0)",
    )

    return p


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "mine-history":
            out = mine_history(
                args.repo,
                ref=args.ref,
                limit=args.limit,
                match_mode=args.match_mode,
                verify_test_cmd=args.verify_test_cmd,
                verify_limit=args.verify_limit,
                verify_timeout=args.verify_timeout,
            )
            if args.verify_test_cmd is not None:
                code = 0 if any((p.get("verification") or {}).get("verified_fail_to_pass") for p in out["pairs"]) else 1
            else:
                code = 0 if out["pairs"] else 1
        elif args.command == "sanity-gate":
            suite = json.loads(args.suite.read_text(encoding="utf-8-sig"))
            pilot_res = (
                json.loads(args.pilot_results.read_text(encoding="utf-8-sig"))
                if args.pilot_results is not None
                else None
            )
            out = run_sanity_gate(
                suite,
                min_clean=args.min_clean,
                min_heldout=args.min_heldout,
                weak_recall=args.weak_recall,
                max_weak_recall=args.max_weak_recall,
                pilot_results=pilot_res,
            )
            code = 0 if out["passed"] else 1
        elif args.command == "audit-sample":
            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            out = audit_sample(
                results,
                sample_size=args.size,
                seed=args.seed,
                strata=args.strata,
            )
            code = 0 if out["selected_count"] > 0 else 1
        elif args.command == "calibrate-grader":
            cal_data = json.loads(args.input.read_text(encoding="utf-8-sig"))
            out = calibrate_grader(cal_data, alpha=args.alpha)
            code = 0 if (out["rogan_gladen"].get("status") == "ok" or out["ppi_pp"].get("status") == "ok") else 1
        elif args.command == "plan-replicates":
            if args.from_pilot is not None:
                pilot = json.loads(args.from_pilot.read_text(encoding="utf-8-sig"))
                out = plan_replicates_from_pilot(
                    pilot,
                    target_lift=args.target_lift,
                    cases=args.cases,
                    baseline_rate=args.baseline_rate,
                    min_replicates=args.min_replicates,
                    alpha=args.alpha,
                    power=args.power,
                    icc=args.icc,
                    paired_corr=args.paired_corr,
                )
            else:
                if args.cases is None or args.baseline_rate is None:
                    raise ValueError("--cases and --baseline-rate are required unless --from-pilot is supplied")
                out = plan_replicates(
                    cases=args.cases,
                    baseline_rate=args.baseline_rate,
                    target_lift=args.target_lift,
                    min_replicates=args.min_replicates,
                    alpha=args.alpha,
                    power=args.power,
                    icc=0.0 if args.icc is None else args.icc,
                    paired_corr=0.0 if args.paired_corr is None else args.paired_corr,
                )
            code = 0 if out["replicates_reachable_at_icc"] else 1
        elif args.command == "sequential-check":
            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            out = sequential_check(
                results,
                split=args.split,
                margin=args.margin,
                alpha=args.alpha,
                suite_role=args.suite_role,
                betting=args.betting,
                guardrail_non_inferiority_margin=args.guardrail_non_inferiority_margin,
            )
            code = 0 if out["recommended_action"] == "stop_supported" else 1
        elif args.command == "report":
            script_dir = str(Path(__file__).resolve().parent)
            if script_dir not in sys.path:
                sys.path.insert(0, script_dir)
            import eval_report  # noqa: E402

            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            scored = score_ab(
                results,
                min_replicates=args.min_replicates,
                ensemble_draw=args.ensemble_draw,
                ensemble_mode=args.ensemble_mode,
                non_inferiority_margin=args.non_inferiority_margin,
                min_cost_reduction=args.min_cost_reduction,
                alpha=args.alpha,
                suite_role=args.suite_role,
                betting=args.betting,
                f_beta=args.f_beta,
                guardrail_non_inferiority_margin=args.guardrail_non_inferiority_margin,
            )
            weak_recall_val = None
            if args.weak_recall is not None:
                weak_recall_val = _require_unit_closed_float(args.weak_recall, "weak_recall")
            gate_out = None
            if args.suite is not None:
                suite = json.loads(args.suite.read_text(encoding="utf-8-sig"))
                gate_out = run_sanity_gate(suite, weak_recall=weak_recall_val)
                if weak_recall_val is None and "weak_recall" in (gate_out.get("baselines") or {}):
                    weak_recall_val = gate_out["baselines"]["weak_recall"]
            ha, na = (int(x) for x in scored["splits"]["all"]["arm_a_pooled"].split("/"))
            hb, nb = (int(x) for x in scored["splits"]["all"]["arm_b_pooled"].split("/"))
            fisher_dist = fisher_exact_distribution(ha, na - ha, hb, nb - hb)
            html_doc = eval_report.render_html_report(
                scored,
                fisher_dist=fisher_dist,
                sanity_gate=gate_out,
                weak_recall=weak_recall_val,
                title=args.title,
            )
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(html_doc, encoding="utf-8")
            out = {
                "schema_version": 1,
                "report_path": str(args.out),
                "bytes": len(html_doc.encode("utf-8")),
                "verdict": scored["verdict"],
                "presumption_warnings": len(scored["presumption_warnings"]),
            }
            code = 0
        else:
            results = json.loads(args.results.read_text(encoding="utf-8-sig"))
            out = score_ab(
                results,
                min_replicates=args.min_replicates,
                ensemble_draw=args.ensemble_draw,
                ensemble_mode=args.ensemble_mode,
                non_inferiority_margin=args.non_inferiority_margin,
                min_cost_reduction=args.min_cost_reduction,
                alpha=args.alpha,
                suite_role=args.suite_role,
                betting=args.betting,
                f_beta=args.f_beta,
                guardrail_non_inferiority_margin=args.guardrail_non_inferiority_margin,
            )
            code = 0 if out["verdict"] in ("supported", "precision_supported", "efficiency_supported") else 1
    except (ValueError, OSError, UnicodeError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    json.dump(out, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
