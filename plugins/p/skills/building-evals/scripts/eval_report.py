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
    return f"{sign}{val * 100:.1f}pp"


def _render_ceiling_gauge_svg(
    scored: dict,
    sanity_gate: dict | None,
    weak_recall: float | None = None,
) -> str:
    all_s = scored["splits"]["all"]
    markers: list[tuple[str, float, str, int]] = [
        ("Always-Good", 0.0, "#64748b", 0),
        ("Arm A", all_s["arm_a_rate"], "#38bdf8", 1),
        ("Arm B", all_s["arm_b_rate"], "#34d399", 0),
        ("Gold", 1.0, "#a78bfa", 1),
    ]
    max_weak = 0.85
    eff_weak = weak_recall
    if sanity_gate:
        bl = sanity_gate.get("baselines") or {}
        if "weak_recall" in bl and bl["weak_recall"] is not None:
            eff_weak = float(bl["weak_recall"])
        max_weak = float(bl.get("max_weak_recall", 0.85))
    if eff_weak is not None:
        markers.append(("Weak Baseline", float(eff_weak), "#f59e0b", 1))

    w, h = 680, 128
    pad_l, pad_r = 44, 44
    track_w = w - pad_l - pad_r
    y_track = 64
    sat_x = pad_l + max_weak * track_w

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Three-tier discrimination and ceiling gauge">',
        f'<rect x="{pad_l}" y="{y_track - 8}" width="{track_w}" height="16" rx="8" fill="#1e293b"/>',
        f'<rect x="{sat_x:.1f}" y="{y_track - 12}" width="{pad_l + track_w - sat_x:.1f}" height="24" rx="4" fill="#ef4444" fill-opacity="0.22" stroke="#ef4444" stroke-dasharray="4 3"/>',
        f'<text x="{(sat_x + pad_l + track_w) / 2:.1f}" y="{y_track - 18}" text-anchor="middle" fill="#fca5a5" font-size="10">Ceiling zone (&gt;={int(max_weak * 100)}%)</text>',
    ]
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * track_w
        parts.append(f'<line x1="{tx:.1f}" y1="{y_track + 10}" x2="{tx:.1f}" y2="{y_track + 16}" stroke="#475569"/>')
        parts.append(f'<text x="{tx:.1f}" y="{y_track + 28}" text-anchor="middle" fill="#94a3b8" font-size="10">{tick}%</text>')

    # Sort markers left-to-right and stagger labels vertically above/below to avoid collisions
    markers.sort(key=lambda m: m[1])
    for idx, (label, rate, color, _pref) in enumerate(markers):
        mx = pad_l + max(0.0, min(1.0, rate)) * track_w
        above = (idx % 2 == 0)
        ly = y_track - 24 if above else y_track + 44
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
    for key, label in (("all", "All"), ("dev", "Dev"), ("heldout", "Held-out")):
        s = splits.get(key) or {}
        if s.get("n_defects", 0) > 0:
            rows.append((label, s))

    w = 680
    row_h = 56
    h = 40 + len(rows) * row_h + 24
    pad_l, pad_r = 95, 148
    plot_w = w - pad_l - pad_r

    parts = [f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Dev vs Held-out Wilson 95 percent CI forest plot">']
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * plot_w
        parts.append(f'<line x1="{tx:.1f}" y1="24" x2="{tx:.1f}" y2="{h - 24}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="{tx:.1f}" y="{h - 8}" text-anchor="middle" fill="#94a3b8" font-size="10">{tick}%</text>')

    label_x = pad_l + plot_w + 10
    for idx, (label, s) in enumerate(rows):
        y0 = 42 + idx * row_h
        parts.append(f'<text x="12" y="{y0 + 8}" fill="#e2e8f0" font-size="12" font-weight="600">{_esc(label)}</text>')
        parts.append(
            f'<text x="12" y="{y0 + 23}" fill="#94a3b8" font-size="10">'
            f'{s["n_cases"]}c / {s["n_defects"]}d ({_signed_pct(s["delta"])})</text>'
        )
        for offset, rate_key, ci_key, color, arm_lbl in (
            (0, "arm_a_rate", "arm_a_wilson_95ci", "#38bdf8", "A"),
            (18, "arm_b_rate", "arm_b_wilson_95ci", "#34d399", "B"),
        ):
            y = y0 + offset
            lo, hi = s[ci_key]
            r = s[rate_key]
            x_lo = pad_l + lo * plot_w
            x_hi = pad_l + hi * plot_w
            x_r = pad_l + r * plot_w
            parts.append(f'<line x1="{x_lo:.1f}" y1="{y}" x2="{x_hi:.1f}" y2="{y}" stroke="{color}" stroke-width="3" stroke-linecap="round"/>')
            parts.append(f'<circle cx="{x_r:.1f}" cy="{y}" r="4.5" fill="{color}" stroke="#0f172a" stroke-width="1.5"/>')
            parts.append(
                f'<text x="{label_x:.1f}" y="{y + 3.5}" fill="{color}" font-size="10">'
                f'{arm_lbl}: {r * 100:.1f}% [{lo * 100:.0f}–{hi * 100:.0f}%]</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


def _render_fisher_histogram_svg(fisher_dist: dict) -> str:
    bins = fisher_dist.get("bins") or []
    w, h = 420, 210
    pad_l, pad_r, pad_t, pad_b = 42, 16, 26, 36
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_p = max((b["prob"] for b in bins), default=1.0) or 1.0
    n = max(1, len(bins))
    bar_w = max(2.0, plot_w / n - 1.5)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Exact Fisher hypergeometric probability distribution">',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" stroke="#475569"/>',
        f'<text x="{pad_l}" y="15" fill="#cbd5e1" font-size="11">Observed Arm A hits = {fisher_dist.get("observed_x")} | Expected under null = {fisher_dist.get("expected_x")}</text>',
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
            f'<title>Arm A hits={b["x"]}, P={b["prob"]:.5f} ({"in tail" if b["in_tail"] else "null bulk"})</title></rect>'
        )
        if b["is_observed"]:
            parts.append(f'<text x="{bx + bar_w / 2:.1f}" y="{max(pad_t + 10, by - 4):.1f}" text-anchor="middle" fill="#fda4af" font-size="10" font-weight="700">obs</text>')
    if bins:
        step = max(1, len(bins) // 6)
        for i in range(0, len(bins), step):
            bx = pad_l + i * (plot_w / n) + bar_w / 2
            parts.append(f'<text x="{bx:.1f}" y="{h - 16}" text-anchor="middle" fill="#94a3b8" font-size="9">{bins[i]["x"]}</text>')
    if fisher_dist.get("window_clipped") and not fisher_dist.get("observed_in_window", True):
        caption = f"Windowed null bulk shown; obs x={fisher_dist.get('observed_x')} lies far in the tail (exact p = {fisher_dist.get('p_two_sided')})"
    elif fisher_dist.get("window_clipped"):
        caption = f"Contiguous window shown (exact two-sided p = {fisher_dist.get('p_two_sided')})"
    else:
        caption = f"Arm A hits (x) — shaded bars sum exactly to p = {fisher_dist.get('p_two_sided')}"
    parts.append(f'<text x="{pad_l + plot_w / 2:.1f}" y="{h - 3}" text-anchor="middle" fill="#64748b" font-size="9">{_esc(caption)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _render_case_deltas_svg(scored: dict) -> str:
    cases = scored["splits"]["all"].get("per_case_deltas") or []
    w = 420
    row_h = 26
    h = max(140, 38 + len(cases) * row_h + 24)
    pad_l, pad_r, gutter = 148, 12, 46
    plot_w = w - pad_l - pad_r - 2 * gutter
    mid_x = pad_l + gutter + plot_w / 2
    max_abs = max((abs(c["mean_delta"]) for c in cases), default=0.25)
    scale = max(0.25, max_abs)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Independent case-level mean recall deltas">',
        f'<line x1="{mid_x:.1f}" y1="22" x2="{mid_x:.1f}" y2="{h - 22}" stroke="#64748b" stroke-dasharray="3 3"/>',
        f'<text x="{mid_x:.1f}" y="14" text-anchor="middle" fill="#94a3b8" font-size="10">0pp (Arm B − Arm A per independent case)</text>',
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
    badge_class = {
        "supported": "badge-good",
        "directional_positive": "badge-warn",
        "inconclusive": "badge-muted",
        "underpowered": "badge-bad",
        "regression": "badge-bad",
    }.get(verdict, "badge-muted")

    all_s = scored["splits"]["all"]
    ho_s = scored["splits"]["heldout"]
    gr = scored["guardrails"]
    case_sf = all_s["case_level_sign_flip"]
    sf_method_label = "Exact" if case_sf.get("method") == "exact" else "Monte Carlo"
    warnings = scored.get("presumption_warnings") or []

    # Build presumption, sanity-gate, and guardrail audit items
    audit_items = []
    if sanity_gate is not None:
        for check_name, passed in (sanity_gate.get("checks") or {}).items():
            if not passed:
                audit_items.append(
                    f'<li class="audit-fail"><strong>Sanity gate failed:</strong> <code>{_esc(check_name)}</code></li>'
                )
    elif weak_recall is not None and weak_recall >= 0.85:
        audit_items.append(
            f'<li class="audit-fail"><strong>Ceiling saturation:</strong> weak baseline recall ({weak_recall * 100:.1f}%) meets or exceeds 85% threshold.</li>'
        )
    for issue in gr.get("issues") or []:
        audit_items.append(f'<li class="audit-fail"><strong>Guardrail failed:</strong> {_esc(issue)}</li>')
    for w in warnings:
        audit_items.append(f'<li class="audit-warn"><strong>Presumption check:</strong> {_esc(w)}</li>')
    if not audit_items:
        audit_items.append('<li class="audit-ok">All automated guardrail and statistical presumption checks passed cleanly.</li>')

    # Per-defect table rows
    has_ens = "ensemble_draw" in scored
    ens_mode = scored.get("ensemble_mode", "pure")
    ens_b_key = "hybrid_ab_p_2plus" if ens_mode == "hybrid" else "arm_b_p_2plus"
    ens_label = "Hybrid 2+/K" if ens_mode == "hybrid" else "Arm B 2+/K"

    defect_rows = []
    for row in scored["per_defect"]:
        dir_cls = {"improved": "dir-up", "regressed": "dir-down", "tied": "dir-tie"}[row["direction"]]
        ens_cell = ""
        if has_ens:
            ens_cell = f'<td>{_pct(row.get("arm_a_p_2plus"))} → <strong>{_pct(row.get(ens_b_key))}</strong></td>'
        defect_rows.append(
            f'<tr data-split="{_esc(row["split"])}">'
            f'<td><code>{_esc(row["case"])}</code></td>'
            f'<td>{_esc(row["defect"])}</td>'
            f'<td><span class="pill pill-{_esc(row["split"])}">{_esc(row["split"])}</span></td>'
            f'<td>{_esc(row["arm_a"])} ({_pct(row["arm_a_rate"])})</td>'
            f'<td>{_esc(row["arm_b"])} ({_pct(row["arm_b_rate"])})</td>'
            f'<td class="{dir_cls}">{_signed_pct(row["delta"])}</td>'
            f'<td>{row["fisher_p"]:.4f}</td>'
            f'{ens_cell}'
            f'</tr>'
        )

    sim_init = {
        "p0": max(0.05, min(0.90, round(all_s["arm_a_rate"], 2))),
        "lift": max(0.02, min(0.40, round(max(0.05, abs(all_s["delta"])), 2))),
        "cases": max(2, all_s["n_cases"]),
        "reps": max(1, min(scored["observed_min_replicates"]["arm_a"], scored["observed_min_replicates"]["arm_b"])),
        "icc": 0.35,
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
  body {{ margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.5; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 24px 20px 64px; }}
  h1 {{ margin: 0 0 6px; font-size: 1.6rem; }}
  h2 {{ margin: 0 0 10px; font-size: 1.1rem; color: #f8fafc; }}
  p.sub {{ margin: 0 0 14px; color: var(--muted); font-size: 0.9rem; }}
  .hero {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-bottom: 18px; }}
  .badge {{ display: inline-block; padding: 4px 12px; border-radius: 999px; font-weight: 700; font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.04em; }}
  .badge-good {{ background: rgba(52,211,153,0.16); color: var(--good); border: 1px solid rgba(52,211,153,0.4); }}
  .badge-warn {{ background: rgba(245,158,11,0.16); color: var(--warn); border: 1px solid rgba(245,158,11,0.4); }}
  .badge-bad {{ background: rgba(244,63,94,0.16); color: var(--bad); border: 1px solid rgba(244,63,94,0.4); }}
  .badge-muted {{ background: rgba(148,163,184,0.16); color: var(--muted); border: 1px solid rgba(148,163,184,0.35); }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-top: 16px; }}
  .kpi {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 12px; }}
  .kpi .k {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; }}
  .kpi .v {{ font-size: 1.25rem; font-weight: 700; margin-top: 3px; }}
  .kpi .s {{ font-size: 0.78rem; color: var(--muted); margin-top: 2px; }}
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
  .controls {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }}
  button.btn {{ background: #1e293b; color: var(--text); border: 1px solid #334155; border-radius: 6px; padding: 5px 11px; cursor: pointer; font-size: 0.82rem; }}
  button.btn.active, button.btn:hover {{ background: #334155; border-color: var(--accent); }}
  .sliders {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 14px; }}
  .slider-box {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }}
  .slider-box label {{ display: flex; justify-content: space-between; font-size: 0.82rem; color: var(--muted); margin-bottom: 6px; }}
  .slider-box strong {{ color: var(--text); }}
  .slider-box input {{ width: 100%; accent-color: var(--accent); }}
  .sim-note {{ padding: 10px 12px; border-radius: 8px; background: #0f172a; border: 1px solid var(--border); font-size: 0.88rem; margin-top: 10px; }}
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
        <p class="sub">{_esc(scored["reason"])}</p>
      </div>
      <span class="badge {badge_class}">{_esc(verdict)}</span>
    </div>
    <div class="kpis">
      <div class="kpi">
        <div class="k">Pooled Recall (All)</div>
        <div class="v">{_pct(all_s["arm_a_rate"])} → {_pct(all_s["arm_b_rate"])}</div>
        <div class="s">{_signed_pct(all_s["delta"])} ({_esc(all_s["arm_a_pooled"])} vs {_esc(all_s["arm_b_pooled"])})</div>
      </div>
      <div class="kpi">
        <div class="k">Held-Out Lift</div>
        <div class="v">{_signed_pct(ho_s.get("delta"))}</div>
        <div class="s">{ho_s.get("n_cases", 0)} cases / {ho_s.get("n_defects", 0)} defects</div>
      </div>
      <div class="kpi">
        <div class="k">Pooled Fisher p</div>
        <div class="v">{all_s["pooled_fisher_p"]:.4f}</div>
        <div class="s">Assumes i.i.d. trials (ICC = 0)</div>
      </div>
      <div class="kpi">
        <div class="k">Case-Level Sign-Flip p</div>
        <div class="v">{case_sf["p_two_sided"]:.4f}</div>
        <div class="s">{_esc(sf_method_label)} across n={case_sf["n_units"]} cases (immune to ICC)</div>
      </div>
      <div class="kpi">
        <div class="k">Clean Specificity</div>
        <div class="v">{_esc(gr["arm_a_clean_specificity"])} → {_esc(gr["arm_b_clean_specificity"])}</div>
        <div class="s">FP/trial: {gr["arm_a_fp_per_trial"]:.4f} → {gr["arm_b_fp_per_trial"]:.4f}</div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>1. Presumptions &amp; Guardrails Audit</h2>
    <p class="sub">Checks what could silently invalidate the score: replicate correlation (pooled vs. case-level disagreement), dev overfitting, missing clean negatives, and asymmetric arm sizes.</p>
    <ul class="audit">{"".join(audit_items)}</ul>
  </div>

  <div class="grid2">
    <div class="card" style="margin-bottom:0;">
      <h2>2. Discrimination &amp; Ceiling Saturation Gauge</h2>
      <p class="sub">A trustworthy benchmark keeps weak baselines well below the red ceiling zone (&gt;=85%) so genuine improvements have room to separate.</p>
      {_render_ceiling_gauge_svg(scored, sanity_gate, weak_recall=weak_recall)}
    </div>
    <div class="card" style="margin-bottom:0;">
      <h2>3. Dev vs. Held-Out Wilson 95% CI Forest Plot</h2>
      <p class="sub">If Arm B shoots ahead on Dev while Held-out error bars stay overlapping or flat, you are looking at dev overfitting.</p>
      {_render_forest_plot_svg(scored)}
    </div>
  </div>

  <div class="grid2" style="margin-top:16px;">
    <div class="card" style="margin-bottom:0;">
      <h2>4a. Where Pooled Fisher p Comes From</h2>
      <p class="sub">Exact hypergeometric probability mass under the null (no difference). Highlighted bars have probability &lt;= the observed table and sum directly to p = {fisher_dist.get("p_two_sided")}.</p>
      {_render_fisher_histogram_svg(fisher_dist)}
    </div>
    <div class="card" style="margin-bottom:0;">
      <h2>4b. Independent Case-Level Paired Deltas</h2>
      <p class="sub">Each bar is one independent case (averaging its defects). {_esc(sf_method_label)} sign-flip permutation p = {case_sf["p_two_sided"]:.4f} (one-sided positive p = {case_sf["p_positive"]:.4f}) stays valid even when replicates of the same case are strongly correlated.</p>
      {_render_case_deltas_svg(scored)}
    </div>
  </div>

  <div class="card" style="margin-top:16px;">
    <h2>5. Interactive Power &amp; Intra-Case Correlation (ICC) Simulator</h2>
    <p class="sub">Drag the sliders to see why small N lies — and why repeating the same few cases hits a hard ceiling when intra-case correlation (ICC &rho;) is non-zero.</p>
    <div class="sliders">
      <div class="slider-box"><label>Baseline rate (p0)<strong id="lbl-p0"></strong></label><input id="sl-p0" type="range" min="0.05" max="0.90" step="0.01"></div>
      <div class="slider-box"><label>Target lift (&Delta;)<strong id="lbl-lift"></strong></label><input id="sl-lift" type="range" min="0.02" max="0.40" step="0.01"></div>
      <div class="slider-box"><label>Independent cases (C)<strong id="lbl-cases"></strong></label><input id="sl-cases" type="range" min="2" max="40" step="1"></div>
      <div class="slider-box"><label>Replicates / case (m)<strong id="lbl-reps"></strong></label><input id="sl-reps" type="range" min="1" max="20" step="1"></div>
      <div class="slider-box"><label>Intra-case ICC (&rho;)<strong id="lbl-icc"></strong></label><input id="sl-icc" type="range" min="0.00" max="0.90" step="0.05"></div>
    </div>
    <svg id="power-svg" viewBox="0 0 680 210" class="chart-svg" role="img" aria-label="Interactive power curve with ICC"></svg>
    <div id="sim-note" class="sim-note"></div>
  </div>

  <div class="card">
    <h2>6. Per-Defect Flip Matrix</h2>
    <div class="controls">
      <button class="btn active" onclick="filterSplit('all', this)">All ({all_s["n_defects"]})</button>
      <button class="btn" onclick="filterSplit('dev', this)">Dev ({scored["splits"]["dev"]["n_defects"]})</button>
      <button class="btn" onclick="filterSplit('heldout', this)">Held-out ({ho_s["n_defects"]})</button>
    </div>
    <div style="overflow-x:auto;">
      <table id="defect-table">
        <thead>
          <tr><th>Case</th><th>Defect</th><th>Split</th><th>Arm A</th><th>Arm B</th><th>Delta</th><th>Fisher p</th>{f"<th>{_esc(ens_label)}</th>" if has_ens else ""}</tr>
        </thead>
        <tbody>{"".join(defect_rows)}</tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <h2 style="margin:0;">7. Audit Data (JSON)</h2>
      <button class="btn" onclick="copyJson(this)">Copy JSON</button>
    </div>
    <details>
      <summary>Inspect exact scored payload</summary>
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
  document.getElementById('lbl-lift').textContent = '+' + (lift * 100).toFixed(0) + 'pp';
  document.getElementById('lbl-cases').textContent = String(cases);
  document.getElementById('lbl-reps').textContent = String(reps);
  document.getElementById('lbl-icc').textContent = icc.toFixed(2);

  const w = 680, h = 210, pl = 48, pr = 24, pt = 22, pb = 34;
  const pw = w - pl - pr, ph = h - pt - pb;
  let svg = '';
  for (const pct of [0, 20, 40, 60, 80, 100]) {{
    const y = pt + ph * (1 - pct / 100);
    const dash = pct === 80 ? 'stroke-dasharray="4 3" stroke="#34d399"' : 'stroke="#1e293b"';
    svg += `<line x1="${{pl}}" y1="${{y.toFixed(1)}}" x2="${{w - pr}}" y2="${{y.toFixed(1)}}" ${{dash}}/>`;
    svg += `<text x="${{pl - 6}}" y="${{(y + 3.5).toFixed(1)}}" text-anchor="end" fill="#94a3b8" font-size="10">${{pct}}%</text>`;
  }}
  const ptsZero = [], ptsIcc = [];
  for (let m = 1; m <= 20; m++) {{
    const x = pl + ((m - 1) / 19) * pw;
    const y0 = pt + ph * (1 - computePower(p0, lift, cases, m, 0.0));
    const yi = pt + ph * (1 - computePower(p0, lift, cases, m, icc));
    ptsZero.push(`${{x.toFixed(1)}},${{y0.toFixed(1)}}`);
    ptsIcc.push(`${{x.toFixed(1)}},${{yi.toFixed(1)}}`);
    if (m === 1 || m % 5 === 0 || m === reps) {{
      svg += `<text x="${{x.toFixed(1)}}" y="${{h - 14}}" text-anchor="middle" fill="#94a3b8" font-size="10">${{m}}</text>`;
    }}
  }}
  svg += `<polyline fill="none" stroke="#64748b" stroke-width="2" stroke-dasharray="5 4" points="${{ptsZero.join(' ')}}"/>`;
  svg += `<polyline fill="none" stroke="#38bdf8" stroke-width="2.5" points="${{ptsIcc.join(' ')}}"/>`;
  const curX = pl + ((reps - 1) / 19) * pw;
  const pwrIcc = computePower(p0, lift, cases, reps, icc);
  const pwrZero = computePower(p0, lift, cases, reps, 0.0);
  const curY = pt + ph * (1 - pwrIcc);
  svg += `<circle cx="${{curX.toFixed(1)}}" cy="${{curY.toFixed(1)}}" r="5.5" fill="#f59e0b" stroke="#0f172a" stroke-width="2"/>`;
  svg += `<text x="${{pl + 8}}" y="14" fill="#38bdf8" font-size="10">Solid: power at ICC=${{icc.toFixed(2)}}</text>`;
  svg += `<text x="${{pl + 175}}" y="14" fill="#94a3b8" font-size="10">Dashed: naive i.i.d. (ICC=0)</text>`;
  svg += `<text x="${{pl + pw / 2}}" y="${{h - 2}}" text-anchor="middle" fill="#64748b" font-size="9">Replicates per arm per case (m)</text>`;
  document.getElementById('power-svg').innerHTML = svg;

  const deff = 1.0 + (reps - 1) * icc;
  const nEff = (cases * reps) / deff;
  const asympPower = icc > 0 ? computePower(p0, lift, cases, 100000, icc) : 1.0;
  let warn = '';
  if (icc > 0 && asympPower < 0.80) {{
    warn = ` <span style="color:#f43f5e;font-weight:600;">Asymptote warning: even infinite replicates on ${{cases}} cases caps at ${{(asympPower * 100).toFixed(1)}}% power at ICC=${{icc.toFixed(2)}} — add more independent cases.</span>`;
  }}
  document.getElementById('sim-note').innerHTML =
    `At <strong>${{cases}} cases &times; ${{reps}} reps</strong> (${{cases * reps * 2}} total runs), design effect DEFF = <strong>${{deff.toFixed(2)}}x</strong> &rarr; effective independent obs/arm = <strong>${{nEff.toFixed(1)}}</strong>. ` +
    `Power = <strong>${{(pwrIcc * 100).toFixed(1)}}%</strong> (vs. naive ICC=0 power <strong>${{(pwrZero * 100).toFixed(1)}}%</strong>).` + warn;
}}

document.getElementById('sl-p0').value = SIM_INIT.p0;
document.getElementById('sl-lift').value = SIM_INIT.lift;
document.getElementById('sl-cases').value = SIM_INIT.cases;
document.getElementById('sl-reps').value = SIM_INIT.reps;
document.getElementById('sl-icc').value = SIM_INIT.icc;
['sl-p0', 'sl-lift', 'sl-cases', 'sl-reps', 'sl-icc'].forEach(id => document.getElementById(id).addEventListener('input', updateSim));
updateSim();
</script>
</body>
</html>
"""
