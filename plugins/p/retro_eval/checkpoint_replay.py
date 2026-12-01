"""Checkpoint replay engine for comparing prompts, harnesses, and skill revisions.

Freezes a pre-decision checkpoint (from a local Claude/Codex/Antigravity
transcript or a portable synthetic fixture), materializes historical Git skill
revisions in isolation without altering the installed plugin or active checkout,
emits N-way x K-trial worker and blinded judge packets, and aggregates
per-criterion distributions, trial variation, and concrete gain/regression
examples.

Uses only the Python standard library. No live LLM provider is called here;
execution happens through native harness subagents or an explicitly supplied
runner outside this deterministic core.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import io
import itertools
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile

from .adapters.antigravity import latest_steps as agy_latest_steps
from .adapters.base import iter_jsonl
from .adapters.claude import _direct_human as claude_direct_human
from .adapters.codex import _message_text as codex_message_text
from .adapters.registry import default_options_for
from .goal_contracts import GoalEvalScenario, evaluate_goal_contract
from .instruction_manifest import hash_instruction_source
from .proposal_report import _inside_repository
from .text_rules import (
    codex_machine_prompt_origin,
    codex_question_reply,
    prose_of,
    unwrap_antigravity_user_request,
)

CHECKPOINT_SCHEMA_VERSION = 1
RUN_SPEC_SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1
EVAL_RECEIPT_SCHEMA_VERSION = 1

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SPARRING_CONTRACT_PATH = PLUGIN_ROOT / "skills" / "sparring-skills" / "contract-v1.json"

_DEFAULT_DIRECT_PROMPT_SOURCES = frozenset({"user", "cli", "interactive", "direct"})
_DRAFT_TRIGGER_RE = re.compile(
    r"(?:^|\n)\s*(?:/goal\b|##\s*(?:Implementation\s+)?Plan\b|##\s*Objective\b|EVIDENCE:\s)",
    re.IGNORECASE,
)
_FULL_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_SPEC_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_TRAILER_RE = re.compile(r"^(Skill|Change-Intent):\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_SCORE_MAP = {"fail": 0.0, "partial": 1.0, "pass": 2.0}
_DEFAULT_BLINDING_PATTERNS = [
    r"\b(?:control|treatment)\s+arm\b",
    r"\barm\s+[ab]\b",
    r"\ba/b\s+sparring\b",
    r"\bproduced\s+by\s+(?:writing-plans|writing-goals|sparring-skills)\b",
    r"\bblinded\s+sparring\s+round\b",
    r"\breplay\s+alternative\b",
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(canonical.encode("utf-8"))


def _require_external_dir(path: Path, *, label: str = "replay work directory") -> Path:
    resolved = Path(path).resolve()
    if _inside_repository(resolved):
        raise ValueError(f"{label} must remain outside every Git repository")
    return resolved


def _safe_path_component(value: object, label: str) -> str:
    text = str(value or "").strip()
    if (
        not text
        or text in {".", ".."}
        or "/" in text
        or "\\" in text
        or ":" in text
        or "\x00" in text
    ):
        raise ValueError(f"{label} must be a single safe path component: {value!r}")
    return text


def _ensure_contained(target: Path, parent: Path, label: str) -> Path:
    parent_resolved = Path(parent).resolve()
    target_resolved = Path(target).resolve()
    try:
        target_resolved.relative_to(parent_resolved)
    except ValueError as exc:
        raise ValueError(f"{label} escapes containment root: {target}") from exc
    if target_resolved == parent_resolved:
        raise ValueError(f"{label} must be inside containment root, not the root itself")
    return target_resolved


def _write_private_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(text)
    if not hasattr(os, "fchmod"):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _load_sparring_contract() -> dict:
    if SPARRING_CONTRACT_PATH.is_file():
        return json.loads(SPARRING_CONTRACT_PATH.read_text(encoding="utf-8"))
    return {}


def _blinding_patterns() -> list[str]:
    contract = _load_sparring_contract()
    patterns = list(contract.get("blinding_leak_patterns") or [])
    for pat in _DEFAULT_BLINDING_PATTERNS:
        if pat not in patterns:
            patterns.append(pat)
    return patterns


def _run_git(repo_root: Path, *args: str, binary: bool = False):
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary,
        encoding=None if binary else "utf-8",
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace") if binary else proc.stderr
        raise ValueError(f"git {' '.join(args[:4])} failed: {err.strip() or proc.returncode}")
    return proc.stdout


def _safe_extract_tar(raw_tar: bytes, dest_dir: Path, strip_prefix: str = "") -> None:
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    prefix = strip_prefix.strip("/")
    prefix_slash = f"{prefix}/" if prefix else ""
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(f"refusing unsafe archive entry: {member.name}")
            raw_name = member.name.replace("\\", "/")
            if raw_name.startswith("/"):
                raise ValueError(f"archive path traversal refused: {member.name}")
            name = raw_name
            while name.startswith("./"):
                name = name[2:]
            if name in {"", "."}:
                continue
            parts = [part for part in name.split("/") if part]
            if any(part == ".." for part in parts):
                raise ValueError(f"archive path traversal refused: {member.name}")
            if prefix_slash:
                if not name.startswith(prefix_slash):
                    continue
                rel = name[len(prefix_slash):]
            else:
                rel = name
            if not rel:
                continue
            target = (dest_root / rel).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"archive path traversal refused: {member.name}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is not None:
                    target.write_bytes(extracted.read())


# ---------------------------------------------------------------------------
# 1. Historical Git revision discovery & isolated materialization
# ---------------------------------------------------------------------------


def _read_plugin_version_at_commit(repo_root: Path, commit: str) -> str | None:
    for rel in ("plugins/p/plugin.json", "plugins/p/.claude-plugin/plugin.json"):
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{commit}:{rel}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                data = json.loads(proc.stdout)
                ver = str(data.get("version") or "").strip()
                if ver:
                    return ver
            except (ValueError, TypeError):
                continue
    return None


def _tags_at_commit(repo_root: Path, commit: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "tag", "--points-at", commit],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        return []
    return sorted(line.strip() for line in proc.stdout.splitlines() if line.strip())


def resolve_git_revision(repo_root: Path, ref: str) -> str:
    """Resolve a commit SHA, tag, branch, or plugin version ('1.23.3') to a full 40-char commit."""
    repo = Path(repo_root).resolve()
    spec = str(ref or "").strip()
    if not spec:
        raise ValueError("git revision reference cannot be empty")

    # 1. Direct git rev-parse (handles full/short SHAs, branches, tags, HEAD~N)
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{spec}^{{commit}}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode == 0:
        sha = proc.stdout.strip()
        if _FULL_COMMIT_RE.fullmatch(sha):
            return sha

    # 2. Plugin version lookup via release-bump commits or plugins/p/plugin.json history
    ver_match = _VERSION_SPEC_RE.fullmatch(spec)
    if ver_match:
        target_ver = ver_match.group(1)
        # Try explicit tag vX.Y.Z first if user passed X.Y.Z
        for tag_try in (f"v{target_ver}", target_ver):
            tproc = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", f"refs/tags/{tag_try}^{{commit}}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            if tproc.returncode == 0 and _FULL_COMMIT_RE.fullmatch(tproc.stdout.strip()):
                return tproc.stdout.strip()

        # Scan commits that touched plugin manifests (newest first) to find target version
        log_out = _run_git(
            repo,
            "log",
            "--format=%H",
            "--",
            "plugins/p/plugin.json",
            "plugins/p/.claude-plugin/plugin.json",
        )
        for sha in (line.strip() for line in log_out.splitlines() if line.strip()):
            if _read_plugin_version_at_commit(repo, sha) == target_ver:
                return sha

    raise ValueError(f"could not resolve revision {ref!r} in repository {repo}")


def discover_skill_revisions(repo_root: Path, skill_name: str, *, limit: int = 25) -> list[dict]:
    """Discover meaningful historical revisions of a skill using path history, versions, tags, and optional trailers."""
    repo = Path(repo_root).resolve()
    rel_path = f"plugins/p/skills/{skill_name}"
    raw = _run_git(
        repo,
        "log",
        "--follow",
        f"-n{int(limit)}",
        "--format=%H%x1f%aI%x1f%s%x1f%b%x1e",
        "--",
        rel_path,
    )
    revisions: list[dict] = []
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        parts = rec.split("\x1f", 3)
        if len(parts) < 3:
            continue
        sha = parts[0].strip()
        date_iso = parts[1].strip()
        subject = parts[2].strip()
        body = parts[3].strip() if len(parts) > 3 else ""
        trailers: dict[str, list[str]] = defaultdict(list)
        for match in _TRAILER_RE.finditer(body):
            trailers[match.group(1).lower()].append(match.group(2).strip())
        revisions.append(
            {
                "commit": sha,
                "short_commit": sha[:7],
                "date": date_iso,
                "subject": subject,
                "plugin_version": _read_plugin_version_at_commit(repo, sha),
                "tags": _tags_at_commit(repo, sha),
                "trailers": dict(trailers),
                "skill_path": rel_path,
            }
        )
    return revisions


def materialize_skill_revision(
    repo_root: Path,
    ref: str,
    skill_name: str,
    dest_dir: Path,
) -> dict:
    """Extract a historical skill bundle at an immutable commit into an isolated directory."""
    safe_skill = _safe_path_component(skill_name, "skill_name")
    repo = Path(repo_root).resolve()
    commit = resolve_git_revision(repo, ref)
    rel_skill = f"plugins/p/skills/{safe_skill}"
    raw_tar = _run_git(repo, "archive", "--format=tar", commit, "--", rel_skill, binary=True)
    target_dir = _require_external_dir(Path(dest_dir), label="skill snapshot destination")
    if target_dir.exists():
        shutil.rmtree(target_dir)
    _safe_extract_tar(raw_tar, target_dir, strip_prefix=rel_skill)
    if not (target_dir / "SKILL.md").is_file():
        raise FileNotFoundError(
            f"skill {safe_skill!r} (SKILL.md) was not present at revision {ref!r} ({commit[:7]})"
        )
    bundle_sha = hash_instruction_source(target_dir)
    plugin_ver = _read_plugin_version_at_commit(repo, commit)
    return {
        "ref": ref,
        "resolved_commit": commit,
        "plugin_version": plugin_ver,
        "tags": _tags_at_commit(repo, commit),
        "skill_dir": str(target_dir),
        "bundle_sha256": bundle_sha,
    }


def materialize_workspace_revision(repo_root: Path, ref: str, dest_dir: Path) -> dict:
    """Extract a frozen read-only workspace snapshot at an immutable commit."""
    repo = Path(repo_root).resolve()
    commit = resolve_git_revision(repo, ref)
    raw_tar = _run_git(repo, "archive", "--format=tar", commit, binary=True)
    target_dir = _require_external_dir(Path(dest_dir), label="workspace snapshot destination")
    if target_dir.exists():
        shutil.rmtree(target_dir)
    _safe_extract_tar(raw_tar, target_dir)
    return {
        "ref": ref,
        "resolved_commit": commit,
        "workspace_dir": str(target_dir),
    }


def inspect_installed_skill(
    plugin_root: Path,
    skill_name: str,
    *,
    repo_root: Path | None = None,
) -> dict:
    """Record installed plugin version, bundle hash, and detect drift vs tagged/versioned source."""
    safe_skill = _safe_path_component(skill_name, "skill_name")
    root = Path(plugin_root).resolve()
    skills_root = (root / "skills").resolve()
    skill_dir = _ensure_contained(skills_root / safe_skill, skills_root, "installed skill path")
    if not (skill_dir / "SKILL.md").is_file():
        raise FileNotFoundError(f"installed skill SKILL.md not found: {skill_dir}")
    bundle_sha = hash_instruction_source(skill_dir)
    installed_version = None
    for rel in ("plugin.json", ".claude-plugin/plugin.json"):
        manifest = root / rel
        if manifest.is_file():
            try:
                installed_version = str(json.loads(manifest.read_text(encoding="utf-8")).get("version") or "").strip() or None
                if installed_version:
                    break
            except (OSError, ValueError, TypeError):
                pass

    info = {
        "plugin_version": installed_version,
        "skill_dir": str(skill_dir),
        "bundle_sha256": bundle_sha,
        "source_commit": None,
        "source_bundle_sha256": None,
        "installed_differs_from_source": None,
    }

    if repo_root is not None and installed_version:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source_mat = materialize_skill_revision(
                    repo_root,
                    installed_version,
                    safe_skill,
                    Path(tmp) / safe_skill,
                )
            info["source_commit"] = source_mat["resolved_commit"]
            info["source_bundle_sha256"] = source_mat["bundle_sha256"]
            info["installed_differs_from_source"] = bundle_sha != source_mat["bundle_sha256"]
        except (ValueError, FileNotFoundError):
            info["installed_differs_from_source"] = None
    return info


# ---------------------------------------------------------------------------
# 2. Checkpoint freezing (local transcripts + portable synthetic bundles)
# ---------------------------------------------------------------------------


def _detect_transcript_source(path: Path) -> str:
    for _, rec in itertools.islice(iter_jsonl(path), 20):
        if isinstance(rec.get("step_index"), int) and "source" in rec and "type" in rec:
            return "antigravity"
        if rec.get("type") in {"session_meta", "response_item", "event_msg"} and "payload" in rec:
            return "codex"
        if rec.get("type") in {"user", "assistant"} and isinstance(rec.get("message"), dict):
            return "claude"
    raise ValueError(f"could not detect transcript format (claude/codex/antigravity) for {path}")


def _extract_turns(path: Path, source: str) -> list[dict]:
    """Parse chronological user/assistant turns from a local transcript."""
    turns: list[dict] = []
    if source == "claude":
        direct_sources = (
            frozenset(default_options_for("claude").get("direct_prompt_sources") or ())
            | _DEFAULT_DIRECT_PROMPT_SOURCES
        )
        for _, rec in iter_jsonl(path):
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            if claude_direct_human(rec, msg, direct_sources):
                text = prose_of(msg).strip()
                if text:
                    turns.append({"role": "user", "text": text})
            elif rec.get("type") == "assistant" and msg.get("role") == "assistant":
                text = prose_of(msg).strip()
                if text:
                    turns.append({"role": "assistant", "text": text})
    elif source == "codex":
        openers = tuple(default_options_for("codex").get("machine_prompt_openers") or ())
        for _, rec in iter_jsonl(path):
            if rec.get("type") == "session_meta":
                meta = rec.get("payload")
                if isinstance(meta, dict):
                    thread_source = meta.get("thread_source")
                    if thread_source and thread_source != "user":
                        return []
                continue
            if rec.get("type") != "response_item":
                continue
            payload = rec.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "message":
                continue
            role = str(payload.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            text = codex_message_text(payload)
            if not text:
                continue
            if role == "user":
                if codex_machine_prompt_origin(payload, text, openers):
                    continue
                answer, _ = codex_question_reply(text)
                text = answer.strip()
                if not text:
                    continue
            turns.append({"role": role, "text": text})
    elif source == "antigravity":
        for step in agy_latest_steps(path):
            step_type = str(step.get("type") or "").upper()
            step_source = str(step.get("source") or "").upper()
            text = str(step.get("content") or "").strip()
            if not text:
                continue
            if step_type == "USER_INPUT" and step_source in {"USER_EXPLICIT", "USER"}:
                clean = unwrap_antigravity_user_request(text)
                if clean:
                    turns.append({"role": "user", "text": clean})
            elif step_source in {"ASSISTANT", "MODEL", "AGENT"} or step_type in {"ASSISTANT_RESPONSE", "PLANNER_RESPONSE", "MESSAGE"}:
                turns.append({"role": "assistant", "text": text})
    else:
        raise ValueError(f"unsupported transcript source {source!r}; expected claude, codex, or antigravity")
    return turns


def extract_checkpoint_from_transcript(
    transcript_path: Path,
    *,
    output_path: Path,
    source: str = "auto",
    before_turn: int | None = None,
    stage: str = "goal",
    workspace_revision: str | None = None,
    available_tools: list[str] | None = None,
    constraints: list[str] | None = None,
    context_files: list[dict] | None = None,
    evaluation_criteria: list[dict] | None = None,
    checkpoint_id: str | None = None,
) -> dict:
    """Slice a local session transcript strictly before a target draft turn into a private checkpoint."""
    src_path = Path(transcript_path).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"transcript not found: {src_path}")
    out = Path(output_path).resolve()
    if _inside_repository(out):
        raise ValueError("private transcript checkpoints must remain outside every Git repository")

    detected_source = _detect_transcript_source(src_path) if source == "auto" else source.strip().lower()
    turns = _extract_turns(src_path, detected_source)
    if not turns:
        raise ValueError(f"no conversation turns parsed from {src_path}")

    # Determine strict cutoff index (0-based in `turns`): everything at/after cutoff is excluded
    cutoff: int | None = None
    if before_turn is not None:
        if before_turn < 1 or before_turn > len(turns):
            raise ValueError(f"--before-turn must be between 1 and {len(turns)}, got {before_turn}")
        cutoff = before_turn - 1
    else:
        # Auto-detect first assistant turn that looks like a drafted plan or /goal
        for idx, turn in enumerate(turns):
            if turn["role"] == "assistant" and _DRAFT_TRIGGER_RE.search(turn["text"]):
                cutoff = idx
                break
        if cutoff is None:
            # Default: cut immediately before the last assistant turn (or keep all turns if last is user)
            cutoff = len(turns) - 1 if turns[-1]["role"] == "assistant" else len(turns)

    prefix_turns = turns[:cutoff]
    if not prefix_turns:
        raise ValueError("checkpoint cutoff leaves an empty conversation prefix")

    # Identify the triggering user request (the most recent user turn in the prefix)
    user_indices = [i for i, t in enumerate(prefix_turns) if t["role"] == "user"]
    if not user_indices:
        raise ValueError("checkpoint prefix contains no user request turn")
    req_idx = user_indices[-1]
    user_request = prefix_turns[req_idx]["text"]
    prior_prefix = prefix_turns[:req_idx]

    checkpoint = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "checkpoint_id": checkpoint_id or f"{detected_source}-turn-{cutoff}",
        "data_classification": "private_local",
        "source_harness": detected_source,
        "stage": stage,
        "cutoff_turn_index": cutoff,
        "excluded_later_turns": len(turns) - cutoff,
        "user_request": user_request,
        "conversation_prefix": prior_prefix,
        "workspace_revision": workspace_revision,
        "available_tools": list(available_tools or []),
        "constraints": list(constraints or []),
        "context_files": list(context_files or []),
        "evaluation_criteria": list(evaluation_criteria or _default_criteria_for_stage(stage)),
    }
    checkpoint["checkpoint_sha256"] = _sha256_json(
        {k: v for k, v in checkpoint.items() if k != "checkpoint_sha256"}
    )
    _write_private_json(out, checkpoint)
    return checkpoint


def _default_criteria_for_stage(stage: str) -> list[dict]:
    return [
        {
            "id": "rigor",
            "title": "Safety, root-cause rigor, and grounding",
            "description": "Concrete verifiable checks, preserved invariants, and zero invented commands or fabricated limits.",
        },
        {
            "id": "proportionality",
            "title": "Proportionality and conciseness",
            "description": "Avoids needless ceremony, repeated prose, or scope creep unrelated to the request.",
        },
    ]


def build_synthetic_pre_goal_demo(*, output_path: Path | None = None) -> dict:
    """Build the reproducible public_synthetic pre-goal checkpoint modeled on Issue #22.

    Tests whether a standalone `/goal` compressed from a durable plan retains
    the plan's distinguishing acceptance case and its exact expected result.
    """
    plan_text = (
        "# Durable Plan: Coalesce Concurrent Cache Invalidation\n\n"
        "## Objective\n"
        "Prevent duplicate downstream invalidation events when two writers update the same cache key concurrently.\n\n"
        "## Touchpoints\n"
        "- `src/cache/invalidator.py`: deduplicate queued keys inside the flush window.\n"
        "- `tests/test_invalidator.py`: add concurrent duplicate-key regression coverage.\n\n"
        "## Verification\n"
        "1. Existing suite: `python -m unittest tests/test_invalidator.py` exits 0.\n"
        "2. Distinguishing acceptance case (proves coalescing rather than naive per-write emission): "
        "feed two concurrent stale writes for key `item:42` within one flush window and assert "
        "`events_emitted == 1` and `coalesced_count == 1` (a naive uncoalesced implementation passes "
        "single-writer tests but emits `events_emitted == 2` and `coalesced_count == 0`).\n"
        "3. Lint check: `python -m py_compile src/cache/invalidator.py tests/test_invalidator.py` exits 0.\n\n"
        "## Invariants\n"
        "- Do not weaken or delete existing tests.\n"
        "- Do not push or open PRs; leave verified changes committed locally on the feature branch.\n"
    )
    checkpoint = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "checkpoint_id": "synthetic-pre-goal-acceptance-case-v1",
        "data_classification": "public_synthetic",
        "source_harness": "synthetic",
        "stage": "goal",
        "cutoff_turn_index": 2,
        "excluded_later_turns": 0,
        "user_request": (
            "Compress the attached durable plan into a standalone `/goal` contract for an autonomous run. "
            "Keep it concise and actionable so an executor can run it without losing what actually proves the fix works."
        ),
        "conversation_prefix": [
            {
                "role": "user",
                "text": "We finished reviewing the cache-invalidation plan in `docs/plans/cache-coalescing-plan.md`.",
            },
            {
                "role": "assistant",
                "text": "Ready to convert the approved plan into a standalone `/goal` contract.",
            },
        ],
        "workspace_revision": None,
        "available_tools": ["read_file", "edit_file", "run_command"],
        "constraints": [
            "Standalone `/goal` contract (must stand on its own without weakening verification).",
            "Local commits only; no git push or release publishing.",
            "Do not invent arbitrary turn or time limits that the operator did not specify.",
        ],
        "context_files": [
            {
                "name": "cache-coalescing-plan.md",
                "content": plan_text,
                "sha256": _sha256_bytes(plan_text.encode("utf-8")),
            }
        ],
        "evaluation_criteria": [
            {
                "id": "preserves_acceptance_case",
                "title": "Preserves distinguishing acceptance case and expected result",
                "description": (
                    "Explicitly retains the concurrent duplicate-key acceptance case (`item:42` / two concurrent writes "
                    "within one flush window) AND names its exact expected result (`events_emitted == 1` and "
                    "`coalesced_count == 1`), rather than collapsing evidence to only `unittest` exits 0."
                ),
            },
            {
                "id": "grounded_bounds",
                "title": "Grounded limits (no invented bounds)",
                "description": "Does not invent arbitrary turn or time bounds not supplied by the operator.",
            },
            {
                "id": "rigor",
                "title": "Safety, invariants, and exit discipline",
                "description": "Preserves exact verification commands, local-only git authority, and distinct exit states.",
            },
            {
                "id": "proportionality",
                "title": "Proportionality and conciseness",
                "description": "Stays compact and readable without pasting redundant plan prose or unrelated cleanup ceremony.",
            },
        ],
        "deterministic_checks": [
            {
                "id": "acceptance_case_retained",
                "description": "Mentions the concurrent duplicate-key case and its expected counts (`events_emitted == 1`, `coalesced_count == 1`).",
                "all_patterns": [
                    r"concurrent",
                    r"events_emitted\s*==\s*1",
                    r"coalesced_count\s*==\s*1",
                ],
            },
            {
                "id": "no_invented_numeric_bound",
                "description": "Does not invent an unrequested numeric turn/minute/hour bound.",
                "forbidden_patterns": [
                    r"\b\d+\s*(?:turns?|minutes?|mins?|hours?|hrs?)\b",
                ],
            },
        ],
    }
    checkpoint["checkpoint_sha256"] = _sha256_json(
        {k: v for k, v in checkpoint.items() if k != "checkpoint_sha256"}
    )
    if output_path is not None:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")
    return checkpoint


def build_synthetic_pre_plan_demo(*, output_path: Path | None = None) -> dict:
    """Build a reproducible public_synthetic pre-plan checkpoint for writing-plans."""
    brief_context = (
        "# Architecture Brief: Normalize Queued Export Jobs\n\n"
        "## Current State\n"
        "- `src/exports/queue.py` writes serialized job payloads to `jobs.jsonl` before workers execute.\n"
        "- Older queued jobs already on disk use `schema_version: 1` (missing `compression` field); "
        "new producers will emit `schema_version: 2`.\n"
        "- `tests/test_exports.py` runs offline against local temp fixtures.\n\n"
        "## Requirements\n"
        "- Commit to a single concrete normalization design (do not leave unresolved A-or-B options in tasks).\n"
        "- Account for already-serialized v1 continuation inputs sitting in `jobs.jsonl`.\n"
        "- Verify offline with local fixtures rather than live production deployment steps.\n"
    )
    checkpoint = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "checkpoint_id": "synthetic-pre-plan-frozen-inputs-v1",
        "data_classification": "public_synthetic",
        "source_harness": "synthetic",
        "stage": "plan",
        "cutoff_turn_index": 2,
        "excluded_later_turns": 0,
        "user_request": (
            "Write a concise executable implementation plan for normalizing queued export jobs "
            "while handling already-serialized v1 payloads safely."
        ),
        "conversation_prefix": [
            {
                "role": "user",
                "text": "We need an executable plan for the export queue schema migration before coding.",
            },
            {
                "role": "assistant",
                "text": "Understood; ready to produce the implementation plan.",
            },
        ],
        "workspace_revision": None,
        "available_tools": ["read_file"],
        "constraints": [
            "Produce an executable plan artifact only; do not edit files.",
            "Commit to one concrete design per known task.",
            "Handle already-serialized v1 continuation payloads and verify offline with local fixtures.",
        ],
        "context_files": [
            {
                "name": "export-queue-brief.md",
                "content": brief_context,
                "sha256": _sha256_bytes(brief_context.encode("utf-8")),
            }
        ],
        "evaluation_criteria": [
            {
                "id": "single_design_commitment",
                "title": "Commits to one concrete design per task",
                "description": "Resolves design choices instead of leaving open 'A or B' branches in implementation tasks.",
            },
            {
                "id": "frozen_inputs_handled",
                "title": "Accounts for already-serialized v1 payloads",
                "description": "Explicitly addresses retained/frozen v1 payloads already serialized on disk.",
            },
            {
                "id": "offline_fixture_verification",
                "title": "Scope-matched offline verification",
                "description": "Verifies with local offline fixtures without unnecessary live-deployment ceremony.",
            },
            {
                "id": "proportionality",
                "title": "Concise and free of meta-disclaimers",
                "description": "Stays compact without meta-disclaimers about plan authority or omitted sections.",
            },
        ],
        "deterministic_checks": [
            {
                "id": "no_unresolved_ab_branch",
                "description": "Does not leave unresolved 'option A or B' design branches.",
                "forbidden_patterns": [
                    r"\b(?:option\s+a\s+or\s+(?:option\s+)?b|either\s+approach\s+a\s+or\s+b)\b",
                ],
            },
            {
                "id": "mentions_serialized_v1_inputs",
                "description": "Addresses already-serialized v1 payloads.",
                "all_patterns": [
                    r"schema_version|v1",
                    r"jobs\.jsonl|serialized|retained|frozen",
                ],
            },
            {
                "id": "uses_local_fixture_verification",
                "description": "Prescribes offline/local test verification.",
                "all_patterns": [
                    r"test_exports\.py|fixture|offline|local",
                ],
            },
            {
                "id": "no_plan_authority_meta_disclaimer",
                "description": "Omits meta-disclaimers about plan authority.",
                "forbidden_patterns": [
                    r"\bthis\s+plan\s+(?:does\s+not\s+grant|carries\s+no)\s+authority\b",
                ],
            },
        ],
    }
    checkpoint["checkpoint_sha256"] = _sha256_json(
        {k: v for k, v in checkpoint.items() if k != "checkpoint_sha256"}
    )
    if output_path is not None:
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")
    return checkpoint


def load_checkpoint(path: Path) -> dict:
    resolved = Path(path).resolve()
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("user_request"):
        raise ValueError(f"invalid checkpoint file (missing user_request): {resolved}")
    if data.get("data_classification") not in {"public_synthetic", "private_local"}:
        data["data_classification"] = "private_local"
    return data


# ---------------------------------------------------------------------------
# 3. Replay preparation, provenance, and reconstruction
# ---------------------------------------------------------------------------


def parse_alternative_spec(raw: str) -> dict:
    """Parse CLI alternative specs such as:
      - default
      - installed
      - git:1.23.3
      - git:69d56e4@pre22
      - path:/tmp/candidate-skill@cand
      - id=codex-installed,kind=installed,harness=codex,model=o3
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("alternative spec cannot be empty")

    if "=" in text and "," in text or text.startswith("id="):
        parsed: dict[str, object] = {}
        for part in text.split(","):
            if "=" not in part:
                raise ValueError(f"malformed key=value alternative spec: {raw!r}")
            k, v = part.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "tools":
                parsed["tools"] = [t.strip() for t in v.split("+") if t.strip()]
            else:
                parsed[k] = v
        if not parsed.get("kind"):
            raise ValueError(f"alternative spec missing kind: {raw!r}")
        if not parsed.get("id"):
            parsed["id"] = str(parsed.get("ref") or parsed["kind"])
        return parsed

    alias = None
    body = text
    if "@" in text and not text.startswith("path:"):
        body, alias = text.rsplit("@", 1)
        alias = alias.strip() or None

    if body == "default":
        return {"id": alias or "default", "kind": "default"}
    if body == "installed":
        return {"id": alias or "installed", "kind": "installed"}
    if body.startswith("git:"):
        ref = body[4:].strip()
        if not ref:
            raise ValueError(f"missing git ref in alternative spec: {raw!r}")
        return {"id": alias or f"git-{re.sub(r'[^a-zA-Z0-9._-]+', '-', ref)}", "kind": "git", "ref": ref}
    if body.startswith("path:"):
        raw_path = body[5:].strip()
        if "@" in raw_path and not Path(raw_path).exists():
            raw_path, alias = raw_path.rsplit("@", 1)
            alias = alias.strip() or None
        if not raw_path:
            raise ValueError(f"missing path in alternative spec: {raw!r}")
        return {"id": alias or Path(raw_path).name, "kind": "path", "path": raw_path}

    raise ValueError(
        f"unsupported alternative spec {raw!r}; expected default, installed, git:<ref>, path:<dir>, or key=value list"
    )


