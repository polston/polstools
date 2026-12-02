"""Self-contained interactive HTML report renderer for building-evals (stdlib only, zero external assets)."""
from __future__ import annotations

import html
import json


def _esc(text: object) -> str:
    return html.escape(str(text), quote=True)


def _safe_json_for_script(obj: object) -> str:
    return (
        json.dumps(obj, sort_keys=True)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _pct(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"{val * 100:.1f}%"


def _signed_pct(val: float | None) -> str:
    if val is None:
        return "n/a"
    sign = "+" if val > 0 else ""
    return f"{sign}{val * 100:.1f} pts"


def _odds_phrase(p: float) -> str:
    if p <= 0.001:
        return "less than 1 in 1,000"
    if p >= 0.99:
        return "basically a coin flip (~100%)"
    one_in = round(1.0 / p)
    if one_in <= 1:
        return f"about {p * 100:.0f}% of the time"
    return f"about 1 in {one_in} times ({p * 100:.1f}%)"


def _build_plain_tldr(scored: dict, sanity_gate: dict | None, weak_recall: float | None) -> tuple[str, str, str]:
    verdict = scored["verdict"]
    all_s = scored["splits"]["all"]
    ho_s = scored["splits"]["heldout"]
    gr = scored["guardrails"]
    p_all = all_s["pooled_fisher_p"]
    case_sf = all_s["case_level_sign_flip"]

    what_happened = (
        f"The new version (Arm B) caught {_pct(all_s['arm_b_rate'])} of bugs vs. "
        f"{_pct(all_s['arm_a_rate'])} for the old version (Arm A) — a {_signed_pct(all_s['delta'])} change "
        f"({all_s['improved']} bugs improved, {all_s['tied']} tied, {all_s['regressed']} got worse)."
    )
    if ho_s.get("n_defects", 0) > 0:
        what_happened += f" On unseen hold-out tests, the change was {_signed_pct(ho_s['delta'])}."

    luck_line = (
        f"If Old and New were actually identical, random luck alone would create a gap this big "
        f"{_odds_phrase(p_all)} across all runs (and {_odds_phrase(case_sf['p_two_sided'])} when each test case gets one equal vote). "
        f"The standard bar to call a win 'proven' is under 5% (less than 1 in 20)."
    )

    gate_failed = (
        (sanity_gate is not None and not sanity_gate.get("passed", True))
        or (sanity_gate is None and weak_recall is not None and weak_recall >= 0.85)
    )
    if gate_failed:
        next_step = (
            "Fix the benchmark first: at least one test-quality or ceiling check failed below, "
            "so you shouldn't trust this score to make a ship/no-ship decision yet."
        )
    elif verdict == "supported":
        next_step = (
            "Looks solid to keep: New beat Old on unseen tests, cleared the <5% luck bar, "
            "and kept false alarms clean."
        )
    elif verdict == "directional_positive":
        next_step = (
            "Promising, not proven yet: New looks better with zero regressions, but the luck chance is still above 5%. "
            "Add more distinct test cases (use the simulator in Section 5 to see how many) before calling it a proven win."
        )
    elif verdict == "underpowered":
        next_step = (
            "Too few runs to judge anything: you didn't run enough retries per case yet. "
            "Run at least the minimum required retries per arm before drawing any conclusion."
        )
    elif verdict == "regression":
        next_step = (
            "Do NOT ship this change: either bug-catching dropped or safety guardrails regressed "
            f"({'; '.join(gr.get('issues') or ['recall dropped'])})."
        )
    else:
        next_step = (
            "No clear win yet: either the difference looks like random noise or unseen hold-out tests didn't improve. "
            "Inspect the per-bug table in Section 6 to diagnose why before iterating."
        )
    return what_happened, luck_line, next_step


def _render_ceiling_gauge_svg(
    scored: dict,
    sanity_gate: dict | None,
    weak_recall: float | None = None,
) -> str:
    all_s = scored["splits"]["all"]
    markers: list[tuple[str, float, str]] = [
        ("Always says OK", 0.0, "#64748b"),
        ("Old (Arm A)", all_s["arm_a_rate"], "#38bdf8"),
        ("New (Arm B)", all_s["arm_b_rate"], "#34d399"),
        ("Perfect (100%)", 1.0, "#a78bfa"),
    ]
    max_weak = 0.85
    eff_weak = weak_recall
    if sanity_gate:
        bl = sanity_gate.get("baselines") or {}
        if "weak_recall" in bl and bl["weak_recall"] is not None:
            eff_weak = float(bl["weak_recall"])
        max_weak = float(bl.get("max_weak_recall", 0.85))
    if eff_weak is not None:
        markers.append(("Weak Baseline", float(eff_weak), "#f59e0b"))

    w, h = 680, 134
    pad_l, pad_r = 56, 56
    track_w = w - pad_l - pad_r
    y_track = 68
    sat_x = pad_l + max_weak * track_w

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Benchmark difficulty and ceiling saturation gauge">',
        f'<rect x="{pad_l}" y="{y_track - 8}" width="{track_w}" height="16" rx="8" fill="#1e293b"/>',
        f'<rect x="{sat_x:.1f}" y="{y_track - 12}" width="{pad_l + track_w - sat_x:.1f}" height="24" rx="4" fill="#ef4444" fill-opacity="0.22" stroke="#ef4444" stroke-dasharray="4 3"/>',
        f'<text x="{(sat_x + pad_l + track_w) / 2:.1f}" y="{y_track - 18}" text-anchor="middle" fill="#fca5a5" font-size="10">Too easy (&gt;={int(max_weak * 100)}%)</text>',
    ]
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * track_w
        parts.append(f'<line x1="{tx:.1f}" y1="{y_track + 10}" x2="{tx:.1f}" y2="{y_track + 16}" stroke="#475569"/>')
        parts.append(f'<text x="{tx:.1f}" y="{y_track + 28}" text-anchor="middle" fill="#94a3b8" font-size="10">{tick}%</text>')

    markers.sort(key=lambda m: m[1])
    for idx, (label, rate, color) in enumerate(markers):
        mx = pad_l + max(0.0, min(1.0, rate)) * track_w
        above = (idx % 2 == 0)
        ly = y_track - 26 if above else y_track + 48
        parts.append(f'<line x1="{mx:.1f}" y1="{y_track}" x2="{mx:.1f}" y2="{ly + (4 if above else -11):.1f}" stroke="{color}" stroke-width="1.5"/>')
        parts.append(f'<circle cx="{mx:.1f}" cy="{y_track}" r="6" fill="{color}" stroke="#0f172a" stroke-width="2"/>')
        parts.append(
            f'<text x="{mx:.1f}" y="{ly}" text-anchor="middle" fill="{color}" font-size="11" font-weight="600">'
            f'{_esc(label)} ({rate * 100:.1f}%)</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _render_forest_plot_svg(scored: dict) -> str:
    splits = scored["splits"]
    rows = []
    for key, label in (("all", "All Tests"), ("dev", "Practice (Dev)"), ("heldout", "Unseen (Held-out)")):
        s = splits.get(key) or {}
        if s.get("n_defects", 0) > 0:
            rows.append((label, s))

    w = 680
    row_h = 58
    h = 40 + len(rows) * row_h + 24
    pad_l, pad_r = 128, 162
    plot_w = w - pad_l - pad_r

    parts = [f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Practice vs Unseen score ranges">']
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * plot_w
        parts.append(f'<line x1="{tx:.1f}" y1="24" x2="{tx:.1f}" y2="{h - 24}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="{tx:.1f}" y="{h - 8}" text-anchor="middle" fill="#94a3b8" font-size="10">{tick}%</text>')

    label_x = pad_l + plot_w + 10
    for idx, (label, s) in enumerate(rows):
        y0 = 42 + idx * row_h
        parts.append(f'<text x="10" y="{y0 + 8}" fill="#e2e8f0" font-size="12" font-weight="600">{_esc(label)}</text>')
        parts.append(
            f'<text x="10" y="{y0 + 23}" fill="#94a3b8" font-size="10">'
            f'{s["n_cases"]} cases, {s["n_defects"]} bugs ({_signed_pct(s["delta"])})</text>'
        )
        for offset, rate_key, ci_key, color, arm_lbl in (
            (0, "arm_a_rate", "arm_a_wilson_95ci", "#38bdf8", "Old"),
            (18, "arm_b_rate", "arm_b_wilson_95ci", "#34d399", "New"),
        ):
            y = y0 + offset
            lo, hi = s[ci_key]
            r = s[rate_key]
            x_lo = pad_l + lo * plot_w
            x_hi = pad_l + hi * plot_w
            x_r = pad_l + r * plot_w
            parts.append(f'<line x1="{x_lo:.1f}" y1="{y}" x2="{x_hi:.1f}" y2="{y}" stroke="{color}" stroke-width="3.5" stroke-linecap="round"/>')
            parts.append(f'<circle cx="{x_r:.1f}" cy="{y}" r="4.5" fill="{color}" stroke="#0f172a" stroke-width="1.5"/>')
            parts.append(
                f'<text x="{label_x:.1f}" y="{y + 3.5}" fill="{color}" font-size="10">'
                f'{arm_lbl}: {r * 100:.1f}% (range {lo * 100:.0f}–{hi * 100:.0f}%)</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


def _render_fisher_histogram_svg(fisher_dist: dict) -> str:
    bins = fisher_dist.get("bins") or []
    w, h = 420, 215
    pad_l, pad_r, pad_t, pad_b = 42, 16, 28, 38
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_p = max((b["prob"] for b in bins), default=1.0) or 1.0
    n = max(1, len(bins))
    bar_w = max(2.0, plot_w / n - 1.5)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Coin-flip luck distribution (Fisher exact test)">',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" stroke="#475569"/>',
        f'<text x="{pad_l}" y="16" fill="#cbd5e1" font-size="10.5">Actual Old hits: {fisher_dist.get("observed_x")} (red) | Expected if identical: {fisher_dist.get("expected_x")}</text>',
    ]
    for i, b in enumerate(bins):
        bx = pad_l + i * (plot_w / n)
        bh = (b["prob"] / max_p) * plot_h
        by = pad_t + plot_h - bh
        if b["is_observed"]:
            fill = "#f43f5e"
        elif b["in_tail"]:
            fill = "#f59e0b"
        else:
            fill = "#334155"
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.0, bh):.1f}" fill="{fill}" rx="1">'
            f'<title>If Old got {b["x"]} hits: {b["prob"] * 100:.2f}% chance ({"counts toward luck %" if b["in_tail"] else "ordinary luck"})</title></rect>'
        )
        if b["is_observed"]:
            parts.append(f'<text x="{bx + bar_w / 2:.1f}" y="{max(pad_t + 10, by - 4):.1f}" text-anchor="middle" fill="#fda4af" font-size="10" font-weight="700">you</text>')
    if bins:
        step = max(1, len(bins) // 6)
        for i in range(0, len(bins), step):
            bx = pad_l + i * (plot_w / n) + bar_w / 2
            parts.append(f'<text x="{bx:.1f}" y="{h - 17}" text-anchor="middle" fill="#94a3b8" font-size="9">{bins[i]["x"]}</text>')
    p_pct = (fisher_dist.get("p_two_sided") or 0.0) * 100
    if fisher_dist.get("window_clipped") and not fisher_dist.get("observed_in_window", True):
        caption = f"Center shown; your score ({fisher_dist.get('observed_x')}) is way out in the rare tail (luck = {p_pct:.2f}%)"
    elif fisher_dist.get("window_clipped"):
        caption = f"Zoomed center window (total colored tail luck = {p_pct:.1f}%)"
    else:
        caption = f"Colored bars (yellow + red) add up to {p_pct:.1f}% luck chance (goal: < 5%)"
    parts.append(f'<text x="{pad_l + plot_w / 2:.1f}" y="{h - 3}" text-anchor="middle" fill="#94a3b8" font-size="9">{_esc(caption)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _render_case_deltas_svg(scored: dict) -> str:
    cases = scored["splits"]["all"].get("per_case_deltas") or []
    w = 420
    row_h = 26
    h = max(145, 38 + len(cases) * row_h + 26)
    pad_l, pad_r, gutter = 148, 12, 50
    plot_w = w - pad_l - pad_r - 2 * gutter
    mid_x = pad_l + gutter + plot_w / 2
    max_abs = max((abs(c["mean_delta"]) for c in cases), default=0.25)
    scale = max(0.25, max_abs)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Case-by-case win or loss chart">',
        f'<line x1="{mid_x:.1f}" y1="22" x2="{mid_x:.1f}" y2="{h - 22}" stroke="#64748b" stroke-dasharray="3 3"/>',
        f'<text x="{mid_x - 10:.1f}" y="14" text-anchor="end" fill="#fca5a5" font-size="9.5">&larr; Old better</text>',
        f'<text x="{mid_x + 10:.1f}" y="14" text-anchor="start" fill="#6ee7b7" font-size="9.5">New better &rarr;</text>',
    ]
    for idx, c in enumerate(cases):
        y = 32 + idx * row_h
        d = c["mean_delta"]
        bw = (abs(d) / scale) * (plot_w / 2)
        bx = mid_x if d >= 0 else mid_x - bw
        fill = "#34d399" if d > 0 else ("#f43f5e" if d < 0 else "#64748b")
        lbl = c["case"] if len(c["case"]) <= 20 else c["case"][:19] + "…"
        parts.append(f'<text x="{pad_l - 6}" y="{y + 12}" text-anchor="end" fill="#cbd5e1" font-size="10">{_esc(lbl)}</text>')
        parts.append(f'<rect x="{bx:.1f}" y="{y + 2}" width="{max(2.0, bw):.1f}" height="14" rx="3" fill="{fill}"/>')
        tx = (bx + bw + 4) if d >= 0 else (bx - 4)
        anchor = "start" if d >= 0 else "end"
        parts.append(f'<text x="{tx:.1f}" y="{y + 12}" text-anchor="{anchor}" fill="{fill}" font-size="10">{_signed_pct(d)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render_html_report(
    scored: dict,
    *,
    fisher_dist: dict,
    sanity_gate: dict | None = None,
    weak_recall: float | None = None,
    title: str = "Evaluation Report",
) -> str:
    """Render a zero-dependency interactive HTML report explaining eval scores, power, and presumptions."""
    verdict = scored["verdict"]
    verdict_labels = {
        "supported": ("Proven Win", "badge-good"),
        "directional_positive": ("Promising — Needs More Data", "badge-warn"),
        "inconclusive": ("Inconclusive / Noise", "badge-muted"),
        "underpowered": ("Too Few Runs", "badge-bad"),
        "regression": ("Regression — Do Not Ship", "badge-bad"),
    }
    verdict_human, badge_class = verdict_labels.get(verdict, (verdict, "badge-muted"))

    all_s = scored["splits"]["all"]
    ho_s = scored["splits"]["heldout"]
    gr = scored["guardrails"]
    case_sf = all_s["case_level_sign_flip"]
    sf_method_label = "Exact" if case_sf.get("method") == "exact" else "Monte Carlo"
    warnings = scored.get("presumption_warnings") or []
    what_happened, luck_line, next_step = _build_plain_tldr(scored, sanity_gate, weak_recall)

    # Build presumption, sanity-gate, and guardrail audit items
    audit_items = []
    if sanity_gate is not None:
        for check_name, passed in (sanity_gate.get("checks") or {}).items():
            if not passed:
                audit_items.append(
                    f'<li class="audit-fail"><strong>Benchmark sanity check failed:</strong> <code>{_esc(check_name)}</code> — fix the test suite before trusting scores.</li>'
                )
    elif weak_recall is not None and weak_recall >= 0.85:
        audit_items.append(
            f'<li class="audit-fail"><strong>Ceiling saturation:</strong> a weak/naive baseline already catches {weak_recall * 100:.1f}% (&ge; 85%), so the test is too easy to prove real skill.</li>'
        )
    for issue in gr.get("issues") or []:
        audit_items.append(f'<li class="audit-fail"><strong>Safety guardrail failed:</strong> {_esc(issue)}</li>')
    for w in warnings:
        audit_items.append(f'<li class="audit-warn"><strong>Heads up (presumption check):</strong> {_esc(w)}</li>')
    if not audit_items:
        audit_items.append('<li class="audit-ok">All automated guardrail and statistical presumption checks passed cleanly.</li>')

    # Per-defect table rows
    has_ens = "ensemble_draw" in scored
    ens_mode = scored.get("ensemble_mode", "pure")
    ens_draw = scored.get("ensemble_draw", 4)
    ens_b_key = "hybrid_ab_p_2plus" if ens_mode == "hybrid" else "arm_b_p_2plus"
    ens_label = f"{ens_draw}-Agent Team (Hybrid 2+)" if ens_mode == "hybrid" else f"{ens_draw}-Agent Team (New 2+)"

    defect_rows = []
    for row in scored["per_defect"]:
        dir_cls = {"improved": "dir-up", "regressed": "dir-down", "tied": "dir-tie"}[row["direction"]]
        split_human = "Practice" if row["split"] == "dev" else "Unseen"
        ens_cell = ""
        if has_ens:
            ens_cell = f'<td>{_pct(row.get("arm_a_p_2plus"))} &rarr; <strong>{_pct(row.get(ens_b_key))}</strong></td>'
        defect_rows.append(
            f'<tr data-split="{_esc(row["split"])}">'
            f'<td><code>{_esc(row["case"])}</code></td>'
            f'<td>{_esc(row["defect"])}</td>'
            f'<td><span class="pill pill-{_esc(row["split"])}">{split_human}</span></td>'
            f'<td>{_esc(row["arm_a"])} ({_pct(row["arm_a_rate"])})</td>'
            f'<td>{_esc(row["arm_b"])} ({_pct(row["arm_b_rate"])})</td>'
            f'<td class="{dir_cls}">{_signed_pct(row["delta"])}</td>'
            f'<td>{row["fisher_p"] * 100:.1f}% <span class="muted">(p={row["fisher_p"]:.3f})</span></td>'
            f'{ens_cell}'
            f'</tr>'
        )

    sim_init = {
        "p0": max(0.05, min(0.90, round(all_s["arm_a_rate"], 2))),
        "lift": max(0.02, min(0.40, round(max(0.05, abs(all_s["delta"])), 2))),
        "cases": max(2, min(40, all_s["n_cases"])),
        "reps": max(1, min(20, min(scored["observed_min_replicates"]["arm_a"], scored["observed_min_replicates"]["arm_b"]))),
        "icc": 0.40,
    }
    raw_payload = {"scored": scored, "sanity_gate": sanity_gate, "fisher_dist": fisher_dist}

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<style>
  :root {{
    --bg: #0b1120; --card: #111827; --border: #1f2937; --text: #e5e7eb; --muted: #94a3b8;
    --good: #34d399; --warn: #f59e0b; --bad: #f43f5e; --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.55; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 24px 20px 64px; }}
  h1 {{ margin: 0 0 6px; font-size: 1.65rem; }}
  h2 {{ margin: 0 0 8px; font-size: 1.12rem; color: #f8fafc; }}
  p.sub {{ margin: 0 0 12px; color: var(--muted); font-size: 0.9rem; }}
  .muted {{ color: var(--muted); font-size: 0.8rem; }}
  .hero {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-bottom: 18px; }}
  .tldr {{ background: #0f172a; border: 1px solid #26334a; border-left: 4px solid var(--accent); border-radius: 8px; padding: 14px 16px; margin-top: 14px; display: grid; gap: 8px; font-size: 0.94rem; }}
  .tldr strong {{ color: #f8fafc; }}
  .howto {{ background: rgba(56,189,248,0.07); border: 1px solid rgba(56,189,248,0.2); border-radius: 8px; padding: 10px 12px; margin-bottom: 12px; font-size: 0.86rem; color: #cbd5e1; }}
  .howto strong {{ color: #7dd3fc; }}
  .badge {{ display: inline-block; padding: 5px 14px; border-radius: 999px; font-weight: 700; font-size: 0.86rem; letter-spacing: 0.02em; }}
  .badge-good {{ background: rgba(52,211,153,0.16); color: var(--good); border: 1px solid rgba(52,211,153,0.4); }}
  .badge-warn {{ background: rgba(245,158,11,0.16); color: var(--warn); border: 1px solid rgba(245,158,11,0.4); }}
  .badge-bad {{ background: rgba(244,63,94,0.16); color: var(--bad); border: 1px solid rgba(244,63,94,0.4); }}
  .badge-muted {{ background: rgba(148,163,184,0.16); color: var(--muted); border: 1px solid rgba(148,163,184,0.35); }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-top: 16px; }}
  .kpi {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 12px; }}
  .kpi .k {{ font-size: 0.78rem; color: #cbd5e1; font-weight: 600; }}
  .kpi .v {{ font-size: 1.25rem; font-weight: 700; margin-top: 4px; color: #f8fafc; }}
  .kpi .s {{ font-size: 0.78rem; color: var(--muted); margin-top: 3px; }}
  .grid2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; margin-bottom: 16px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }}
  .chart-svg {{ width: 100%; height: auto; display: block; }}
  ul.audit {{ list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }}
  ul.audit li {{ padding: 10px 12px; border-radius: 8px; font-size: 0.9rem; }}
  .audit-ok {{ background: rgba(52,211,153,0.1); border-left: 3px solid var(--good); }}
  .audit-warn {{ background: rgba(245,158,11,0.1); border-left: 3px solid var(--warn); }}
  .audit-fail {{ background: rgba(244,63,94,0.12); border-left: 3px solid var(--bad); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }}
  .dir-up {{ color: var(--good); font-weight: 600; }}
  .dir-down {{ color: var(--bad); font-weight: 600; }}
  .dir-tie {{ color: var(--muted); }}
  .pill {{ padding: 2px 7px; border-radius: 6px; font-size: 0.75rem; font-weight: 600; }}
  .pill-dev {{ background: rgba(56,189,248,0.15); color: var(--accent); }}
  .pill-heldout {{ background: rgba(167,139,250,0.18); color: #c4b5fd; }}
  .controls {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; align-items: center; }}
  button.btn {{ background: #1e293b; color: var(--text); border: 1px solid #334155; border-radius: 6px; padding: 6px 12px; cursor: pointer; font-size: 0.83rem; }}
  button.btn.active, button.btn:hover {{ background: #334155; border-color: var(--accent); }}
  .preset-bar {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; align-items: center; }}
  .preset-bar span {{ font-size: 0.82rem; color: var(--muted); font-weight: 600; }}
  .sliders {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 14px; }}
  .slider-box {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }}
  .slider-box label {{ display: flex; justify-content: space-between; font-size: 0.83rem; color: #e2e8f0; font-weight: 600; margin-bottom: 4px; }}
  .slider-box strong {{ color: var(--accent); }}
  .slider-box .hint {{ font-size: 0.76rem; color: var(--muted); margin-bottom: 6px; }}
  .slider-box input {{ width: 100%; accent-color: var(--accent); }}
  .sim-note {{ padding: 12px 14px; border-radius: 8px; background: #0f172a; border: 1px solid #26334a; font-size: 0.92rem; margin-top: 10px; }}
  details summary {{ cursor: pointer; color: var(--accent); font-size: 0.9rem; }}
  pre {{ background: #0f172a; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 0.8rem; max-height: 360px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
      <div>
        <h1>{_esc(title)}</h1>
        <p class="sub">Verdict code: <code>{_esc(verdict)}</code> &mdash; {_esc(scored["reason"])}</p>
      </div>
      <span class="badge {badge_class}">{_esc(verdict_human)}</span>
    </div>

    <div class="tldr">
      <div><strong>What happened:</strong> {_esc(what_happened)}</div>
      <div><strong>Could it just be luck?</strong> {_esc(luck_line)}</div>
      <div><strong>What to do next:</strong> {_esc(next_step)}</div>
    </div>

    <div class="kpis">
      <div class="kpi">
        <div class="k">Bug Catch Rate (Old &rarr; New)</div>
        <div class="v">{_pct(all_s["arm_a_rate"])} &rarr; {_pct(all_s["arm_b_rate"])}</div>
        <div class="s">{_signed_pct(all_s["delta"])} ({_esc(all_s["arm_a_pooled"])} vs {_esc(all_s["arm_b_pooled"])} bug checks)</div>
      </div>
      <div class="kpi">
        <div class="k">Score on Unseen Tests</div>
        <div class="v">{_signed_pct(ho_s.get("delta"))}</div>
        <div class="s">{ho_s.get("n_cases", 0)} unseen cases / {ho_s.get("n_defects", 0)} bugs &mdash; did it generalize?</div>
      </div>
      <div class="kpi">
        <div class="k">Luck Chance (All Runs)</div>
        <div class="v">{all_s["pooled_fisher_p"] * 100:.1f}%</div>
        <div class="s">Goal: &lt; 5% (Fisher p = {all_s["pooled_fisher_p"]:.4f})</div>
      </div>
      <div class="kpi">
        <div class="k">Luck Chance (Per Test Case)</div>
        <div class="v">{case_sf["p_two_sided"] * 100:.1f}%</div>
        <div class="s">{_esc(sf_method_label)} Case-Level Sign-Flip p = {case_sf["p_two_sided"]:.4f} across {case_sf["n_units"]} cases</div>
      </div>
      <div class="kpi">
        <div class="k">False-Alarm Check (Clean Code)</div>
        <div class="v">{_esc(gr["arm_a_clean_specificity"])} &rarr; {_esc(gr["arm_b_clean_specificity"])}</div>
        <div class="s">Stayed quiet on bug-free code (FP/run: {gr["arm_a_fp_per_trial"]:.3f} &rarr; {gr["arm_b_fp_per_trial"]:.3f})</div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>1. Could This Test Be Tricking Us? (Presumptions &amp; Safety Audit)</h2>
    <div class="howto"><strong>How to read this:</strong> Even a big score jump can be fake if the test was too easy, if one lucky case drove everything, if New memorized the practice cases, or if New just started complaining about everything. Any red or yellow box below tells you what to watch out for.</div>
    <ul class="audit">{"".join(audit_items)}</ul>
  </div>

  <div class="grid2">
    <div class="card" style="margin-bottom:0;">
      <h2>2. Is This Test Actually Hard Enough?</h2>
      <div class="howto"><strong>How to read this:</strong> If a dumb/weak prompt (orange) already lands in the red <em>Too easy (&ge;85%)</em> zone, the test can't separate good changes from bad ones. You want <strong>orange well left of red</strong>, and <strong>green (New) right of blue (Old)</strong>.</div>
      {_render_ceiling_gauge_svg(scored, sanity_gate, weak_recall=weak_recall)}
    </div>
    <div class="card" style="margin-bottom:0;">
      <h2>3. Did It Generalize — or Just Memorize Practice Tests?</h2>
      <div class="howto"><strong>How to read this:</strong> Each dot is the measured catch rate; the horizontal line is the 95% uncertainty range (shorter line = more runs = more certainty). If <strong>New beats Old on Practice (Dev)</strong> but falls back on <strong>Unseen (Held-out)</strong>, you overfit.</div>
      {_render_forest_plot_svg(scored)}
    </div>
  </div>

  <div class="grid2" style="margin-top:16px;">
    <div class="card" style="margin-bottom:0;">
      <h2>4a. How Likely Is This Gap From Pure Luck?</h2>
      <div class="howto"><strong>How to read this:</strong> Pretend Old and New were identical twins. Each bar shows how likely a score is by coin-flip luck. <strong>Grey</strong> = ordinary luck. <strong>Yellow + Red</strong> = results at least as lopsided as ours. Add up all colored bars to get the luck % (we want <strong>under 5%</strong>).</div>
      {_render_fisher_histogram_svg(fisher_dist)}
    </div>
    <div class="card" style="margin-bottom:0;">
      <h2>4b. Did It Help Across Different Cases, or Just One?</h2>
      <div class="howto"><strong>How to read this:</strong> One easy case tested 20 times can fool Chart 4a. Here, every distinct test case gets <strong>one equal vote</strong>. Green bars pointing right mean New won that case; red bars pointing left mean Old won. ({_esc(sf_method_label)} Case-Level Sign-Flip p = {case_sf["p_two_sided"]:.4f}, one-sided p = {case_sf["p_positive"]:.4f}.)</div>
      {_render_case_deltas_svg(scored)}
    </div>
  </div>

  <div class="card" style="margin-top:16px;">
    <h2>5. Interactive Power &amp; Intra-Case Correlation (ICC) Simulator &mdash; Try It Yourself</h2>
    <div class="howto">
      <strong>What you are fiddling with:</strong> Suppose your New version really <em>is</em> better. If you don't run enough test cases, your experiment will often miss a real win and look like "random noise."
      The <strong>green dashed line at 80%</strong> is the standard target (an 80%+ chance of proving a real win).
      Click a preset below or drag the sliders &mdash; watch why the <strong>blue line flattens out</strong> when you keep retrying the same few cases instead of adding new ones!
    </div>
    <div class="preset-bar">
      <span>Try a preset:</span>
      <button class="btn" type="button" onclick="applyPreset('actual')">Your Actual Run</button>
      <button class="btn" type="button" onclick="applyPreset('one_retry')">Why 1 Retry Lies</button>
      <button class="btn" type="button" onclick="applyPreset('repeat_trap')">The Repeat-Same-Case Trap</button>
      <button class="btn" type="button" onclick="applyPreset('works')">What Actually Works</button>
    </div>
    <div class="sliders">
      <div class="slider-box">
        <label>Old catch rate<strong id="lbl-p0"></strong></label>
        <div class="hint">How often the baseline already gets it right.</div>
        <input id="sl-p0" type="range" min="0.05" max="0.90" step="0.01">
      </div>
      <div class="slider-box">
        <label>Real improvement<strong id="lbl-lift"></strong></label>
        <div class="hint">How many points better New truly is. Smaller gains need more data.</div>
        <input id="sl-lift" type="range" min="0.02" max="0.40" step="0.01">
      </div>
      <div class="slider-box">
        <label>Different test cases<strong id="lbl-cases"></strong></label>
        <div class="hint">Distinct bugs/commits. Adding new cases is the #1 way to get certainty.</div>
        <input id="sl-cases" type="range" min="2" max="40" step="1">
      </div>
      <div class="slider-box">
        <label>Retries per case<strong id="lbl-reps"></strong></label>
        <div class="hint">Running the same case multiple times to smooth out LLM randomness.</div>
        <input id="sl-reps" type="range" min="1" max="20" step="1">
      </div>
      <div class="slider-box">
        <label>Case stickiness (ICC)<strong id="lbl-icc"></strong></label>
        <div class="hint">0 = every retry is fresh; 0.5 = hard bugs stay hard across retries.</div>
        <input id="sl-icc" type="range" min="0.00" max="0.90" step="0.05">
      </div>
    </div>
    <svg id="power-svg" viewBox="0 0 680 220" class="chart-svg" role="img" aria-label="Interactive power curve showing diminishing returns from retrying the same cases"></svg>
    <div id="sim-note" class="sim-note"></div>
  </div>

  <div class="card">
    <h2>6. Every Single Bug, Side by Side</h2>
    <p class="sub">Filter between Practice (Dev) and Unseen (Held-out) bugs to see exactly which ones flipped from misses to catches.</p>
    <div class="controls">
      <button class="btn active" type="button" onclick="filterSplit('all', this)">All ({all_s["n_defects"]})</button>
      <button class="btn" type="button" onclick="filterSplit('dev', this)">Practice / Dev ({scored["splits"]["dev"]["n_defects"]})</button>
      <button class="btn" type="button" onclick="filterSplit('heldout', this)">Unseen / Held-out ({ho_s["n_defects"]})</button>
    </div>
    <div style="overflow-x:auto;">
      <table id="defect-table">
        <thead>
          <tr><th>Test Case</th><th>Bug</th><th>Split</th><th>Old Caught</th><th>New Caught</th><th>Change</th><th>Luck Chance</th>{f"<th>{_esc(ens_label)}</th>" if has_ens else ""}</tr>
        </thead>
        <tbody>{"".join(defect_rows)}</tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <h2 style="margin:0;">7. Raw Numbers for Verification (JSON)</h2>
      <button class="btn" type="button" onclick="copyJson(this)">Copy JSON</button>
    </div>
    <details>
      <summary>Click to inspect every raw number used to draw this page</summary>
      <pre id="raw-json">{_esc(json.dumps(raw_payload, indent=2, sort_keys=True))}</pre>
    </details>
  </div>
</div>

<script>
const SIM_INIT = {_safe_json_for_script(sim_init)};
const RAW_PAYLOAD = {_safe_json_for_script(raw_payload)};

function filterSplit(split, btn) {{
  document.querySelectorAll('.controls .btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('#defect-table tbody tr').forEach(tr => {{
    tr.style.display = (split === 'all' || tr.dataset.split === split) ? '' : 'none';
  }});
}}

function copyJson(btn) {{
  const text = JSON.stringify(RAW_PAYLOAD, null, 2);
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).then(() => {{ btn.textContent = 'Copied!'; setTimeout(() => btn.textContent = 'Copy JSON', 1500); }});
  }}
}}

function applyPreset(name) {{
  let cfg = SIM_INIT;
  if (name === 'one_retry') cfg = {{ p0: 0.35, lift: 0.12, cases: 5, reps: 1, icc: 0.40 }};
  else if (name === 'repeat_trap') cfg = {{ p0: 0.35, lift: 0.10, cases: 6, reps: 20, icc: 0.50 }};
  else if (name === 'works') cfg = {{ p0: 0.35, lift: 0.15, cases: 28, reps: 6, icc: 0.40 }};
  document.getElementById('sl-p0').value = cfg.p0;
  document.getElementById('sl-lift').value = cfg.lift;
  document.getElementById('sl-cases').value = cfg.cases;
  document.getElementById('sl-reps').value = cfg.reps;
  document.getElementById('sl-icc').value = cfg.icc;
  updateSim();
}}

// Abramowitz & Stegun 7.1.26 erf approximation for normal CDF (zero external libs)
function normCdf(x) {{
  const sign = x < 0 ? -1 : 1;
  const ax = Math.abs(x) / Math.SQRT2;
  const t = 1.0 / (1.0 + 0.3275911 * ax);
  const y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-ax * ax);
  return 0.5 * (1.0 + sign * y);
}}

function computePower(p0, lift, cases, reps, icc) {{
  const p2 = Math.min(0.999, Math.max(0.001, p0 + lift));
  const deff = 1.0 + (reps - 1) * icc;
  const nEff = (cases * reps) / deff;
  const pBar = (p0 + p2) / 2.0;
  const seNull = Math.sqrt(2.0 * pBar * (1.0 - pBar) / nEff);
  const seAlt = Math.sqrt((p0 * (1.0 - p0) + p2 * (1.0 - p2)) / nEff);
  if (seAlt <= 0) return 0;
  const zCrit = 1.959964;
  const z = (Math.abs(p2 - p0) - zCrit * seNull) / seAlt;
  return Math.max(0, Math.min(1, normCdf(z)));
}}

function updateSim() {{
  const p0 = parseFloat(document.getElementById('sl-p0').value);
  const lift = parseFloat(document.getElementById('sl-lift').value);
  const cases = parseInt(document.getElementById('sl-cases').value, 10);
  const reps = parseInt(document.getElementById('sl-reps').value, 10);
  const icc = parseFloat(document.getElementById('sl-icc').value);
  document.getElementById('lbl-p0').textContent = (p0 * 100).toFixed(0) + '%';
  document.getElementById('lbl-lift').textContent = '+' + (lift * 100).toFixed(0) + ' pts';
  document.getElementById('lbl-cases').textContent = String(cases);
  document.getElementById('lbl-reps').textContent = String(reps);
  document.getElementById('lbl-icc').textContent = icc.toFixed(2);

  const w = 680, h = 220, pl = 52, pr = 24, pt = 28, pb = 36;
  const pw = w - pl - pr, ph = h - pt - pb;
  let svg = '';
  for (const pct of [0, 20, 40, 60, 80, 100]) {{
    const y = pt + ph * (1 - pct / 100);
    const dash = pct === 80 ? 'stroke-dasharray="4 3" stroke="#34d399" stroke-width="1.5"' : 'stroke="#1e293b"';
    svg += `<line x1="${{pl}}" y1="${{y.toFixed(1)}}" x2="${{w - pr}}" y2="${{y.toFixed(1)}}" ${{dash}}/>`;
    svg += `<text x="${{pl - 6}}" y="${{(y + 3.5).toFixed(1)}}" text-anchor="end" fill="${{pct === 80 ? '#34d399' : '#94a3b8'}}" font-size="10">${{pct}}%</text>`;
  }}
  const y80 = pt + ph * 0.2;
  svg += `<text x="${{w - pr - 4}}" y="${{(y80 - 5).toFixed(1)}}" text-anchor="end" fill="#34d399" font-size="9.5">80% target (reliable proof)</text>`;

  const ptsZero = [], ptsIcc = [];
  for (let m = 1; m <= 20; m++) {{
    const x = pl + ((m - 1) / 19) * pw;
    const y0 = pt + ph * (1 - computePower(p0, lift, cases, m, 0.0));
    const yi = pt + ph * (1 - computePower(p0, lift, cases, m, icc));
    ptsZero.push(`${{x.toFixed(1)}},${{y0.toFixed(1)}}`);
    ptsIcc.push(`${{x.toFixed(1)}},${{yi.toFixed(1)}}`);
    if (m === 1 || m % 5 === 0 || m === reps) {{
      svg += `<text x="${{x.toFixed(1)}}" y="${{h - 15}}" text-anchor="middle" fill="#94a3b8" font-size="10">${{m}}</text>`;
    }}
  }}
  svg += `<polyline fill="none" stroke="#64748b" stroke-width="2" stroke-dasharray="5 4" points="${{ptsZero.join(' ')}}"/>`;
  svg += `<polyline fill="none" stroke="#38bdf8" stroke-width="2.5" points="${{ptsIcc.join(' ')}}"/>`;
  const curX = pl + ((reps - 1) / 19) * pw;
  const pwrIcc = computePower(p0, lift, cases, reps, icc);
  const pwrZero = computePower(p0, lift, cases, reps, 0.0);
  const curY = pt + ph * (1 - pwrIcc);
  svg += `<circle cx="${{curX.toFixed(1)}}" cy="${{curY.toFixed(1)}}" r="6" fill="#f59e0b" stroke="#0f172a" stroke-width="2"/>`;
  svg += `<text x="${{pl + 6}}" y="15" fill="#38bdf8" font-size="10.5">Blue line: realistic chance of proving win (stickiness=${{icc.toFixed(2)}})</text>`;
  svg += `<text x="${{w - pr}}" y="15" text-anchor="end" fill="#94a3b8" font-size="10">Grey dashed: overly optimistic (pretends retries are new cases)</text>`;
  svg += `<text x="${{pl + pw / 2}}" y="${{h - 2}}" text-anchor="middle" fill="#94a3b8" font-size="9.5">Retries per test case (orange dot = your current slider setting)</text>`;
  document.getElementById('power-svg').innerHTML = svg;

  const deff = 1.0 + (reps - 1) * icc;
  const nEff = (cases * reps) / deff;
  const asympPower = icc > 0 ? computePower(p0, lift, cases, 100000, icc) : 1.0;
  let verdictBox = '';
  if (pwrIcc >= 0.80) {{
    verdictBox = `<span style="color:#34d399;font-weight:700;">Good setup:</span> you have a <strong>${{(pwrIcc * 100).toFixed(0)}}% chance</strong> of proving a real +${{(lift * 100).toFixed(0)}}-point gain.`;
  }} else if (icc > 0 && asympPower < 0.80) {{
    verdictBox = `<span style="color:#f43f5e;font-weight:700;">Stuck below 80% no matter how many retries you add!</span> Even infinite retries on just <strong>${{cases}} cases</strong> maxes out at <strong>${{(asympPower * 100).toFixed(0)}}%</strong> because hard bugs stay hard. Drag <strong>Different test cases</strong> to the right instead.`;
  }} else {{
    verdictBox = `<span style="color:#f59e0b;font-weight:700;">Underpowered (${{(pwrIcc * 100).toFixed(0)}}%):</span> even if New is genuinely +${{(lift * 100).toFixed(0)}} pts better, this setup will miss it <strong>${{((1 - pwrIcc) * 100).toFixed(0)}}% of the time</strong>. Add more test cases or retries.`;
  }}
  document.getElementById('sim-note').innerHTML =
    `${{verdictBox}}<br><span style="color:#94a3b8;font-size:0.83rem;">Math note: ${{cases}} cases &times; ${{reps}} retries = ${{cases * reps * 2}} total agent runs, which acts like ~<strong>${{nEff.toFixed(1)}}</strong> fresh independent tests per arm once stickiness (DEFF=${{deff.toFixed(2)}}x) is factored in (naive grey curve would claim ${{(pwrZero * 100).toFixed(0)}}%).</span>`;
}}

applyPreset('actual');
['sl-p0', 'sl-lift', 'sl-cases', 'sl-reps', 'sl-icc'].forEach(id => document.getElementById(id).addEventListener('input', updateSim));
</script>
</body>
</html>
"""
