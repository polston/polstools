"""Repo-local guidance discovery, proposal, and storage seam for sparring-skills.

Keeps repo- or domain-specific lessons inside the target repository (never in
upstream global skills) while leaving a clean backend interface for a future
memory service. Uses only the Python standard library.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
if str(PLUGIN_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "bin"))

from repo_privacy_audit import DEFAULT_CATEGORIES  # noqa: E402

DEFAULT_LOCAL_GUIDANCE_PATH = ".agents/local-lessons.md"
DEFAULT_DEDUP_MARKER_PREFIX = "local-lesson-key:"
DEFAULT_MAX_BYTES = 32768
_MARKER_RE_TEMPLATE = r"<!--\s*{prefix}\s*([A-Za-z0-9_.:/-]+)\s*-->"
_SECTION_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)


def _sanitize_id(raw: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", str(raw or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "lesson"


def _normalize_title(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip().lower())


def _check_contained_no_symlink(workspace_root: Path, candidate: Path) -> Path:
    """Resolve candidate relative to workspace_root and refuse escapes or symlinks."""
    root = workspace_root.resolve()
    raw_target = candidate if candidate.is_absolute() else (root / candidate)

    # Walk lexical parents inside root before resolving to catch symlinks on any segment.
    try:
        rel = raw_target.relative_to(root) if raw_target.is_absolute() else candidate
    except ValueError:
        resolved = raw_target.resolve()
        try:
            rel = resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("local guidance path must stay inside the target repository") from exc

    cur = root
    for part in rel.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("local guidance path must not traverse above the target repository")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"local guidance path refuses symlink component: {part!r}")

    resolved_target = cur.resolve()
    try:
        resolved_target.relative_to(root)
    except ValueError as exc:
        raise ValueError("local guidance path escapes the target repository") from exc
    return resolved_target


def discover_local_guidance_targets(
    workspace_dir: Path,
    *,
    default_path: str = DEFAULT_LOCAL_GUIDANCE_PATH,
) -> dict:
    """Inspect a target repository read-only for existing guidance files."""
    root = Path(workspace_dir).resolve()
    if not root.is_dir():
        raise ValueError("workspace_dir must be an existing directory")

    discovered: list[dict] = []
    seen: set[str] = set()

    def _add(rel_path: Path, kind: str) -> None:
        rel_posix = rel_path.as_posix()
        if rel_posix in seen:
            return
        full = root / rel_path
        if full.is_symlink() or not full.is_file():
            return
        try:
            full.resolve().relative_to(root)
        except ValueError:
            return
        seen.add(rel_posix)
        discovered.append(
            {
                "relative_path": rel_posix,
                "kind": kind,
                "bytes": full.stat().st_size,
            }
        )

    for top_name in ("AGENTS.md", "CLAUDE.md"):
        _add(Path(top_name), "repo_standing_instructions")

    default_rel = Path(default_path)
    _add(default_rel, "dedicated_local_lessons")

    for subdir, kind in (
        (Path(".agents") / "rules", "repo_agent_rules"),
        (Path(".agents") / "guidance", "repo_agent_guidance"),
        (Path("docs"), "repo_docs_guidance"),
    ):
        folder = root / subdir
        if not folder.is_dir() or folder.is_symlink():
            continue
        for md in sorted(folder.glob("*.md")):
            if kind == "repo_docs_guidance" and not re.search(
                r"(?:guide|guidance|convention|agents|rules|lessons)", md.name, re.IGNORECASE
            ):
                continue
            _add(md.relative_to(root), kind)

    has_agents = any(item["relative_path"] == "AGENTS.md" for item in discovered)
    has_claude = any(item["relative_path"] == "CLAUDE.md" for item in discovered)
    has_default = any(item["relative_path"] == default_rel.as_posix() for item in discovered)

    if has_default:
        recommended = default_rel.as_posix()
        recommendation_reason = (
            f"Target repository already has `{recommended}` for repo-local sparring lessons."
        )
    elif has_agents:
        recommended = default_rel.as_posix()
        recommendation_reason = (
            f"Keep durable standing repo rules in `AGENTS.md` (and `CLAUDE.md` if paired) "
            f"or place skill-specific repo reminders in `{recommended}`."
            if has_claude
            else f"Keep durable standing repo rules in `AGENTS.md` or place skill-specific repo reminders in `{recommended}`."
        )
    else:
        recommended = default_rel.as_posix()
        recommendation_reason = (
            f"No existing repo guidance file was detected; `{recommended}` keeps repo-local lessons isolated."
        )

    return {
        "existing_targets": discovered,
        "recommended_target": recommended,
        "recommendation_reason": recommendation_reason,
        "has_paired_agents_claude": has_agents and has_claude,
    }


def scan_local_lesson_privacy(fields: dict[str, str], extra_patterns: list[str] | None = None) -> list[dict]:
    """Scan local lesson fields for secrets or private patterns without echoing values."""
    compiled_privacy = [(name, re.compile(pattern)) for name, pattern, _ in DEFAULT_CATEGORIES]
    compiled_extra = [
        (f"forbidden_pattern_{idx}", re.compile(pat))
        for idx, pat in enumerate(extra_patterns or [], 1)
    ]
    findings: list[dict] = []
    for field_name, text in fields.items():
        if not text:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            matched_default = False
            for cat_name, regex in compiled_privacy:
                if regex.search(line):
                    matched_default = True
                    findings.append({"field": field_name, "line": line_no, "category": cat_name})
            if not matched_default:
                for cat_name, regex in compiled_extra:
                    if regex.search(line):
                        findings.append({"field": field_name, "line": line_no, "category": cat_name})
                        break
    return findings


@dataclass(frozen=True)
class LocalLessonEntry:
    lesson_id: str
    title: str
    applies_when: str
    guidance: str
    skill_name: str | None = None
    evidence_ref: str | None = None
    scope: str = "repo_local"

    def normalized(self) -> "LocalLessonEntry":
        if self.scope != "repo_local":
            raise ValueError(f"LocalLessonEntry requires scope='repo_local', got {self.scope!r}")
        title = (self.title or "").strip()
        applies_when = (self.applies_when or "").strip()
        guidance = (self.guidance or "").strip()
        if not title:
            raise ValueError("LocalLessonEntry requires a non-empty title")
        if not guidance:
            raise ValueError("LocalLessonEntry requires non-empty guidance")
        if not applies_when:
            applies_when = "When working in this repository."
        lid = _sanitize_id(self.lesson_id or title)
        skill = (self.skill_name or "").strip() or None
        ev = (self.evidence_ref or "").strip() or None
        return LocalLessonEntry(
            lesson_id=lid,
            title=title,
            applies_when=applies_when,
            guidance=guidance,
            skill_name=skill,
            evidence_ref=ev,
            scope="repo_local",
        )

    def to_dict(self) -> dict:
        return asdict(self)


class LocalGuidanceStore(ABC):
    """Abstract seam for repo-local guidance (file-backed now; memory-service ready)."""

    backend_name: str = "abstract"

    @abstractmethod
    def list_lessons(self, skill_name: str | None = None) -> list[dict]:
        raise NotImplementedError

    @abstractmethod
    def find_duplicate(self, entry: LocalLessonEntry) -> dict | None:
        raise NotImplementedError

    @abstractmethod
    def record_lesson(self, entry: LocalLessonEntry, *, dry_run: bool = True) -> dict:
        raise NotImplementedError


class MarkdownFileGuidanceStore(LocalGuidanceStore):
    """Stores repo-local lessons in a Markdown file inside the target repository."""

    backend_name = "file"

    def __init__(
        self,
        workspace_root: Path,
        target_path: Path | str = DEFAULT_LOCAL_GUIDANCE_PATH,
        *,
        dedup_marker_prefix: str = DEFAULT_DEDUP_MARKER_PREFIX,
        max_bytes: int = DEFAULT_MAX_BYTES,
        owning_plugin_repo_root: Path | None = None,
        forbidden_patterns: list[str] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        if not self.workspace_root.is_dir():
            raise ValueError("workspace_dir must be an existing directory")
        self.owning_plugin_repo_root = (
            Path(owning_plugin_repo_root).resolve() if owning_plugin_repo_root is not None else None
        )
        self.path = _check_contained_no_symlink(self.workspace_root, Path(target_path))
        self.relative_path = self.path.relative_to(self.workspace_root).as_posix()
        self.dedup_marker_prefix = dedup_marker_prefix
        self.max_bytes = int(max_bytes)
        self.forbidden_patterns = list(forbidden_patterns or [])
        if (
            self.owning_plugin_repo_root is not None
            and self.workspace_root != self.owning_plugin_repo_root
        ):
            try:
                self.path.relative_to(self.owning_plugin_repo_root)
            except ValueError:
                pass
            else:
                raise ValueError(
                    "refusing to write repo-local lesson from another workspace into the plugin repository"
                )

    def _marker(self, lesson_id: str) -> str:
        return f"<!-- {self.dedup_marker_prefix} {lesson_id} -->"

    def _parse_entries(self, text: str) -> list[dict]:
        marker_re = re.compile(
            _MARKER_RE_TEMPLATE.format(prefix=re.escape(self.dedup_marker_prefix)),
            re.IGNORECASE,
        )
        entries: list[dict] = []
        blocks = re.split(r"(?=^###\s+)", text or "", flags=re.MULTILINE)
        for block in blocks:
            m_title = _SECTION_HEADING_RE.search(block)
            if not m_title:
                continue
            title = m_title.group(1).strip()
            m_key = marker_re.search(block)
            lesson_id = m_key.group(1).strip().lower() if m_key else _sanitize_id(title)
            m_skill = re.search(r"^- \*\*Skill:\*\*\s*`?([^`\n]+?)`?\s*$", block, re.MULTILINE)
            skill = m_skill.group(1).strip() if m_skill else None
            entries.append(
                {
                    "lesson_id": lesson_id,
                    "title": title,
                    "skill_name": skill,
                    "relative_path": self.relative_path,
                }
            )
        return entries

    def list_lessons(self, skill_name: str | None = None) -> list[dict]:
        if not self.path.is_file():
            return []
        entries = self._parse_entries(self.path.read_text(encoding="utf-8"))
        if skill_name:
            target = skill_name.strip().lower()
            entries = [e for e in entries if (e.get("skill_name") or "").lower() == target]
        return entries

    def find_duplicate(self, entry: LocalLessonEntry) -> dict | None:
        norm = entry.normalized()
        norm_title = _normalize_title(norm.title)
        for existing in self.list_lessons():
            if existing["lesson_id"] == norm.lesson_id:
                return {**existing, "match_reason": "lesson_id"}
            if _normalize_title(existing["title"]) == norm_title:
                return {**existing, "match_reason": "normalized_title"}
        return None

    def render_entry_markdown(self, entry: LocalLessonEntry) -> str:
        norm = entry.normalized()
        lines = [
            f"### {norm.title}",
            self._marker(norm.lesson_id),
            f"- **Scope:** `{norm.scope}`",
        ]
        if norm.skill_name:
            lines.append(f"- **Skill:** `{norm.skill_name}`")
        lines.append(f"- **Applies when:** {norm.applies_when}")
        lines.append(f"- **Guidance:** {norm.guidance}")
        if norm.evidence_ref:
            lines.append(f"- **Evidence:** {norm.evidence_ref}")
        return "\n".join(lines) + "\n"

    def record_lesson(self, entry: LocalLessonEntry, *, dry_run: bool = True) -> dict:
        norm = entry.normalized()
        privacy_findings = scan_local_lesson_privacy(
            {
                "title": norm.title,
                "applies_when": norm.applies_when,
                "guidance": norm.guidance,
                "evidence_ref": norm.evidence_ref or "",
            },
            extra_patterns=self.forbidden_patterns,
        )
        if privacy_findings:
            return {
                "status": "blocked_private_content",
                "written": False,
                "dry_run": dry_run,
                "backend": self.backend_name,
                "relative_path": self.relative_path,
                "privacy_findings": privacy_findings,
                "entry": norm.to_dict(),
            }

        dup = self.find_duplicate(norm)
        if dup is not None:
            return {
                "status": "duplicate_existing",
                "written": False,
                "dry_run": dry_run,
                "backend": self.backend_name,
                "relative_path": self.relative_path,
                "duplicate": dup,
                "entry": norm.to_dict(),
            }

        block = self.render_entry_markdown(norm)
        existing_text = self.path.read_text(encoding="utf-8") if self.path.is_file() else ""
        if existing_text.strip():
            new_text = existing_text.rstrip() + "\n\n" + block
        else:
            header = (
                "# Repo-Local Guidance Lessons\n\n"
                "Project-specific lessons kept in this repository rather than global skills.\n\n"
            )
            new_text = header + block

        after_bytes = len(new_text.encode("utf-8"))
        if after_bytes > self.max_bytes:
            return {
                "status": "blocked_size_cap",
                "written": False,
                "dry_run": dry_run,
                "backend": self.backend_name,
                "relative_path": self.relative_path,
                "after_bytes": after_bytes,
                "max_bytes": self.max_bytes,
                "entry": norm.to_dict(),
            }

        if not dry_run:
            # Re-verify containment & no-symlink immediately before writing.
            _check_contained_no_symlink(self.workspace_root, self.path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(new_text, encoding="utf-8", newline="\n")

        return {
            "status": "recorded" if not dry_run else "proposed",
            "written": not dry_run,
            "dry_run": dry_run,
            "backend": self.backend_name,
            "relative_path": self.relative_path,
            "after_bytes": after_bytes,
            "max_bytes": self.max_bytes,
            "rendered_markdown": block,
            "entry": norm.to_dict(),
        }


def resolve_guidance_store(
    workspace_dir: Path,
    *,
    backend: str | None = None,
    target_path: Path | str | None = None,
    config: dict | None = None,
    owning_plugin_repo_root: Path | None = None,
    forbidden_patterns: list[str] | None = None,
) -> LocalGuidanceStore:
    """Resolve the configured repo-local guidance backend."""
    cfg = dict(config or {})
    chosen = (backend or cfg.get("backend") or "file").strip().lower()
    if chosen == "memory_service":
        raise ValueError("memory_service backend is not configured")
    if chosen != "file":
        raise ValueError(f"unsupported local_guidance backend: {chosen!r}")

    chosen_path = target_path if target_path is not None else cfg.get("default_path", DEFAULT_LOCAL_GUIDANCE_PATH)
    return MarkdownFileGuidanceStore(
        workspace_root=Path(workspace_dir),
        target_path=chosen_path,
        dedup_marker_prefix=str(cfg.get("dedup_marker_prefix") or DEFAULT_DEDUP_MARKER_PREFIX),
        max_bytes=int(cfg.get("max_bytes") or DEFAULT_MAX_BYTES),
        owning_plugin_repo_root=owning_plugin_repo_root,
        forbidden_patterns=forbidden_patterns,
    )