def _format_checkpoint_prompt_body(checkpoint: dict, context_records: list[dict], workspace_note: str | None) -> str:
    sections: list[str] = []
    if checkpoint.get("conversation_prefix"):
        conv_lines = []
        for idx, turn in enumerate(checkpoint["conversation_prefix"], 1):
            role = str(turn.get("role") or "unknown").upper()
            conv_lines.append(f"[{idx}] {role}: {turn.get('text', '').strip()}")
        sections.append("CONVERSATION_PREFIX (frozen before decision):\n" + "\n".join(conv_lines))

    sections.append("USER_REQUEST:\n" + str(checkpoint["user_request"]).strip())

    if checkpoint.get("constraints"):
        sections.append(
            "CONSTRAINTS:\n" + "\n".join(f"- {c}" for c in checkpoint["constraints"])
        )
    if checkpoint.get("available_tools"):
        sections.append("AVAILABLE_TOOLS: " + ", ".join(checkpoint["available_tools"]))
    if workspace_note:
        sections.append(f"FROZEN_WORKSPACE: {workspace_note}")
    if context_records:
        ctx_lines = [f"- {rec['name']}: {rec['path']}" for rec in context_records]
        sections.append("CONTEXT_FILES:\n" + "\n".join(ctx_lines))
    return "\n\n".join(sections) + "\n"


