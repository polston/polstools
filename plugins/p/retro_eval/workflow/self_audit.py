"""Local evaluator self-audit and lightweight due-followup nudge state.

Everything stays strictly inside the private local workflow store outside Git.
No background daemon or external network call is used; the statusline or CLI
evaluates stored due timestamps on read.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile

from .pilot_followup import followups as pilot_followups
from .records import canonical, strict_loads, timestamp, utc_now
from .recurring import followups as recurring_followups, local_attention
from .runner import Runner

NUDGE_FILENAME = "nudge-state.json"
CONFIRMED_STATES = frozenset({"adopted", "provisional", "active"})
DISMISSED_STATES = frozenset({"dismissed"})
CLOSED_PILOT_DISPOSITIONS = frozenset({"keep", "revert", "retired"})
ACTIVE_ATTENTION_STATES = frozenset({"ready_for_review", "waiting_for_due_time"})


def _candidate_categories(store, *, runs=None):
    """Map candidate keys to their detector category across stored runs."""
    mapping = {}
    if runs is None:
        runs = Runner(store).list_runs()
    for run in runs:
        for op in run.get("operations", ()):
            if op.get("state") != "completed":
                continue
            if not str(op.get("unit_key", "")).startswith("source:"):
                continue
            ref = (op.get("result") or {}).get("artifact_ref")
            if not isinstance(ref, dict):
                continue
            try:
                data, _ = store.read_artifact(ref)
                payload = strict_loads(data)
            except Exception:
                continue
            for pack in payload.get("packs") or ():
                for candidate in pack.get("candidates") or ():
                    key = candidate.get("key")
                    category = candidate.get("category")
                    if isinstance(key, str) and key and isinstance(category, str) and category:
                        mapping[key] = category
    return mapping


def audit_detectors(store, *, min_judged=3, noise_threshold=0.50, runs=None):
    """Measure observed confirmation precision per detector category locally.

    Flags known detector categories whose confirmed / (confirmed + dismissed)
    rate falls below ``noise_threshold`` once at least ``min_judged`` candidates
    have been judged. Retired rules and unmapped (``unknown``) manual decisions
    do not count as detector false positives.
    """
    with store.read_snapshot():
        categories_by_key = _candidate_categories(store, runs=runs)
        tallies = {}
        for record in store.heads(kind="decision", study_scope="recurring"):
            state, key, metadata_issues = local_attention(record)
            if metadata_issues or not key:
                continue
            category = categories_by_key.get(key, "unknown")
            bucket = tallies.setdefault(
                category, {"confirmed": 0, "dismissed": 0, "snoozed": 0, "retired": 0}
            )
            if state in CONFIRMED_STATES:
                bucket["confirmed"] += 1
            elif state in DISMISSED_STATES:
                bucket["dismissed"] += 1
            elif state == "snoozed":
                bucket["snoozed"] += 1
            elif state == "retired":
                bucket["retired"] += 1

    categories = {}
    noisy = []
    for category, counts in sorted(tallies.items()):
        judged = counts["confirmed"] + counts["dismissed"]
        raw_precision = (counts["confirmed"] / judged) if judged else None
        precision = round(raw_precision, 4) if raw_precision is not None else None
        is_noisy = bool(
            category != "unknown"
            and judged >= min_judged
            and raw_precision is not None
            and raw_precision < noise_threshold
        )
        if is_noisy:
            noisy.append(category)
        categories[category] = {
            **counts,
            "judged": judged,
            "precision": precision,
            "noisy": is_noisy,
        }
    return {
        "schema_version": 1,
        "min_judged": min_judged,
        "noise_threshold": noise_threshold,
        "categories": categories,
        "noisy_categories": noisy,
    }


def format_nudge_badge(due_count, noisy_count):
    parts = []
    if due_count > 0:
        parts.append(f"{due_count} due")
    if noisy_count > 0:
        parts.append(f"{noisy_count} noisy")
    return f"[{', '.join(parts)}]" if parts else ""


def nudge_state(
    store,
    *,
    now=None,
    min_judged=3,
    noise_threshold=0.50,
    rec_items=None,
    pil_items=None,
    audit=None,
):
    """Compute due follow-up timers and noisy-detector alerts from the local store."""
    now_iso = now or utc_now()
    current = timestamp(now_iso)
    if rec_items is None or pil_items is None or audit is None:
        with store.read_snapshot():
            if rec_items is None:
                rec_items = recurring_followups(store, now=now_iso)
            if pil_items is None:
                pil_items = pilot_followups(store, now=now_iso)
            if audit is None:
                audit = audit_detectors(
                    store, min_judged=min_judged, noise_threshold=noise_threshold
                )

    due_timestamps = []
    for item in rec_items:
        if item.get("attention_status") not in ACTIVE_ATTENTION_STATES:
            continue
        due_at = item.get("due_at")
        if isinstance(due_at, str) and due_at.strip():
            due_timestamps.append(due_at)
    for item in pil_items:
        if item.get("disposition") in CLOSED_PILOT_DISPOSITIONS:
            continue
        if not item.get("current_applicability", {}).get("current", True):
            continue
        due_at = item.get("due_at")
        if isinstance(due_at, str) and due_at.strip():
            due_timestamps.append(due_at)

    due_timestamps.sort(key=timestamp)
    due_count = sum(1 for ts in due_timestamps if timestamp(ts) <= current)
    upcoming = [ts for ts in due_timestamps if timestamp(ts) > current]
    noisy_categories = audit["noisy_categories"]
    badge = format_nudge_badge(due_count, len(noisy_categories))
    return {
        "schema_version": 1,
        "initialized": True,
        "checked_at": now_iso,
        "due_count": due_count,
        "due_timestamps": due_timestamps,
        "next_due_at": upcoming[0] if upcoming else None,
        "noisy_categories": noisy_categories,
        "badge": badge,
    }


def write_nudge_cache(store, *, now=None):
    """Atomically write the lightweight, content-free nudge cache beside the store."""
    try:
        state = nudge_state(store, now=now)
        cache_path = Path(store.root) / NUDGE_FILENAME
        if cache_path.is_symlink():
            return None
        payload = {
            "schema_version": 1,
            "updated_at": state["checked_at"],
            "due_timestamps": state["due_timestamps"],
            "noisy_categories": state["noisy_categories"],
        }
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd, temp_name = tempfile.mkstemp(
            prefix="." + NUDGE_FILENAME + ".", suffix=".tmp", dir=cache_path.parent
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
            try:
                os.chmod(temp_name, 0o600)
            except OSError:
                pass
            if cache_path.is_symlink():
                os.unlink(temp_name)
                return None
            os.replace(temp_name, cache_path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return cache_path
    except Exception:
        return None
