"""Deterministic upstream skill-feedback handoff for sparring-skills.

Resolves the owning GitHub repository for any participating skill (including
sparring-skills itself), checks existing open PRs/issues to avoid duplicates,
enforces edit-gate and publication-privacy gates, keeps skill publication
approval separate from application-goal approval, and produces a terminal
summary naming the PR/issue link and who acts next.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

SKILL_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = Path(__file__).resolve().parent

for _path in (str(SCRIPTS_DIR), str(PLUGIN_ROOT / "bin"), str(PLUGIN_ROOT / "lib")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import local_guidance  # noqa: E402
from p_harness.source import SourceError, read_defaults  # noqa: E402

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SSH_GITHUB_RE = re.compile(
    r"^(?:ssh://)?git@github\.com[:/](?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
_MARKER_RE_TEMPLATE = r"<!--\s*{prefix}\s*([A-Za-z0-9_.:/-]+)\s*-->"
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "when",
        "only",
        "keep",
        "make",
        "fix",
        "feat",
        "chore",
        "docs",
        "test",
        "skill",
        "skills",
        "update",
        "change",
        "changes",
        "should",
        "about",
        "before",
        "after",
        "more",
        "less",
    }
)


def parse_github_repo(raw: str) -> str:
    """Normalize owner/repo, HTTPS GitHub URL, or SSH GitHub URL to 'owner/repo'."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("empty repository identifier")

    if _REPO_SLUG_RE.fullmatch(text):
        owner, repo = text.split("/", 1)
        if repo.endswith(".git"):
            repo = repo[:-4]
        if not owner or not repo:
            raise ValueError(f"malformed GitHub repository: {raw!r}")
        return f"{owner}/{repo}"

    ssh_match = _SSH_GITHUB_RE.fullmatch(text)
    if ssh_match:
        return f"{ssh_match.group('owner')}/{ssh_match.group('repo')}"

    parsed = urlsplit(text)
    if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() == "github.com":
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) == 2:
            owner, repo = parts
            if repo.endswith(".git"):
                repo = repo[:-4]
            if owner and repo:
                return f"{owner}/{repo}"

    raise ValueError(f"unsupported or malformed GitHub repository reference: {raw!r}")


def _sanitize_slug(raw: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "feedback"


def _infer_plugin_root(skill_dir: Path | None, plugin_root: Path | None) -> Path | None:
    if plugin_root is not None:
        return plugin_root.resolve()
    if skill_dir is not None:
        resolved = skill_dir.resolve()
        if resolved.parent.name == "skills":
            return resolved.parent.parent
    return PLUGIN_ROOT


def _git_remote_origin(directory: Path) -> tuple[str | None, str | None]:
    if not directory.is_dir():
        return None, None
    top = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    if top.returncode != 0:
        return None, None
    repo_root = top.stdout.strip() or None
    remote = subprocess.run(
        ["git", "-C", str(directory), "remote", "get-url", "origin"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    if remote.returncode != 0:
        return repo_root, None
    return repo_root, remote.stdout.strip() or None


def resolve_owning_repo(
    *,
    skill_dir: Path | None = None,
    plugin_root: Path | None = None,
    explicit_repo: str | None = None,
    base_branch: str | None = None,
) -> dict:
    """Identify the owning GitHub repo for a participating skill."""
    if explicit_repo:
        slug = parse_github_repo(explicit_repo)
        repo_root = None
        if skill_dir is not None:
            repo_root, _ = _git_remote_origin(skill_dir.resolve())
        return {
            "repo": slug,
            "url": f"https://github.com/{slug}",
            "source": "explicit",
            "default_branch": (base_branch or "main").strip() or "main",
            "local_repo_root": repo_root,
        }

    if skill_dir is not None:
        repo_root, origin_url = _git_remote_origin(skill_dir.resolve())
        if origin_url:
            try:
                slug = parse_github_repo(origin_url)
                return {
                    "repo": slug,
                    "url": f"https://github.com/{slug}",
                    "source": "git_origin",
                    "default_branch": (base_branch or "main").strip() or "main",
                    "local_repo_root": repo_root,
                }
            except ValueError:
                pass

    resolved_plugin = _infer_plugin_root(skill_dir, plugin_root)
    if resolved_plugin is not None:
        try:
            remote, ref = read_defaults(resolved_plugin)
            slug = parse_github_repo(remote)
            return {
                "repo": slug,
                "url": f"https://github.com/{slug}",
                "source": "update_source_profile",
                "default_branch": (base_branch or ref or "main").strip() or "main",
                "local_repo_root": None,
            }
        except (SourceError, ValueError):
            pass

    raise ValueError(
        "could not identify owning GitHub repository from --repo, skill git origin, or plugin update-source.json"
    )


def build_feedback_key(skill_name: str, title: str, explicit_key: str | None = None) -> str:
    skill_slug = _sanitize_slug(skill_name, max_len=32)
    if explicit_key and explicit_key.strip():
        raw = explicit_key.strip().lower()
        if ":" in raw:
            left, right = raw.split(":", 1)
            return f"{_sanitize_slug(left, max_len=32)}:{_sanitize_slug(right, max_len=48)}"
        return f"{skill_slug}:{_sanitize_slug(raw, max_len=48)}"
    return f"{skill_slug}:{_sanitize_slug(title, max_len=48)}"


def build_branch_name(branch_prefix: str, skill_name: str, title: str, explicit_branch: str | None = None) -> str:
    if explicit_branch and explicit_branch.strip():
        return explicit_branch.strip()
    prefix = _sanitize_slug(branch_prefix, max_len=24)
    skill_slug = _sanitize_slug(skill_name, max_len=24)
    topic_slug = _sanitize_slug(title, max_len=36)
    return f"{prefix}/{skill_slug}/{topic_slug}"


def marker_comment(prefix: str, feedback_key: str) -> str:
    return f"<!-- {prefix} {feedback_key} -->"


def _extract_marker_key(body: str, prefix: str) -> str | None:
    pattern = _MARKER_RE_TEMPLATE.format(prefix=re.escape(prefix))
    match = re.search(pattern, body or "", re.IGNORECASE)
    return match.group(1).strip().lower() if match else None


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS}


def _skill_aliases(skill_name: str) -> set[str]:
    low = (skill_name or "").strip().lower()
    if not low:
        return set()
    aliases = {low, low.replace("-", " "), low.replace("-", "_")}
    parts = [p for p in low.split("-") if p]
    if len(parts) == 2:
        aliases.add(f"{parts[1]}-{parts[0]}")
        aliases.add(f"{parts[1]} {parts[0]}")
        if parts[1].endswith("s") and len(parts[1]) > 3:
            singular = parts[1][:-1]
            aliases.add(f"{singular}-{parts[0]}")
            aliases.add(f"{singular} {parts[0]}")
    return aliases


def _mentions_skill(item: dict, skill_name: str) -> bool:
    haystack = " ".join(
        str(item.get(field) or "") for field in ("title", "body", "headRefName")
    ).lower()
    return any(alias in haystack for alias in _skill_aliases(skill_name))


_GENERIC_WORKFLOW_TOKENS = frozenset(
    {
        "plan",
        "plans",
        "planning",
        "goal",
        "goals",
        "check",
        "checks",
        "audit",
        "verify",
        "verification",
        "rule",
        "rules",
        "block",
        "blocks",
        "contract",
        "evidence",
        "scope",
        "bound",
        "bounds",
        "stage",
        "sparring",
        "draft",
        "prose",
        "tighten",
        "guidance",
        "prompt",
        "harness",
        "claude",
        "codex",
        "antigravity",
        "plugin",
        "polstools",
        "review",
        "edit",
        "gate",
        "regression",
        "artifact",
        "diff",
        "summary",
        "writing",
        "task",
        "tasks",
        "step",
        "steps",
        "file",
        "files",
        "command",
        "commands",
        "section",
        "sections",
        "issue",
        "feedback",
        "finding",
        "upstream",
        "local",
    }
)
_CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?:fix|feat|chore|docs|refactor|test)(?:\([^)]*\))?:\s*",
    re.IGNORECASE,
)