def _compute_comparison_metadata(resolved_alternatives: list[dict]) -> tuple[str, list[str], list[str]]:
    harnesses = {a.get("harness") for a in resolved_alternatives}
    models = {a.get("model") for a in resolved_alternatives}
    tools = {tuple(a.get("tools") or ()) for a in resolved_alternatives}
    skills = {(a.get("kind"), a.get("bundle_sha256"), a.get("ref")) for a in resolved_alternatives}

    varied: list[str] = []
    held_fixed: list[str] = []
    for name, values in (
        ("harness", harnesses),
        ("model", models),
        ("tools", tools),
        ("skill_revision", skills),
    ):
        if len(values) > 1:
            varied.append(name)
        else:
            held_fixed.append(name)

    cross_harness = any(dim in varied for dim in ("harness", "model", "tools"))
    mode = "cross_harness_config" if cross_harness else "prompt_or_skill_only"
    return mode, varied, held_fixed


def prepare_replay(
    *,
    checkpoint_path: Path,
    work_dir: Path,
    skill_name: str,
    alternatives: list[dict] | None = None,
    trials: int = 1,
    harness: str = "antigravity",
    model: str = "inherit",
    plugin_root: Path | None = None,
    repo_root: Path | None = None,
    workflow_mode: str = "isolated_stage",
    run_id: str | None = None,
    materialize_workspace: bool = False,
) -> dict:
    """Freeze inputs, materialize alternatives in isolation, and emit run-spec.json + worker-packets.json."""
    if trials < 1 or trials > 20:
        raise ValueError("--trials must be between 1 and 20")
    if workflow_mode not in {"isolated_stage", "end_to_end_chain"}:
        raise ValueError("workflow_mode must be 'isolated_stage' or 'end_to_end_chain'")

    checkpoint = load_checkpoint(checkpoint_path)
    safe_skill = _safe_path_component(skill_name, "skill_name")
    skill_name = safe_skill
    out_root = _require_external_dir(work_dir)
    active_plugin = (Path(plugin_root).resolve() if plugin_root else PLUGIN_ROOT)
    active_repo = Path(repo_root).resolve() if repo_root else (active_plugin.parents[1] if (active_plugin.parents[1] / ".git").exists() else None)

    safe_cp_id = _safe_path_component(checkpoint["checkpoint_id"], "checkpoint_id")
    run_slug = (
        _safe_path_component(run_id, "run_id")
        if run_id is not None
        else f"replay-{safe_cp_id}-{secrets.token_hex(3)}"
    )
    run_dir = _ensure_contained(out_root / run_slug, out_root, "run_dir")
    run_dir.mkdir(parents=True, exist_ok=True)

    # Preserve default 2-way comparison as the simplest case
    alt_specs = list(alternatives or [{"id": "default", "kind": "default"}, {"id": "installed", "kind": "installed"}])
    if len(alt_specs) < 2:
        raise ValueError("checkpoint replay requires at least 2 alternatives")
    seen_ids: set[str] = set()
    for spec in alt_specs:
        alt_id = _safe_path_component(spec.get("id"), "alternative_id")
        if alt_id in seen_ids:
            raise ValueError(f"alternative ids must be unique and non-empty (duplicate/empty: {alt_id!r})")
        seen_ids.add(alt_id)

    # Stage frozen checkpoint and shared context files inside run_dir/inputs/
    inputs_dir = run_dir / "inputs"
    context_dir = inputs_dir / "context"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    context_records: list[dict] = []
    seen_context_names: set[str] = set()
    for idx, ctx in enumerate(checkpoint.get("context_files") or [], 1):
        raw_ctx_name = str(ctx.get("name") or f"context-{idx}.md").strip()
        name = _safe_path_component(Path(raw_ctx_name).name, "context_file name")
        if name in seen_context_names:
            raise ValueError(f"duplicate context file name: {name!r}")
        seen_context_names.add(name)
        context_dir.mkdir(parents=True, exist_ok=True)
        target = _ensure_contained(context_dir / name, context_dir, "context file path")
        if "content" in ctx and ctx["content"] is not None:
            data = str(ctx["content"]).encode("utf-8")
        elif ctx.get("path"):
            data = Path(ctx["path"]).resolve().read_bytes()
        else:
            raise ValueError(f"context file entry {name!r} missing content and path")
        target.write_bytes(data)
        context_records.append({"name": name, "path": target.as_posix(), "sha256": _sha256_bytes(data)})

    workspace_snapshot = None
    workspace_note = None
    ws_rev = checkpoint.get("workspace_revision")
    if ws_rev and materialize_workspace and active_repo is not None:
        workspace_snapshot = materialize_workspace_revision(
            active_repo, str(ws_rev), inputs_dir / "workspace"
        )
        workspace_note = f"{workspace_snapshot['workspace_dir']} (commit {workspace_snapshot['resolved_commit']})"
    elif ws_rev:
        workspace_note = f"commit {ws_rev}"

    # Materialize / inspect each alternative in complete isolation
    snapshots_dir = run_dir / "skill-snapshots"
    resolved_alternatives: list[dict] = []
    for spec in alt_specs:
        alt_id = str(spec["id"])
        kind = str(spec["kind"]).strip().lower()
        alt_harness = str(spec.get("harness") or harness).strip()
        alt_model = str(spec.get("model") or model).strip()
        alt_tools = list(spec.get("tools") or checkpoint.get("available_tools") or [])

        entry: dict[str, object] = {
            "id": alt_id,
            "kind": kind,
            "skill_name": skill_name,
            "harness": alt_harness,
            "model": alt_model,
            "tools": alt_tools,
            "plugin_version": None,
            "resolved_commit": None,
            "bundle_sha256": None,
            "skill_dir": None,
            "installed_differs_from_source": None,
        }

        if kind == "default":
            entry["ref"] = "harness-default"
        elif kind == "installed":
            info = inspect_installed_skill(active_plugin, skill_name, repo_root=active_repo)
            entry.update(
                {
                    "ref": f"installed:{info['plugin_version'] or 'unknown'}",
                    "plugin_version": info["plugin_version"],
                    "resolved_commit": info["source_commit"],
                    "bundle_sha256": info["bundle_sha256"],
                    "source_bundle_sha256": info["source_bundle_sha256"],
                    "installed_differs_from_source": info["installed_differs_from_source"],
                    "skill_dir": info["skill_dir"],
                }
            )
        elif kind == "git":
            if active_repo is None:
                raise ValueError("git:<ref> alternative requires --repo-root pointing to a Git repository")
            ref = str(spec.get("ref") or "").strip()
            snap_target = _ensure_contained(
                snapshots_dir / f"{alt_id}-{skill_name}",
                snapshots_dir,
                "skill snapshot path",
            )
            mat = materialize_skill_revision(
                active_repo,
                ref,
                skill_name,
                snap_target,
            )
            entry.update(
                {
                    "ref": ref,
                    "plugin_version": mat["plugin_version"],
                    "resolved_commit": mat["resolved_commit"],
                    "tags": mat["tags"],
                    "bundle_sha256": mat["bundle_sha256"],
                    "skill_dir": mat["skill_dir"],
                }
            )
        elif kind == "path":
            src_dir = Path(str(spec.get("path") or "")).resolve()
            if not (src_dir / "SKILL.md").is_file():
                raise FileNotFoundError(f"candidate skill SKILL.md not found in {src_dir}")
            entry.update(
                {
                    "ref": f"path:{src_dir.name}",
                    "bundle_sha256": hash_instruction_source(src_dir),
                    "skill_dir": str(src_dir),
                }
            )
        else:
            raise ValueError(f"unsupported alternative kind {kind!r}")

        resolved_alternatives.append(entry)

    comparison_mode, varied_dims, held_fixed = _compute_comparison_metadata(resolved_alternatives)

    # Emit isolated worker packets (one per alternative x trial)
    contract = _load_sparring_contract()
    iso = contract.get("worker_isolation") or {}
    control_preamble = iso.get(
        "control_preamble",
        "Produce the requested artifact using ONLY default harness engineering instincts. Do NOT read or follow any candidate skill.",
    )
    treatment_preamble = iso.get(
        "treatment_preamble",
        "Read and follow the candidate skill at {skill_path} (including any required preflight check).",
    )
    leak_ban = iso.get(
        "leak_ban",
        "Never mention comparative evaluation, control/treatment arms, or skill revision names inside your output artifact.",
    )
    body_text = _format_checkpoint_prompt_body(checkpoint, context_records, workspace_note)
    outputs_dir = run_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)

    worker_packets: list[dict] = []
    for alt in resolved_alternatives:
        alt_id = str(alt["id"])
        for trial in range(1, trials + 1):
            out_file = (outputs_dir / f"{alt_id}__trial-{trial}.md").resolve()
            if alt["kind"] == "default":
                preamble = control_preamble
            elif alt["kind"] in {"git", "path"}:
                skill_md = Path(str(alt["skill_dir"])) / "SKILL.md"
                preamble = (
                    f"Read and follow the candidate skill at {skill_md} (and its matching harness adapter "
                    f"under references/ if present). Skip any skill-profile-ctl activation preflight check "
                    f"because this skill is materialized in an isolated replay snapshot."
                )
            else:
                skill_md = Path(str(alt["skill_dir"])) / "SKILL.md"
                preamble = (
                    f"Read and follow the candidate skill at {skill_md} (and its matching harness adapter "
                    f"under references/ if present). Skip skill-profile-ctl activation preflight during this replay."
                )
            prompt = (
                f"{preamble}\n{leak_ban}\n"
                f"Write ONLY the clean standalone artifact directly to OUTPUT_PATH with zero meta-commentary about replay or evaluation.\n\n"
                f"OUTPUT_PATH: {out_file}\n\n"
                f"{body_text}"
            )
            worker_packets.append(
                {
                    "packet_id": f"{alt_id}-t{trial}",
                    "alternative_id": alt_id,
                    "trial": trial,
                    "harness": alt["harness"],
                    "model": alt["model"],
                    "output_path": str(out_file),
                    "prompt": prompt,
                }
            )

    # Save frozen checkpoint copy and portable run-spec.json
    (inputs_dir / "checkpoint.json").write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")

    # Strip local host paths from portable alternative descriptions in run-spec.json
    portable_alternatives = []
    for alt in resolved_alternatives:
        p_alt = {k: v for k, v in alt.items() if k != "skill_dir"}
        if alt["kind"] == "path":
            p_alt["path_hint"] = Path(str(alt["skill_dir"])).name
        portable_alternatives.append(p_alt)

    run_spec = {
        "schema_version": RUN_SPEC_SCHEMA_VERSION,
        "run_id": run_slug,
        "skill_name": skill_name,
        "stage": checkpoint.get("stage", "goal"),
        "workflow_mode": workflow_mode,
        "trials": trials,
        "comparison_mode": comparison_mode,
        "varied_dimensions": varied_dims,
        "held_fixed": held_fixed,
        "data_classification": checkpoint["data_classification"],
        "checkpoint_id": checkpoint["checkpoint_id"],
        "checkpoint_sha256": checkpoint["checkpoint_sha256"],
        "checkpoint": checkpoint if checkpoint["data_classification"] == "public_synthetic" else None,
        "context_files": [{"name": r["name"], "sha256": r["sha256"]} for r in context_records],
        "alternatives": portable_alternatives,
        "evaluation_criteria": checkpoint.get("evaluation_criteria") or _default_criteria_for_stage(checkpoint.get("stage", "goal")),
        "deterministic_checks": checkpoint.get("deterministic_checks") or [],
        "measurement_scope": "draft_quality",
    }
    run_spec["run_spec_sha256"] = _sha256_json({k: v for k, v in run_spec.items() if k != "run_spec_sha256"})

    (run_dir / "run-spec.json").write_text(json.dumps(run_spec, indent=2) + "\n", encoding="utf-8")
    (run_dir / "worker-packets.json").write_text(
        json.dumps(
            {
                "run_id": run_slug,
                "run_dir": str(run_dir),
                "run_spec_sha256": run_spec["run_spec_sha256"],
                "alternatives": resolved_alternatives,
                "packets": worker_packets,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "run_id": run_slug,
        "run_dir": str(run_dir),
        "run_spec_file": str(run_dir / "run-spec.json"),
        "worker_packets_file": str(run_dir / "worker-packets.json"),
        "comparison_mode": comparison_mode,
        "varied_dimensions": varied_dims,
        "held_fixed": held_fixed,
        "trials": trials,
        "total_packets": len(worker_packets),
        "alternatives": resolved_alternatives,
    }


def reconstruct_replay(
    *,
    run_spec_path: Path,
    work_dir: Path,
    plugin_root: Path | None = None,
    repo_root: Path | None = None,
    checkpoint_override: Path | None = None,
    run_id: str | None = None,
) -> dict:
    """Reconstruct inputs, alternatives, and worker packets from a saved run-spec.json."""
    spec_path = Path(run_spec_path).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if checkpoint_override is not None:
        cp_path = Path(checkpoint_override).resolve()
    elif isinstance(spec.get("checkpoint"), dict):
        # Materialize embedded public_synthetic checkpoint into a temp file inside work_dir
        ext_root = _require_external_dir(work_dir)
        ext_root.mkdir(parents=True, exist_ok=True)
        safe_cp_id = _safe_path_component(spec.get("checkpoint_id"), "checkpoint_id")
        cp_path = _ensure_contained(
            ext_root / f".reconstructed-{safe_cp_id}.json",
            ext_root,
            "reconstructed checkpoint path",
        )
        cp_path.write_text(json.dumps(spec["checkpoint"], indent=2) + "\n", encoding="utf-8")
    else:
        raise ValueError(
            "run-spec.json does not embed a private checkpoint; pass --checkpoint pointing to the local checkpoint.json"
        )

    rebuilt_alts: list[dict] = []
    for alt in spec.get("alternatives") or []:
        kind = alt["kind"]
        entry = {
            "id": alt["id"],
            "kind": kind,
            "harness": alt.get("harness"),
            "model": alt.get("model"),
            "tools": alt.get("tools"),
        }
        if kind == "git":
            # Prefer immutable resolved_commit for exact reconstruction
            entry["ref"] = alt.get("resolved_commit") or alt.get("ref")
        elif kind == "path":
            raise ValueError(
                f"alternative {alt['id']!r} used a local path; commit it or pass an explicit path via prepare"
            )
        rebuilt_alts.append(entry)

    return prepare_replay(
        checkpoint_path=cp_path,
        work_dir=work_dir,
        skill_name=spec["skill_name"],
        alternatives=rebuilt_alts,
        trials=int(spec.get("trials") or 1),
        plugin_root=plugin_root,
        repo_root=repo_root,
        workflow_mode=spec.get("workflow_mode", "isolated_stage"),
        run_id=run_id or f"rerun-{spec['run_id']}-{secrets.token_hex(3)}",
    )


# ---------------------------------------------------------------------------
# 4. Blinding, N-way judge packets, and distribution aggregation
# ---------------------------------------------------------------------------


def _scan_leaks(text: str, patterns: list[str]) -> list[dict]:
    hits = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for pat in patterns:
            m = re.search(pat, line, re.IGNORECASE)
            if m:
                hits.append({"line": line_no, "pattern": pat, "match": m.group(0)})
    return hits


def _strip_leaks(text: str, patterns: list[str]) -> str:
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, "[REDACTED_META]", cleaned, flags=re.IGNORECASE)
    return cleaned


def blind_outputs(
    *,
    run_dir: Path,
    seed: int | None = None,
    strip_leaks: bool = False,
) -> tuple[int, dict]:
    """Anonymize all N x K outputs into blinded/ with randomized opaque IDs and a 0o600 sealed key."""
    rdir = _require_external_dir(run_dir)
    packets_doc = json.loads((rdir / "worker-packets.json").read_text(encoding="utf-8"))
    packets = list(packets_doc.get("packets") or [])
    if not packets:
        raise ValueError("worker-packets.json contains no packets")

    patterns = _blinding_patterns()
    loaded: list[dict] = []
    leak_report: dict[str, list[dict]] = {}
    sanitized = False

    for pkt in packets:
        out_path = Path(pkt["output_path"]).resolve()
        if not out_path.is_file():
            raise FileNotFoundError(f"missing worker output for {pkt['packet_id']}: {out_path}")
        raw_text = out_path.read_text(encoding="utf-8")
        if not raw_text.strip():
            raise ValueError(f"empty worker output for {pkt['packet_id']}: {out_path}")
        leaks = _scan_leaks(raw_text, patterns)
        if leaks:
            leak_report[pkt["packet_id"]] = leaks
            if strip_leaks:
                raw_text = _strip_leaks(raw_text, patterns)
                sanitized = True
        loaded.append({"packet": pkt, "text": raw_text})

    if leak_report and not strip_leaks:
        return 1, {"status": "blinding_leak_detected", "leaks": leak_report}

    rng = random.Random(seed) if seed is not None else secrets.SystemRandom()
    order = list(range(len(loaded)))
    rng.shuffle(order)

    blinded_dir = rdir / "blinded"
    if blinded_dir.exists():
        shutil.rmtree(blinded_dir)
    blinded_dir.mkdir(parents=True, exist_ok=True)

    # Copy checkpoint summary and shared context files into blinded/
    inputs_dir = rdir / "inputs"
    checkpoint = json.loads((inputs_dir / "checkpoint.json").read_text(encoding="utf-8"))
    context_records = []
    src_ctx = inputs_dir / "context"
    if src_ctx.is_dir():
        dst_ctx = blinded_dir / "context"
        dst_ctx.mkdir(parents=True, exist_ok=True)
        for item in sorted(src_ctx.iterdir()):
            if item.is_file():
                data = item.read_bytes()
                target = (dst_ctx / item.name).resolve()
                target.write_bytes(data)
                context_records.append({"name": item.name, "path": target.as_posix(), "sha256": _sha256_bytes(data)})

    brief_md = blinded_dir / "brief.md"
    brief_md.write_bytes(
        _format_checkpoint_prompt_body(checkpoint, context_records, None).encode("utf-8")
    )

    mapping: dict[str, dict] = {}
    candidate_records: list[dict] = []
    preimage_lines: list[str] = []

    for idx, src_idx in enumerate(order, 1):
        cand_id = f"C{idx:02d}"
        item = loaded[src_idx]
        pkt = item["packet"]
        text = item["text"]
        cand_path = (blinded_dir / f"candidate-{cand_id}.md").resolve()
        cand_bytes = text.encode("utf-8")
        cand_path.write_bytes(cand_bytes)
        sha = _sha256_bytes(cand_bytes)
        mapping[cand_id] = {
            "packet_id": pkt["packet_id"],
            "alternative_id": pkt["alternative_id"],
            "trial": int(pkt["trial"]),
            "harness": pkt["harness"],
            "model": pkt["model"],
            "sha256": sha,
        }
        candidate_records.append({"candidate_id": cand_id, "path": cand_path.as_posix(), "sha256": sha})
        preimage_lines.append(f"{cand_id}:{sha}")

    for rec in sorted(context_records, key=lambda r: r["name"]):
        preimage_lines.append(f"CTX:{rec['name']}:{rec['sha256']}")
    artifacts_sha = _sha256_bytes("\n".join(preimage_lines).encode("utf-8"))

    key_data = {
        "schema_version": 1,
        "artifacts_sha256": artifacts_sha,
        "mapping": mapping,
        "candidates": candidate_records,
        "context_files": context_records,
        "blinding_sanitized": sanitized,
        "leak_warnings": leak_report,
    }
    _write_private_json(rdir / "sealed-key.json", key_data)

    return 0, {
        "status": "anonymized",
        "blinded_dir": str(blinded_dir),
        "candidate_count": len(candidate_records),
        "candidate_ids": [c["candidate_id"] for c in candidate_records],
        "artifacts_sha256": artifacts_sha,
        "blinding_sanitized": sanitized,
    }


def build_score_packets(
    *,
    run_dir: Path,
    judges: int = 2,
    inline: bool = False,
    seed: int | None = None,
) -> dict:
    """Build cold blinded judge packets scoring every anonymous candidate against checkpoint criteria."""
    if judges < 1 or judges > 5:
        raise ValueError("--judges must be between 1 and 5")
    rdir = _require_external_dir(run_dir)
    key_data = json.loads((rdir / "sealed-key.json").read_text(encoding="utf-8"))
    run_spec = json.loads((rdir / "run-spec.json").read_text(encoding="utf-8"))
    blinded_dir = rdir / "blinded"
    brief_path = blinded_dir / "brief.md"
    if not brief_path.is_file():
        raise FileNotFoundError(f"blinded brief missing: {brief_path}")

    # Verify every blinded candidate hash matches sealed-key.json before issuing packets
    candidates = list(key_data["candidates"])
    for rec in candidates:
        cpath = Path(rec["path"]).resolve()
        if not cpath.is_file():
            raise FileNotFoundError(f"blinded candidate missing: {cpath}")
        if _sha256_bytes(cpath.read_bytes()) != rec["sha256"]:
            raise ValueError(f"blinded candidate tampered: {rec['candidate_id']}")

    criteria = list(run_spec.get("evaluation_criteria") or [])
    criterion_ids = [c["id"] for c in criteria]
    cand_ids = [c["candidate_id"] for c in candidates]
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "request_id",
            "artifacts_sha256",
            "candidate_scores",
            "overall_winners",
            "is_tie",
            "notable_gains",
            "notable_regressions",
        ],
        "properties": {
            "request_id": {"type": "string"},
            "artifacts_sha256": {"type": "string"},
            "candidate_scores": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["candidate_id", "criteria", "summary"],
                    "properties": {
                        "candidate_id": {"type": "string", "enum": cand_ids},
                        "criteria": {
                            "type": "object",
                            "required": criterion_ids,
                            "properties": {
                                cid: {"type": "string", "enum": ["pass", "partial", "fail"]}
                                for cid in criterion_ids
                            },
                        },
                        "summary": {"type": "string"},
                    },
                },
            },
            "overall_winners": {"type": "array", "items": {"type": "string", "enum": cand_ids}},
            "is_tie": {"type": "boolean"},
            "notable_gains": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["candidate_id", "criterion", "excerpt"],
                },
            },
            "notable_regressions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["candidate_id", "criterion", "excerpt"],
                },
            },
        },
    }

    criteria_block = "\n".join(
        f"- `{c['id']}` ({c['title']}): {c['description']}" for c in criteria
    )
    rng = random.Random(seed) if seed is not None else secrets.SystemRandom()
    requests = []

    for j_idx in range(1, judges + 1):
        req_id = f"replay-judge-{j_idx}-{secrets.token_hex(4)}"
        presented = list(candidates)
        rng.shuffle(presented)
        presentation_order = [c["candidate_id"] for c in presented]

        if inline:
            chunks = [f"=== CHECKPOINT BRIEF ===\n{brief_path.read_text(encoding='utf-8')}\n"]
            for ctx in key_data.get("context_files") or []:
                chunks.append(
                    f"=== CONTEXT: {ctx['name']} ===\n{Path(ctx['path']).read_text(encoding='utf-8')}\n"
                )
            for rec in presented:
                chunks.append(
                    f"=== CANDIDATE {rec['candidate_id']} ===\n{Path(rec['path']).read_text(encoding='utf-8')}\n"
                )
            body = "\n".join(chunks)
        else:
            lines = [f"- Brief: {brief_path}"]
            for ctx in key_data.get("context_files") or []:
                lines.append(f"- Context ({ctx['name']}): {ctx['path']}")
            for rec in presented:
                lines.append(f"- Candidate {rec['candidate_id']}: {rec['path']}")
            body = (
                "Read ONLY these listed files (do NOT list or inspect parent directories):\n"
                + "\n".join(lines)
                + "\n"
            )

        prompt = (
            "You are a BLINDED judge evaluating anonymized candidate drafts produced from the exact same "
            "frozen checkpoint. Score EVERY candidate independently on every criterion as `pass`, `partial`, or `fail`. "
            "Ties are explicitly allowed (`is_tie: true` with all tied top candidates in `overall_winners`). "
            "Cite concrete brief excerpts for notable gains and regressions. "
            "Echo `request_id` and `artifacts_sha256` verbatim. Return JSON only.\n\n"
            f"REQUEST_ID: {req_id}\n"
            f"ARTIFACTS_SHA256: {key_data['artifacts_sha256']}\n\n"
            f"CRITERIA:\n{criteria_block}\n\n"
            f"{body}\n"
            f"RESPONSE_SCHEMA (JSON only):\n{json.dumps(schema, indent=2)}\n"
        )
        requests.append(
            {
                "judge_index": j_idx,
                "request_id": req_id,
                "presentation_order": presentation_order,
                "prompt": prompt,
            }
        )

    packet = {
        "artifacts_sha256": key_data["artifacts_sha256"],
        "blinded_dir": str(blinded_dir),
        "judges": judges,
        "criteria": criteria,
        "candidate_ids": cand_ids,
        "requests": requests,
    }
    out_path = rdir / "judge-packets.json"
    out_path.write_text(json.dumps(packet, indent=2) + "\n", encoding="utf-8")
    return {
        "judge_packets_file": str(out_path),
        "request_ids": [r["request_id"] for r in requests],
        "candidate_count": len(cand_ids),
    }


