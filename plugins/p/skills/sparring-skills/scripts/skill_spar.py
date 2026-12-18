#!/usr/bin/env python3
"""Deterministic helper for blinded A/B skill sparring and anti-bloat edit gating."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

SKILL_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = SKILL_ROOT / "contract-v1.json"
ANTIGRAVITY_INLINE_MAX_BYTES = 40 * 1024

for _p in (str(SKILL_ROOT / "scripts"), str(PLUGIN_ROOT), str(PLUGIN_ROOT / "bin")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import feedback_handoff
from p_validate import parse_frontmatter
from retro_eval import checkpoint_replay_cli
from retro_eval.instruction_manifest import hash_instruction_source
from retro_eval.proposal_report import _inside_repository

_SKILL_PATH_RE = re.compile(r"(?:^|/)skills/([a-z0-9-]+)/")
_PLAN_PATH_RE = re.compile(r"(?:^|/)[^/]*plan[^/]*\.md$", re.IGNORECASE)
_DEFAULT_BRANCHES = {"main", "master", "HEAD"}
_TEST_DIR_SEGMENTS = frozenset({"tests", "test", "__tests__", "spec"})
_RESERVED_CONTEXT_NAMES = {
    "control.md",
    "treatment.md",
    "brief.md",
    "candidate-x.md",
    "candidate-y.md",
}
_LINE_BOUNDARIES = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
DISALLOWED_MODEL_NAMES = frozenset(
    {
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
    }
)


def _require_single_line_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if any(ch in value for ch in _LINE_BOUNDARIES):
        raise ValueError(f"{label} must be a single line")
    cleaned = value.strip()
    if cleaned.startswith("-"):
        raise ValueError(f"{label} must not start with '-'")
    return cleaned


def _optional_single_line_text(value: object, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if any(ch in value for ch in _LINE_BOUNDARIES):
        raise ValueError(f"{label} must be a single line")
    cleaned = value.strip()
    if cleaned.startswith("-"):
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


def _load_contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _require_external_dir(path: Path) -> Path:
    resolved = path.resolve()
    if _inside_repository(resolved):
        raise ValueError("sparring work directory must remain outside every Git repository")
    return resolved


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_ignored_cache_path(path: Path) -> bool:
    if "__pycache__" in path.parts:
        return True
    return path.suffix in (".pyc", ".pyo")


def _dir_total_bytes(root: Path) -> int:
    total = 0
    for item in sorted(root.rglob("*")):
        if item.is_file() and not _is_ignored_cache_path(item):
            total += item.stat().st_size
    return total


def _markdown_files(root: Path) -> list[Path]:
    return [
        item
        for item in sorted(root.rglob("*.md"))
        if item.is_file() and not _is_ignored_cache_path(item)
    ]


def _scan_blinding_leaks(text: str, patterns: list[str]) -> list[dict]:
    hits = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for pat in patterns:
            m = re.search(pat, line, re.IGNORECASE)
            if m:
                hits.append({"line": line_no, "pattern": pat, "match": m.group(0)})
    return hits


def _strip_blinding_leaks(text: str, patterns: list[str]) -> str:
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, "[REDACTED_META]", cleaned, flags=re.IGNORECASE)
    return cleaned


def _validate_context_source(raw_path: Path, round_dir: Path) -> tuple[Path, bytes, str]:
    raw_base = Path(raw_path).name
    if raw_base.lower() == "sealed-key.json":
        raise ValueError("refusing to stage sealed-key.json as a context file")
    resolved = raw_path.resolve()
    if resolved.name.lower() == "sealed-key.json":
        raise ValueError("refusing to stage sealed-key.json as a context file")
    if resolved == (round_dir / "sealed-key.json").resolve():
        raise ValueError("refusing to stage round sealed-key.json as a context file")
    if not resolved.is_file():
        raise FileNotFoundError(f"context file not found or not a regular file: {raw_path}")
    data = resolved.read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"context file is not valid UTF-8 text: {raw_path}") from exc
    return resolved, data, _sha256_bytes(data)


def _safe_context_name(raw_name: str, used_lower: set[str], neutral_counter: list[int]) -> str:
    base = Path(raw_name).name
    if not base or base in (".", ".."):
        base = "context.md"
    if base.lower() in _RESERVED_CONTEXT_NAMES:
        suffix = Path(base).suffix or ".md"
        while True:
            neutral_counter[0] += 1
            candidate = f"context-{neutral_counter[0]}{suffix}"
            if candidate.lower() not in used_lower:
                used_lower.add(candidate.lower())
                return candidate
    if base.lower() not in used_lower:
        used_lower.add(base.lower())
        return base
    idx = 2
    while True:
        candidate = f"{idx:02d}-{base}"
        if candidate.lower() not in used_lower:
            used_lower.add(candidate.lower())
            return candidate
        idx += 1


def _stage_context_files(
    sources: list[Path],
    dest_dir: Path,
    round_dir: Path,
    *,
    clear_dest: bool = False,
    existing_records: list[dict] | None = None,
) -> list[dict]:
    records: list[dict] = []
    seen_paths: set[Path] = set()
    seen_shas: set[str] = set()
    used_lower: set[str] = set()
    neutral_counter = [0]

    if clear_dest and dest_dir.is_dir():
        shutil.rmtree(dest_dir)

    for rec in existing_records or []:
        rec_name = rec["name"]
        rec_path = Path(rec["path"]).resolve()
        rec_sha = rec["sha256"]
        records.append({"name": rec_name, "path": rec_path.as_posix(), "sha256": rec_sha})
        seen_paths.add(rec_path)
        seen_shas.add(rec_sha)
        used_lower.add(rec_name.lower())

    pending: list[tuple[str, bytes, str]] = []
    for raw in sources:
        resolved, data, sha = _validate_context_source(raw, round_dir)
        if resolved in seen_paths or sha in seen_shas:
            continue
        safe_name = _safe_context_name(raw.name, used_lower, neutral_counter)
        seen_paths.add(resolved)
        seen_shas.add(sha)
        pending.append((safe_name, data, sha))

    if pending:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for safe_name, data, sha in pending:
            target = (dest_dir / safe_name).resolve()
            target.write_bytes(data)
            records.append({"name": safe_name, "path": target.as_posix(), "sha256": sha})
    return records


def _verify_blinded_context_files(key_data: dict, blinded_dir: Path) -> list[dict]:
    verified: list[dict] = []
    for rec in key_data.get("context_files") or []:
        name = rec["name"]
        expected_sha = rec["sha256"]
        target = (blinded_dir / "context" / name).resolve()
        if not target.is_file():
            raise FileNotFoundError(f"blinded context file missing: {target}")
        actual_sha = _sha256_bytes(target.read_bytes())
        if actual_sha != expected_sha:
            raise ValueError(
                f"blinded context file tampered ({name}): expected {expected_sha}, got {actual_sha}"
            )
        verified.append({"name": name, "path": target.as_posix(), "sha256": actual_sha})
    return verified


def _verify_blinded_candidates(key_data: dict, x_path: Path, y_path: Path) -> None:
    """Verify candidate-X.md and candidate-Y.md against sealed-key hashes when recorded."""
    for sha_key, label, path in (
        ("candidate_x_sha256", "candidate-X.md", x_path),
        ("candidate_y_sha256", "candidate-Y.md", y_path),
    ):
        expected_sha = key_data.get(sha_key)
        if not expected_sha:
            continue
        actual_sha = _sha256_bytes(path.read_bytes())
        if actual_sha != expected_sha:
            raise ValueError(
                f"blinded artifact tampered ({label}): expected {expected_sha}, got {actual_sha}"
            )


def _wrap_judge_file(src: Path, dest: Path, role: str, display_name: str, bundle_tag: str) -> dict:
    """Copy a blinded artifact to dest wrapped with self-identifying role/hash banners."""
    raw_bytes = src.read_bytes()
    body = raw_bytes.decode("utf-8")
    sha = _sha256_bytes(raw_bytes)
    n_lines = len(body.splitlines())
    header = (
        f"=== SPARRING ARTIFACT: {role} | file={display_name} | "
        f"content_lines={n_lines} | sha256={sha[:12]} | bundle={bundle_tag} ==="
    )
    footer = (
        f"=== END SPARRING ARTIFACT: {role} | file={display_name} | bundle={bundle_tag} ==="
    )
    if not body:
        wrapped = f"{header}\n{footer}\n"
    elif body.endswith("\n"):
        wrapped = f"{header}\n{body}{footer}\n"
    else:
        wrapped = f"{header}\n{body}\n{footer}\n"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(wrapped.encode("utf-8"))
    return {
        "role": role,
        "name": display_name,
        "path": str(dest.resolve()),
        "content_lines": n_lines,
        "sha256": sha,
    }


def _write_wrapped_judge_files(
    blinded_dir: Path,
    bundle_tag: str,
    brief_path: Path,
    x_path: Path,
    y_path: Path,
    all_context: list[dict],
) -> dict:
    """Write self-identifying judge-read copies under blinded/judge-files/ without altering blinded/."""
    judge_files_dir = (blinded_dir / "judge-files").resolve()
    if judge_files_dir.exists():
        shutil.rmtree(judge_files_dir)
    judge_files_dir.mkdir(parents=True, exist_ok=True)

    return {
        "judge_files_dir": judge_files_dir,
        "brief": _wrap_judge_file(brief_path, judge_files_dir / "brief.md", "SHARED BRIEF", "brief.md", bundle_tag),
        "candidate_x": _wrap_judge_file(x_path, judge_files_dir / "candidate-X.md", "CANDIDATE X", "candidate-X.md", bundle_tag),
        "candidate_y": _wrap_judge_file(y_path, judge_files_dir / "candidate-Y.md", "CANDIDATE Y", "candidate-Y.md", bundle_tag),
        "context_files": [
            _wrap_judge_file(
                Path(rec["path"]),
                judge_files_dir / "context" / rec["name"],
                f"CONTEXT ({rec['name']})",
                rec["name"],
                bundle_tag,
            )
            for rec in all_context
        ],
    }


def _validate_judge_payload(payload: dict, expected_request_id: str, expected_sha: str) -> None:
    required = {
        "request_id",
        "artifacts_sha256",
        "axis_a_winner",
        "axis_b_winner",
        "overall_winner",
        "candidate_x_defects",
        "candidate_y_defects",
        "concrete_skill_gaps",
        "unchecked",
    }
    if not isinstance(payload, dict):
        raise ValueError("judge response must be a JSON object")
    missing = sorted(required - set(payload))
    if missing:
        raise ValueError(f"judge response missing required fields: {missing}")
    if payload["request_id"] != expected_request_id:
        raise ValueError(
            f"request_id mismatch: expected {expected_request_id!r}, got {payload['request_id']!r}"
        )
    if payload["artifacts_sha256"] != expected_sha:
        raise ValueError(
            f"artifacts_sha256 mismatch: expected {expected_sha!r}, got {payload['artifacts_sha256']!r}"
        )
    for key in ("axis_a_winner", "axis_b_winner", "overall_winner"):
        if payload[key] not in ("X", "Y", "tie"):
            raise ValueError(f"invalid {key}: {payload[key]!r}")


def _sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    return slug[:40] or "run"


def _suggest_external_work_dir(slug: str) -> str:
    candidate = Path(tempfile.gettempdir()) / f"skill-spar-{_sanitize_slug(slug)}"
    return str(_require_external_dir(candidate))


def _probe_git_workspace(workspace_dir: Path | None) -> dict:
    info = {
        "in_git_repo": False,
        "branch": None,
        "non_default_branch": False,
        "tracked_changes": [],
        "modified_skills": [],
        "modified_plans": [],
        "changed_file_count": 0,
        "changed_dir_count": 0,
        "changed_non_test_dir_count": 0,
    }
    if workspace_dir is None or not workspace_dir.is_dir():
        return info
    check = subprocess.run(
        ["git", "-C", str(workspace_dir), "rev-parse", "--is-inside-work-tree"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check.returncode != 0 or check.stdout.strip() != "true":
        return info
    info["in_git_repo"] = True

    branch_proc = subprocess.run(
        ["git", "-C", str(workspace_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if branch_proc.returncode == 0:
        branch = branch_proc.stdout.strip()
        if branch:
            info["branch"] = branch
            info["non_default_branch"] = branch not in _DEFAULT_BRANCHES

    diff_proc = subprocess.run(
        ["git", "-C", str(workspace_dir), "diff", "--name-only", "--diff-filter=ACMR", "-z", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if diff_proc.returncode != 0:
        diff_proc = subprocess.run(
            ["git", "-C", str(workspace_dir), "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    paths = []
    if diff_proc.returncode == 0 and diff_proc.stdout:
        paths = sorted(
            {
                raw.decode("utf-8", errors="surrogateescape")
                for raw in diff_proc.stdout.split(b"\x00")
                if raw
            }
        )
    info["tracked_changes"] = paths
    skills = sorted({m.group(1) for p in paths if (m := _SKILL_PATH_RE.search(p))})
    plans = sorted(p for p in paths if _PLAN_PATH_RE.search(p))
    info["modified_skills"] = skills
    info["modified_plans"] = plans
    info["changed_file_count"] = len(paths)
    info["changed_dir_count"] = len({PurePosixPath(p).parent.as_posix() for p in paths})
    info["changed_non_test_dir_count"] = len(
        {
            PurePosixPath(p).parent.as_posix()
            for p in paths
            if not any(seg.lower() in _TEST_DIR_SEGMENTS for seg in PurePosixPath(p).parts[:-1])
        }
    )
    return info


def _resolve_skill_dir(plugin_root: Path, skill_name: str) -> Path:
    skill_dir = (plugin_root / "skills" / skill_name).resolve()
    if not (skill_dir / "SKILL.md").is_file():
        raise FileNotFoundError(f"SKILL.md not found for skill {skill_name!r} under {plugin_root}")
    return skill_dir


def _matches_any(text: str, patterns: list[str]) -> bool:
    return bool(text) and any(re.search(pat, text, re.IGNORECASE) for pat in patterns)


def _evaluate_task_routing(
    cfg: dict,
    ws_info: dict,
    task_summary: str | None,
    *,
    start_with: str,
    acceptance_concrete: bool,
    design_uncertain: bool,
    finish_line_unsettled: bool,
) -> tuple[str, str, list[dict], str, dict]:
    sig_cfg = cfg["routing_signals"]
    dir_threshold = int(sig_cfg["multi_module_dir_threshold"])
    file_threshold = int(sig_cfg["multi_file_threshold"])
    summary = task_summary or ""

    text_unsettled = _matches_any(summary, sig_cfg["unsettled_finish_line_patterns"])
    text_design = _matches_any(summary, sig_cfg["design_uncertainty_patterns"])
    text_narrow = _matches_any(summary, sig_cfg["narrow_concrete_patterns"])

    changed_dir_count = int(ws_info.get("changed_dir_count", 0))
    changed_non_test_dir_count = int(ws_info.get("changed_non_test_dir_count", 0))
    changed_file_count = int(ws_info.get("changed_file_count", 0))
    multi_module_dirs = changed_non_test_dir_count >= dir_threshold
    multi_file_diff = changed_file_count >= file_threshold

    matched_signals: list[str] = []
    if finish_line_unsettled:
        matched_signals.append("flag:finish_line_unsettled")
    if design_uncertain:
        matched_signals.append("flag:design_uncertain")
    if acceptance_concrete:
        matched_signals.append("flag:acceptance_concrete")
    if text_unsettled:
        matched_signals.append("text:unsettled_finish_line")
    if text_design:
        matched_signals.append("text:design_uncertainty")
    if text_narrow:
        matched_signals.append("text:narrow_concrete")
    if multi_module_dirs:
        matched_signals.append("workspace:multi_module_dirs")
    if multi_file_diff:
        matched_signals.append("workspace:multi_file_diff")

    routing_signals = {
        "start_with": start_with,
        "finish_line_unsettled": finish_line_unsettled,
        "design_uncertain": design_uncertain,
        "acceptance_concrete": acceptance_concrete,
        "matched_signals": matched_signals,
        "changed_dir_count": changed_dir_count,
        "changed_non_test_dir_count": changed_non_test_dir_count,
        "changed_file_count": changed_file_count,
    }

    # P3a: Explicit --start-with overrides
    if start_with == "plan":
        return (
            "explicit_plan_then_goal",
            "chain",
            list(cfg["default_chain"]),
            "Explicit --start-with plan override: run writing-plans first to settle design before drafting the goal.",
            routing_signals,
        )
    if start_with == "goal":
        return (
            "explicit_goal_only",
            "single",
            [dict(cfg["goal_only_stage"])],
            "Explicit --start-with goal override: start directly with writing-goals and skip upfront planning.",
            routing_signals,
        )
    if start_with == "goal-plan":
        return (
            "explicit_goal_then_plan",
            "chain",
            list(cfg["goal_then_plan_chain"]),
            "Explicit --start-with goal-plan override: lock the done-contract in writing-goals before planning implementation.",
            routing_signals,
        )

    # P3b (auto): Finish-line / trade-off uncertainty dominates
    if finish_line_unsettled or (text_unsettled and not acceptance_concrete):
        cause = "--finish-line-unsettled" if finish_line_unsettled else "unsettled stopping/trade-off cues"
        return (
            "unsettled_finish_line_goal_then_plan",
            "chain",
            list(cfg["goal_then_plan_chain"]),
            f"Finish-line uncertainty dominates ({cause}): lock stopping criteria in writing-goals before planning how to reach them.",
            routing_signals,
        )

    # P3c (auto): Concrete, narrow acceptance criteria with settled design
    explicit_narrow = acceptance_concrete and not design_uncertain
    inferred_narrow = (
        text_narrow
        and not design_uncertain
        and not text_design
        and not multi_module_dirs
        and not multi_file_diff
    )
    if explicit_narrow or inferred_narrow:
        cause = "--acceptance-concrete" if explicit_narrow else "narrow concrete verification cues"
        return (
            "narrow_verified_goal_only",
            "single",
            [dict(cfg["goal_only_stage"])],
            f"Execution and verification discipline dominates ({cause}): finish line is concrete and narrow, so start directly with writing-goals.",
            routing_signals,
        )

    # P3d (auto): Design uncertainty or neutral fallback
    design_reasons = [
        label
        for flag, label in (
            (design_uncertain, "--design-uncertain"),
            (text_design, "architectural/design cues"),
            (multi_module_dirs, f"{changed_non_test_dir_count} non-test directories changed"),
            (multi_file_diff, f"{changed_file_count} files changed"),
        )
        if flag
    ]
    if design_reasons:
        rationale = (
            f"Design uncertainty dominates ({', '.join(design_reasons)}): "
            "settle architecture in writing-plans before drafting the goal."
        )
    else:
        rationale = (
            "No existing plan or narrow verified check signaled: "
            "default to writing-plans -> writing-goals to settle approach before execution."
        )
    return (
        "no_plan_yet_default_chain",
        "chain",
        list(cfg["default_chain"]),
        rationale,
        routing_signals,
    )


def _resolve_defaults_payload(args) -> tuple[int, dict]:
    contract = _load_contract()
    cfg = contract["zero_arg_defaults"]
    plugin_root = (getattr(args, "plugin_root", None) or PLUGIN_ROOT).resolve()
    workspace_arg = getattr(args, "workspace_dir", None)
    ws_info = _probe_git_workspace(workspace_arg.resolve() if workspace_arg else None)

    explicit_target_skill = (getattr(args, "target_skill", None) or "").strip() or None
    task_summary = (getattr(args, "task_summary", None) or "").strip() or None
    has_plan = bool(getattr(args, "has_plan", False))
    plan_arg = getattr(args, "plan_file", None)
    plan_file = plan_arg.resolve() if plan_arg else None
    slug_arg = getattr(args, "slug", None)
    start_with = (getattr(args, "start_with", None) or "auto").strip()
    acceptance_concrete = bool(getattr(args, "acceptance_concrete", False))
    design_uncertain = bool(getattr(args, "design_uncertain", False))
    finish_line_unsettled = bool(getattr(args, "finish_line_unsettled", False))

    valid_start_with = list(cfg["start_with_values"])
    if start_with not in valid_start_with:
        raise ValueError(f"unsupported --start-with {start_with!r}; expected one of {valid_start_with}")
    if explicit_target_skill is not None and start_with != "auto":
        raise ValueError(f"--target-skill cannot be combined with --start-with {start_with!r}")
    if acceptance_concrete and finish_line_unsettled:
        raise ValueError("--acceptance-concrete cannot be combined with --finish-line-unsettled")
    if plan_file is not None and not plan_file.is_file():
        raise FileNotFoundError(f"plan file not found: {plan_file}")

    # Priority 1: Explicit --target-skill, or (under auto) single skill edited in tracked diff
    target_skill = explicit_target_skill
    if target_skill is None and start_with == "auto":
        if len(ws_info["modified_skills"]) == 1:
            target_skill = ws_info["modified_skills"][0]
        elif len(ws_info["modified_skills"]) > 1:
            skill_list = ", ".join(ws_info["modified_skills"])
            return 1, {
                "status": "needs_clarification",
                "route": "ambiguous_target_skills",
                "max_clarifying_questions": int(cfg["max_clarifying_questions"]),
                "question": f"Multiple skills have tracked edits ({skill_list}). Which single skill should I evaluate?",
                "workspace": ws_info,
            }

    if target_skill is not None:
        skill_dir = _resolve_skill_dir(plugin_root, target_skill)
        stage = cfg["skill_stage_map"].get(target_skill, cfg["fallback_skill_stage"])
        slug = slug_arg or target_skill
        source_note = "explicit --target-skill" if explicit_target_skill else "single modified skill in tracked diff"
        return 0, {
            "status": "resolved",
            "route": "target_skill_in_context",
            "mode": "single",
            "recursive_guard": target_skill == "sparring-skills",
            "route_rationale": f"Target skill in context ({target_skill}, via {source_note}): run a single-stage skill evaluation.",
            "steps": [{"stage": stage, "skill": target_skill, "skill_dir": str(skill_dir)}],
            "suggested_work_dir": _suggest_external_work_dir(slug),
            "approval_boundary": cfg["approval_boundary"],
            "workspace": ws_info,
        }

    # Priority 2: Existing plan in context when start_with in ("auto", "goal")
    inferred_plan = None
    if start_with in ("auto", "goal"):
        if plan_file is not None:
            inferred_plan = str(plan_file)
        elif not has_plan:
            if len(ws_info["modified_plans"]) == 1:
                inferred_plan = str((workspace_arg.resolve() / ws_info["modified_plans"][0]).resolve())
            elif len(ws_info["modified_plans"]) > 1 and not task_summary:
                plan_list = ", ".join(ws_info["modified_plans"])
                return 1, {
                    "status": "needs_clarification",
                    "route": "ambiguous_plan_files",
                    "max_clarifying_questions": int(cfg["max_clarifying_questions"]),
                    "question": f"Multiple tracked plan files are modified ({plan_list}). Which plan should I turn into a goal?",
                    "workspace": ws_info,
                }

        if has_plan or inferred_plan is not None:
            step_cfg = cfg["existing_plan_stage"]
            skill_dir = _resolve_skill_dir(plugin_root, step_cfg["skill"])
            slug = slug_arg or (Path(inferred_plan).stem if inferred_plan else "goal")
            return 0, {
                "status": "resolved",
                "route": "existing_plan_in_context",
                "mode": "single",
                "recursive_guard": False,
                "plan_file": inferred_plan,
                "route_rationale": "Existing plan already present in context: skip writing-plans and start directly with writing-goals.",
                "steps": [{"stage": step_cfg["stage"], "skill": step_cfg["skill"], "skill_dir": str(skill_dir)}],
                "suggested_work_dir": _suggest_external_work_dir(slug),
                "approval_boundary": cfg["approval_boundary"],
                "workspace": ws_info,
            }

    # Priority 3: Identifiable task context -> context-aware routing (P3a / P3b / P3c / P3d)
    has_task = bool(
        task_summary
        or ws_info["non_default_branch"]
        or ws_info["tracked_changes"]
        or plan_file is not None
        or has_plan
    )
    if has_task:
        route, mode, step_specs, route_rationale, routing_signals = _evaluate_task_routing(
            cfg,
            ws_info,
            task_summary,
            start_with=start_with,
            acceptance_concrete=acceptance_concrete,
            design_uncertain=design_uncertain,
            finish_line_unsettled=finish_line_unsettled,
        )
        steps = [
            {
                "stage": item["stage"],
                "skill": item["skill"],
                "skill_dir": str(_resolve_skill_dir(plugin_root, item["skill"])),
            }
            for item in step_specs
        ]
        default_slug = ws_info["branch"] if ws_info["non_default_branch"] else ("goal" if mode == "single" else "chain")
        slug = slug_arg or default_slug
        out = {
            "status": "resolved",
            "route": route,
            "mode": mode,
            "recursive_guard": False,
            "route_rationale": route_rationale,
            "routing_signals": routing_signals,
            "steps": steps,
            "suggested_work_dir": _suggest_external_work_dir(slug),
            "approval_boundary": cfg["approval_boundary"],
            "workspace": ws_info,
        }
        if mode == "chain":
            out["contested_chain_policy"] = cfg["contested_chain_policy"]
        return 0, out

    # Priority 4: Zero identifiable context
    return 1, {
        "status": "needs_clarification",
        "route": "none",
        "max_clarifying_questions": int(cfg["max_clarifying_questions"]),
        "question": cfg["clarification_prompt"],
        "workspace": ws_info,
    }


def cmd_resolve_defaults(args) -> int:
    rc, out = _resolve_defaults_payload(args)
    print(json.dumps(out, indent=2))
    return rc


def cmd_init(args) -> int:
    contract = _load_contract()
    if args.stage not in contract["stages"]:
        raise ValueError(f"unsupported stage {args.stage!r}; expected one of {contract['stages']}")
    worker_model = _validate_explicit_model(getattr(args, "worker_model", None), "--worker-model")
    worker_effort = _optional_single_line_text(
        getattr(args, "worker_reasoning_effort", ""), "--worker-reasoning-effort"
    )
    work_dir = _require_external_dir(args.work_dir)
    skill_dir = args.skill_dir.resolve()
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"SKILL.md not found in {skill_dir}")
    brief_text = args.brief.resolve().read_text(encoding="utf-8")
    work_dir.mkdir(parents=True, exist_ok=True)
    round_id = args.round_id or f"{args.stage}-{secrets.token_hex(4)}"
    round_dir = work_dir / round_id
    round_dir.mkdir(parents=True, exist_ok=True)
    brief_copy = round_dir / "brief.md"
    brief_copy.write_text(brief_text, encoding="utf-8")

    context_sources = list(getattr(args, "context_file", None) or [])
    context_records = _stage_context_files(
        context_sources,
        round_dir / "context",
        round_dir,
        clear_dest=True,
    )
    context_block = ""
    if context_records:
        lines = "\n".join(f"- {rec['name']}: {rec['path']}" for rec in context_records)
        context_block = f"CONTEXT_FILES:\n{lines}\n\n"

    iso = contract["worker_isolation"]
    stage_deliverables = iso.get("stage_deliverables") or {}
    stage_deliverable = stage_deliverables.get(args.stage)
    if not isinstance(stage_deliverable, str) or not stage_deliverable.strip():
        raise ValueError(f"missing stage_deliverables entry in contract for stage {args.stage!r}")
    control_prompt = (
        f"{iso['control_preamble']}\n{iso['leak_ban']}\n{stage_deliverable}\n\n"
        f"OUTPUT_PATH: {round_dir / 'control.md'}\n\n"
        f"{context_block}"
        f"SHARED_BRIEF:\n{brief_text}"
    )
    treatment_prompt = (
        f"{iso['treatment_preamble'].format(skill_path=skill_md)}\n{iso['leak_ban']}\n{stage_deliverable}\n\n"
        f"OUTPUT_PATH: {round_dir / 'treatment.md'}\n\n"
        f"{context_block}"
        f"SHARED_BRIEF:\n{brief_text}"
    )
    meta = {
        "contract_version": contract["contract_version"],
        "round_id": round_id,
        "stage": args.stage,
        "harness": args.harness,
        "worker_model": worker_model,
        "skill_dir": str(skill_dir),
        "skill_sha256": hash_instruction_source(skill_dir),
        "skill_bytes": sum(p.stat().st_size for p in _markdown_files(skill_dir)),
        "brief_sha256": _sha256_bytes(brief_text.encode("utf-8")),
        "control_output": str(round_dir / "control.md"),
        "treatment_output": str(round_dir / "treatment.md"),
    }
    if worker_effort:
        meta["worker_reasoning_effort"] = worker_effort
    if context_records:
        meta["context_files"] = context_records
    (round_dir / "round.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    packet = {
        **meta,
        "round_dir": str(round_dir),
        "control_prompt": control_prompt,
        "treatment_prompt": treatment_prompt,
    }
    (round_dir / "worker-packets.json").write_text(json.dumps(packet, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(packet, indent=2))
    return 0


def cmd_anonymize(args) -> int:
    contract = _load_contract()
    round_dir = _require_external_dir(args.round_dir)
    control_path = args.control_file.resolve()
    treatment_path = args.treatment_file.resolve()
    control_txt = control_path.read_text(encoding="utf-8")
    treatment_txt = treatment_path.read_text(encoding="utf-8")
    if not control_txt.strip() or not treatment_txt.strip():
        raise ValueError("both control and treatment artifacts must be non-empty")

    patterns = contract["blinding_leak_patterns"]
    control_leaks = _scan_blinding_leaks(control_txt, patterns)
    treatment_leaks = _scan_blinding_leaks(treatment_txt, patterns)
    sanitized = False
    if control_leaks or treatment_leaks:
        if not args.strip_leaks:
            print(
                json.dumps(
                    {
                        "status": "blinding_leak_detected",
                        "control_leaks": control_leaks,
                        "treatment_leaks": treatment_leaks,
                    },
                    indent=2,
                )
            )
            return 1
        control_txt = _strip_blinding_leaks(control_txt, patterns)
        treatment_txt = _strip_blinding_leaks(treatment_txt, patterns)
        sanitized = True

    rng = random.Random(args.seed) if args.seed is not None else secrets.SystemRandom()
    if rng.choice([0, 1]) == 0:
        mapping = {"X": "control", "Y": "treatment"}
        x_txt, y_txt = control_txt, treatment_txt
    else:
        mapping = {"X": "treatment", "Y": "control"}
        x_txt, y_txt = treatment_txt, control_txt

    blinded_dir = round_dir / "blinded"
    blinded_dir.mkdir(parents=True, exist_ok=True)
    brief_src = round_dir / "brief.md"
    if brief_src.is_file():
        (blinded_dir / "brief.md").write_bytes(brief_src.read_text(encoding="utf-8").encode("utf-8"))
    x_path = blinded_dir / "candidate-X.md"
    y_path = blinded_dir / "candidate-Y.md"
    x_path.write_bytes(x_txt.encode("utf-8"))
    y_path.write_bytes(y_txt.encode("utf-8"))

    # Auto-inherit round.json context files plus any CLI --context-file inputs
    inherited_sources: list[Path] = []
    round_meta_path = round_dir / "round.json"
    if round_meta_path.is_file():
        round_meta = json.loads(round_meta_path.read_text(encoding="utf-8"))
        for rec in round_meta.get("context_files") or []:
            inherited_sources.append(Path(rec["path"]))
    cli_sources = list(getattr(args, "context_file", None) or [])
    context_records = _stage_context_files(
        inherited_sources + cli_sources,
        blinded_dir / "context",
        round_dir,
        clear_dest=True,
    )

    x_sha = _sha256_bytes(x_txt.encode("utf-8"))
    y_sha = _sha256_bytes(y_txt.encode("utf-8"))
    preimage = f"X:{x_sha}\nY:{y_sha}"
    if context_records:
        ctx_lines = "\n".join(
            f"C:{rec['name']}:{rec['sha256']}"
            for rec in sorted(context_records, key=lambda r: r["name"])
        )
        preimage = f"{preimage}\n{ctx_lines}"
    artifacts_sha = _sha256_bytes(preimage.encode("utf-8"))

    key_data = {
        "mapping": mapping,
        "candidate_x_sha256": x_sha,
        "candidate_y_sha256": y_sha,
        "artifacts_sha256": artifacts_sha,
        "blinding_sanitized": sanitized,
        "leak_warnings": {"control": control_leaks, "treatment": treatment_leaks},
    }
    if context_records:
        key_data["context_files"] = context_records
    key_path = round_dir / "sealed-key.json"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(json.dumps(key_data, indent=2) + "\n")
    if not hasattr(os, "fchmod"):
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass

    out = {
        "status": "anonymized",
        "blinded_dir": str(blinded_dir),
        "candidate_x": str(x_path),
        "candidate_y": str(y_path),
        "artifacts_sha256": artifacts_sha,
        "blinding_sanitized": sanitized,
    }
    if context_records:
        out["context_files"] = context_records
    print(json.dumps(out, indent=2))
    return 0


def cmd_judge_packet(args) -> int:
    contract = _load_contract()
    judge_model = _validate_explicit_model(getattr(args, "judge_model", None), "--judge-model")
    judge_effort = _optional_single_line_text(
        getattr(args, "judge_reasoning_effort", ""), "--judge-reasoning-effort"
    )
    round_dir = _require_external_dir(args.round_dir)
    key_data = json.loads((round_dir / "sealed-key.json").read_text(encoding="utf-8"))
    blinded_dir = round_dir / "blinded"
    if not blinded_dir.is_dir():
        blinded_dir = round_dir
    brief_path = blinded_dir / "brief.md"
    if not brief_path.is_file():
        brief_path = round_dir / "brief.md"
    x_path = blinded_dir / "candidate-X.md"
    y_path = blinded_dir / "candidate-Y.md"
    if not brief_path.is_file() or not x_path.is_file() or not y_path.is_file():
        raise FileNotFoundError("anonymized brief and candidate files not found")

    _verify_blinded_candidates(key_data, x_path, y_path)
    verified_context = _verify_blinded_context_files(key_data, blinded_dir)
    late_sources = list(getattr(args, "context_file", None) or [])
    all_context = _stage_context_files(
        late_sources,
        blinded_dir / "context",
        round_dir,
        clear_dest=False,
        existing_records=verified_context,
    )

    judges = args.judges if args.judges is not None else int(contract["defaults"]["judges"])
    if judges < 1 or judges > 5:
        raise ValueError("--judges must be between 1 and 5")

    schema_json = json.dumps(contract["judge_schema"], indent=2)
    inline_mode = bool(getattr(args, "inline", False))
    wrapped_files = None
    if not inline_mode:
        bundle_tag = str(key_data["artifacts_sha256"])[:12]
        wrapped_files = _write_wrapped_judge_files(
            blinded_dir,
            bundle_tag,
            brief_path,
            x_path,
            y_path,
            all_context,
        )
        integrity_note = contract["judge_prompt"]["file_backed_integrity_instruction"]

        def _format_wrapped_line(label: str, rec: dict) -> str:
            return f"- {label}: {rec['path']} ({rec['content_lines']} lines)"

        file_lines = [
            _format_wrapped_line("Brief", wrapped_files["brief"]),
            _format_wrapped_line("Candidate X", wrapped_files["candidate_x"]),
            _format_wrapped_line("Candidate Y", wrapped_files["candidate_y"]),
            *[
                _format_wrapped_line(f"Context ({rec['name']})", rec)
                for rec in wrapped_files["context_files"]
            ],
        ]
        file_header = (
            "Read ONLY these listed files (do NOT list or read parent directories):"
            if all_context
            else "Read ONLY these three files (do NOT list or read parent directories):"
        )
        file_backed_body = f"{file_header}\n" + "\n".join(file_lines) + f"\n\n{integrity_note}\n\n"

    requests = []
    for idx in range(1, judges + 1):
        req_id = f"judge-{idx}-{secrets.token_hex(4)}"
        if inline_mode:
            brief_txt = brief_path.read_text(encoding="utf-8")
            x_txt = x_path.read_text(encoding="utf-8")
            y_txt = y_path.read_text(encoding="utf-8")
            ctx_chunks = []
            for rec in all_context:
                c_txt = Path(rec["path"]).read_text(encoding="utf-8")
                ctx_chunks.append(f"=== CONTEXT: {rec['name']} ===\n{c_txt}\n\n")
            ctx_inline = "".join(ctx_chunks)
            body = (
                f"SHARED_BRIEF:\n{brief_txt}\n\n"
                f"{ctx_inline}"
                f"=== CANDIDATE X ===\n{x_txt}\n\n"
                f"=== CANDIDATE Y ===\n{y_txt}\n\n"
            )
        else:
            body = file_backed_body
        prompt = (
            f"{contract['judge_prompt']['preamble']}\n\n"
            f"REQUEST_ID: {req_id}\n"
            f"ARTIFACTS_SHA256: {key_data['artifacts_sha256']}\n\n"
            f"{body}"
            f"RESPONSE_SCHEMA (JSON only):\n{schema_json}"
        )
        requests.append({"judge_index": idx, "request_id": req_id, "prompt": prompt})

    max_prompt_bytes = max(len(req["prompt"].encode("utf-8")) for req in requests)
    warnings = []
    if inline_mode:
        harness = args.harness
        if harness is None:
            try:
                meta = json.loads((round_dir / "round.json").read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError):
                meta = {}
            harness = meta.get("harness") if isinstance(meta, dict) else None
        if isinstance(harness, str) and harness.strip().lower() == "antigravity":
            if max_prompt_bytes > ANTIGRAVITY_INLINE_MAX_BYTES:
                raise ValueError(
                    f"Inline judge prompt is {max_prompt_bytes} bytes (limit {ANTIGRAVITY_INLINE_MAX_BYTES} bytes). "
                    "Antigravity invoke_subagent truncates oversized inline prompts. "
                    "Rerun judge-packet without --inline to use file-backed blinded paths."
                )
            warnings.append("On Antigravity, omit --inline for larger judge packets.")
        elif max_prompt_bytes > ANTIGRAVITY_INLINE_MAX_BYTES:
            warnings.append(
                f"Large inline judge prompt ({max_prompt_bytes} bytes). "
                "Omit --inline on size-constrained harnesses such as Antigravity."
            )

    packet = {
        "artifacts_sha256": key_data["artifacts_sha256"],
        "blinded_dir": str(blinded_dir),
        "judges": judges,
        "judge_model": judge_model,
        "requests": requests,
    }
    if judge_effort:
        packet["judge_reasoning_effort"] = judge_effort
    if wrapped_files is not None:
        packet["judge_files_dir"] = str(wrapped_files["judge_files_dir"])
    if all_context:
        packet["context_files"] = all_context
    out_path = round_dir / "judge-packets.json"
    out_path.write_text(json.dumps(packet, indent=2) + "\n", encoding="utf-8")
    result = {
        "judge_packets_file": str(out_path),
        "judge_model": judge_model,
        "request_ids": [r["request_id"] for r in requests],
        "max_prompt_bytes": max_prompt_bytes,
    }
    if judge_effort:
        result["judge_reasoning_effort"] = judge_effort
    if warnings:
        result["warnings"] = warnings
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
    print(json.dumps(result, indent=2))
    return 0


def _map_winner(label: str, mapping: dict) -> str:
    if label == "tie":
        return "tie"
    return mapping[label]


def _majority_consensus(votes: dict) -> str:
    if votes["treatment"] > votes["control"]:
        return "treatment"
    if votes["control"] > votes["treatment"]:
        return "control"
    return "tie"


def cmd_unblind_score(args) -> int:
    round_dir = _require_external_dir(args.round_dir)
    round_path = round_dir / "round.json"
    try:
        round_meta = json.loads(round_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("round.json is missing or unreadable; cannot verify worker_model") from exc
    if not isinstance(round_meta, dict):
        raise ValueError("round.json must be a JSON object")
    worker_model = _validate_explicit_model(round_meta.get("worker_model"), "round.json worker_model")
    worker_effort = _optional_single_line_text(
        round_meta.get("worker_reasoning_effort", ""), "round.json worker_reasoning_effort"
    )
    key_data = json.loads((round_dir / "sealed-key.json").read_text(encoding="utf-8"))
    packets = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
    judge_model = _validate_explicit_model(packets.get("judge_model"), "judge-packets.json judge_model")
    judge_effort = _optional_single_line_text(
        packets.get("judge_reasoning_effort", ""), "judge-packets.json judge_reasoning_effort"
    )
    models_meta = {"worker": worker_model, "judge": judge_model}
    if worker_effort:
        models_meta["worker_reasoning_effort"] = worker_effort
    if judge_effort:
        models_meta["judge_reasoning_effort"] = judge_effort
    responses = json.loads(args.responses_file.resolve().read_text(encoding="utf-8-sig"))
    if not isinstance(responses, list) or len(responses) != len(packets["requests"]):
        raise ValueError("judge responses must be a JSON array matching the canonical judge request count")

    mapping = key_data["mapping"]
    expected_sha = key_data["artifacts_sha256"]
    unblinded = []
    overall_votes = {"control": 0, "treatment": 0, "tie": 0}
    axis_a_votes = {"control": 0, "treatment": 0, "tie": 0}
    axis_b_votes = {"control": 0, "treatment": 0, "tie": 0}
    defects_by_arm = {"control": [], "treatment": []}
    skill_gaps = []
    unchecked = []

    for req, resp in zip(packets["requests"], responses):
        _validate_judge_payload(resp, req["request_id"], expected_sha)
        ov = _map_winner(resp["overall_winner"], mapping)
        aa = _map_winner(resp["axis_a_winner"], mapping)
        ab = _map_winner(resp["axis_b_winner"], mapping)
        overall_votes[ov] += 1
        axis_a_votes[aa] += 1
        axis_b_votes[ab] += 1
        defects_by_arm[mapping["X"]].extend(resp["candidate_x_defects"])
        defects_by_arm[mapping["Y"]].extend(resp["candidate_y_defects"])
        skill_gaps.extend(resp["concrete_skill_gaps"])
        unchecked.extend(resp["unchecked"])
        unblinded.append({
            "request_id": req["request_id"],
            "axis_a_winner": aa,
            "axis_b_winner": ab,
            "overall_winner": ov,
        })

    consensus = _majority_consensus(overall_votes)
    axis_a_consensus = _majority_consensus(axis_a_votes)
    axis_b_consensus = _majority_consensus(axis_b_votes)
    axis_divergence = {axis_a_consensus, axis_b_consensus} == {"control", "treatment"}

    if overall_votes["control"] > 0 and overall_votes["treatment"] > 0:
        contested = True
        contested_reason = "split_overall_votes"
    elif (overall_votes["control"] > 0 or overall_votes["treatment"] > 0) and overall_votes["tie"] > 0:
        contested = True
        contested_reason = "mixed_tie_and_arm_votes"
    elif consensus == "tie":
        contested = True
        contested_reason = "unanimous_tie"
    else:
        contested = False
        contested_reason = None

    verdict = {
        "artifacts_sha256": expected_sha,
        "models": models_meta,
        "judges": len(unblinded),
        "consensus_winner": consensus,
        "contested": contested,
        "contested_reason": contested_reason,
        "axis_divergence": axis_divergence,
        "overall_votes": overall_votes,
        "axis_a_votes": axis_a_votes,
        "axis_b_votes": axis_b_votes,
        "per_judge": unblinded,
        "defects_by_arm": defects_by_arm,
        "concrete_skill_gaps": skill_gaps,
        "unchecked": unchecked,
    }
    (round_dir / "verdict.json").write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(verdict, indent=2))
    return 0


def _file_hash_map(skill_dir: Path) -> dict[str, str]:
    """Hash every non-bytecode file under skill_dir keyed by POSIX relative path."""
    root = Path(skill_dir).resolve()
    result: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if _is_ignored_cache_path(rel) or not p.is_file():
            continue
        result[rel.as_posix()] = _sha256_bytes(p.read_bytes())
    return result


def cmd_edit_gate(args) -> int:
    contract = _load_contract()
    gate_cfg = contract["edit_gate"]
    before_dir = args.before_skill_dir.resolve()
    after_dir = args.after_skill_dir.resolve()
    if not (before_dir / "SKILL.md").is_file() or not (after_dir / "SKILL.md").is_file():
        raise FileNotFoundError("both before and after skill directories must contain SKILL.md")

    before_md = _markdown_files(before_dir)
    after_md = _markdown_files(after_dir)
    before_bytes = sum(p.stat().st_size for p in before_md)
    after_bytes = sum(p.stat().st_size for p in after_md)
    delta_bytes = after_bytes - before_bytes
    before_skill_md_bytes = (before_dir / "SKILL.md").stat().st_size
    after_skill_md_bytes = (after_dir / "SKILL.md").stat().st_size
    before_dir_bytes = _dir_total_bytes(before_dir)
    after_dir_bytes = _dir_total_bytes(after_dir)
    max_markdown_file_bytes = max((p.stat().st_size for p in after_md), default=0)
    max_bytes = args.max_bytes if args.max_bytes is not None else int(gate_cfg["max_skill_bytes"])

    before_map = _file_hash_map(before_dir)
    after_map = _file_hash_map(after_dir)
    changed_paths = sorted(
        path for path in (set(before_map) | set(after_map)) if before_map.get(path) != after_map.get(path)
    )
    markdown_changed = any(path.lower().endswith(".md") for path in changed_paths)
    non_markdown_changed = any(not path.lower().endswith(".md") for path in changed_paths)
    if markdown_changed:
        change_kind = "prose"
    elif non_markdown_changed:
        change_kind = "script_or_contract"
    else:
        change_kind = "none"

    diff_text = args.diff_file.resolve().read_text(encoding="utf-8") if args.diff_file else ""
    added_lines = [
        line[1:]
        for line in diff_text.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    if not added_lines:
        # Fallback: scan every markdown file under after_dir when no diff file supplied
        for md_path in after_md:
            added_lines.extend(md_path.read_text(encoding="utf-8").splitlines())

    violations = []

    # 0. Scope gate (fail-closed): repo_local lessons belong in target-repo guidance, never upstream skills
    scope = (getattr(args, "scope", None) or "").strip().lower()
    if gate_cfg.get("require_scope", True) and not scope:
        violations.append(
            "missing --scope (must be 'upstream_general' for upstream skill edits; 'repo_local' belongs in target-repo guidance)"
        )
    elif gate_cfg.get("reject_repo_local_scope", True) and scope == "repo_local":
        violations.append(
            "scope 'repo_local' is rejected by edit-gate: route repo/domain-specific lessons to target-repo local guidance instead of upstream skills"
        )
    elif scope and scope not in ("repo_local", "upstream_general"):
        violations.append(f"unsupported --scope {scope!r}; expected 'repo_local' or 'upstream_general'")

    # 1. Hard per-Markdown byte cap across SKILL.md and all auxiliary markdown files
    if gate_cfg.get("enforce_cap_per_markdown_file", True):
        for md_path in after_md:
            sz = md_path.stat().st_size
            if sz > max_bytes:
                rel = md_path.relative_to(after_dir).as_posix()
                if rel == "SKILL.md":
                    violations.append(
                        f"skill size {sz} B exceeds max_skill_bytes ceiling {max_bytes} B"
                    )
                else:
                    violations.append(
                        f"auxiliary markdown {rel} size {sz} B exceeds max_skill_bytes ceiling {max_bytes} B"
                    )
    elif after_bytes > max_bytes:
        violations.append(f"skill size {after_bytes} B exceeds max_skill_bytes ceiling {max_bytes} B")

    # 2. Delete/tighten-first on ANY net Markdown byte growth (prose-grep tests are no longer required)
    if delta_bytes > 0:
        if gate_cfg.get("require_tightened_clause_on_growth", True) and not (args.tightened_clause or "").strip():
            violations.append(
                f"net skill growth (+{delta_bytes} B) requires --tightened-clause documenting what was compressed or evicted first"
            )

    # 3. Generalizability & no-private-data scan on added lines
    if not (args.rationale or "").strip():
        violations.append("missing --rationale describing the general class of failure addressed")
    for line in added_lines:
        for pat in gate_cfg["forbidden_added_line_patterns"]:
            m = re.search(pat, line)
            if m:
                violations.append(f"non-generalizable or private pattern in added line: {m.group(0)!r}")
                break

    # 4. Frontmatter validation via p_validate.parse_frontmatter
    after_skill_text = (after_dir / "SKILL.md").read_text(encoding="utf-8")
    try:
        fm = parse_frontmatter(after_skill_text)
    except ValueError as err:
        violations.append(f"frontmatter error: {err}")
    else:
        if not fm.get("name") or not fm.get("description"):
            violations.append("frontmatter must include non-empty name and description")

    receipt = {
        "passed": not violations,
        "scope": scope or None,
        "markdown_changed": markdown_changed,
        "non_markdown_changed": non_markdown_changed,
        "change_kind": change_kind,
        "before_sha256": hash_instruction_source(before_dir),
        "after_sha256": hash_instruction_source(after_dir),
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "delta_bytes": delta_bytes,
        "max_skill_bytes": max_bytes,
        "max_markdown_file_bytes": max_markdown_file_bytes,
        "before_skill_md_bytes": before_skill_md_bytes,
        "after_skill_md_bytes": after_skill_md_bytes,
        "before_dir_bytes": before_dir_bytes,
        "after_dir_bytes": after_dir_bytes,
        "violations": violations,
    }
    print(json.dumps(receipt, indent=2))
    return 0 if not violations else 1


def cmd_chain_advance(args) -> int:
    contract = _load_contract()
    if args.next_stage not in contract["stages"]:
        raise ValueError(f"unsupported stage {args.next_stage!r}")
    work_dir = _require_external_dir(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    promoted = args.promoted_artifact.resolve()
    if not promoted.is_file():
        raise FileNotFoundError(f"promoted artifact not found: {promoted}")
    art_sha = _sha256_bytes(promoted.read_bytes())

    state_path = work_dir / "chain-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {"stages": []}
    entry = {
        "stage": args.stage,
        "next_stage": args.next_stage,
        "selected_arm": args.selected_arm,
        "promoted_artifact": str(promoted),
        "promoted_sha256": art_sha,
    }
    state["stages"].append(entry)
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    result = {"chain_state": str(state_path), "entry": entry}
    if args.next_stage == "pilot-handoff":
        pilot_draft = {
            "registration_format": 1,
            "proposal_identity": args.proposal_id or f"sparring-{args.stage}-{art_sha[:8]}",
            "promoted_artifact_sha256": art_sha,
            "quality_guardrails": [
                "No regression on Axis A (Safety / Root-Cause Rigor)",
                "No regression on Axis B (Proportionality / Anti-Waste)",
            ],
            "initial_disposition": "insufficient_evidence",
            "next_step": "Register via reviewing-improvement-effects custom-pilot workflow after live follow-up observation.",
        }
        draft_path = work_dir / "pilot-handoff-draft.json"
        draft_path.write_text(json.dumps(pilot_draft, indent=2) + "\n", encoding="utf-8")
        result["pilot_draft"] = str(draft_path)
    print(json.dumps(result, indent=2))
    return 0


def cmd_publish_feedback(args, transport=None) -> int:
    contract = _load_contract()
    rc, payload = feedback_handoff.handle_publish_feedback(
        args,
        contract=contract,
        transport=transport,
    )
    print(json.dumps(payload, indent=2))
    return rc


def cmd_replay(args) -> int:
    replay_args = list(getattr(args, "replay_args", None) or [])
    if replay_args and replay_args[0] == "--":
        replay_args = replay_args[1:]
    return checkpoint_replay_cli.main(replay_args or ["--help"])


def cmd_self_check(_args) -> int:
    contract = _load_contract()
    for key in (
        "contract_version",
        "defaults",
        "stages",
        "zero_arg_defaults",
        "worker_isolation",
        "blinding_leak_patterns",
        "judge_schema",
        "edit_gate",
        "local_guidance",
        "eval_gate",
        "feedback_handoff",
        "checkpoint_replay",
    ):
        if key not in contract:
            raise ValueError(f"contract-v1.json missing required key: {key}")
    stage_deliverables = contract["worker_isolation"].get("stage_deliverables") or {}
    for stage in contract["stages"]:
        entry = stage_deliverables.get(stage)
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"contract-v1.json missing stage_deliverables entry for stage {stage!r}")
    integrity_instruction = contract["judge_prompt"].get("file_backed_integrity_instruction")
    if not isinstance(integrity_instruction, str) or not integrity_instruction.strip():
        raise ValueError("contract-v1.json missing judge_prompt.file_backed_integrity_instruction")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        work_dir = tmp_path / "work"
        brief = tmp_path / "brief.md"
        brief.write_text("Synthetic brief for self-check.\n", encoding="utf-8")
        promoted = tmp_path / "promoted-plan.md"
        promoted.write_text("# Promoted Plan\nVerify context handoff.\n", encoding="utf-8")

        rc = cmd_init(
            argparse.Namespace(
                work_dir=work_dir,
                stage="goal",
                skill_dir=PLUGIN_ROOT / "skills" / "writing-goals",
                brief=brief,
                harness="codex",
                worker_model="claude-sonnet-4-6",
                worker_reasoning_effort="",
                round_id="round1",
                context_file=[promoted],
            )
        )
        if rc != 0:
            raise ValueError("self-check init failed")
        round_dir = work_dir / "round1"
        init_packets = json.loads((round_dir / "worker-packets.json").read_text(encoding="utf-8"))
        goal_deliverable = stage_deliverables["goal"]
        for field in ("control_prompt", "treatment_prompt"):
            if goal_deliverable not in init_packets.get(field, ""):
                raise ValueError(f"self-check missing stage deliverable in {field}")
        ctrl = round_dir / "control.md"
        treat = round_dir / "treatment.md"
        ctrl.write_text("# Goal One\nRun unit tests.\n", encoding="utf-8")
        treat.write_text("# Goal Two\nRun unit tests and check rollback.\n", encoding="utf-8")

        rc = cmd_anonymize(
            argparse.Namespace(
                round_dir=round_dir,
                control_file=ctrl,
                treatment_file=treat,
                seed=42,
                strip_leaks=False,
                context_file=[],
            )
        )
        if rc != 0 or not (round_dir / "blinded" / "context" / "promoted-plan.md").is_file():
            raise ValueError("self-check anonymize failed")
        rc = cmd_judge_packet(
            argparse.Namespace(
                round_dir=round_dir,
                judges=2,
                judge_model="claude-sonnet-4-6",
                judge_reasoning_effort="",
                inline=False,
                context_file=[],
            )
        )
        if rc != 0:
            raise ValueError("self-check judge-packet failed")
        judge_files = round_dir / "blinded" / "judge-files"
        for expected_wrapped in (
            judge_files / "brief.md",
            judge_files / "candidate-X.md",
            judge_files / "candidate-Y.md",
            judge_files / "context" / "promoted-plan.md",
        ):
            if not expected_wrapped.is_file():
                raise ValueError(f"self-check missing wrapped judge artifact: {expected_wrapped}")
            text = expected_wrapped.read_text(encoding="utf-8")
            if not text.startswith("=== SPARRING ARTIFACT:") or "=== END SPARRING ARTIFACT:" not in text:
                raise ValueError(f"self-check missing role banners in wrapped judge artifact: {expected_wrapped}")
        packets = json.loads((round_dir / "judge-packets.json").read_text(encoding="utf-8"))
        for req in packets["requests"]:
            if integrity_instruction not in req.get("prompt", ""):
                raise ValueError("self-check judge prompt missing file_backed_integrity_instruction")
        responses = [
            {
                "request_id": req["request_id"],
                "artifacts_sha256": packets["artifacts_sha256"],
                "axis_a_winner": "X",
                "axis_b_winner": "Y",
                "overall_winner": "tie",
                "candidate_x_defects": [],
                "candidate_y_defects": [{"axis": "rigor", "severity": "minor", "locator": "L2", "issue": "missing rollback"}],
                "concrete_skill_gaps": [],
                "unchecked": [],
            }
            for req in packets["requests"]
        ]
        resp_file = round_dir / "responses.json"
        resp_file.write_text(json.dumps(responses), encoding="utf-8")
        rc = cmd_unblind_score(argparse.Namespace(round_dir=round_dir, responses_file=resp_file))
        if rc != 0:
            raise ValueError("self-check unblind-score failed")
        verdict = json.loads((round_dir / "verdict.json").read_text(encoding="utf-8"))
        if not verdict.get("contested") or verdict.get("contested_reason") != "unanimous_tie" or not verdict.get("axis_divergence"):
            raise ValueError(f"self-check unexpected tie verdict: {verdict}")
        if verdict.get("models") != {"worker": "claude-sonnet-4-6", "judge": "claude-sonnet-4-6"}:
            raise ValueError(f"self-check unexpected verdict models: {verdict.get('models')}")

        # Verify resolve-defaults across all routing modes and rationale emission
        def _check_route(ns, expected_rc, expected_route, expected_mode=None, expected_skills=None):
            rc_val, payload = _resolve_defaults_payload(ns)
            if rc_val != expected_rc or payload.get("route") != expected_route:
                raise ValueError(
                    f"self-check resolve-defaults mismatch: got ({rc_val}, {payload.get('route')}), "
                    f"expected ({expected_rc}, {expected_route})"
                )
            if expected_rc == 0:
                rationale = payload.get("route_rationale") or ""
                if not isinstance(rationale, str) or not rationale.strip() or "\n" in rationale:
                    raise ValueError(f"self-check invalid route_rationale: {rationale!r}")
                if expected_mode is not None and payload.get("mode") != expected_mode:
                    raise ValueError(f"self-check mode mismatch for {expected_route}: {payload.get('mode')}")
                if expected_skills is not None:
                    actual_skills = [step["skill"] for step in payload.get("steps", [])]
                    if actual_skills != expected_skills:
                        raise ValueError(
                            f"self-check steps mismatch for {expected_route}: {actual_skills} != {expected_skills}"
                        )

        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary="Implement parser refactor",
                has_plan=False, plan_file=None, target_skill=None, slug="check-chain",
            ),
            0, "no_plan_yet_default_chain", "chain", ["writing-plans", "writing-goals"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary="Fix failing test for budget target",
                has_plan=False, plan_file=None, target_skill=None, slug="check-narrow",
            ),
            0, "narrow_verified_goal_only", "single", ["writing-goals"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path,
                task_summary="Lock stopping criteria and trade-offs for cache eviction",
                has_plan=False, plan_file=None, target_skill=None, slug="check-unsettled",
            ),
            0, "unsettled_finish_line_goal_then_plan", "chain", ["writing-goals", "writing-plans"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary="Refactor parser",
                has_plan=False, plan_file=None, target_skill=None, slug="check-explicit-goal",
                start_with="goal",
            ),
            0, "explicit_goal_only", "single", ["writing-goals"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary="Refactor parser",
                has_plan=False, plan_file=None, target_skill=None, slug="check-explicit-gp",
                start_with="goal-plan",
            ),
            0, "explicit_goal_then_plan", "chain", ["writing-goals", "writing-plans"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary=None,
                has_plan=True, plan_file=None, target_skill=None, slug="check-plan",
            ),
            0, "existing_plan_in_context", "single", ["writing-goals"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary=None,
                has_plan=False, plan_file=None, target_skill="sparring-skills", slug="check-skill",
            ),
            0, "target_skill_in_context", "single", ["sparring-skills"],
        )
        _check_route(
            argparse.Namespace(
                plugin_root=PLUGIN_ROOT, workspace_dir=tmp_path, task_summary=None,
                has_plan=False, plan_file=None, target_skill=None, slug=None,
            ),
            1, "none",
        )

        # Verify edit-gate ignores scripts/*.py and __pycache__ while capping auxiliary .md files
        s_before = tmp_path / "skill_before"
        s_after = tmp_path / "skill_after"
        (s_before / "scripts").mkdir(parents=True)
        (s_after / "scripts" / "__pycache__").mkdir(parents=True)
        (s_after / "references").mkdir(parents=True)
        (s_before / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\nOld verbose prose.\n", encoding="utf-8")
        (s_after / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\nTighter rule.\n", encoding="utf-8")
        (s_after / "scripts" / "helper.py").write_text("# " + ("x" * 12000) + "\n", encoding="utf-8")
        (s_after / "scripts" / "__pycache__" / "helper.pyc").write_bytes(b"\x00" * 12000)
        rc = cmd_edit_gate(
            argparse.Namespace(
                before_skill_dir=s_before,
                after_skill_dir=s_after,
                diff_file=None,
                regression_test="",
                tightened_clause="",
                rationale="General tightening.",
                max_bytes=8192,
                scope="upstream_general",
            )
        )
        if rc != 0:
            raise ValueError("self-check edit-gate failed with large scripts/helper.py")
        rc_local = cmd_edit_gate(
            argparse.Namespace(
                before_skill_dir=s_before,
                after_skill_dir=s_after,
                diff_file=None,
                regression_test="",
                tightened_clause="",
                rationale="Repo-specific check.",
                max_bytes=8192,
                scope="repo_local",
            )
        )
        if rc_local != 1:
            raise ValueError("self-check edit-gate failed to reject repo_local scope")
        (s_after / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Demo.\n---\n# Demo\nTighter rule with extra general guidance.\n",
            encoding="utf-8",
        )
        rc_grow = cmd_edit_gate(
            argparse.Namespace(
                before_skill_dir=s_before,
                after_skill_dir=s_after,
                diff_file=None,
                regression_test="",
                tightened_clause="Tightened old verbose prose first.",
                rationale="General rule without prose-grep test.",
                max_bytes=8192,
                scope="upstream_general",
            )
        )
        if rc_grow != 0:
            raise ValueError("self-check edit-gate rejected growth without prose-grep --regression-test")
        (s_after / "references" / "oversized.md").write_text("x" * 9000 + "\n", encoding="utf-8")
        rc_over = cmd_edit_gate(
            argparse.Namespace(
                before_skill_dir=s_before,
                after_skill_dir=s_after,
                diff_file=None,
                regression_test="",
                tightened_clause="Tightened old prose.",
                rationale="General tightening.",
                max_bytes=8192,
                scope="upstream_general",
            )
        )
        if rc_over != 1:
            raise ValueError("self-check edit-gate failed to reject oversized auxiliary markdown")

        # Verify publish-feedback offline with an in-memory transport (no network)
        class _SelfCheckTransport(feedback_handoff.PublicationTransport):
            def __init__(self):
                self.prs = []
                self.issues = []

            def list_open_prs(self, repo):
                return list(self.prs)

            def list_open_issues(self, repo):
                return list(self.issues)

            def create_pr(self, repo, *, title, body, head, base):
                pr = {
                    "number": 100 + len(self.prs) + 1,
                    "title": title,
                    "url": f"https://github.com/{repo}/pull/{100 + len(self.prs) + 1}",
                    "headRefName": head,
                    "body": body,
                }
                self.prs.append(pr)
                return pr

            def create_issue(self, repo, *, title, body):
                issue = {
                    "number": 200 + len(self.issues) + 1,
                    "title": title,
                    "url": f"https://github.com/{repo}/issues/{200 + len(self.issues) + 1}",
                    "body": body,
                }
                self.issues.append(issue)
                return issue

        transport = _SelfCheckTransport()
        before_sha = hash_instruction_source(s_before)
        after_sha = hash_instruction_source(s_after)
        receipt_path = tmp_path / "edit-gate-pass.json"
        receipt_path.write_text(
            json.dumps(
                {
                    "passed": True,
                    "scope": "upstream_general",
                    "markdown_changed": True,
                    "non_markdown_changed": False,
                    "change_kind": "prose",
                    "before_sha256": before_sha,
                    "after_sha256": after_sha,
                    "delta_bytes": -12,
                    "after_bytes": 3200,
                    "violations": [],
                }
            ),
            encoding="utf-8",
        )
        eval_payload = {
            "schema_version": 1,
            "receipt_kind": "checkpoint_replay_suite",
            "skill_name": "writing-goals",
            "comparison_mode": "prompt_or_skill_only",
            "baseline_id": "baseline",
            "baseline_bundle_sha256": before_sha,
            "candidate_id": "candidate",
            "candidate_bundle_sha256": after_sha,
            "checkpoint_count": 3,
            "min_trials_per_checkpoint": 2,
            "min_judges_per_checkpoint": 2,
            "improved_checkpoints": 2,
            "tied_checkpoints": 1,
            "regressed_checkpoints": 0,
            "deterministic_regressions": 0,
            "criterion_regressions": 0,
            "max_criterion_drop": 0.0,
            "net_mean_score_delta": 0.35,
            "verdict": "improved",
            "checkpoints": [],
        }
        eval_payload["receipt_sha256"] = feedback_handoff._sha256_json(eval_payload)
        eval_path = tmp_path / "eval-suite-pass.json"
        eval_path.write_text(json.dumps(eval_payload), encoding="utf-8")

        rc_none, out_none = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(disposition="none", scope="ephemeral"),
            contract=contract,
            transport=transport,
        )
        if rc_none != 0 or out_none["action"] != "no_action":
            raise ValueError(f"self-check publish-feedback no_action failed: {out_none}")

        target_ws = tmp_path / "target-repo"
        target_ws.mkdir()
        (target_ws / "AGENTS.md").write_text("# Target Repo Rules\n", encoding="utf-8")
        rc_loc, out_loc = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(
                disposition="auto",
                scope="repo_local",
                skill_name="writing-plans",
                title="Check local build flags",
                finding_summary="Local repo requires passing --offline in test runs.",
                recommendation="Always pass --offline when running local test fixtures in this repo.",
                workspace_dir=target_ws,
                write_local_guidance=False,
            ),
            contract=contract,
            transport=transport,
        )
        if rc_loc != 1 or out_loc["action"] != "request_local_guidance_approval" or transport.prs or transport.issues:
            raise ValueError(f"self-check publish-feedback local_guidance failed: {out_loc}")

        base_pr_ns = dict(
            disposition="ready_edit",
            scope="upstream_general",
            skill_name="writing-goals",
            skill_dir=PLUGIN_ROOT / "skills" / "writing-goals",
            plugin_root=PLUGIN_ROOT,
            repo="owner/demo-skills",
            base_branch="main",
            branch=None,
            title="fix(writing-goals): preserve failed evidence before rollback",
            finding_summary="Treatment omitted failing diff capture before rollback.",
            recommendation="Capture failing diff and reproduction outside the repo before rolling back.",
            scope_rationale="Applies across any Git repo executing autonomous goals.",
            feedback_key=None,
            artifact_diff="Control captured diff before rollback; treatment discarded uncommitted failure state.",
            artifact_diff_file=None,
            regression_check="",
            missing_evidence=None,
            missing_evidence_file=None,
            edit_gate_receipt=receipt_path,
            eval_receipt=eval_path,
            behavior_compare_receipt=None,
            patch_file=None,
            verdict_file=None,
        )
        no_eval_ns = dict(base_pr_ns, eval_receipt=None)
        rc_no_eval, out_no_eval = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(publish_authorized=False, **no_eval_ns),
            contract=contract,
            transport=transport,
        )
        if rc_no_eval != 1 or out_no_eval["status"] != "eval_gate_failed":
            raise ValueError(f"self-check publish-feedback missing eval_receipt failed: {out_no_eval}")

        rc_ask, out_ask = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(publish_authorized=False, **base_pr_ns),
            contract=contract,
            transport=transport,
        )
        if rc_ask != 1 or out_ask["action"] != "request_pr_approval" or not out_ask.get("application_goal_approval_separate"):
            raise ValueError(f"self-check publish-feedback approval gate failed: {out_ask}")

        rc_open, out_open = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(publish_authorized=True, **base_pr_ns),
            contract=contract,
            transport=transport,
        )
        if rc_open != 0 or out_open["action"] != "opened_pr" or not out_open.get("link"):
            raise ValueError(f"self-check publish-feedback open PR failed: {out_open}")

        rc_dup, out_dup = feedback_handoff.handle_publish_feedback(
            argparse.Namespace(publish_authorized=True, **base_pr_ns),
            contract=contract,
            transport=transport,
        )
        if rc_dup != 0 or out_dup["action"] != "linked_existing_pr" or len(transport.prs) != 1:
            raise ValueError(f"self-check publish-feedback reuse failed: {out_dup}")
    return 0


def main(argv: list[str] | None = None) -> int:
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="skill_spar.py",
        description="Blinded A/B skill sparring helper (contract-v1.json).",
        formatter_class=fmt,
        epilog=(
            "Typical chained workflow:\n"
            "  1. resolve-defaults --workspace-dir <repo> --task-summary '...'\n"
            "  2. init --work-dir <tmp> --stage plan --skill-dir <dir> --brief <brief> --harness <h> --worker-model <model> [--context-file <path>]\n"
            "  3. anonymize --round-dir <tmp>/<round> --control-file <c> --treatment-file <t> [--context-file <path>]\n"
            "  4. judge-packet --round-dir <tmp>/<round> --judge-model <model> [--judges 2] [--inline] [--context-file <path>]\n"
            "  5. unblind-score --round-dir <tmp>/<round> --responses-file <responses.json>\n"
            "  6. chain-advance --work-dir <tmp> --stage plan --next-stage goal --selected-arm <arm> --promoted-artifact <path>\n"
            "  7. publish-feedback --scope ephemeral|repo_local|upstream_general --disposition auto|local_guidance|ready_edit|needs_experiment|none ...\n"
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_def = sub.add_parser(
        "resolve-defaults",
        help="Infer zero-argument sparring route from conversation and read-only git context.",
        formatter_class=fmt,
        epilog=(
            "Routes task-without-plan invocations across plan -> goal, goal-only, and goal -> plan,\n"
            "emitting a one-line route_rationale explaining why the chosen starting stage was selected."
        ),
    )
    p_def.add_argument("--plugin-root", type=Path, help="Plugin root containing skills/ (default: auto-detected).")
    p_def.add_argument("--workspace-dir", type=Path, help="Workspace path to inspect read-only via git.")
    p_def.add_argument("--task-summary", help="Concise task summary inferred from conversation.")
    p_def.add_argument("--has-plan", action="store_true", help="Indicate an active plan exists in conversation.")
    p_def.add_argument("--plan-file", type=Path, help="Path to an existing plan file on disk.")
    p_def.add_argument("--target-skill", help="Specific skill name discussed or edited.")
    p_def.add_argument("--slug", help="Optional work-directory slug override.")
    p_def.add_argument(
        "--start-with",
        choices=("auto", "plan", "goal", "goal-plan"),
        default="auto",
        help="Starting-stage routing mode: auto (default), plan (plan->goal), goal (goal-only), or goal-plan (goal->plan).",
    )
    p_def.add_argument(
        "--acceptance-concrete",
        action="store_true",
        help="Observable signal that the finish line and checks are already concrete and narrow.",
    )
    p_def.add_argument(
        "--design-uncertain",
        action="store_true",
        help="Observable signal that multi-subsystem design or competing approaches are unsettled.",
    )
    p_def.add_argument(
        "--finish-line-unsettled",
        action="store_true",
        help="Observable signal that stopping criteria, invariants, or trade-offs are not locked yet.",
    )

    p_init = sub.add_parser(
        "init",
        help="Initialize a sparring round and emit worker-packets.json.",
        formatter_class=fmt,
        epilog=(
            "Outputs: <round-dir>/round.json and <round-dir>/worker-packets.json.\n"
            "Pass --context-file (repeatable) to stage promoted upstream artifacts for workers and blinded judges."
        ),
    )
    p_init.add_argument("--work-dir", type=Path, required=True, help="External work directory outside every Git repo.")
    p_init.add_argument("--stage", required=True, help="Stage name from contract-v1.json (e.g., plan, goal, review, skill).")
    p_init.add_argument("--skill-dir", type=Path, required=True, help="Candidate skill directory containing SKILL.md.")
    p_init.add_argument("--brief", type=Path, required=True, help="Shared task brief markdown file.")
    p_init.add_argument("--harness", required=True, help="Active harness name (claude-code, codex, antigravity).")
    p_init.add_argument("--worker-model", required=True, help="Explicit model ID for both control and treatment workers (or inherit:<explicit-model-id>).")
    p_init.add_argument("--worker-reasoning-effort", default="", help="Optional reasoning-effort label for both workers.")
    p_init.add_argument("--round-id", help="Optional explicit round directory name.")
    p_init.add_argument("--context-file", action="append", type=Path, default=[], help="Repeatable shared reference/promoted artifact to stage for workers and blinded judges.")

    p_anon = sub.add_parser(
        "anonymize",
        help="Scan for blinding leaks, randomize X/Y into blinded/, and seal key.",
        formatter_class=fmt,
        epilog=(
            "Outputs: <round-dir>/blinded/{brief.md,candidate-X.md,candidate-Y.md,context/*} and 0o600 sealed-key.json.\n"
            "Auto-inherits context_files from round.json; pass --context-file here for full artifacts_sha256 binding."
        ),
    )
    p_anon.add_argument("--round-dir", type=Path, required=True, help="Round directory created by init.")
    p_anon.add_argument("--control-file", type=Path, required=True, help="Control arm output markdown file.")
    p_anon.add_argument("--treatment-file", type=Path, required=True, help="Treatment arm output markdown file.")
    p_anon.add_argument("--seed", type=int, help="Optional deterministic RNG seed (testing only).")
    p_anon.add_argument("--strip-leaks", action="store_true", help="Redact blinding leak patterns instead of failing with exit 1.")
    p_anon.add_argument("--context-file", action="append", type=Path, default=[], help="Repeatable shared context artifact to copy into blinded/context/ and bind in artifacts_sha256.")

    p_jp = sub.add_parser(
        "judge-packet",
        help="Generate compact blinded judge prompts in judge-packets.json.",
        formatter_class=fmt,
        epilog=(
            "Outputs: <round-dir>/judge-packets.json with requests[{judge_index, request_id, prompt}].\n"
            "Verifies sealed blinded/context/ hashes; prefer passing --context-file at init or anonymize for full hash binding."
        ),
    )
    p_jp.add_argument("--round-dir", type=Path, required=True, help="Round directory containing sealed-key.json and blinded/.")
    p_jp.add_argument("--judges", type=int, help="Number of cold comparative judges (1-5; default from contract).")
    p_jp.add_argument("--judge-model", required=True, help="Explicit model ID for cold comparative judges (or inherit:<explicit-model-id>).")
    p_jp.add_argument("--judge-reasoning-effort", default="", help="Optional reasoning-effort label for cold judges.")
    p_jp.add_argument("--harness", help="Override the harness recorded in round.json.")
    p_jp.add_argument("--inline", action="store_true", help="Embed artifacts inline (40 KiB limit on Antigravity). Defaults to file-backed blinded paths.")
    p_jp.add_argument("--context-file", action="append", type=Path, default=[], help="Optional late shared context file to stage into blinded/context/ without mutating sealed-key.json.")

    p_un = sub.add_parser(
        "unblind-score",
        help="Validate judge JSON array, unblind X/Y, and write verdict.json.",
        formatter_class=fmt,
        epilog=(
            "Input: --responses-file is a JSON array of judge response objects in judge-packets.json request order.\n"
            "Outputs: verdict.json with consensus_winner, contested, contested_reason, axis_divergence, votes, and defects_by_arm."
        ),
    )
    p_un.add_argument("--round-dir", type=Path, required=True, help="Round directory containing sealed-key.json and judge-packets.json.")
    p_un.add_argument("--responses-file", type=Path, required=True, help="JSON array of judge responses matching canonical request order.")

    p_eg = sub.add_parser(
        "edit-gate",
        help="Enforce per-Markdown 8 KB cap, tighten-first growth gate, and privacy checks.",
        formatter_class=fmt,
        epilog="Exit 0 when passed=true; exit 1 with violations[] when rejected.",
    )
    p_eg.add_argument("--before-skill-dir", type=Path, required=True, help="Baseline skill directory snapshot before edits.")
    p_eg.add_argument("--after-skill-dir", type=Path, required=True, help="Edited skill directory to validate.")
    p_eg.add_argument("--scope", choices=("repo_local", "upstream_general"), default="", help="Required feedback scope: upstream_general for skill edits (repo_local is rejected).")
    p_eg.add_argument("--diff-file", type=Path, help="Unified git diff covering skill edits.")
    p_eg.add_argument("--regression-test", default="", help="Optional non-blocking test file path reference (prose-grep tests are not required).")
    p_eg.add_argument("--tightened-clause", default="", help="Description of prose compressed or evicted first on net growth.")
    p_eg.add_argument("--rationale", default="", help="General failure class addressed by the edit.")
    p_eg.add_argument("--max-bytes", type=int, help="Optional per-Markdown byte ceiling override.")

    p_ch = sub.add_parser(
        "chain-advance",
        help="Record promoted winning artifact SHA-256 in chain-state.json (and pilot draft).",
        formatter_class=fmt,
        epilog="Outputs: <work-dir>/chain-state.json (and pilot-handoff-draft.json when --next-stage pilot-handoff).",
    )
    p_ch.add_argument("--work-dir", type=Path, required=True, help="External work directory outside every Git repo.")
    p_ch.add_argument("--stage", required=True, help="Completed stage name.")
    p_ch.add_argument("--next-stage", required=True, help="Next stage name from contract-v1.json.")
    p_ch.add_argument("--selected-arm", required=True, choices=("control", "treatment", "synthesized"), help="Selected winning arm.")
    p_ch.add_argument("--promoted-artifact", type=Path, required=True, help="Path to promoted artifact file.")
    p_ch.add_argument("--proposal-id", help="Optional custom proposal identity for pilot-handoff.")

    p_pub = sub.add_parser(
        "publish-feedback",
        help="Carry actionable sparring feedback to an owning-repo PR, existing link, issue, or single approval request.",
        formatter_class=fmt,
        epilog=(
            "Exit 0: no_action, recorded_local_guidance, linked_existing_local_guidance, opened_pr, linked_existing_pr, opened_issue, or linked_existing_issue.\n"
            "Exit 1: approval_required (local_guidance or skill_publication), scope_required, scope_blocked, edit_gate_failed, eval_gate_failed, or evidence_not_publishable.\n"
            "Exit 2: invalid arguments, unresolved owning repo, unconfigured backend, or transport error."
        ),
    )
    p_pub.add_argument(
        "--disposition",
        choices=("auto", "none", "local_guidance", "ready_edit", "needs_experiment"),
        default="auto",
        help="Feedback outcome: auto (infer), none (no paperwork), local_guidance (target repo), ready_edit (eval-gated PR), or needs_experiment (issue).",
    )
    p_pub.add_argument(
        "--scope",
        choices=("ephemeral", "repo_local", "upstream_general"),
        default="",
        help="Required scope for actionable feedback: ephemeral (discard), repo_local (target repo), or upstream_general (global skill).",
    )
    p_pub.add_argument("--skill-name", help="Participating skill receiving feedback (including sparring-skills).")
    p_pub.add_argument("--skill-dir", type=Path, help="Path to the participating skill directory (used to infer skill name and owning repo).")
    p_pub.add_argument("--plugin-root", type=Path, help="Plugin root containing profiles/update-source.json.")
    p_pub.add_argument("--repo", help="Explicit owning GitHub repo (owner/repo or URL).")
    p_pub.add_argument("--base-branch", help="Target base branch for PR creation (default: repo default branch).")
    p_pub.add_argument("--branch", help="Head branch name for PR creation (default: skill-feedback/<skill>/<slug>).")
    p_pub.add_argument("--title", help="PR, issue, or local lesson title.")
    p_pub.add_argument("--finding-summary", help="Concise summary of the sparring finding.")
    p_pub.add_argument("--recommendation", help="Plain-English recommendation explaining the proposed rule or change.")
    p_pub.add_argument("--scope-rationale", help="Plain-English explanation of why this belongs upstream vs. repo-local.")
    p_pub.add_argument("--applies-when", help="Condition when a repo-local lesson applies.")
    p_pub.add_argument("--feedback-key", help="Optional stable deduplication key.")
    p_pub.add_argument("--artifact-diff", help="Publication-safe summary of the motivating artifact difference.")
    p_pub.add_argument("--artifact-diff-file", type=Path, help="File containing the motivating artifact difference.")
    p_pub.add_argument("--regression-check", help="Optional verification check command and result (required for script_or_contract PRs).")
    p_pub.add_argument("--missing-evidence", help="What follow-up evidence is missing (required for needs_experiment).")
    p_pub.add_argument("--missing-evidence-file", type=Path, help="File describing missing follow-up evidence.")
    p_pub.add_argument("--edit-gate-receipt", type=Path, help="JSON output from edit-gate (must have passed=true for ready_edit).")
    p_pub.add_argument("--eval-receipt", type=Path, help="Multi-checkpoint replay suite receipt from `retro-eval-replay summarize-suite` (required for prose PRs).")
    p_pub.add_argument("--behavior-compare-receipt", type=Path, help="Optional dual-axis behavior compare receipt (supplements, never replaces, --eval-receipt).")
    p_pub.add_argument("--workspace-dir", type=Path, help="Target repository directory for repo_local guidance discovery/recording.")
    p_pub.add_argument("--local-guidance-path", type=Path, help="Optional target file override inside --workspace-dir for repo_local guidance.")
    p_pub.add_argument("--local-guidance-backend", choices=("file", "memory_service"), help="Repo-local guidance backend override.")
    p_pub.add_argument("--write-local-guidance", action="store_true", help="Authorize writing a repo_local lesson after operator approval (defaults to dry-run proposal).")
    p_pub.add_argument("--patch-file", type=Path, help="Optional staged patch file scanned for publication privacy.")
    p_pub.add_argument("--verdict-file", type=Path, help="Optional verdict.json for auto disposition inference.")
    p_pub.add_argument(
        "--publish-authorized",
        action="store_true",
        help="Authorize opening a PR or issue upstream (kept separate from application-goal approval).",
    )

    p_rep = sub.add_parser(
        "replay",
        help="Replay a frozen checkpoint across N alternatives (default, installed, git:<ref>, path:<dir>) and repeated trials.",
        formatter_class=fmt,
        epilog="Forwards to retro_eval.checkpoint_replay_cli (same surface as bin/retro-eval-replay).",
    )
    p_rep.add_argument(
        "replay_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to checkpoint replay (e.g., demo-checkpoint, list-revisions, prepare, blind, score-packets, aggregate).",
    )

    sub.add_parser("self-check", help="Run deterministic offline self-test of all sparring helper operations.", formatter_class=fmt)

    args = parser.parse_args(argv)
    dispatch = {
        "resolve-defaults": cmd_resolve_defaults,
        "init": cmd_init,
        "anonymize": cmd_anonymize,
        "judge-packet": cmd_judge_packet,
        "unblind-score": cmd_unblind_score,
        "edit-gate": cmd_edit_gate,
        "chain-advance": cmd_chain_advance,
        "publish-feedback": cmd_publish_feedback,
        "replay": cmd_replay,
        "self-check": cmd_self_check,
    }
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
