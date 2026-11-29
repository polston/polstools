"""Deterministic upstream skill-feedback handoff for sparring-skills.

Resolves the owning GitHub repository for any participating skill (including
sparring-skills itself), checks existing open PRs/issues to avoid duplicates,
enforces edit-gate and publication-privacy gates, keeps skill publication
approval separate from application-goal approval, and produces a terminal
summary naming the PR/issue link and who acts next.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

SKILL_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = Path(__file__).resolve().parents[3]

for _path in (str(PLUGIN_ROOT / "bin"), str(PLUGIN_ROOT / "lib")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from p_harness.source import SourceError, read_defaults  # noqa: E402
from repo_privacy_audit import DEFAULT_CATEGORIES  # noqa: E402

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

    target_title_norm = re.sub(r"\s+", " ", (title or "").strip().lower())
    title_tokens = _tokens(title)
    summary_tokens = _tokens(finding_summary)
    query_tokens = title_tokens | summary_tokens

    for item in ordered:
        item_title = str(item.get("title") or "")
        item_title_norm = re.sub(r"\s+", " ", item_title.strip().lower())
        if target_title_norm and item_title_norm == target_title_norm:
            return {
                "kind": kind,
                "number": item.get("number"),
                "title": item.get("title"),
                "url": item.get("url"),
                "headRefName": item.get("headRefName"),
                "match_reason": "exact_title",
            }
        if not _mentions_skill(item, skill_name):
            continue
        item_tokens = _tokens(item_title + " " + str(item.get("body") or ""))
        if not query_tokens or not item_tokens:
            continue
        shared_title = title_tokens & item_tokens
        shared_all = query_tokens & item_tokens
        title_recall = (len(shared_title) / len(title_tokens)) if title_tokens else 0.0
        if (len(shared_title) >= 2 and title_recall >= 0.5) or len(shared_all) >= 4:
            return {
                "kind": kind,
                "number": item.get("number"),
                "title": item.get("title"),
                "url": item.get("url"),
                "headRefName": item.get("headRefName"),
                "match_reason": "title_and_skill_overlap",
            }

    return None


def scan_publishable_fields(fields: dict[str, str], contract: dict) -> list[dict]:
    """Scan outbound PR/issue fields for private or non-publishable data.

    Returns counts/locations only (never echoes matched secret values).
    """
    compiled_privacy = [(name, re.compile(pattern)) for name, pattern, _ in DEFAULT_CATEGORIES]
    forbidden_patterns = [
        (f"edit_gate_forbidden_{idx}", re.compile(pat))
        for idx, pat in enumerate(contract.get("edit_gate", {}).get("forbidden_added_line_patterns", []), 1)
    ]

    findings: list[dict] = []
    for field_name, text in fields.items():
        if not text:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            seen_categories: set[str] = set()
            for cat_name, regex in compiled_privacy:
                if regex.search(line):
                    seen_categories.add(cat_name)
                    findings.append({"field": field_name, "line": line_no, "category": cat_name})
            for cat_name, regex in forbidden_patterns:
                if regex.search(line) and not seen_categories:
                    findings.append({"field": field_name, "line": line_no, "category": cat_name})
                    break
    return findings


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


def _render_pr_body(
    *,
    skill_name: str,
    finding_summary: str,
    artifact_diff: str,
    regression_check: str,
    receipt: dict,
    related_issue: dict | None,
    marker: str,
) -> str:
    lines = [
        f"## Summary",
        f"",
        f"Upstream skill improvement for `{skill_name}` identified during blinded sparring.",
        f"",
        finding_summary.strip(),
        f"",
        f"## Motivating artifact difference",
        f"",
        artifact_diff.strip(),
        f"",
        f"## Regression check",
        f"",
        regression_check.strip(),
        f"",
        f"## Edit gate",
        f"",
        f"- Passed: `true` (delta: `{receipt.get('delta_bytes', 0):+d}` B; after: `{receipt.get('after_bytes', 0)}` B)",
    ]
    if related_issue and related_issue.get("number"):
        lines.extend(["", f"Refs #{related_issue['number']}"])
    lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def _render_issue_body(
    *,
    skill_name: str,
    finding_summary: str,
    missing_evidence: str,
    artifact_diff: str,
    marker: str,
) -> str:
    lines = [
        "## Summary",
        "",
        f"Sparring finding for `{skill_name}` that needs follow-up experiment before changing skill guidance.",
        "",
        finding_summary.strip(),
        "",
        "## Missing evidence",
        "",
        missing_evidence.strip(),
    ]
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
    artifact_diff: str,
    regression_check: str,
    missing_evidence: str,
    related_issue: dict | None,
) -> str:
    if kind == "pr":
        parts = [
            f"Skill publication approval (separate from application-goal approval): "
            f"approve opening 1 PR in `{repo}` for skill `{skill_name}`?",
            f"- PR title: {title}",
            f"- Branch: `{branch}` -> `{base}`",
            f"- Motivating artifact difference: {artifact_diff.strip()}",
            f"- Regression check: {regression_check.strip()}",
        ]
        if related_issue and related_issue.get("url"):
            parts.append(f"- Related existing issue: #{related_issue['number']} ({related_issue['url']})")
        return "\n".join(parts)

    parts = [
        f"Skill publication approval (separate from application-goal approval): "
        f"approve opening 1 tracking issue in `{repo}` for skill `{skill_name}`?",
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
    if explicit != "auto":
        if explicit not in ("none", "ready_edit", "needs_experiment"):
            raise ValueError(
                f"unsupported --disposition {explicit!r}; expected one of auto, none, ready_edit, needs_experiment"
            )
        return explicit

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
        "could not infer --disposition; pass --disposition ready_edit|needs_experiment|none "
        "(or supply --edit-gate-receipt / --missing-evidence)"
    )


def handle_publish_feedback(
    args,
    *,
    contract: dict,
    transport: PublicationTransport | None = None,
) -> tuple[int, dict]:
    """Execute the deterministic sparring feedback handoff policy."""
    cfg = contract["feedback_handoff"]
    disposition = _infer_disposition(args)

    skill_dir_arg = getattr(args, "skill_dir", None)
    skill_dir = Path(skill_dir_arg).resolve() if skill_dir_arg else None
    skill_name = (getattr(args, "skill_name", None) or "").strip()
    if not skill_name and skill_dir is not None:
        skill_name = skill_dir.name

    # Path 1: No actionable finding -> zero paperwork, zero remote calls
    if disposition == "none":
        summary = "No actionable skill feedback found; finished without creating a PR, issue, or approval request. Next actor: none."
        return 0, {
            "status": "completed",
            "disposition": "none",
            "action": "no_action",
            "target_skill": skill_name or None,
            "owning_repo": None,
            "link": None,
            "reused_existing": False,
            "next_actor": "none",
            "next_action": "No upstream skill publication action needed.",
            "terminal_summary": summary,
        }

    if not skill_name:
        raise ValueError("--skill-name or --skill-dir is required for actionable feedback")

    title = (getattr(args, "title", None) or "").strip()
    finding_summary = (getattr(args, "finding_summary", None) or "").strip()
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
    if disposition == "ready_edit":
        receipt_path = getattr(args, "edit_gate_receipt", None)
        if receipt_path is None:
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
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
        receipt = json.loads(Path(receipt_path).resolve().read_text(encoding="utf-8"))
        if not receipt.get("passed") or receipt.get("violations"):
            violations = list(receipt.get("violations") or ["edit-gate did not pass"])
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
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
        missing_pr_fields = []
        if not artifact_diff:
            missing_pr_fields.append("missing motivating artifact difference (--artifact-diff or --artifact-diff-file)")
        if not regression_check:
            missing_pr_fields.append("missing regression check (--regression-check)")
        if missing_pr_fields:
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
                "action": "blocked_missing_pr_evidence",
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "link": None,
                "violations": missing_pr_fields,
                "next_actor": "agent",
                "next_action": "Provide the motivating artifact difference and regression check before publishing.",
                "terminal_summary": (
                    f"Blocked skill PR handoff for `{skill_name}` in `{owning_repo}`: "
                    + "; ".join(missing_pr_fields)
                    + ". Next actor: agent."
                ),
            }
    elif disposition == "needs_experiment":
        if not missing_evidence:
            return 1, {
                "status": "edit_gate_failed",
                "disposition": disposition,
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

    if disposition == "ready_edit":
        if matching_pr is not None:
            url = matching_pr["url"]
            num = matching_pr["number"]
            return 0, {
                "status": "completed",
                "disposition": disposition,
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
            artifact_diff=artifact_diff,
            regression_check=regression_check,
            receipt=receipt,
            related_issue=matching_issue,
            marker=marker,
        )

        if not publish_authorized:
            approval_request = _render_approval_request(
                kind="pr",
                repo=owning_repo,
                skill_name=skill_name,
                title=title,
                branch=branch_name,
                base=base_branch,
                artifact_diff=artifact_diff,
                regression_check=regression_check,
                missing_evidence="",
                related_issue=matching_issue,
            )
            return 1, {
                "status": "approval_required",
                "disposition": disposition,
                "action": "request_pr_approval",
                "approval_scope": "skill_publication",
                "application_goal_approval_separate": True,
                "target_skill": skill_name,
                "owning_repo": owning_repo,
                "owning_repo_source": repo_info["source"],
                "feedback_key": feedback_key,
                "reused_existing": False,
                "related_issue": matching_issue,
                "link": matching_issue["url"] if matching_issue else None,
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
                    f"Tested `{skill_name}` edit passed edit-gate for `{owning_repo}`; "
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
            "action": "opened_pr",
            "target_skill": skill_name,
            "owning_repo": owning_repo,
            "owning_repo_source": repo_info["source"],
            "feedback_key": feedback_key,
            "reused_existing": False,
            "related_issue": matching_issue,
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
        missing_evidence=missing_evidence,
        artifact_diff=artifact_diff,
        marker=marker,
    )

    if not publish_authorized:
        approval_request = _render_approval_request(
            kind="issue",
            repo=owning_repo,
            skill_name=skill_name,
            title=title,
            branch=None,
            base=None,
            artifact_diff=artifact_diff,
            regression_check="",
            missing_evidence=missing_evidence,
            related_issue=None,
        )
        return 1, {
            "status": "approval_required",
            "disposition": disposition,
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
        "action": "opened_issue",
        "target_skill": skill_name,
        "owning_repo": owning_repo,
        "owning_repo_source": repo_info["source"],
        "feedback_key": feedback_key,
        "reused_existing": False,
        "missing_evidence": missing_evidence,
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