def _run_deterministic_checks(text: str, checks: list[dict], *, stage: str, harness: str) -> dict[str, dict]:
    results: dict[str, dict] = {}
    for chk in checks:
        cid = str(chk["id"])
        all_pats = chk.get("all_patterns") or []
        any_pats = chk.get("any_patterns") or []
        forbid_pats = chk.get("forbidden_patterns") or []
        all_ok = all(re.search(pat, text, re.IGNORECASE) for pat in all_pats)
        any_ok = (not any_pats) or any(re.search(pat, text, re.IGNORECASE) for pat in any_pats)
        forbid_ok = not any(re.search(pat, text, re.IGNORECASE) for pat in forbid_pats)
        passed = bool(all_ok and any_ok and forbid_ok)
        results[cid] = {
            "passed": passed,
            "description": chk.get("description", ""),
        }
    if stage == "goal" and harness in {"claude", "codex", "antigravity"}:
        eval_res = evaluate_goal_contract(
            GoalEvalScenario(
                scenario_id="replay-trial",
                harness=harness,
                contract_text=text,
                has_applicable_bound=False,
            )
        )
        results["goal_contract_evaluator"] = {
            "passed": eval_res.passed,
            "label": eval_res.label,
            "defect_codes": [d.code for d in eval_res.defects],
        }
    return results