def _strip_title_prefix(title: str) -> str:
    return _CONVENTIONAL_PREFIX_RE.sub("", (title or "").strip()).strip()


def _salient_tokens(text: str, skill_name: str) -> set[str]:
    cleaned = _strip_title_prefix(text)
    skill_words = _tokens(" ".join(_skill_aliases(skill_name)))
    return _tokens(cleaned) - _GENERIC_WORKFLOW_TOKENS - skill_words


def _sha256_json(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def find_matching_item(
    items: list[dict],
    *,
    kind: str,
    marker_prefix: str,
    feedback_key: str,
    branch_name: str | None,
    skill_name: str,
    title: str,
    finding_summary: str,
) -> dict | None:
    """Find an existing open PR or issue covering the same skill feedback."""
    key_low = feedback_key.lower()
    ordered = sorted(items or [], key=lambda entry: int(entry.get("number") or 0))

    for item in ordered:
        marker = _extract_marker_key(str(item.get("body") or ""), marker_prefix)
        if marker and marker == key_low:
            return {
                "kind": kind,
                "number": item.get("number"),
                "title": item.get("title"),
                "url": item.get("url"),
                "headRefName": item.get("headRefName"),
                "match_reason": "feedback_key",
            }

    if kind == "pr" and branch_name:
        for item in ordered:
            if (item.get("headRefName") or "").strip() == branch_name:
                return {
                    "kind": kind,
                    "number": item.get("number"),
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "headRefName": item.get("headRefName"),
                    "match_reason": "head_branch",
                }

    target_title_norm = re.sub(r"\s+", " ", _strip_title_prefix(title).lower())
    target_salient = _salient_tokens(title, skill_name)

    scored_candidates: list[tuple[tuple[float, int, int], dict]] = []
    for item in ordered:
        if not _mentions_skill(item, skill_name):
            continue
        item_title = str(item.get("title") or "")
        item_title_norm = re.sub(r"\s+", " ", _strip_title_prefix(item_title).lower())
        if target_title_norm and item_title_norm == target_title_norm:
            return {
                "kind": kind,
                "number": item.get("number"),
                "title": item.get("title"),
                "url": item.get("url"),
                "headRefName": item.get("headRefName"),
                "match_reason": "exact_title",
            }
        item_salient = _salient_tokens(item_title, skill_name)
        if not target_salient or not item_salient:
            continue
        shared = target_salient & item_salient
        union = target_salient | item_salient
        jaccard = len(shared) / len(union)
        # Exact rational check for 2/3 avoids float boundary rejection (2/3 = 0.6667 < 0.67).
        passes = (len(shared) >= 3 and jaccard >= 0.5) or (
            len(shared) == 2 and len(shared) * 3 >= len(union) * 2
        )
        if passes:
            num = int(item.get("number") or 0)
            scored_candidates.append(
                (
                    (jaccard, len(shared), -num),
                    {
                        "kind": kind,
                        "number": item.get("number"),
                        "title": item.get("title"),
                        "url": item.get("url"),
                        "headRefName": item.get("headRefName"),
                        "match_reason": "title_salient_overlap",
                    },
                )
            )

    if scored_candidates:
        scored_candidates.sort(key=lambda pair: pair[0], reverse=True)
        return scored_candidates[0][1]

    return None


def scan_publishable_fields(fields: dict[str, str], contract: dict) -> list[dict]:
    """Scan outbound PR/issue fields for private or non-publishable data.

    Returns counts/locations only (never echoes matched secret values).
    """
    return local_guidance.scan_local_lesson_privacy(
        fields,
        extra_patterns=list((contract.get("edit_gate") or {}).get("forbidden_added_line_patterns") or []),
        extra_prefix="edit_gate_forbidden",
    )


class PublicationTransport:
    """Interface for querying and publishing PRs/issues in an owning repo."""

    def list_open_prs(self, repo: str) -> list[dict]:
        raise NotImplementedError

    def list_open_issues(self, repo: str) -> list[dict]:
        raise NotImplementedError

    def create_pr(self, repo: str, *, title: str, body: str, head: str, base: str) -> dict:
        raise NotImplementedError

    def create_issue(self, repo: str, *, title: str, body: str) -> dict:
        raise NotImplementedError


class GhCliTransport(PublicationTransport):
    """GitHub CLI (`gh`) transport for real upstream queries and publication."""

    def __init__(self, runner=subprocess.run, timeout: int = 30):
        self._runner = runner
        self._timeout = timeout

    def _run_gh(self, argv: list[str]) -> str:
        proc = self._runner(
            ["gh", *argv],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            timeout=self._timeout,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
            raise RuntimeError(f"gh {' '.join(argv[:3])} failed: {detail}")
        return proc.stdout

    def list_open_prs(self, repo: str) -> list[dict]:
        raw = self._run_gh(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                "number,title,url,headRefName,body",
            ]
        )
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []

    def list_open_issues(self, repo: str) -> list[dict]:
        raw = self._run_gh(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                "number,title,url,body",
            ]
        )
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []

    def create_pr(self, repo: str, *, title: str, body: str, head: str, base: str) -> dict:
        raw = self._run_gh(
            [
                "pr",
                "create",
                "--repo",
                repo,
                "--title",
                title,
                "--body",
                body,
                "--head",
                head,
                "--base",
                base,
            ]
        )
        url = raw.strip().splitlines()[-1].strip() if raw.strip() else ""
        number = _parse_trailing_number(url)
        return {"number": number, "title": title, "url": url, "headRefName": head}

    def create_issue(self, repo: str, *, title: str, body: str) -> dict:
        raw = self._run_gh(
            [
                "issue",
                "create",
                "--repo",
                repo,
                "--title",
                title,
                "--body",
                body,
            ]
        )
        url = raw.strip().splitlines()[-1].strip() if raw.strip() else ""
        number = _parse_trailing_number(url)
        return {"number": number, "title": title, "url": url}


def _parse_trailing_number(url: str) -> int | None:
    match = re.search(r"/(\d+)/?$", url or "")
    return int(match.group(1)) if match else None


def _parse_nonneg_int(data: dict, field: str, violations: list[str], *, default: int = 0) -> int:
    raw = data.get(field, default)
    if isinstance(raw, bool):
        violations.append(f"eval receipt field {field!r} must be a non-negative integer")
        return -1
    try:
        val = int(raw)
    except (TypeError, ValueError):
        violations.append(f"eval receipt field {field!r} must be a non-negative integer")
        return -1
    if val < 0:
        violations.append(f"eval receipt field {field!r} cannot be negative ({val})")
    return val


def _parse_float(data: dict, field: str, violations: list[str], *, default: float = 0.0) -> float:
    raw = data.get(field, default)
    if isinstance(raw, bool):
        violations.append(f"eval receipt field {field!r} must be numeric")
        return float("nan")
    try:
        return float(raw)
    except (TypeError, ValueError):
        violations.append(f"eval receipt field {field!r} must be numeric")
        return float("nan")