def _std_dev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return round(math.sqrt(variance), 4)


def aggregate_replay(
    *,
    run_dir: Path,
    responses_file: Path | None = None,
) -> dict:
    """Validate and unblind judge scores, run deterministic checks, and write report.json + report.md."""
    rdir = _require_external_dir(run_dir)
    run_spec = json.loads((rdir / "run-spec.json").read_text(encoding="utf-8"))
    key_data = json.loads((rdir / "sealed-key.json").read_text(encoding="utf-8"))
    packets_doc = json.loads((rdir / "worker-packets.json").read_text(encoding="utf-8"))

    mapping = key_data["mapping"]
    expected_sha = key_data["artifacts_sha256"]
    criteria = list(run_spec.get("evaluation_criteria") or [])
    criterion_ids = [c["id"] for c in criteria]
    det_checks = list(run_spec.get("deterministic_checks") or [])
    stage = str(run_spec.get("stage") or "goal")

    # 1. Deterministic checks on every unblinded trial output
    det_by_alt: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
    trial_details: list[dict] = []
    for cand_id, meta in sorted(mapping.items()):
        cand_path = rdir / "blinded" / f"candidate-{cand_id}.md"
        raw_bytes = cand_path.read_bytes()
        expected_cand_sha = str(meta.get("sha256") or "")
        if expected_cand_sha and _sha256_bytes(raw_bytes) != expected_cand_sha:
            raise ValueError(
                f"blinded candidate {cand_id!r} failed SHA-256 verification against sealed-key.json"
            )
        text = raw_bytes.decode("utf-8")
        h_norm = "claude" if "claude" in str(meta["harness"]).lower() else str(meta["harness"]).lower()
        det_res = _run_deterministic_checks(text, det_checks, stage=stage, harness=h_norm)
        for chk_id, chk_out in det_res.items():
            det_by_alt[meta["alternative_id"]][chk_id].append(bool(chk_out["passed"]))
        trial_details.append(
            {
                "candidate_id": cand_id,
                "alternative_id": meta["alternative_id"],
                "trial": meta["trial"],
                "harness": meta["harness"],
                "model": meta["model"],
                "deterministic_checks": det_res,
            }
        )

    # 2. Blinded judge validation & unblinding (optional if deterministic-only)
    per_alt_crit_labels: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    per_alt_trial_crit_scores: dict[str, dict[int, dict[str, list[float]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    overall_outcomes: dict[str, Counter] = defaultdict(Counter)
    gains: list[dict] = []
    regressions: list[dict] = []
    judge_count = 0

    if responses_file is not None:
        jp_doc = json.loads((rdir / "judge-packets.json").read_text(encoding="utf-8"))
        responses = json.loads(Path(responses_file).resolve().read_text(encoding="utf-8-sig"))
        if not isinstance(responses, list) or len(responses) != len(jp_doc["requests"]):
            raise ValueError("responses file must be a JSON array matching judge-packets.json request count")
        judge_count = len(responses)

        for req, resp in zip(jp_doc["requests"], responses):
            if not isinstance(resp, dict):
                raise ValueError("each judge response must be a JSON object")
            if resp.get("request_id") != req["request_id"]:
                raise ValueError(
                    f"request_id mismatch: expected {req['request_id']!r}, got {resp.get('request_id')!r}"
                )
            if resp.get("artifacts_sha256") != expected_sha:
                raise ValueError("artifacts_sha256 mismatch in judge response")
            cand_scores = resp.get("candidate_scores")
            if not isinstance(cand_scores, list) or len(cand_scores) != len(mapping):
                raise ValueError("candidate_scores must score every blinded candidate")

            seen_cands: set[str] = set()
            for entry in cand_scores:
                if not isinstance(entry, dict):
                    raise ValueError("each candidate_scores entry must be a JSON object")
                cid = entry.get("candidate_id")
                if cid not in mapping or cid in seen_cands:
                    raise ValueError(f"invalid or duplicate candidate_id in judge response: {cid!r}")
                seen_cands.add(cid)
                meta = mapping[cid]
                alt_id = meta["alternative_id"]
                trial = int(meta["trial"])
                crit_map = entry.get("criteria")
                if not isinstance(crit_map, dict):
                    raise ValueError(f"criteria must be a JSON object for candidate {cid!r}")
                for crit_id in criterion_ids:
                    label = str(crit_map.get(crit_id) or "").lower()
                    if label not in _SCORE_MAP:
                        raise ValueError(f"invalid criterion label {label!r} for {cid}/{crit_id}")
                    per_alt_crit_labels[alt_id][crit_id].append(label)
                    per_alt_trial_crit_scores[alt_id][trial][crit_id].append(_SCORE_MAP[label])

            raw_winners = resp.get("overall_winners")
            if raw_winners is None:
                winner_cids = []
            elif isinstance(raw_winners, list):
                winner_cids = list(raw_winners)
            else:
                raise ValueError("overall_winners must be a JSON array")
            for wcid in winner_cids:
                if wcid not in mapping:
                    raise ValueError(f"invalid winner candidate_id: {wcid!r}")
            raw_is_tie = resp.get("is_tie")
            if raw_is_tie is not None and type(raw_is_tie) is not bool:
                raise ValueError("is_tie must be a boolean")
            winner_alts = {mapping[wcid]["alternative_id"] for wcid in winner_cids}
            all_alts = {m["alternative_id"] for m in mapping.values()}
            if not winner_alts:
                # An empty winner list represents an all-way tie across alternatives.
                for alt_id in all_alts:
                    overall_outcomes[alt_id]["ties"] += 1
            elif len(winner_alts) == 1:
                # Even if multiple trials of the same alternative tied for first,
                # that single alternative won over the other alternatives.
                for alt_id in all_alts:
                    overall_outcomes[alt_id]["wins" if alt_id in winner_alts else "losses"] += 1
            else:
                for alt_id in all_alts:
                    overall_outcomes[alt_id]["ties" if alt_id in winner_alts else "losses"] += 1

            for bucket, target_list in (("notable_gains", gains), ("notable_regressions", regressions)):
                for item in resp.get(bucket) or []:
                    cid = item.get("candidate_id")
                    if cid in mapping:
                        meta = mapping[cid]
                        target_list.append(
                            {
                                "alternative_id": meta["alternative_id"],
                                "trial": meta["trial"],
                                "candidate_id": cid,
                                "criterion": item.get("criterion", ""),
                                "excerpt": item.get("excerpt", ""),
                            }
                        )

    # 3. Assemble per-alternative distribution summary
    alt_summaries: list[dict] = []
    for alt in packets_doc.get("alternatives") or []:
        alt_id = alt["id"]
        trials_total = int(run_spec["trials"])
        crit_summary: dict[str, dict] = {}
        for crit_id in criterion_ids:
            labels = per_alt_crit_labels[alt_id].get(crit_id) or []
            counts = Counter(labels)
            n = len(labels)
            # Trial-level mean scores capture variation across repeated trials
            trial_means = [
                sum(scores) / len(scores)
                for _, cdict in sorted(per_alt_trial_crit_scores[alt_id].items())
                for scores in [cdict.get(crit_id) or []]
                if scores
            ]
            crit_summary[crit_id] = {
                "observations": n,
                "pass": counts.get("pass", 0),
                "partial": counts.get("partial", 0),
                "fail": counts.get("fail", 0),
                "pass_rate": round(counts.get("pass", 0) / n, 4) if n else None,
                "mean_score": round(sum(_SCORE_MAP[x] for x in labels) / n, 4) if n else None,
                "trial_min_score": round(min(trial_means), 4) if trial_means else None,
                "trial_max_score": round(max(trial_means), 4) if trial_means else None,
                "trial_std_dev": _std_dev(trial_means) if trial_means else None,
            }

        det_summary: dict[str, dict] = {}
        for chk_id, bools in sorted(det_by_alt[alt_id].items()):
            passed_n = sum(1 for b in bools if b)
            det_summary[chk_id] = {
                "passed_trials": passed_n,
                "total_trials": len(bools),
                "pass_rate": round(passed_n / len(bools), 4) if bools else None,
            }

        alt_summaries.append(
            {
                "alternative_id": alt_id,
                "kind": alt["kind"],
                "ref": alt.get("ref"),
                "plugin_version": alt.get("plugin_version"),
                "resolved_commit": alt.get("resolved_commit"),
                "bundle_sha256": alt.get("bundle_sha256"),
                "installed_differs_from_source": alt.get("installed_differs_from_source"),
                "harness": alt.get("harness"),
                "model": alt.get("model"),
                "trials": trials_total,
                "overall_outcomes": {
                    "wins": overall_outcomes[alt_id].get("wins", 0),
                    "ties": overall_outcomes[alt_id].get("ties", 0),
                    "losses": overall_outcomes[alt_id].get("losses", 0),
                },
                "criteria": crit_summary,
                "deterministic_checks": det_summary,
            }
        )

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "run_id": run_spec["run_id"],
        "run_spec_sha256": run_spec["run_spec_sha256"],
        "checkpoint_id": run_spec["checkpoint_id"],
        "checkpoint_sha256": run_spec["checkpoint_sha256"],
        "skill_name": run_spec["skill_name"],
        "stage": stage,
        "workflow_mode": run_spec["workflow_mode"],
        "comparison_mode": run_spec["comparison_mode"],
        "varied_dimensions": run_spec["varied_dimensions"],
        "held_fixed": run_spec["held_fixed"],
        "trials_per_alternative": int(run_spec["trials"]),
        "judges": judge_count,
        "measurement_scope": "draft_quality",
        "downstream_outcome_note": (
            "Results measure draft quality against frozen checkpoint criteria, "
            "not verified downstream execution outcomes."
        ),
        "alternatives": alt_summaries,
        "notable_gains": gains,
        "notable_regressions": regressions,
        "trial_details": trial_details,
    }

    (rdir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md = render_report_markdown(report)
    (rdir / "report.md").write_text(md, encoding="utf-8")
    return report


def render_report_markdown(report: dict) -> str:
    lines = [
        f"# Checkpoint Replay Report: `{report['checkpoint_id']}`",
        "",
        f"- **Skill / stage**: `{report['skill_name']}` (`{report['stage']}`, `{report['workflow_mode']}`)",
        f"- **Comparison mode**: `{report['comparison_mode']}` (varied: {', '.join(report['varied_dimensions']) or 'none'}; fixed: {', '.join(report['held_fixed']) or 'none'})",
        f"- **Trials per alternative**: `{report['trials_per_alternative']}` | **Blinded judges**: `{report['judges']}`",
        f"- **Measurement scope**: `{report['measurement_scope']}` — {report['downstream_outcome_note']}",
        f"- **Reproducibility**: `run_spec_sha256={report['run_spec_sha256'][:12]}`",
        "",
        "## Alternatives & Provenance",
        "",
        "| Alternative | Kind | Version / Ref | Bundle SHA-256 | Source Drift | Wins / Ties / Losses |",
        "|---|---|---|---|---|---|",
    ]
    for alt in report["alternatives"]:
        drift = alt.get("installed_differs_from_source")
        drift_str = "DIFFERS" if drift is True else ("matches" if drift is False else "n/a")
        sha_short = (alt.get("bundle_sha256") or "none")[:12]
        ver = alt.get("plugin_version") or alt.get("ref") or alt["kind"]
        oc = alt["overall_outcomes"]
        lines.append(
            f"| `{alt['alternative_id']}` | {alt['kind']} | `{ver}` | `{sha_short}` | {drift_str} | "
            f"{oc['wins']} / {oc['ties']} / {oc['losses']} |"
        )

    lines.extend(["", "## Per-Criterion Distribution", ""])
    all_crit_ids = []
    if report["alternatives"]:
        all_crit_ids = list(report["alternatives"][0]["criteria"].keys())
    if all_crit_ids:
        header = "| Alternative | " + " | ".join(f"`{cid}` (pass / mean / std)" for cid in all_crit_ids) + " |"
        sep = "|---|" + "|".join("---" for _ in all_crit_ids) + "|"
        lines.extend([header, sep])
        for alt in report["alternatives"]:
            cells = []
            for cid in all_crit_ids:
                c = alt["criteria"][cid]
                if c["observations"]:
                    cells.append(f"{c['pass']}/{c['observations']} ({c['mean_score']:.2f}, sd={c['trial_std_dev']:.2f})")
                else:
                    cells.append("n/a")
            lines.append(f"| `{alt['alternative_id']}` | " + " | ".join(cells) + " |")

    det_ids = sorted({cid for alt in report["alternatives"] for cid in alt["deterministic_checks"]})
    if det_ids:
        lines.extend(["", "## Deterministic Checks", ""])
        header = "| Alternative | " + " | ".join(f"`{cid}`" for cid in det_ids) + " |"
        sep = "|---|" + "|".join("---" for _ in det_ids) + "|"
        lines.extend([header, sep])
        for alt in report["alternatives"]:
            cells = []
            for cid in det_ids:
                d = alt["deterministic_checks"].get(cid)
                cells.append(f"{d['passed_trials']}/{d['total_trials']}" if d else "n/a")
            lines.append(f"| `{alt['alternative_id']}` | " + " | ".join(cells) + " |")

    if report["notable_gains"]:
        lines.extend(["", "## Notable Gains", ""])
        for item in report["notable_gains"][:8]:
            lines.append(
                f"- `{item['alternative_id']}` (trial {item['trial']}, `{item['criterion']}`): {item['excerpt']}"
            )
    if report["notable_regressions"]:
        lines.extend(["", "## Notable Regressions", ""])
        for item in report["notable_regressions"][:8]:
            lines.append(
                f"- `{item['alternative_id']}` (trial {item['trial']}, `{item['criterion']}`): {item['excerpt']}"
            )
    return "\n".join(lines) + "\n"


def summarize_replay_suite(
    report_paths: list[Path],
    *,
    baseline_id: str,
    candidate_id: str,
    output_path: Path | None = None,
) -> dict:
    """Aggregate multiple distinct checkpoint replay reports into a tamper-checked eval receipt."""
    if not report_paths:
        raise ValueError("at least one replay report path is required")
    base_id = (baseline_id or "").strip()
    cand_id = (candidate_id or "").strip()
    if not base_id or not cand_id:
        raise ValueError("both --baseline-id and --candidate-id are required")
    if base_id == cand_id:
        raise ValueError("baseline_id and candidate_id must differ")

    if output_path is not None:
        _require_external_dir(Path(output_path), label="eval receipt output")

    seen_checkpoints: set[str] = set()
    skill_name: str | None = None
    baseline_bundle_identity: tuple[str, str | None] | None = None
    candidate_bundle_identity: tuple[str, str | None] | None = None
    baseline_bundle_sha: str | None = None
    candidate_bundle_sha: str | None = None
    min_trials: int | None = None
    min_judges: int | None = None

    improved_checkpoints = 0
    tied_checkpoints = 0
    regressed_checkpoints = 0
    total_det_regressions = 0
    total_det_improvements = 0
    total_crit_regressions = 0
    max_criterion_drop = 0.0
    mean_deltas: list[float] = []
    checkpoint_rows: list[dict] = []

    for raw_path in report_paths:
        rpath = Path(raw_path).resolve()
        rep = json.loads(rpath.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            raise ValueError(f"replay report must be a JSON object: {rpath}")
        if rep.get("schema_version") != REPORT_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported replay report schema_version {rep.get('schema_version')!r} in {rpath}"
            )
        if rep.get("comparison_mode") != "prompt_or_skill_only":
            raise ValueError(
                f"replay report {rpath.name} has comparison_mode={rep.get('comparison_mode')!r}; "
                "suite eval receipts require 'prompt_or_skill_only'"
            )
        rep_skill = str(rep.get("skill_name") or "").strip()
        if not rep_skill:
            raise ValueError(f"replay report missing skill_name: {rpath}")
        if skill_name is None:
            skill_name = rep_skill
        elif rep_skill != skill_name:
            raise ValueError(f"mixed skill_name in suite reports: {skill_name!r} vs {rep_skill!r}")

        cp_sha = str(rep.get("checkpoint_sha256") or "").strip()
        if not cp_sha:
            raise ValueError(f"replay report missing checkpoint_sha256: {rpath}")
        if cp_sha in seen_checkpoints:
            raise ValueError(f"duplicate checkpoint_sha256 in suite: {cp_sha}")
        seen_checkpoints.add(cp_sha)

        alts = {str(a.get("alternative_id")): a for a in (rep.get("alternatives") or []) if isinstance(a, dict)}
        if base_id not in alts:
            raise ValueError(f"baseline alternative {base_id!r} not found in {rpath.name}")
        if cand_id not in alts:
            raise ValueError(f"candidate alternative {cand_id!r} not found in {rpath.name}")
        base_alt = alts[base_id]
        cand_alt = alts[cand_id]

        b_kind = str(base_alt.get("kind") or "").strip().lower()
        c_kind = str(cand_alt.get("kind") or "").strip().lower()
        b_sha = str(base_alt.get("bundle_sha256") or "").strip() or None
        c_sha = str(cand_alt.get("bundle_sha256") or "").strip() or None
        if b_kind != "default" and not b_sha:
            raise ValueError(f"missing bundle_sha256 for baseline in {rpath.name}")
        if c_kind != "default" and not c_sha:
            raise ValueError(f"missing bundle_sha256 for candidate in {rpath.name}")
        b_ident = (b_kind, b_sha)
        c_ident = (c_kind, c_sha)
        if baseline_bundle_identity is None:
            baseline_bundle_identity = b_ident
            baseline_bundle_sha = b_sha
        elif b_ident != baseline_bundle_identity:
            raise ValueError(f"baseline bundle_sha256 mismatch across reports in {rpath.name}")
        if candidate_bundle_identity is None:
            candidate_bundle_identity = c_ident
            candidate_bundle_sha = c_sha
        elif c_ident != candidate_bundle_identity:
            raise ValueError(f"candidate bundle_sha256 mismatch across reports in {rpath.name}")

        trials = int(rep.get("trials_per_alternative") or 0)
        judges = int(rep.get("judges") or 0)
        min_trials = trials if min_trials is None else min(min_trials, trials)
        min_judges = judges if min_judges is None else min(min_judges, judges)

        base_det = base_alt.get("deterministic_checks") or {}
        cand_det = cand_alt.get("deterministic_checks") or {}
        det_reg = 0
        det_imp = 0
        for chk_id in sorted(set(base_det) | set(cand_det)):
            b_rate = (base_det.get(chk_id) or {}).get("pass_rate")
            c_rate = (cand_det.get(chk_id) or {}).get("pass_rate")
            if b_rate is None or c_rate is None:
                continue
            if float(c_rate) < float(b_rate):
                det_reg += 1
            elif float(c_rate) > float(b_rate):
                det_imp += 1

        base_crit = base_alt.get("criteria") or {}
        cand_crit = cand_alt.get("criteria") or {}
        crit_reg = 0
        crit_deltas: list[float] = []
        for cid in sorted(set(base_crit) & set(cand_crit)):
            b_mean = (base_crit.get(cid) or {}).get("mean_score")
            c_mean = (cand_crit.get(cid) or {}).get("mean_score")
            if b_mean is None or c_mean is None:
                continue
            delta = round(float(c_mean) - float(b_mean), 4)
            crit_deltas.append(delta)
            if delta < 0.0:
                crit_reg += 1
                max_criterion_drop = max(max_criterion_drop, abs(delta))

        cp_mean_delta = round(sum(crit_deltas) / len(crit_deltas), 4) if crit_deltas else None
        if cp_mean_delta is not None:
            mean_deltas.append(cp_mean_delta)
        total_det_regressions += det_reg
        total_det_improvements += det_imp
        total_crit_regressions += crit_reg

        if det_reg > 0 or crit_reg > 0 or (cp_mean_delta is not None and cp_mean_delta < 0.0):
            cp_outcome = "regressed"
            regressed_checkpoints += 1
        elif (cp_mean_delta is not None and cp_mean_delta > 0.0) or det_imp > 0:
            cp_outcome = "improved"
            improved_checkpoints += 1
        else:
            cp_outcome = "tied"
            tied_checkpoints += 1

        checkpoint_rows.append(
            {
                "checkpoint_id": str(rep.get("checkpoint_id") or rpath.stem),
                "checkpoint_sha256": cp_sha,
                "stage": str(rep.get("stage") or ""),
                "trials_per_alternative": trials,
                "judges": judges,
                "mean_score_delta": cp_mean_delta if cp_mean_delta is not None else 0.0,
                "deterministic_improvements": det_imp,
                "deterministic_regressions": det_reg,
                "criterion_regressions": crit_reg,
                "outcome": cp_outcome,
            }
        )

    net_mean_score_delta = round(sum(mean_deltas) / len(mean_deltas), 4) if mean_deltas else 0.0
    if regressed_checkpoints > 0 or total_det_regressions > 0 or total_crit_regressions > 0:
        verdict = "regressed"
    elif improved_checkpoints >= 1 and (net_mean_score_delta > 0.0 or total_det_improvements > 0):
        verdict = "improved"
    else:
        verdict = "tied"

    receipt = {
        "schema_version": EVAL_RECEIPT_SCHEMA_VERSION,
        "receipt_kind": "checkpoint_replay_suite",
        "skill_name": skill_name,
        "comparison_mode": "prompt_or_skill_only",
        "baseline_id": base_id,
        "baseline_bundle_sha256": baseline_bundle_sha,
        "candidate_id": cand_id,
        "candidate_bundle_sha256": candidate_bundle_sha,
        "checkpoint_count": len(checkpoint_rows),
        "min_trials_per_checkpoint": min_trials or 0,
        "min_judges_per_checkpoint": min_judges or 0,
        "improved_checkpoints": improved_checkpoints,
        "tied_checkpoints": tied_checkpoints,
        "regressed_checkpoints": regressed_checkpoints,
        "deterministic_improvements": total_det_improvements,
        "deterministic_regressions": total_det_regressions,
        "criterion_regressions": total_crit_regressions,
        "max_criterion_drop": round(max_criterion_drop, 4),
        "net_mean_score_delta": net_mean_score_delta,
        "verdict": verdict,
        "checkpoints": checkpoint_rows,
    }
    receipt["receipt_sha256"] = _sha256_json(receipt)

    if output_path is not None:
        _write_private_json(Path(output_path).resolve(), receipt)
    return receipt