def _validate_eval_receipt(
    eval_receipt_path: Path | None,
    edit_gate_receipt: dict,
    skill_name: str,
    contract: dict,
) -> tuple[dict | None, list[str]]:
    """Validate a checkpoint_replay_suite eval receipt against contract thresholds."""
    gate = contract.get("eval_gate") or {}
    if eval_receipt_path is None:
        return None, [
            "prose skill PR requires a multi-checkpoint eval receipt (--eval-receipt from `retro-eval-replay summarize-suite`)"
        ]
    try:
        data = json.loads(Path(eval_receipt_path).resolve().read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None, ["eval receipt could not be read or parsed as JSON"]
    if not isinstance(data, dict):
        return None, ["eval receipt must be a JSON object"]

    violations: list[str] = []
    recorded_sha = str(data.get("receipt_sha256") or "").strip()
    if not recorded_sha:
        violations.append("eval receipt missing tamper-check receipt_sha256")
    else:
        computed_sha = _sha256_json({k: v for k, v in data.items() if k != "receipt_sha256"})
        if computed_sha != recorded_sha:
            violations.append("eval receipt receipt_sha256 failed tamper verification")

    if data.get("schema_version") != 1:
        violations.append(
            f"unsupported eval receipt schema_version {data.get('schema_version')!r}; expected 1"
        )
    if data.get("receipt_kind") != "checkpoint_replay_suite":
        violations.append(
            f"unsupported eval receipt_kind {data.get('receipt_kind')!r}; expected 'checkpoint_replay_suite'"
        )
    verdict = str(data.get("verdict") or "").strip()
    if verdict not in {"improved", "tied", "regressed"}:
        violations.append(
            f"unsupported eval receipt verdict {verdict!r}; expected 'improved', 'tied', or 'regressed'"
        )
    elif verdict == "regressed":
        violations.append("eval receipt verdict is 'regressed'")

    if str(data.get("skill_name") or "").strip() != skill_name:
        violations.append(
            f"eval receipt skill_name {data.get('skill_name')!r} does not match target skill {skill_name!r}"
        )
    if gate.get("require_prompt_or_skill_only", True) and data.get("comparison_mode") != "prompt_or_skill_only":
        violations.append(
            f"eval receipt comparison_mode {data.get('comparison_mode')!r} must be 'prompt_or_skill_only'"
        )

    if gate.get("require_bundle_sha_binding", True):
        before_sha = str(edit_gate_receipt.get("before_sha256") or "").strip()
        after_sha = str(edit_gate_receipt.get("after_sha256") or "").strip()
        base_sha = str(data.get("baseline_bundle_sha256") or "").strip()
        cand_sha = str(data.get("candidate_bundle_sha256") or "").strip()
        if not before_sha or not after_sha:
            violations.append("edit-gate receipt missing before_sha256/after_sha256 for bundle binding")
        else:
            if base_sha != before_sha:
                violations.append("eval receipt baseline_bundle_sha256 does not match edit-gate before_sha256")
            if cand_sha != after_sha:
                violations.append("eval receipt candidate_bundle_sha256 does not match edit-gate after_sha256")

    min_cp = int(gate.get("min_checkpoints", 3))
    min_trials = int(gate.get("min_trials_per_checkpoint", 2))
    min_judges = int(gate.get("min_judges_per_checkpoint", 2))
    cp_count = _parse_nonneg_int(data, "checkpoint_count", violations)
    trials = _parse_nonneg_int(data, "min_trials_per_checkpoint", violations)
    judges = _parse_nonneg_int(data, "min_judges_per_checkpoint", violations)
    if cp_count >= 0 and cp_count < min_cp:
        violations.append(f"eval receipt covers {cp_count} checkpoint(s); minimum required is {min_cp}")
    if trials >= 0 and trials < min_trials:
        violations.append(f"eval receipt has min_trials_per_checkpoint={trials}; minimum required is {min_trials}")
    if judges >= 0 and (judges < min_judges or judges == 0):
        violations.append(f"eval receipt has min_judges_per_checkpoint={judges}; minimum required is {min_judges}")

    det_reg = _parse_nonneg_int(data, "deterministic_regressions", violations)
    det_imp = _parse_nonneg_int(data, "deterministic_improvements", violations, default=0)
    crit_reg = _parse_nonneg_int(data, "criterion_regressions", violations)
    cp_reg = _parse_nonneg_int(data, "regressed_checkpoints", violations)
    improved_cp = _parse_nonneg_int(data, "improved_checkpoints", violations)
    net_delta = _parse_float(data, "net_mean_score_delta", violations)
    max_crit_drop = _parse_float(data, "max_criterion_drop", violations, default=0.0)
    if max_crit_drop < 0.0:
        violations.append(f"eval receipt field 'max_criterion_drop' cannot be negative ({max_crit_drop})")

    max_det_reg = int(gate.get("max_deterministic_regressions", 0))
    max_crit_reg_delta = float(gate.get("max_criterion_regression_delta", 0.0))
    if det_reg > max_det_reg:
        violations.append(f"eval receipt recorded {det_reg} deterministic regression(s)")
    if max_crit_drop > max_crit_reg_delta:
        violations.append(
            f"eval receipt max_criterion_drop ({max_crit_drop:.4f}) exceeds allowed threshold ({max_crit_reg_delta:.4f})"
        )
    if cp_reg > 0 or (crit_reg > 0 and max_crit_reg_delta <= 0.0):
        violations.append(
            f"eval receipt recorded regressions ({cp_reg} regressed checkpoint(s), {crit_reg} criterion regression(s))"
        )

    min_imp = int(gate.get("min_improved_checkpoints", 1))
    delta_bytes = int(edit_gate_receipt.get("delta_bytes") or 0)
    allow_compression_tie = bool(gate.get("allow_compression_tie", True))

    numeric_ok = (
        cp_count >= 0
        and trials >= 0
        and judges >= 0
        and det_reg >= 0
        and det_imp >= 0
        and crit_reg >= 0
        and cp_reg >= 0
        and improved_cp >= 0
        and net_delta == net_delta
        and max_crit_drop == max_crit_drop
        and max_crit_drop >= 0.0
    )
    if numeric_ok:
        is_improved = (
            verdict != "regressed"
            and improved_cp >= min_imp
            and (net_delta > 0.0 or det_imp > 0)
        )
        is_valid_compression_tie = (
            allow_compression_tie
            and verdict != "regressed"
            and delta_bytes < 0
            and net_delta >= 0.0
            and det_reg <= max_det_reg
            and max_crit_drop <= max_crit_reg_delta
            and cp_reg == 0
            and (crit_reg == 0 or max_crit_reg_delta > 0.0)
        )
        if not is_improved and not is_valid_compression_tie:
            violations.append(
                f"eval receipt did not show net improvement (improved_checkpoints={improved_cp}, "
                f"net_mean_score_delta={net_delta:+.4f}, delta_bytes={delta_bytes:+d}); "
                "ties pass only for pure compression (delta_bytes < 0) with zero regressions"
            )

    return data, violations


def _validate_behavior_compare_receipt(path: Path | None) -> tuple[dict | None, list[str]]:
    if path is None:
        return None, []
    try:
        data = json.loads(Path(path).resolve().read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return None, [f"behavior compare receipt could not be read: {exc}"]
    if not isinstance(data, dict):
        return None, ["behavior compare receipt must be a JSON object"]
    violations: list[str] = []
    verdict = str(data.get("verdict") or "").strip()
    if verdict not in {"pareto_improved", "no_change"}:
        violations.append(
            f"behavior compare verdict {verdict!r} is not acceptable (expected 'pareto_improved' or 'no_change')"
        )
    if data.get("pass_regressions"):
        violations.append(
            f"behavior compare receipt reported pass_regressions: {data.get('pass_regressions')}"
        )
    return data, violations


def _render_eval_summary_line(eval_receipt: dict | None) -> str:
    if not eval_receipt:
        return ""
    return (
        f"verdict=`{eval_receipt.get('verdict')}`, "
        f"checkpoints={eval_receipt.get('checkpoint_count')}, "
        f"trials/cp>={eval_receipt.get('min_trials_per_checkpoint')}, "
        f"judges/cp>={eval_receipt.get('min_judges_per_checkpoint')}, "
        f"improved={eval_receipt.get('improved_checkpoints')}, "
        f"regressed={eval_receipt.get('regressed_checkpoints')}, "
        f"net_mean_score_delta={float(eval_receipt.get('net_mean_score_delta') or 0.0):+.4f}"
    )


def _render_recommendation_card(
    *,
    destination: str,
    recommendation: str,
    why_here: str,
    target_location: str,
    evidence: str,
    other_targets: list[str] | None = None,
) -> str:
    """Plain-English summary card presented before asking for approval."""
    lines = [
        f"Recommendation ({destination}):",
        f"- What we recommend: {recommendation.strip()}",
        f"- Why it belongs here: {why_here.strip()}",
        f"- Where it would go: {target_location.strip()}",
    ]
    if other_targets:
        lines.append("- Other existing guidance files found in this repo: " + ", ".join(other_targets))
    lines.append(f"- What backs it up: {evidence.strip()}")
    return "\n".join(lines)


def _render_pr_body(
    *,
    skill_name: str,
    finding_summary: str,
    recommendation: str,
    scope_rationale: str,
    artifact_diff: str,
    regression_check: str,
    receipt: dict,
    eval_receipt: dict | None,
    related_issue: dict | None,
    marker: str,
) -> str:
    lines = [
        "## Summary",
        "",
        f"Upstream skill improvement for `{skill_name}` identified during blinded sparring.",
        "",
        finding_summary.strip(),
    ]
    if recommendation.strip() and recommendation.strip() != finding_summary.strip():
        lines.extend(["", "## Recommendation", "", recommendation.strip()])
    if scope_rationale.strip():
        lines.extend(["", "## Why this belongs upstream", "", scope_rationale.strip()])
    lines.extend(
        [
            "",
            "## Motivating artifact difference",
            "",
            artifact_diff.strip(),
        ]
    )
    if eval_receipt:
        lines.extend(
            [
                "",
                "## Behavioral eval suite",
                "",
                f"- {_render_eval_summary_line(eval_receipt)}",
                f"- `receipt_sha256`: `{str(eval_receipt.get('receipt_sha256') or '')[:16]}`",
            ]
        )
    if regression_check.strip():
        lines.extend(["", "## Verification check", "", regression_check.strip()])
    lines.extend(
        [
            "",
            "## Edit gate",
            "",
            f"- Passed: `true` (change_kind: `{receipt.get('change_kind', 'prose')}`, "
            f"delta: `{receipt.get('delta_bytes', 0):+d}` B; after: `{receipt.get('after_bytes', 0)}` B)",
        ]
    )
    if related_issue and related_issue.get("number"):
        lines.extend(["", f"Refs #{related_issue['number']}"])
    lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def _render_issue_body(
    *,
    skill_name: str,
    finding_summary: str,
    recommendation: str,
    scope_rationale: str,
    missing_evidence: str,
    artifact_diff: str,
    marker: str,
) -> str:
    lines = [
        "## Summary",
        "",
        f"Sparring finding for `{skill_name}` that needs multi-checkpoint eval evidence before changing skill guidance.",
        "",
        finding_summary.strip(),
    ]
    if recommendation.strip() and recommendation.strip() != finding_summary.strip():
        lines.extend(["", "## Proposed hypothesis", "", recommendation.strip()])
    if scope_rationale.strip():
        lines.extend(["", "## Why this is scoped upstream", "", scope_rationale.strip()])
    lines.extend(["", "## Missing evidence", "", missing_evidence.strip()])
    if artifact_diff.strip():
        lines.extend(["", "## Observed artifact difference", "", artifact_diff.strip()])
    lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def _render_approval_request(
    *,
    kind: str,
    repo: str,
    skill_name: str,
    title: str,
    branch: str | None,
    base: str | None,
    recommendation_card: str,
    artifact_diff: str,
    regression_check: str,
    missing_evidence: str,
    related_issue: dict | None,
) -> str:
    if kind == "pr":
        parts = [
            f"Skill publication approval (separate from application-goal approval): "
            f"approve opening 1 PR in `{repo}` for skill `{skill_name}`?",
            "",
            recommendation_card,
            "",
            f"- PR title: {title}",
            f"- Branch: `{branch}` -> `{base}`",
        ]
        if artifact_diff.strip():
            parts.append(f"- Motivating artifact difference: {artifact_diff.strip()}")
        if regression_check.strip():
            parts.append(f"- Verification check: {regression_check.strip()}")
        if related_issue and related_issue.get("url"):
            parts.append(f"- Related existing issue: #{related_issue['number']} ({related_issue['url']})")
        return "\n".join(parts)

    parts = [
        f"Skill publication approval (separate from application-goal approval): "
        f"approve opening 1 tracking issue in `{repo}` for skill `{skill_name}`?",
        "",
        recommendation_card,
        "",
        f"- Issue title: {title}",
        f"- Missing evidence: {missing_evidence.strip()}",
    ]
    if artifact_diff.strip():
        parts.append(f"- Observed artifact difference: {artifact_diff.strip()}")
    return "\n".join(parts)


def _read_optional_text(inline_value: str | None, file_path: Path | None) -> str:
    if inline_value and inline_value.strip():
        return inline_value.strip()
    if file_path is not None:
        return Path(file_path).resolve().read_text(encoding="utf-8").strip()
    return ""


def _infer_disposition(args) -> str:
    explicit = (getattr(args, "disposition", None) or "auto").strip().lower()
    scope = (getattr(args, "scope", None) or "").strip().lower()
    if explicit != "auto":
        if explicit not in ("none", "local_guidance", "ready_edit", "needs_experiment"):
            raise ValueError(
                f"unsupported --disposition {explicit!r}; expected one of auto, none, local_guidance, ready_edit, needs_experiment"
            )
        return explicit

    if scope == "ephemeral":
        return "none"
    if scope == "repo_local":
        return "local_guidance"

    receipt_path = getattr(args, "edit_gate_receipt", None)
    missing_evidence = _read_optional_text(
        getattr(args, "missing_evidence", None),
        getattr(args, "missing_evidence_file", None),
    )
    finding_summary = (getattr(args, "finding_summary", None) or "").strip()
    title = (getattr(args, "title", None) or "").strip()
    verdict_file = getattr(args, "verdict_file", None)

    if receipt_path is not None:
        return "ready_edit"
    if missing_evidence:
        return "needs_experiment"
    if verdict_file is not None:
        verdict = json.loads(Path(verdict_file).resolve().read_text(encoding="utf-8"))
        gaps = verdict.get("concrete_skill_gaps") or []
        if not gaps and not finding_summary and not title:
            return "none"
    if not finding_summary and not title:
        return "none"
    raise ValueError(
        "could not infer --disposition; pass --disposition local_guidance|ready_edit|needs_experiment|none "
        "(or supply --scope repo_local / --edit-gate-receipt / --missing-evidence)"
    )


def handle_publish_feedback(
    args,
    *,
    contract: dict,
    transport: PublicationTransport | None = None,
) -> tuple[int, dict]:
    """Execute the deterministic sparring feedback handoff policy."""
    cfg = contract["feedback_handoff"]
    explicit_disposition = (getattr(args, "disposition", None) or "auto").strip().lower()
    scope = (getattr(args, "scope", None) or "").strip().lower()
    if scope and scope not in tuple(cfg.get("scopes") or ("ephemeral", "repo_local", "upstream_general")):
        raise ValueError(f"unsupported --scope {scope!r}; expected ephemeral, repo_local, or upstream_general")

    disposition = _infer_disposition(args)

    skill_dir_arg = getattr(args, "skill_dir", None)
    skill_dir = Path(skill_dir_arg).resolve() if skill_dir_arg else None
    skill_name = (getattr(args, "skill_name", None) or "").strip()
    if not skill_name and skill_dir is not None:
        skill_name = skill_dir.name

    # Path 1: No actionable finding or ephemeral session-only note -> zero paperwork, zero remote calls
    if disposition == "none" or scope == "ephemeral":
        reason = (
            "Finding classified as ephemeral/session-only; not saved to global skills or repo guidance."
            if scope == "ephemeral"
            else "No actionable skill feedback found; finished without creating a PR, issue, or approval request."
        )
        return 0, {
            "status": "completed",
            "disposition": "none",
            "scope": scope or "ephemeral",
            "action": "no_action",
            "target_skill": skill_name or None,
            "owning_repo": None,
            "link": None,
            "reused_existing": False,
            "next_actor": "none",
            "next_action": "No upstream skill or repo guidance action needed.",
            "terminal_summary": f"{reason} Next actor: none.",
        }

    # Path 2: Fail-closed scope requirement on any actionable feedback
    if cfg.get("require_scope_for_actionable", True) and not scope:
        return 1, {
            "status": "scope_required",
            "disposition": disposition,
            "scope": None,
            "action": "blocked_missing_scope",
            "target_skill": skill_name or None,
            "owning_repo": None,
            "link": None,
            "violations": [
                "actionable feedback requires explicit --scope (ephemeral, repo_local, or upstream_general)"
            ],
            "next_actor": "agent",
            "next_action": "Classify whether this finding is ephemeral, repo_local, or upstream_general before handoff.",
            "terminal_summary": (
                "Blocked feedback handoff: missing --scope classification "
                "(ephemeral, repo_local, or upstream_general). Next actor: agent."
            ),
        }

    title = (getattr(args, "title", None) or "").strip()
    finding_summary = (getattr(args, "finding_summary", None) or "").strip()
    recommendation = (getattr(args, "recommendation", None) or "").strip() or finding_summary or title
    scope_rationale = (getattr(args, "scope_rationale", None) or "").strip()

    # Path 3: Repo-local scope -> NEVER calls upstream PublicationTransport
    if scope == "repo_local":
        if explicit_disposition in ("ready_edit", "needs_experiment"):
            return 1, {
                "status": "scope_blocked",
                "disposition": explicit_disposition,
                "scope": "repo_local",
                "action": "blocked_repo_local_upstream",
                "target_skill": skill_name or None,
                "owning_repo": None,
                "link": None,
                "violations": [
                    "repo_local findings cannot open upstream skill PRs or issues; route to target-repo local guidance instead"
                ],
                "next_actor": "agent",
                "next_action": "Route this repo-local finding through local_guidance in the target repository.",
                "terminal_summary": (
                    "Blocked upstream publication: repo_local findings belong in target-repo guidance, "
                    "not upstream skills. Next actor: agent."
                ),
            }
        if not title:
            raise ValueError("--title is required for repo_local guidance")
        workspace_arg = getattr(args, "workspace_dir", None)
        if not workspace_arg:
            raise ValueError("--workspace-dir is required for repo_local guidance")
        workspace_dir = Path(workspace_arg).resolve()
        local_cfg = contract.get("local_guidance") or {}
        discovered = local_guidance.discover_local_guidance_targets(
            workspace_dir,
            default_path=str(local_cfg.get("default_path") or local_guidance.DEFAULT_LOCAL_GUIDANCE_PATH),
        )
        owning_plugin_root = None
        if skill_dir is not None:
            owning_plugin_root, _ = _git_remote_origin(skill_dir)
        store = local_guidance.resolve_guidance_store(
            workspace_dir,
            backend=getattr(args, "local_guidance_backend", None),
            target_path=getattr(args, "local_guidance_path", None),
            config=local_cfg,
            owning_plugin_repo_root=Path(owning_plugin_root) if owning_plugin_root else None,
            forbidden_patterns=list((contract.get("edit_gate") or {}).get("forbidden_added_line_patterns") or []),
        )
        applies_when = (getattr(args, "applies_when", None) or "").strip() or (
            f"When working in this repository (surfaced while using `{skill_name}`)."
            if skill_name
            else "When working in this repository."
        )
        evidence_ref = _read_optional_text(
            getattr(args, "artifact_diff", None),
            getattr(args, "artifact_diff_file", None),
        ) or finding_summary
        lesson_key = getattr(args, "feedback_key", None) or title
        entry = local_guidance.LocalLessonEntry(
            lesson_id=lesson_key,
            title=title,
            applies_when=applies_when,
            guidance=recommendation,
            skill_name=skill_name or None,
            evidence_ref=evidence_ref or None,
            scope="repo_local",
        )
        write_authorized = bool(getattr(args, "write_local_guidance", False))
        result = store.record_lesson(entry, dry_run=not write_authorized)

        target_rel = result["relative_path"]
        other_targets = [
            item["relative_path"]
            for item in discovered["existing_targets"]
            if item["relative_path"] != target_rel
        ]
        why_here = scope_rationale or (
            "This lesson is specific to this repository's conventions or domain, "
            "so keeping it local avoids bloating global cross-project skills."
        )
        recommendation_card = _render_recommendation_card(
            destination="repo-local guidance",
            recommendation=recommendation,
            why_here=why_here,
            target_location=f"`{target_rel}` in the target repository ({discovered['recommendation_reason']})",
            evidence=evidence_ref or "Observed during this repository's sparring run.",
            other_targets=other_targets,
        )

        if result["status"] == "blocked_private_content":
            return 1, {
                "status": "evidence_not_publishable",
                "disposition": "local_guidance",
                "scope": "repo_local",
                "action": "blocked_private_local_guidance",
                "target_skill": skill_name or None,
                "owning_repo": None,
                "link": None,
                "privacy_findings": result["privacy_findings"],
                "next_actor": "agent",
                "next_action": "Scrub secrets or private paths before recording repo-local guidance.",
                "terminal_summary": (
                    f"Blocked repo-local guidance for `{target_rel}`: "
                    f"{len(result['privacy_findings'])} private pattern(s) detected. Next actor: agent."
                ),
            }
        if result["status"] == "blocked_size_cap":
            return 1, {
                "status": "edit_gate_failed",
                "disposition": "local_guidance",
                "scope": "repo_local",
                "action": "blocked_local_guidance_size_cap",
                "target_skill": skill_name or None,
                "owning_repo": None,
                "link": None,
                "violations": [
                    f"local guidance file `{target_rel}` would reach {result['after_bytes']} B (cap {result['max_bytes']} B)"
                ],
                "next_actor": "operator",
                "next_action": f"Prune or consolidate `{target_rel}` before adding more repo-local lessons.",
                "terminal_summary": (
                    f"Blocked repo-local guidance: `{target_rel}` exceeds {result['max_bytes']} B cap. Next actor: operator."
                ),
            }
        if result["status"] == "duplicate_existing":
            return 0, {
                "status": "completed",
                "disposition": "local_guidance",
                "scope": "repo_local",
                "action": "linked_existing_local_guidance",
                "target_skill": skill_name or None,
                "owning_repo": None,
                "link": target_rel,
                "reused_existing": True,
                "duplicate": result["duplicate"],
                "discovered_targets": discovered,
                "recommendation_card": recommendation_card,
                "next_actor": "none",
                "next_action": f"Existing repo-local lesson already recorded in `{target_rel}`.",
                "terminal_summary": (
                    f"Repo-local guidance in `{target_rel}` already covers '{title}'; no duplicate written. Next actor: none."
                ),
            }
        if not write_authorized:
            return 1, {
                "status": "approval_required",
                "disposition": "local_guidance",
                "scope": "repo_local",
                "action": "request_local_guidance_approval",
                "approval_scope": "local_guidance",
                "application_goal_approval_separate": True,
                "target_skill": skill_name or None,
                "owning_repo": None,
                "link": target_rel,
                "reused_existing": False,
                "discovered_targets": discovered,
                "proposed_entry": result["entry"],
                "rendered_markdown": result["rendered_markdown"],
                "recommendation_card": recommendation_card,
                "approval_request": (
                    f"Repo-local guidance approval: write this lesson to `{target_rel}` "
                    f"(or pass `--local-guidance-path` to redirect it to another file)?\n\n{recommendation_card}"
                ),
                "next_actor": "operator",
                "next_action": f"Approve writing to `{target_rel}`, redirect to another guidance file, or skip.",
                "terminal_summary": (
                    f"Proposed repo-local guidance for `{target_rel}` (dry run; no upstream PR/issue created). "
                    "Next actor: operator."
                ),
            }
        return 0, {
            "status": "completed",
            "disposition": "local_guidance",
            "scope": "repo_local",
            "action": "recorded_local_guidance",
            "target_skill": skill_name or None,
            "owning_repo": None,
            "link": target_rel,
            "reused_existing": False,
            "discovered_targets": discovered,
            "recorded_entry": result["entry"],
            "recommendation_card": recommendation_card,
            "next_actor": "none",
            "next_action": f"Review `{target_rel}` in the target repository before committing.",
            "terminal_summary": (
                f"Recorded repo-local lesson '{title}' in `{target_rel}` (zero upstream skill mutation). Next actor: none."
            ),
        }

    # Path 4: upstream_general scope
    if explicit_disposition == "local_guidance":
        return 1, {
            "status": "scope_blocked",
            "disposition": "local_guidance",
            "scope": "upstream_general",
            "action": "blocked_upstream_local_mismatch",
            "target_skill": skill_name or None,
            "owning_repo": None,
            "link": None,
            "violations": ["disposition local_guidance requires --scope repo_local"],
            "next_actor": "agent",
            "next_action": "Use --scope repo_local for local guidance or ready_edit/needs_experiment for upstream_general.",
            "terminal_summary": (
                "Blocked feedback handoff: local_guidance disposition cannot pair with --scope upstream_general. Next actor: agent."
            ),
        }

    if not skill_name:
        raise ValueError("--skill-name or --skill-dir is required for actionable feedback")
    if not title:
        raise ValueError("--title is required for actionable feedback")
    if not finding_summary:
        finding_summary = title

    artifact_diff = _read_optional_text(
        getattr(args, "artifact_diff", None),
        getattr(args, "artifact_diff_file", None),
    )
    regression_check = (getattr(args, "regression_check", None) or "").strip()
    missing_evidence = _read_optional_text(
        getattr(args, "missing_evidence", None),
        getattr(args, "missing_evidence_file", None),
    )
    patch_text = _read_optional_text(None, getattr(args, "patch_file", None))
    publish_authorized = bool(getattr(args, "publish_authorized", False))

    plugin_root_arg = getattr(args, "plugin_root", None)
    repo_info = resolve_owning_repo(
        skill_dir=skill_dir,
        plugin_root=Path(plugin_root_arg) if plugin_root_arg else None,
        explicit_repo=getattr(args, "repo", None),
        base_branch=getattr(args, "base_branch", None),
    )
    owning_repo = repo_info["repo"]
    base_branch = repo_info["default_branch"]
    marker_prefix = cfg["dedup_marker_prefix"]
    feedback_key = build_feedback_key(skill_name, title, getattr(args, "feedback_key", None))
    marker = marker_comment(marker_prefix, feedback_key)
    branch_name = build_branch_name(cfg["branch_prefix"], skill_name, title, getattr(args, "branch", None))

    # Validate disposition-specific gates before querying/publishing
    receipt: dict = {}
    eval_receipt: dict | None = None
    behavior_receipt: dict | None = None

    if disposition == "ready_edit":
        receipt_path = getattr(args, "edit_gate_receipt", None)
        if receipt_path is None:
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
                "scope": scope,
                "action": "blocked_edit_gate",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "link": None,
                "violations": ["ready_edit requires a passed --edit-gate-receipt JSON file"],
                "next_actor": "agent",
                "next_action": "Run edit-gate on the staged skill edit and fix all violations before publishing.",
                "terminal_summary": (
                    f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                    "missing passed edit-gate receipt. Next actor: agent."
                ),
            }
        try:
            receipt = json.loads(Path(receipt_path).resolve().read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            receipt = None
        require_scope_in_receipt = bool((contract.get("edit_gate") or {}).get("require_scope", True))
        receipt_scope = str(receipt.get("scope") or "").strip().lower() if isinstance(receipt, dict) else ""
        if (
            not isinstance(receipt, dict)
            or not receipt.get("passed")
            or receipt.get("violations")
            or receipt_scope == "repo_local"
            or (require_scope_in_receipt and receipt_scope != "upstream_general")
        ):
            violations = list(receipt.get("violations") or []) if isinstance(receipt, dict) else [
                "edit-gate receipt must be a valid JSON object"
            ]
            if isinstance(receipt, dict) and receipt_scope == "repo_local":
                violations.append("edit-gate receipt carries scope='repo_local'")
            elif isinstance(receipt, dict) and require_scope_in_receipt and receipt_scope != "upstream_general":
                violations.append(
                    f"edit-gate receipt requires scope='upstream_general', got {receipt.get('scope')!r}"
                )
            if not violations:
                violations.append("edit-gate did not pass")
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
                "scope": scope,
                "action": "blocked_edit_gate",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "link": None,
                "violations": violations,
                "next_actor": "agent",
                "next_action": "Resolve edit-gate violations before requesting or opening a skill PR.",
                "terminal_summary": (
                    f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                    f"edit-gate failed ({len(violations)} violation(s)). Next actor: agent."
                ),
            }

        change_kind = str(receipt.get("change_kind") or "prose")
        markdown_changed = bool(receipt.get("markdown_changed", change_kind == "prose"))
        non_markdown_changed = bool(receipt.get("non_markdown_changed", change_kind == "script_or_contract"))
        is_script_only = change_kind == "script_or_contract" and not markdown_changed

        # Optional dual-axis behavior compare receipt validation (never replaces checkpoint replay)
        beh_path = getattr(args, "behavior_compare_receipt", None)
        behavior_receipt, beh_violations = _validate_behavior_compare_receipt(beh_path)
        if beh_violations:
            return 1, {
                "status": "eval_gate_failed",
                "disposition": disposition,
                "scope": scope,
                "action": "blocked_eval_gate",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "link": None,
                "violations": beh_violations,
                "next_actor": "agent",
                "next_action": "Resolve behavioral comparison regressions before proposing an upstream skill PR.",
                "terminal_summary": (
                    f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                    f"behavior compare gate failed ({len(beh_violations)} violation(s)). Next actor: agent."
                ),
            }

        if not is_script_only and cfg.get("require_eval_receipt_for_prose_pr", True):
            eval_path = getattr(args, "eval_receipt", None)
            eval_receipt, eval_violations = _validate_eval_receipt(
                eval_path, receipt, skill_name, contract
            )
            if eval_violations:
                # Only downgrade `auto` to needs_experiment when no --eval-receipt was supplied yet.
                # Supplied receipts that fail tamper, binding, schema, or regression checks always fail closed.
                if explicit_disposition == "auto" and eval_path is None:
                    disposition = "needs_experiment"
                    if not missing_evidence:
                        missing_evidence = (
                            "Missing passing multi-checkpoint replay suite receipt "
                            "(`retro-eval-replay summarize-suite` across >=3 distinct checkpoints, "
                            ">=2 trials/checkpoint, >=2 judges/checkpoint): "
                            + "; ".join(eval_violations)
                        )
                else:
                    return 1, {
                        "status": "eval_gate_failed",
                        "disposition": disposition,
                        "scope": scope,
                        "action": "blocked_eval_gate",
                        "target_skill": skill_name,
                        "owning_repo": owning_repo,
                        "link": None,
                        "violations": eval_violations,
                        "next_actor": "agent",
                        "next_action": (
                            "Run `retro-eval-replay summarize-suite` across >=3 distinct checkpoints "
                            "and pass --eval-receipt, or downgrade to --disposition needs_experiment."
                        ),
                        "terminal_summary": (
                            f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                            f"eval gate failed ({len(eval_violations)} violation(s)). Next actor: agent."
                        ),
                    }

        if disposition == "ready_edit":
            missing_pr_fields = []
            if not artifact_diff:
                missing_pr_fields.append("missing motivating artifact difference (--artifact-diff or --artifact-diff-file)")
            if (is_script_only or non_markdown_changed) and not regression_check:
                missing_pr_fields.append("script or contract changes require --regression-check")
            if missing_pr_fields:
                return 1, {
                    "status": "edit_gate_failed",
                    "disposition": disposition,
                    "scope": scope,
                    "action": "blocked_missing_pr_evidence",
                    "target_skill": skill_name,
                    "owning_repo": owning_repo,
                    "link": None,
                    "violations": missing_pr_fields,
                    "next_actor": "agent",
                    "next_action": "Provide the required PR evidence before publishing.",
                    "terminal_summary": (
                        f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                        + "; ".join(missing_pr_fields)
                        + ". Next actor: agent."
                    ),
                }

    if disposition == "needs_experiment":
        if not missing_evidence:
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
                "scope": scope,
                "action": "blocked_missing_experiment_details",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "link": None,
                "violations": ["needs_experiment requires --missing-evidence describing what evidence is missing"],
                "next_actor": "agent",
                "next_action": "Explain what evidence is missing before filing a follow-up issue.",
                "terminal_summary": (
                    f"Blocked follow-up issue handoff for `{skill_name}` in `{owning_repo}`: "
                    "missing explanation of required experiment evidence. Next actor: agent."
                ),
            }

    # Publication-suitability privacy scan (counts/locations only; never prints matched values)
    privacy_findings = scan_publishable_fields(
        {
            "title": title,
            "finding_summary": finding_summary,
            "recommendation": recommendation,
            "scope_rationale": scope_rationale,
            "artifact_diff": artifact_diff,
            "regression_check": regression_check,
            "missing_evidence": missing_evidence,
            "patch_file": patch_text,
        },
        contract,
    )
    if privacy_findings:
        return 1, {
            "status": "evidence_not_publishable",
            "disposition": disposition,
            "scope": scope,
            "action": "blocked_private_evidence",
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "link": None,
            "privacy_findings": privacy_findings,
            "next_actor": "agent",
            "next_action": "Generalize or scrub private details from PR/issue evidence before publication.",
            "terminal_summary": (
                f"Blocked upstream publication for `{skill_name}` in `{owning_repo}`: "
                f"{len(privacy_findings)} non-publishable pattern(s) detected in evidence. Next actor: agent."
            ),
        }

    active_transport = transport if transport is not None else GhCliTransport()
    open_prs = active_transport.list_open_prs(owning_repo)
    open_issues = active_transport.list_open_issues(owning_repo)

    matching_pr = find_matching_item(
        open_prs,
        kind="pr",
        marker_prefix=marker_prefix,
        feedback_key=feedback_key,
        branch_name=branch_name,
        skill_name=skill_name,
        title=title,
        finding_summary=finding_summary,
    )
    matching_issue = find_matching_item(
        open_issues,
        kind="issue",
        marker_prefix=marker_prefix,
        feedback_key=feedback_key,
        branch_name=None,
        skill_name=skill_name,
        title=title,
        finding_summary=finding_summary,
    )

    why_upstream = scope_rationale or (
        f"Cross-project general improvement to `{skill_name}` (not specific to a single repository's domain)."
    )

    if disposition == "ready_edit":
        if matching_pr is not None:
            url = matching_pr["url"]
            num = matching_pr["number"]
            return 0, {
                "status": "completed",
                "disposition": disposition,
                "scope": scope,
                "action": "linked_existing_pr",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "owning_repo_source": repo_info["source"],
                "feedback_key": feedback_key,
                "reused_existing": True,
                "matched_existing": matching_pr,
                "pr_number": num,
                "link": url,
                "next_actor": "reviewer",
                "next_action": f"Review and merge existing PR #{num}.",
                "terminal_summary": (
                    f"Existing PR #{num} ({url}) already covers `{skill_name}` in `{owning_repo}`; "
                    "reused without opening a duplicate. Next actor: reviewer."
                ),
            }

        pr_body = _render_pr_body(
            skill_name=skill_name,
            finding_summary=finding_summary,
            recommendation=recommendation,
            scope_rationale=why_upstream,
            artifact_diff=artifact_diff,
            regression_check=regression_check,
            receipt=receipt,
            eval_receipt=eval_receipt,
            related_issue=matching_issue,
            marker=marker,
        )
        evidence_line = (
            _render_eval_summary_line(eval_receipt)
            if eval_receipt
            else (regression_check or "Verified script/contract regression check passed.")
        )
        recommendation_card = _render_recommendation_card(
            destination=f"upstream skill PR in `{owning_repo}`",
            recommendation=recommendation,
            why_here=why_upstream,
            target_location=f"Skill `{skill_name}` on branch `{branch_name}` -> `{base_branch}` in `{owning_repo}`",
            evidence=evidence_line,
        )

        if not publish_authorized:
            approval_request = _render_approval_request(
                kind="pr",
                repo=owning_repo,
                skill_name=skill_name,
                title=title,
                branch=branch_name,
                base=base_branch,
                recommendation_card=recommendation_card,
                artifact_diff=artifact_diff,
                regression_check=regression_check,
                missing_evidence="",
                related_issue=matching_issue,
            )
            return 1, {
                "status": "approval_required",
                "disposition": disposition,
                "scope": scope,
                "action": "request_pr_approval",
                "approval_scope": "skill_publication",
                "application_goal_approval_separate": True,
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "owning_repo_source": repo_info["source"],
                "feedback_key": feedback_key,
                "reused_existing": False,
                "related_issue": matching_issue,
                "eval_summary": _render_eval_summary_line(eval_receipt) or None,
                "behavior_compare_verdict": behavior_receipt.get("verdict") if behavior_receipt else None,
                "link": matching_issue["url"] if matching_issue else None,
                "recommendation_card": recommendation_card,
                "proposed_pr": {
                    "repo": owning_repo,
                    "title": title,
                    "head": branch_name,
                    "base": base_branch,
                    "body": pr_body,
                },
                "approval_request": approval_request,
                "next_actor": "operator",
                "next_action": f"Approve or decline opening PR '{title}' in {owning_repo}.",
                "terminal_summary": (
                    f"Tested `{skill_name}` edit passed edit-gate and eval checks for `{owning_repo}`; "
                    f"skill publication approval required (separate from application-goal approval) to open PR '{title}'. "
                    "Next actor: operator."
                ),
            }

        created = active_transport.create_pr(
            owning_repo,
            title=title,
            body=pr_body,
            head=branch_name,
            base=base_branch,
        )
        url = created.get("url")
        num = created.get("number")
        return 0, {
            "status": "completed",
            "disposition": disposition,
            "scope": scope,
            "action": "opened_pr",
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "owning_repo_source": repo_info["source"],
            "feedback_key": feedback_key,
            "reused_existing": False,
            "related_issue": matching_issue,
            "eval_summary": _render_eval_summary_line(eval_receipt) or None,
            "recommendation_card": recommendation_card,
            "pr_number": num,
            "link": url,
            "pr_body": pr_body,
            "next_actor": "reviewer",
            "next_action": f"Review and merge PR #{num}." if num else "Review and merge the opened PR.",
            "terminal_summary": (
                f"Opened PR #{num} ({url}) for `{skill_name}` in `{owning_repo}`. Next actor: reviewer."
                if num
                else f"Opened PR ({url}) for `{skill_name}` in `{owning_repo}`. Next actor: reviewer."
            ),
        }

    # disposition == "needs_experiment"
    if matching_pr is not None:
        url = matching_pr["url"]
        num = matching_pr["number"]
        return 0, {
            "status": "completed",
            "disposition": disposition,
            "scope": scope,
            "action": "linked_existing_pr",
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "owning_repo_source": repo_info["source"],
            "feedback_key": feedback_key,
            "reused_existing": True,
            "matched_existing": matching_pr,
            "missing_evidence": missing_evidence,
            "pr_number": num,
            "link": url,
            "next_actor": "reviewer",
            "next_action": f"Review existing PR #{num} against missing evidence: {missing_evidence}",
            "terminal_summary": (
                f"Existing PR #{num} ({url}) already tracks `{skill_name}` in `{owning_repo}`; "
                f"missing evidence noted ({missing_evidence}). Next actor: reviewer."
            ),
        }

    if matching_issue is not None:
        url = matching_issue["url"]
        num = matching_issue["number"]
        return 0, {
            "status": "completed",
            "disposition": disposition,
            "scope": scope,
            "action": "linked_existing_issue",
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "owning_repo_source": repo_info["source"],
            "feedback_key": feedback_key,
            "reused_existing": True,
            "matched_existing": matching_issue,
            "missing_evidence": missing_evidence,
            "issue_number": num,
            "link": url,
            "next_actor": "operator",
            "next_action": f"Run the follow-up experiment tracked in issue #{num}: {missing_evidence}",
            "terminal_summary": (
                f"Existing issue #{num} ({url}) already tracks this `{skill_name}` follow-up in `{owning_repo}`; "
                f"missing evidence: {missing_evidence}. Next actor: operator."
            ),
        }

    issue_body = _render_issue_body(
        skill_name=skill_name,
        finding_summary=finding_summary,
        recommendation=recommendation,
        scope_rationale=why_upstream,
        missing_evidence=missing_evidence,
        artifact_diff=artifact_diff,
        marker=marker,
    )
    recommendation_card = _render_recommendation_card(
        destination=f"upstream follow-up issue in `{owning_repo}` (not ready for PR yet)",
        recommendation=recommendation,
        why_here=why_upstream,
        target_location=f"Tracking issue for skill `{skill_name}` in `{owning_repo}`",
        evidence=f"Single-run observation only; missing evidence: {missing_evidence}",
    )

    if not publish_authorized:
        approval_request = _render_approval_request(
            kind="issue",
            repo=owning_repo,
            skill_name=skill_name,
            title=title,
            branch=None,
            base=None,
            recommendation_card=recommendation_card,
            artifact_diff=artifact_diff,
            regression_check="",
            missing_evidence=missing_evidence,
            related_issue=None,
        )
        return 1, {
            "status": "approval_required",
            "disposition": disposition,
            "scope": scope,
            "action": "request_issue_approval",
            "approval_scope": "skill_publication",
            "application_goal_approval_separate": True,
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "owning_repo_source": repo_info["source"],
            "feedback_key": feedback_key,
            "reused_existing": False,
            "missing_evidence": missing_evidence,
            "link": None,
            "recommendation_card": recommendation_card,
            "proposed_issue": {
                "repo": owning_repo,
                "title": title,
                "body": issue_body,
            },
            "approval_request": approval_request,
            "next_actor": "operator",
            "next_action": f"Approve or decline filing issue '{title}' in {owning_repo}.",
            "terminal_summary": (
                f"Follow-up experiment needed for `{skill_name}` in `{owning_repo}` ({missing_evidence}); "
                "skill publication approval required (separate from application-goal approval) to file tracking issue. "
                "Next actor: operator."
            ),
        }

    created = active_transport.create_issue(owning_repo, title=title, body=issue_body)
    url = created.get("url")
    num = created.get("number")
    return 0, {
        "status": "completed",
        "disposition": disposition,
        "scope": scope,
        "action": "opened_issue",
        "target_skill": skill_name,
        "owning_repo": owning_repo,
        "owning_repo_source": repo_info["source"],
        "feedback_key": feedback_key,
        "reused_existing": False,
        "missing_evidence": missing_evidence,
        "recommendation_card": recommendation_card,
        "issue_number": num,
        "link": url,
        "issue_body": issue_body,
        "next_actor": "operator",
        "next_action": f"Run follow-up experiment for issue #{num}: {missing_evidence}"
        if num
        else f"Run follow-up experiment: {missing_evidence}",
        "terminal_summary": (
            f"Opened issue #{num} ({url}) for `{skill_name}` in `{owning_repo}` (missing evidence: {missing_evidence}). "
            "Next actor: operator."
            if num
            else f"Opened issue ({url}) for `{skill_name}` in `{owning_repo}` (missing evidence: {missing_evidence}). "
            "Next actor: operator."
        ),
    }
