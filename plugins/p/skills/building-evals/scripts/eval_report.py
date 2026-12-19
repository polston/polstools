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


def _fmt_cost(val: float | None, unit: str = "") -> str:
    if val is None:
        return "n/a"
    if val == 0.0:
        num = "0"
    elif abs(val) < 0.01:
        num = f"{val:.4g}"
    elif abs(val - round(val)) < 1e-6:
        num = f"{int(round(val)):,}"
    else:
        num = f"{val:,.2f}"
    return f"{num} {unit}".strip() if unit else num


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
    obs_s = scored["splits"].get("observable")
    gr = scored["guardrails"]
    prec = scored.get("precision") or {}
    p_all = all_s["pooled_fisher_p"]
    case_sf = all_s["case_level_sign_flip"]

    what_happened = (
        f"The new version (Arm B) caught {_pct(all_s['arm_b_rate'])} of bugs vs. "
        f"{_pct(all_s['arm_a_rate'])} for the old version (Arm A) — a {_signed_pct(all_s['delta'])} change "
        f"({all_s['improved']} bugs improved, {all_s['tied']} tied, {all_s['regressed']} got worse)."
    )
    if obs_s and obs_s.get("n_defects", 0) > 0 and obs_s["n_defects"] < all_s["n_defects"]:
        what_happened += (
            f" Counting only observable bugs with sufficient context ({obs_s['n_defects']}/{all_s['n_defects']}), "
            f"catch rate moved from {_pct(obs_s['arm_a_rate'])} to {_pct(obs_s['arm_b_rate'])} ({_signed_pct(obs_s['delta'])})."
        )
    if ho_s.get("n_defects", 0) > 0:
        what_happened += f" On unseen hold-out tests, bug catch rate changed by {_signed_pct(ho_s['delta'])}."
    if prec.get("fp_reduction_pct") is not None and prec["fp_reduction_pct"] > 0:
        what_happened += (
            f" False alarms dropped by {prec['fp_reduction_pct'] * 100:.1f}% "
            f"({gr['arm_a_false_positives']} -> {gr['arm_b_false_positives']})."
        )
    if prec.get("clean_delta") is not None and prec["clean_delta"] > 0:
        what_happened += (
            f" Clean-code accuracy jumped from {_pct(prec['arm_a_clean_rate'])} to {_pct(prec['arm_b_clean_rate'])}."
        )

    if verdict == "precision_supported":
        odds_bits = []
        fp_ho = prec.get("fp_sign_flip_heldout")
        if fp_ho and fp_ho.get("mean_diff", 0) > 0:
            odds_bits.append(f"held-out false-alarm drop by luck: {_odds_phrase(fp_ho['p_two_sided'])}")
        if prec.get("clean_fisher_p") is not None and (prec.get("clean_delta") or 0) > 0:
            odds_bits.append(f"clean-code accuracy jump by luck: {_odds_phrase(prec['clean_fisher_p'])}")
        luck_line = (
            "Random luck is ruled out on precision ("
            + "; ".join(odds_bits)
            + f") — well below the 1-in-20 (5%) bar — while bug recall stayed non-inferior (recall luck chance: {_odds_phrase(p_all)})."
        )
    elif verdict == "efficiency_supported":
        eff = scored.get("efficiency") or {}
        cost_pct = (eff.get("cost_reduction_pct") or 0.0) * 100
        m_pts = (eff.get("margin") or 0.0) * 100
        luck_line = (
            f"Non-inferiority holds within -{m_pts:.1f} pts on both All and Unseen splits "
            f"(Newcombe one-sided lower bounds: {_signed_pct(eff.get('all_newcombe_one_sided_lower'))} / "
            f"{_signed_pct(eff.get('heldout_newcombe_one_sided_lower'))}; "
            f"shifted case sign-flip p = {((eff.get('all_shifted_sign_flip') or {}).get('p_positive', 1.0)):.4f}) "
            f"while cutting {eff.get('cost_metric', 'cost')} by {cost_pct:.1f}%."
        )
    else:
        luck_line = (
            f"If Old and New were actually identical, random luck alone would create a recall gap this big "
            f"{_odds_phrase(p_all)} across all runs (and {_odds_phrase(case_sf['p_two_sided'])} when each test case gets one equal vote). "
            f"The standard bar to call a win 'proven' is under 5% (less than 1 in 20)."
        )

    ni_tol = (gr.get("non_inferiority") or {}).get("tolerated") or []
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
        if ni_tol:
            next_step = (
                "Looks promising within guardrail margin: New beat Old on unseen tests and cleared the <5% luck bar, "
                f"while tolerated guardrail check(s) ({', '.join(str(x) for x in ni_tol)}) stayed inside your non-inferiority margin."
            )
        else:
            next_step = (
                "Looks solid to keep: New beat Old on unseen tests, cleared the <5% luck bar, "
                "and kept false alarms clean."
            )
    elif verdict == "precision_supported":
        next_step = (
            "Proven precision win — safe to ship: New dramatically cut false alarms / improved clean-code accuracy "
            "below the 5% luck bar without losing bug-catching recall on unseen tests."
        )
    elif verdict == "efficiency_supported":
        if ni_tol:
            next_step = (
                "Efficiency win within guardrail margin — inspect tolerated blips before shipping: New stayed non-inferior "
                f"and kept {', '.join(str(x) for x in ni_tol)} inside the guardrail non-inferiority margin while delivering a substantial cost/token reduction."
            )
        else:
            next_step = (
                "Proven efficiency win — safe to ship: New stayed non-inferior within the allowed margin with clean safety guardrails "
                "while delivering a substantial cost/token reduction."
            )
    elif verdict == "directional_positive":
        rg_fails = scored.get("release_gate_failures") or []
        if rg_fails:
            next_step = (
                "Blocked by release_gate — do NOT ship yet: New beat Old on dev and held-out splits with zero regressions, "
                f"but strict promotion checks failed ({'; '.join(str(x) for x in rg_fails)})."
            )
        else:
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
        rg_fails = scored.get("release_gate_failures") or []
        if rg_fails:
            next_step = (
                "Blocked by release_gate — do NOT ship yet: strict promotion checks failed "
                f"({'; '.join(str(x) for x in rg_fails)}). "
                "Inspect Section 6 and release-gate diagnostics before iterating."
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
    rows = []
    for key, label in (
        ("all", "All Bugs"),
        ("dev", "Practice (Dev)"),
        ("heldout", "Unseen (Held-out)"),
        ("observable", "Observable Only"),
        ("observable_heldout", "Observable Unseen"),
    ):
        sp = scored["splits"].get(key) or {}
        if sp.get("n_defects", 0) > 0:
            rows.append((label, sp))

    w = 680
    row_h = 52
    pad_l, pad_r, pad_t, pad_b = 148, 36, 30, 32
    plot_w = w - pad_l - pad_r
    h = pad_t + row_h * max(1, len(rows)) + pad_b

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Old vs New bug catch rates with 95 percent confidence ranges">',
        f'<text x="{pad_l}" y="16" fill="#38bdf8" font-size="11" font-weight="600">&#9679; Old (Arm A)</text>',
        f'<text x="{pad_l + 100}" y="16" fill="#34d399" font-size="11" font-weight="600">&#9679; New (Arm B)</text>',
        f'<text x="{w - pad_r}" y="16" text-anchor="end" fill="#94a3b8" font-size="10">Horizontal line = 95% uncertainty range</text>',
    ]
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * plot_w
        parts.append(f'<line x1="{tx:.1f}" y1="{pad_t}" x2="{tx:.1f}" y2="{h - pad_b}" stroke="#1e293b"/>')
        parts.append(f'<text x="{tx:.1f}" y="{h - 10}" text-anchor="middle" fill="#94a3b8" font-size="10">{tick}%</text>')

    for idx, (label, sp) in enumerate(rows):
        yc = pad_t + idx * row_h + row_h / 2
        parts.append(f'<text x="{pad_l - 10}" y="{yc - 3:.1f}" text-anchor="end" fill="#e2e8f0" font-size="11.5" font-weight="600">{_esc(label)}</text>')
        parts.append(f'<text x="{pad_l - 10}" y="{yc + 11:.1f}" text-anchor="end" fill="#94a3b8" font-size="9.5">{sp["n_cases"]} cases, {sp["n_defects"]} bugs</text>')

        for arm_idx, (rate_k, ci_k, color, dy) in enumerate((
            ("arm_a_rate", "arm_a_wilson_95ci", "#38bdf8", -9),
            ("arm_b_rate", "arm_b_wilson_95ci", "#34d399", 9),
        )):
            rate = sp[rate_k]
            lo, hi = sp[ci_k]
            y = yc + dy
            x_lo = pad_l + lo * plot_w
            x_hi = pad_l + hi * plot_w
            x_pt = pad_l + rate * plot_w
            parts.append(f'<line x1="{x_lo:.1f}" y1="{y:.1f}" x2="{x_hi:.1f}" y2="{y:.1f}" stroke="{color}" stroke-width="2.5" stroke-linecap="round"/>')
            parts.append(f'<circle cx="{x_pt:.1f}" cy="{y:.1f}" r="4.5" fill="{color}" stroke="#0f172a" stroke-width="1.5"/>')
            tx = min(x_hi + 6, w - pad_r - 28) if arm_idx == 0 else min(x_hi + 6, w - pad_r - 28)
            parts.append(f'<text x="{tx:.1f}" y="{y + 3.5:.1f}" fill="{color}" font-size="10">{rate * 100:.1f}%</text>')

    parts.append("</svg>")
    return "".join(parts)


def _render_precision_svg(scored: dict) -> str:
    gr = scored["guardrails"]
    prec = scored.get("precision") or {}
    fp_totals_known = prec.get("fp_totals_known", True)
    bars = []

    if prec.get("arm_a_clean_rate") is not None and prec.get("arm_b_clean_rate") is not None:
        p_txt = f"p={prec['clean_fisher_p']:.4f}" if prec.get("clean_fisher_p") is not None else ""
        bars.append((
            "Clean-Code Accuracy",
            f"Higher is better ({p_txt})",
            prec["arm_a_clean_rate"],
            prec["arm_b_clean_rate"],
            f"{gr['arm_a_clean_specificity']} ({prec['arm_a_clean_rate']*100:.1f}%)",
            f"{gr['arm_b_clean_specificity']} ({prec['arm_b_clean_rate']*100:.1f}%)",
            True,
        ))

    if fp_totals_known:
        max_fp_rate = max(gr["arm_a_fp_per_trial"], gr["arm_b_fp_per_trial"], 0.01)
        bars.append((
            "False Alarms / Run",
            f"Lower is better ({gr['arm_a_false_positives']} -> {gr['arm_b_false_positives']} total)",
            gr["arm_a_fp_per_trial"] / max_fp_rate,
            gr["arm_b_fp_per_trial"] / max_fp_rate,
            f"{gr['arm_a_fp_per_trial']:.3f}/run",
            f"{gr['arm_b_fp_per_trial']:.3f}/run",
            False,
        ))
    else:
        bars.append((
            "False Alarms / Run",
            "Aggregate totals unavailable (incomplete FP data)",
            None,
            None,
            "n/a (incomplete)",
            "n/a (incomplete)",
            False,
        ))

    fp_ho = prec.get("fp_sign_flip_heldout")
    if fp_ho and fp_ho.get("n_units", 0) > 0:
        ho_cases = [x for x in (prec.get("per_case_fp_diffs") or []) if x["split"] == "heldout"]
        ho_a_cnt = sum(x["arm_a_fp"] for x in ho_cases)
        ho_b_cnt = sum(x["arm_b_fp"] for x in ho_cases)
        if ho_cases and all("arm_a_fp_per_trial" in x and "arm_b_fp_per_trial" in x for x in ho_cases):
            ho_rate_a = sum(x["arm_a_fp_per_trial"] for x in ho_cases) / len(ho_cases)
            ho_rate_b = sum(x["arm_b_fp_per_trial"] for x in ho_cases) / len(ho_cases)
            denom = max(ho_rate_a, ho_rate_b, 0.01)
            bars.append((
                "Unseen (Held-out) FP / Trial",
                f"Lower is better (mean case rate; sign-flip p={fp_ho['p_two_sided']:.4f})",
                ho_rate_a / denom,
                ho_rate_b / denom,
                f"{ho_rate_a:.3f}/trial ({ho_a_cnt})",
                f"{ho_rate_b:.3f}/trial ({ho_b_cnt})",
                False,
            ))
        else:
            denom = max(ho_a_cnt, ho_b_cnt, 1)
            bars.append((
                "Unseen (Held-out) FPs",
                f"Lower is better (sign-flip p={fp_ho['p_two_sided']:.4f})",
                ho_a_cnt / denom,
                ho_b_cnt / denom,
                f"{ho_a_cnt} FPs",
                f"{ho_b_cnt} FPs",
                False,
            ))

    if prec.get("arm_a_precision") is not None and prec.get("arm_b_precision") is not None:
        bars.append((
            "Rate Precision (TP/(TP+FP))",
            "Higher is better (normalized rate)",
            prec["arm_a_precision"],
            prec["arm_b_precision"],
            f"{prec['arm_a_precision'] * 100:.1f}%",
            f"{prec['arm_b_precision'] * 100:.1f}%",
            True,
        ))
        if prec.get("arm_a_f_beta") is not None and prec.get("arm_b_f_beta") is not None:
            beta_s = prec.get("f_beta_beta", 1.0)
            bars.append((
                f"Weighted F_beta (b={beta_s})",
                "Higher is better (recall & precision)",
                prec["arm_a_f_beta"],
                prec["arm_b_f_beta"],
                f"{prec['arm_a_f_beta'] * 100:.1f}%",
                f"{prec['arm_b_f_beta'] * 100:.1f}%",
                True,
            ))

    w = 680
    row_h = 58
    pad_l, pad_r, pad_t, pad_b = 196, 132, 28, 16
    plot_w = w - pad_l - pad_r
    h = pad_t + row_h * len(bars) + pad_b

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Precision and false alarm reduction comparison">',
        f'<text x="{pad_l}" y="15" fill="#38bdf8" font-size="11" font-weight="600">&#9632; Old (Arm A)</text>',
        f'<text x="{pad_l + 96}" y="15" fill="#34d399" font-size="11" font-weight="600">&#9632; New (Arm B)</text>',
    ]
    for idx, (label, sub, va, vb, la, lb, higher_good) in enumerate(bars):
        yt = pad_t + idx * row_h + 6
        parts.append(f'<text x="{pad_l - 10}" y="{yt + 13}" text-anchor="end" fill="#e2e8f0" font-size="11.5" font-weight="600">{_esc(label)}</text>')
        parts.append(f'<text x="{pad_l - 10}" y="{yt + 27}" text-anchor="end" fill="#94a3b8" font-size="9.5">{_esc(sub)}</text>')

        if va is None or vb is None:
            wa = 2.0
            wb = 2.0
            a_fill, a_op, a_text_fill = "#64748b", "0.65", "#94a3b8"
            b_color, b_op, b_text_fill = "#64748b", "0.65", "#94a3b8"
        else:
            wa = max(3.0, min(1.0, va) * plot_w) if va > 0 else 2.0
            wb = max(3.0, min(1.0, vb) * plot_w) if vb > 0 else 2.0
            a_fill, a_op, a_text_fill = "#38bdf8", "0.85", "#7dd3fc"
            b_color = "#34d399" if ((vb >= va) if higher_good else (vb <= va)) else "#f43f5e"
            b_op, b_text_fill = "0.9", b_color
        parts.append(f'<rect x="{pad_l}" y="{yt + 2}" width="{wa:.1f}" height="14" rx="3" fill="{a_fill}" fill-opacity="{a_op}"/>')
        parts.append(f'<text x="{pad_l + wa + 6:.1f}" y="{yt + 13}" fill="{a_text_fill}" font-size="10">{_esc(la)}</text>')
        parts.append(f'<rect x="{pad_l}" y="{yt + 20}" width="{wb:.1f}" height="14" rx="3" fill="{b_color}" fill-opacity="{b_op}"/>')
        parts.append(f'<text x="{pad_l + wb + 6:.1f}" y="{yt + 31}" fill="{b_text_fill}" font-size="10" font-weight="600">{_esc(lb)}</text>')

    parts.append("</svg>")
    return "".join(parts)


def _render_lang_breakdown_svg(by_lang: dict) -> str:
    items = sorted(by_lang.items(), key=lambda kv: (-kv[1]["n_defects"], kv[0]))
    w = 680
    row_h = 44
    pad_l, pad_r, pad_t, pad_b = 112, 138, 28, 22
    plot_w = w - pad_l - pad_r
    h = pad_t + row_h * max(1, len(items)) + pad_b

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Catch rate and false alarms by language">',
        f'<text x="{pad_l}" y="15" fill="#38bdf8" font-size="11" font-weight="600">&#9632; Old (Arm A)</text>',
        f'<text x="{pad_l + 96}" y="15" fill="#34d399" font-size="11" font-weight="600">&#9632; New (Arm B)</text>',
        f'<text x="{w - pad_r}" y="15" text-anchor="end" fill="#94a3b8" font-size="10">Catch rate (0-100%)</text>',
    ]
    for tick in (0, 25, 50, 75, 100):
        tx = pad_l + (tick / 100.0) * plot_w
        parts.append(f'<line x1="{tx:.1f}" y1="{pad_t}" x2="{tx:.1f}" y2="{h - pad_b}" stroke="#1e293b"/>')
        parts.append(f'<text x="{tx:.1f}" y="{h - 6}" text-anchor="middle" fill="#94a3b8" font-size="9.5">{tick}%</text>')

    for idx, (lang, st) in enumerate(items):
        yt = pad_t + idx * row_h + 4
        parts.append(f'<text x="{pad_l - 8}" y="{yt + 14}" text-anchor="end" fill="#e2e8f0" font-size="11.5" font-weight="600">{_esc(lang)}</text>')
        parts.append(f'<text x="{pad_l - 8}" y="{yt + 27}" text-anchor="end" fill="#94a3b8" font-size="9.5">{st["n_cases"]} cases</text>')
        wa = max(2.0, st["arm_a_rate"] * plot_w)
        wb = max(2.0, st["arm_b_rate"] * plot_w)
        parts.append(f'<rect x="{pad_l}" y="{yt + 3}" width="{wa:.1f}" height="12" rx="3" fill="#38bdf8" fill-opacity="0.85"/>')
        parts.append(f'<rect x="{pad_l}" y="{yt + 18}" width="{wb:.1f}" height="12" rx="3" fill="#34d399" fill-opacity="0.9"/>')
        fp_txt = ""
        if st.get("arm_a_fp") is not None and st.get("arm_b_fp") is not None:
            fp_txt = f" | FP {st['arm_a_fp']}->{st['arm_b_fp']}"
        parts.append(
            f'<text x="{w - pad_r + 8}" y="{yt + 18}" fill="#cbd5e1" font-size="10">'
            f'{st["arm_a_rate"]*100:.0f}%&rarr;{st["arm_b_rate"]*100:.0f}%{_esc(fp_txt)}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def _render_fisher_histogram_svg(fisher_dist: dict) -> str:
    bins = fisher_dist["bins"]
    obs_x = fisher_dist["observed_x"]
    p_two = fisher_dist["p_two_sided"]
    max_prob = max((b["prob"] for b in bins), default=1.0) or 1.0

    w, h = 680, 214
    pad_l, pad_r, pad_t, pad_b = 52, 24, 30, 44
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    n = max(1, len(bins))
    bar_w = max(4.0, (plot_w / n) - 3.0)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Chance distribution if Old and New were identical">',
        f'<text x="{pad_l}" y="16" fill="#e2e8f0" font-size="11" font-weight="600">Luck chance: {p_two * 100:.1f}% (Fisher p = {p_two:.4f})</text>',
        f'<text x="{w - pad_r}" y="16" text-anchor="end" fill="#94a3b8" font-size="10">Yellow/Red = at least as extreme as our run</text>',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{w - pad_r}" y2="{pad_t + plot_h}" stroke="#475569"/>',
    ]
    step_label = max(1, n // 12)
    for idx, b in enumerate(bins):
        bh = (b["prob"] / max_prob) * (plot_h - 6)
        bx = pad_l + (idx + 0.5) * (plot_w / n) - bar_w / 2
        by = pad_t + plot_h - bh
        is_obs = b.get("is_observed") or b["x"] == obs_x
        if is_obs:
            fill = "#f59e0b"
        elif b["in_tail"]:
            fill = "#ef4444"
        else:
            fill = "#475569"
        parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.5, bh):.1f}" rx="2" fill="{fill}"/>')
        if idx % step_label == 0 or is_obs:
            lbl_color = "#fbbf24" if is_obs else "#94a3b8"
            parts.append(f'<text x="{bx + bar_w / 2:.1f}" y="{pad_t + plot_h + 14}" text-anchor="middle" fill="{lbl_color}" font-size="9.5">{b["x"]}</text>')
        if is_obs:
            parts.append(f'<text x="{bx + bar_w / 2:.1f}" y="{max(pad_t + 10, by - 5):.1f}" text-anchor="middle" fill="#fbbf24" font-size="10" font-weight="700">Our run ({obs_x})</text>')

    parts.append(f'<text x="{pad_l + plot_w / 2:.1f}" y="{h - 6}" text-anchor="middle" fill="#94a3b8" font-size="10">Old (Arm A) hits if Old and New had identical skill</text>')
    parts.append("</svg>")
    return "".join(parts)


def _render_case_deltas_svg(scored: dict) -> str:
    deltas = scored["splits"]["all"]["per_case_deltas"]
    # Show moving cases first when there are many cases so the chart stays readable
    ordered = sorted(deltas, key=lambda x: (-abs(x["mean_delta"]), x["case"]))
    shown = ordered[:20]
    omitted_ties = len(ordered) - len(shown)

    w = 680
    row_h = 24
    pad_l, pad_r, pad_t, pad_b = 200, 62, 26, 26
    plot_w = w - pad_l - pad_r
    h = pad_t + row_h * max(1, len(shown)) + pad_b + (18 if omitted_ties else 0)
    mid_x = pad_l + plot_w / 2

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Per-case score difference between Old and New">',
        f'<line x1="{mid_x:.1f}" y1="{pad_t - 4}" x2="{mid_x:.1f}" y2="{pad_t + row_h * max(1, len(shown))}" stroke="#64748b" stroke-dasharray="3 3"/>',
        f'<text x="{mid_x:.1f}" y="15" text-anchor="middle" fill="#94a3b8" font-size="10">No change (0)</text>',
        f'<text x="{pad_l}" y="15" fill="#f43f5e" font-size="10">&larr; Old won</text>',
        f'<text x="{w - pad_r}" y="15" text-anchor="end" fill="#34d399" font-size="10">New won &rarr;</text>',
    ]
    for idx, item in enumerate(shown):
        y = pad_t + idx * row_h + 3
        d = item["mean_delta"]
        bw = abs(d) * (plot_w / 2)
        bx = mid_x if d >= 0 else mid_x - bw
        fill = "#34d399" if d > 0 else ("#f43f5e" if d < 0 else "#64748b")
        lbl = item["case"] if len(item["case"]) <= 28 else item["case"][:26] + "..."
        parts.append(f'<text x="{pad_l - 6}" y="{y + 12}" text-anchor="end" fill="#cbd5e1" font-size="10">{_esc(lbl)}</text>')
        parts.append(f'<rect x="{bx:.1f}" y="{y + 2}" width="{max(2.0, bw):.1f}" height="14" rx="3" fill="{fill}"/>')
        tx = (bx + bw + 4) if d >= 0 else (bx - 4)
        anchor = "start" if d >= 0 else "end"
        parts.append(f'<text x="{tx:.1f}" y="{y + 12}" text-anchor="{anchor}" fill="{fill}" font-size="10">{_signed_pct(d)}</text>')
    if omitted_ties:
        parts.append(
            f'<text x="{mid_x:.1f}" y="{h - 6}" text-anchor="middle" fill="#94a3b8" font-size="10">'
            f'+ {omitted_ties} additional tied cases omitted from chart (see table below)</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _render_e_process_svg(e_proc: dict | None) -> str:
    """Plot log10 anytime-valid e-value trajectories (E+ and E-) against the safe stopping threshold."""
    if not e_proc or not e_proc.get("trajectory"):
        return '<p class="muted">No sequential case trajectory available.</p>'
    traj = e_proc["trajectory"]
    thresh = float(e_proc.get("two_sided_threshold", 40.0))
    import math as _math

    def _log10(v: float) -> float:
        return _math.log10(max(1e-3, float(v)))

    y_vals = [_log10(thresh), 0.0]
    for pt in traj:
        y_vals.append(_log10(pt["e_pos"]))
        y_vals.append(_log10(pt["e_neg"]))
    y_min = min(-0.5, min(y_vals) - 0.15)
    y_max = max(_log10(thresh) + 0.3, max(y_vals) + 0.2)
    span_y = max(0.5, y_max - y_min)

    w, h = 640, 210
    pad_l, pad_r, pad_t, pad_b = 54, 24, 24, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    n = len(traj)

    def _x(step: int) -> float:
        if n <= 1:
            return pad_l + plot_w / 2.0
        return pad_l + ((step - 1) / (n - 1)) * plot_w

    def _y(lv: float) -> float:
        return pad_t + plot_h * (1.0 - (lv - y_min) / span_y)

    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Anytime-valid e-value evidence trajectory">',
    ]
    # Baseline E=1 line
    y_one = _y(0.0)
    parts.append(f'<line x1="{pad_l}" y1="{y_one:.1f}" x2="{w - pad_r}" y2="{y_one:.1f}" stroke="#334155" stroke-dasharray="3 3"/>')
    parts.append(f'<text x="{pad_l - 6}" y="{y_one + 3.5:.1f}" text-anchor="end" fill="#94a3b8" font-size="9.5">1x</text>')

    # Stop threshold line
    y_thr = _y(_log10(thresh))
    parts.append(f'<line x1="{pad_l}" y1="{y_thr:.1f}" x2="{w - pad_r}" y2="{y_thr:.1f}" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="5 3"/>')
    parts.append(f'<text x="{pad_l - 6}" y="{y_thr + 3.5:.1f}" text-anchor="end" fill="#f59e0b" font-size="9.5">{thresh:.0f}x</text>')
    parts.append(f'<text x="{w - pad_r}" y="{y_thr - 4:.1f}" text-anchor="end" fill="#f59e0b" font-size="9.5">Safe early-stop bar ({thresh:.0f}x, anytime &alpha;={e_proc.get("alpha", 0.05)})</text>')

    pts_pos = [f'{_x(p["step"]):.1f},{_y(_log10(p["e_pos"])):.1f}' for p in traj]
    pts_neg = [f'{_x(p["step"]):.1f},{_y(_log10(p["e_neg"])):.1f}' for p in traj]
    if len(traj) == 1:
        x0 = _x(1)
        parts.append(f'<circle cx="{x0:.1f}" cy="{_y(_log10(traj[0]["e_pos"])):.1f}" r="4" fill="#34d399"/>')
        parts.append(f'<circle cx="{x0:.1f}" cy="{_y(_log10(traj[0]["e_neg"])):.1f}" r="4" fill="#f43f5e"/>')
    else:
        parts.append(f'<polyline fill="none" stroke="#34d399" stroke-width="2.2" points="{" ".join(pts_pos)}"/>')
        parts.append(f'<polyline fill="none" stroke="#f43f5e" stroke-width="1.8" stroke-dasharray="4 3" points="{" ".join(pts_neg)}"/>')

    stop_step = e_proc.get("first_stop_step")
    if stop_step is not None and 1 <= stop_step <= n:
        sx = _x(stop_step)
        pt = traj[stop_step - 1]
        first_dec = e_proc.get("first_stop_decision")
        if first_dec is None:
            first_dec = e_proc.get("stop_decision")
        is_pos = first_dec == "stop_supported"
        sy = _y(_log10(pt["e_pos"] if is_pos else pt["e_neg"]))
        scol = "#34d399" if is_pos else "#f43f5e"
        parts.append(f'<circle cx="{sx:.1f}" cy="{sy:.1f}" r="5.5" fill="{scol}" stroke="#0f172a" stroke-width="2"/>')
        parts.append(f'<text x="{sx:.1f}" y="{max(14.0, sy - 9):.1f}" text-anchor="middle" fill="{scol}" font-size="9.5" font-weight="700">Stop @ case {stop_step}</text>')

    parts.append(f'<text x="{pad_l}" y="14" fill="#34d399" font-size="10">Green: E+ (New &gt; null) = {e_proc["e_pos"]:.2f}x (max {e_proc["max_e_pos"]:.2f}x)</text>')
    parts.append(f'<text x="{w - pad_r}" y="14" text-anchor="end" fill="#f43f5e" font-size="10">Red: E- (Harm) = {e_proc["e_neg"]:.2f}x</text>')
    cs_info = e_proc.get("confidence_sequence")
    bet_lbl = e_proc.get("betting", "mixture")
    cs_txt = ""
    if cs_info:
        conf_pct = round((1.0 - float(e_proc.get("alpha", 0.05))) * 100.0, 2)
        if cs_info.get("empty") or cs_info.get("lower") is None or cs_info.get("upper") is None:
            cs_txt = f" &middot; {conf_pct:g}% CS: empty (regime shift)"
        else:
            cs_txt = f" &middot; {conf_pct:g}% CS [{cs_info['lower']:+.3f}, {cs_info['upper']:+.3f}]"
    parts.append(
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{h - 6}" text-anchor="middle" fill="#94a3b8" font-size="9.5">'
        f'Cases (1..{n}) &middot; Betting: {_esc(bet_lbl)} &middot; Anytime p = {e_proc["anytime_p_two_sided"]:.4f}{cs_txt} &middot; {_esc(e_proc["stop_decision"])}</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


def _render_efficiency_svg(eff: dict, scored: dict) -> str:
    """Plot Newcombe one-sided lower bounds vs. non-inferiority margin plus cost reduction bar."""
    margin = float(eff["margin"])
    all_lo = float(eff["all_newcombe_one_sided_lower"])
    ho_lo = eff.get("heldout_newcombe_one_sided_lower")
    all_d = float(scored["splits"]["all"]["delta"])
    ho_d = float(scored["splits"]["heldout"]["delta"]) if scored["splits"]["heldout"].get("n_defects") else None

    w, h = 640, 175
    pad_l, pad_r, pad_t = 128, 36, 26
    plot_w = w - pad_l - pad_r
    lo_x, hi_x = -0.35, 0.35

    def _x(v: float) -> float:
        clamped = max(lo_x, min(hi_x, v))
        return pad_l + ((clamped - lo_x) / (hi_x - lo_x)) * plot_w

    xm = _x(-margin)
    x0 = _x(0.0)
    tango = eff.get("tango_paired")
    rows = [("All Cases", all_lo, all_d, eff["non_inferior_all"])]
    if ho_lo is not None and ho_d is not None:
        rows.append(("Unseen / Held-out", float(ho_lo), float(ho_d), eff["non_inferior_heldout"]))
    if tango is not None:
        rows.append((f"Tango Paired (p={tango['p_noninferiority']:.3f})", float(tango["one_sided_lower"]), float(tango["obs_delta"]), bool(tango["non_inferior"])))
    h = 105 + len(rows) * 34
    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Non-inferiority lower bounds against margin">',
        f'<rect x="{pad_l}" y="{pad_t}" width="{max(1.0, xm - pad_l):.1f}" height="{len(rows) * 34 + 8}" fill="#4c0519" opacity="0.45"/>',
        f'<line x1="{xm:.1f}" y1="{pad_t}" x2="{xm:.1f}" y2="{pad_t + len(rows) * 34 + 12}" stroke="#f43f5e" stroke-width="1.8" stroke-dasharray="4 3"/>',
        f'<line x1="{x0:.1f}" y1="{pad_t}" x2="{x0:.1f}" y2="{pad_t + len(rows) * 34 + 12}" stroke="#475569" stroke-dasharray="3 3"/>',
        f'<text x="{xm:.1f}" y="17" text-anchor="middle" fill="#fda4af" font-size="9.5">Non-inferiority cutoff (-{margin * 100:.1f} pts)</text>',
        f'<text x="{x0:.1f}" y="17" text-anchor="middle" fill="#94a3b8" font-size="9.5">0 pts (parity)</text>',
    ]
    for i, (lbl, bound, pt, ok) in enumerate(rows):
        y = pad_t + 20 + i * 34
        col = "#34d399" if ok else "#f43f5e"
        parts.append(f'<text x="{pad_l - 8}" y="{y + 4}" text-anchor="end" fill="#e2e8f0" font-size="10.5">{_esc(lbl)}</text>')
        parts.append(f'<line x1="{_x(bound):.1f}" y1="{y}" x2="{_x(pt):.1f}" y2="{y}" stroke="{col}" stroke-width="3"/>')
        parts.append(f'<circle cx="{_x(bound):.1f}" cy="{y}" r="4" fill="{col}"/>')
        parts.append(f'<circle cx="{_x(pt):.1f}" cy="{y}" r="5.5" fill="#38bdf8" stroke="#0f172a" stroke-width="1.5"/>')
        parts.append(f'<text x="{_x(pt) + 8:.1f}" y="{y + 4}" fill="{col}" font-size="10">lower {_signed_pct(bound)} (delta {_signed_pct(pt)})</text>')

    ca, cb, cr = eff.get("arm_a_cost"), eff.get("arm_b_cost"), eff.get("cost_reduction_pct")
    if ca is not None and cb is not None and cr is not None:
        unit = f" {eff['cost_unit']}" if eff.get("cost_unit") else ""
        pct_fill = "#34d399" if eff["cost_reduction_met"] else "#f59e0b"
        parts.append(
            f'<text x="{pad_l}" y="{h - 14}" fill="#cbd5e1" font-size="11">'
            f'Cost ({_esc(eff.get("cost_metric", "cost"))}): '
            f'<tspan font-weight="700" fill="#e2e8f0">{ca:g}{_esc(unit)}</tspan> &rarr; '
            f'<tspan font-weight="700" fill="#34d399">{cb:g}{_esc(unit)}</tspan> '
            f'(<tspan font-weight="700" fill="{pct_fill}">{-cr * 100:+.1f}%</tspan>; '
            f'target &le; -{eff["min_cost_reduction"] * 100:.0f}%)</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _fmt_tok_summary(prov_info: dict, arm_prefix: str) -> str:
    """Format compact mean token summary for one provider and arm."""
    inp = float(prov_info.get(f"{arm_prefix}_input_tokens_mean") or 0.0)
    cached = float(prov_info.get(f"{arm_prefix}_cached_input_tokens_mean") or 0.0)
    cw = float(prov_info.get(f"{arm_prefix}_cache_write_tokens_mean") or 0.0)
    out = float(prov_info.get(f"{arm_prefix}_output_tokens_mean") or 0.0)
    reas = float(prov_info.get(f"{arm_prefix}_reasoning_tokens_mean") or 0.0)
    if inp == 0.0 and cached == 0.0 and cw == 0.0 and out == 0.0 and reas == 0.0:
        return "-"
    parts = [f"in {inp:,.0f}" + (f" (cached {cached:,.0f})" if cached > 0 else "")]
    if cw > 0:
        parts.append(f"write {cw:,.0f}")
    parts.append(f"out {out:,.0f}" + (f" (reas {reas:,.0f})" if reas > 0 else ""))
    return " / ".join(parts)


def _fmt_model_entries(entries: list[dict] | None) -> str:
    if not entries:
        return "not recorded"
    parts = []
    for entry in entries:
        label = f"{entry.get('provider', '?')}/{entry.get('model_id', '?')}"
        extras = []
        if entry.get("reasoning_effort"):
            extras.append(f"effort={entry['reasoning_effort']}")
        if entry.get("role"):
            extras.append(f"role={entry['role']}")
        if entry.get("count", 1) != 1:
            extras.append(f"x{entry['count']}")
        if extras:
            label += f" ({', '.join(extras)})"
        parts.append(label)
    return "; ".join(parts)


def _render_model_provenance_html(mp: dict | None) -> str:
    if not isinstance(mp, dict):
        return ""
    cmp_type = mp.get("comparison_type") or "unspecified"
    if not mp.get("present"):
        status_pill = '<span class="pill" style="background:rgba(245,158,11,0.18);color:#f59e0b;">Missing</span>'
        body = (
            f'<div class="sub">Comparison: <code>{_esc(cmp_type)}</code> &middot; '
            'Old/New arm model IDs and reasoning effort were omitted.</div>'
        )
    else:
        match = mp.get("models_match")
        if match:
            status_pill = '<span class="pill" style="background:rgba(52,211,153,0.16);color:#34d399;">Matched Arms</span>'
        elif cmp_type == "model_or_config":
            status_pill = '<span class="pill" style="background:rgba(56,189,248,0.16);color:#38bdf8;">Intentional Model/Config Comparison</span>'
        else:
            status_pill = '<span class="pill" style="background:rgba(248,113,113,0.18);color:#f87171;">Model Mismatch</span>'
        body = (
            f'<div class="sub" style="margin-top:4px;">'
            f'Comparison: <code>{_esc(cmp_type)}</code> &middot; '
            f'<strong>Old (Arm A):</strong> <code>{_esc(_fmt_model_entries(mp.get("arm_a_model")))}</code> &middot; '
            f'<strong>New (Arm B):</strong> <code>{_esc(_fmt_model_entries(mp.get("arm_b_model")))}</code>'
            f'</div>'
        )
    return (
        '<div style="margin-top:12px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:rgba(15,23,42,0.35);">'
        f'<div style="display:flex;align-items:center;gap:8px;font-size:0.86rem;"><strong>Model Provenance</strong>{status_pill}</div>'
        f'{body}'
        '</div>'
    )


def _render_preflight_html(pf: dict | None) -> str:
    if not isinstance(pf, dict) or not pf.get("present"):
        return ""
    passed = bool(pf.get("passed"))
    if passed:
        pill = '<span class="pill" style="background:rgba(52,211,153,0.16);color:#34d399;">Passed</span>'
    else:
        pill = '<span class="pill" style="background:rgba(248,113,113,0.18);color:#f87171;">Failed</span>'
    details = [
        f'Arm A denials: <code>{int(pf.get("arm_a_search_denials") or 0)}</code>',
        f'Arm B denials: <code>{int(pf.get("arm_b_search_denials") or 0)}</code>',
        f'Snapshot mutated: <code>{"yes" if pf.get("snapshot_mutated") else "no"}</code>',
        f'MCP calls: <code>{int(pf.get("unexpected_mcp_calls") or 0)}</code>',
        f'Hooks: <code>{int(pf.get("unexpected_hooks") or 0)}</code>',
    ]
    if pf.get("harness"):
        details.insert(0, f'Harness: <code>{_esc(pf["harness"])}</code>')
    asym_html = (
        f'<div class="sub" style="margin-top:4px;"><strong>Tool asymmetry:</strong> {_esc(pf["tool_asymmetry"])}</div>'
        if pf.get("tool_asymmetry")
        else ""
    )
    return (
        '<div style="margin-top:12px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:rgba(15,23,42,0.35);">'
        f'<div style="display:flex;align-items:center;gap:8px;font-size:0.86rem;"><strong>Clean-Room Preflight</strong>{pill}</div>'
        f'<div class="sub" style="margin-top:4px;">{" &middot; ".join(details)}</div>'
        f'{asym_html}'
        '</div>'
    )


def _render_cost_breakdown_table(cb: dict) -> str:
    """Render per-provider USD spend, token usage, and unpriced-provider status."""
    all_cb = cb.get("all") or {}
    providers = all_cb.get("providers") or {}
    if not providers:
        return ""
    banner = ""
    if not cb.get("complete", True):
        unp = cb.get("unpriced_providers") or {}
        bits = [
            f"{arm}: {', '.join(provs)}"
            for arm, provs in (("Old (Arm A)", unp.get("arm_a") or ()), ("New (Arm B)", unp.get("arm_b") or ()))
            if provs
        ]
        banner = (
            '<div class="audit-warn" style="padding:10px 12px;border-radius:8px;margin:10px 0;font-size:0.86rem;">'
            f'<strong>Unpriced provider spend detected ({_esc("; ".join(bits))}):</strong> '
            'combined USD totals omit unpriced token spend and <code>efficiency_supported</code> is blocked.'
            '</div>'
        )
    rows_html = []
    for prov, pinfo in providers.items():
        a_usd = _fmt_cost(pinfo.get("arm_a_usd_mean"), "USD") if pinfo.get("arm_a_priced") else "unpriced"
        b_usd = _fmt_cost(pinfo.get("arm_b_usd_mean"), "USD") if pinfo.get("arm_b_priced") else "unpriced"
        a_tok = _fmt_tok_summary(pinfo, "arm_a")
        b_tok = _fmt_tok_summary(pinfo, "arm_b")
        ok = bool(pinfo.get("arm_a_priced") and pinfo.get("arm_b_priced"))
        status_html = (
            '<span class="pill" style="background:rgba(52,211,153,0.16);color:#34d399;">Priced</span>'
            if ok
            else '<span class="pill" style="background:rgba(245,158,11,0.18);color:#f59e0b;">Unpriced</span>'
        )
        rows_html.append(
            f'<tr><td><code>{_esc(prov)}</code></td>'
            f'<td>{_esc(a_usd)}</td><td class="muted">{_esc(a_tok)}</td>'
            f'<td>{_esc(b_usd)}</td><td class="muted">{_esc(b_tok)}</td>'
            f'<td>{status_html}</td></tr>'
        )
    scope_note = (
        "Aggregate mean/case"
        if cb.get("aggregate_only")
        else f"Mean per case across n={all_cb.get('n_cases', 0)} cases"
    )
    a_sub = _fmt_cost(all_cb.get("arm_a_priced_usd_mean"), "USD")
    b_sub = _fmt_cost(all_cb.get("arm_b_priced_usd_mean"), "USD")
    return (
        f'{banner}'
        f'<div class="sub" style="margin:12px 0 6px;"><strong>Per-Provider Breakdown</strong> '
        f'({ _esc(scope_note) }; priced subtotal: {_esc(a_sub)} &rarr; {_esc(b_sub)})</div>'
        '<table><thead><tr><th>Provider</th><th>Old Mean USD</th><th>Old Mean Tokens</th>'
        '<th>New Mean USD</th><th>New Mean Tokens</th><th>Status</th></tr></thead>'
        f'<tbody>{"".join(rows_html)}</tbody></table>'
    )


def _render_per_case_cost_svg(pcc: dict) -> str:
    """Plot paired per-case cost savings (green = saved, red = higher cost)."""
    items = sorted(
        pcc.get("per_case") or [],
        key=lambda x: (0 if x["split"] == "heldout" else 1, -(x["reduction"] or 0.0), x["case"]),
    )
    if not items:
        return '<p class="muted">No per-case cost data.</p>'
    max_abs = max(abs(x["reduction"]) for x in items) or 1.0
    unit = pcc.get("unit", "")
    w = 780
    label_col = 165
    gutter_l, gutter_r, pad_t = 140, 140, 24
    plot_l = label_col + gutter_l
    plot_r = w - gutter_r
    row_h = 24
    h = pad_t + len(items) * row_h + 18
    plot_w = plot_r - plot_l
    mid_x = plot_l + plot_w / 2
    parts = [
        f'<svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Per-case paired cost reduction">',
        f'<line x1="{mid_x:.1f}" y1="{pad_t - 4}" x2="{mid_x:.1f}" y2="{h - 14}" stroke="#475569" stroke-dasharray="3 3"/>',
        f'<text x="{plot_l}" y="15" fill="#f43f5e" font-size="10">&larr; Higher cost</text>',
        f'<text x="{plot_r}" y="15" text-anchor="end" fill="#34d399" font-size="10">Cost saved &rarr;</text>',
    ]
    for idx, item in enumerate(items):
        y = pad_t + idx * row_h + 3
        red = item["reduction"]
        bw = (abs(red) / max_abs) * (plot_w / 2)
        bx = mid_x if red >= 0 else mid_x - bw
        fill = "#34d399" if red > 0 else ("#f43f5e" if red < 0 else "#64748b")
        tag = "[H] " if item["split"] == "heldout" else "[D] "
        raw_lbl = tag + item["case"]
        lbl = raw_lbl if len(raw_lbl) <= 28 else raw_lbl[:26] + "..."
        pct_s = f" ({-item['reduction_pct'] * 100:+.0f}%)" if item.get("reduction_pct") is not None else ""
        val_s = f"{'-' if red > 0 else ('+' if red < 0 else '')}{_fmt_cost(abs(red), unit)}{pct_s}"
        parts.append(f'<text x="{label_col - 6}" y="{y + 12}" text-anchor="end" fill="#cbd5e1" font-size="10">{_esc(lbl)}</text>')
        parts.append(f'<rect x="{bx:.1f}" y="{y + 2}" width="{max(2.0, bw):.1f}" height="14" rx="3" fill="{fill}"/>')
        tx = (bx + bw + 4) if red >= 0 else (bx - 4)
        anchor = "start" if red >= 0 else "end"
        parts.append(f'<text x="{tx:.1f}" y="{y + 12}" text-anchor="{anchor}" fill="{fill}" font-size="10">{_esc(val_s)}</text>')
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
    """Render a zero-dependency interactive HTML report explaining eval scores, power, precision, and presumptions."""
    verdict = scored["verdict"]
    verdict_labels = {
        "supported": ("Proven Win", "badge-good"),
        "precision_supported": ("Proven Precision Win", "badge-good"),
        "efficiency_supported": ("Proven Efficiency Win", "badge-good"),
        "directional_positive": ("Promising — Needs More Data", "badge-warn"),
        "inconclusive": ("Inconclusive / Noise", "badge-muted"),
        "underpowered": ("Too Few Runs", "badge-bad"),
        "regression": ("Regression — Do Not Ship", "badge-bad"),
    }
    verdict_human, badge_class = verdict_labels.get(verdict, (verdict, "badge-muted"))
    if scored.get("release_gate_failures"):
        verdict_human, badge_class = ("Blocked by Release Gate", "badge-bad")

    all_s = scored["splits"]["all"]
    ho_s = scored["splits"]["heldout"]
    obs_s = scored["splits"].get("observable")
    gr = scored["guardrails"]
    prec = scored.get("precision") or {}
    by_lang = scored.get("by_lang") or {}
    case_sf = all_s["case_level_sign_flip"]
    sf_method_label = "Exact" if case_sf.get("method") == "exact" else "Monte Carlo"
    warnings = scored.get("presumption_warnings") or []
    what_happened, luck_line, next_step = _build_plain_tldr(scored, sanity_gate, weak_recall)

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
    for rgf in scored.get("release_gate_failures") or []:
        audit_items.append(f'<li class="audit-fail"><strong>Release gate blocked:</strong> {_esc(rgf)}</li>')
    for w in warnings:
        audit_items.append(f'<li class="audit-warn"><strong>Heads up (presumption check):</strong> {_esc(w)}</li>')
    if not audit_items:
        audit_items.append('<li class="audit-ok">All automated guardrail and statistical presumption checks passed cleanly.</li>')

    has_ens = "ensemble_draw" in scored
    ens_mode = scored.get("ensemble_mode", "pure")
    ens_draw = scored.get("ensemble_draw", 4)
    ens_b_key = "hybrid_ab_p_2plus" if ens_mode == "hybrid" else "arm_b_p_2plus"
    ens_label = f"{ens_draw}-Agent Team (Hybrid 2+)" if ens_mode == "hybrid" else f"{ens_draw}-Agent Team (New 2+)"
    has_lang = any("lang" in r for r in scored["per_defect"])
    has_ctx = any("context_sufficient" in r for r in scored["per_defect"])
    has_row_fp = any("arm_a_fp" in r for r in scored["per_defect"])
    pcc = scored.get("per_case_cost")
    has_row_cost = any("arm_a_cost" in r for r in scored["per_defect"])
    pcc_unit = (pcc or {}).get("unit", "")
    pcc_metric = (pcc or {}).get("metric", "cost")

    defect_rows = []
    for row in scored["per_defect"]:
        dir_cls = {"improved": "dir-up", "regressed": "dir-down", "tied": "dir-tie"}[row["direction"]]
        split_human = "Practice" if row["split"] == "dev" else "Unseen"
        lang_val = row.get("lang", "")
        ctx_val = row.get("context_sufficient")
        fp_fixed = (row.get("arm_a_fp", 0) > row.get("arm_b_fp", 0)) if has_row_fp else False
        cost_saved = (
            row.get("arm_a_cost") is not None
            and row.get("arm_b_cost") is not None
            and row["arm_b_cost"] < row["arm_a_cost"]
        ) if has_row_cost else False
        lang_cell = f'<td><span class="pill pill-lang">{_esc(lang_val or "-")}</span></td>' if has_lang else ""
        ctx_cell = ""
        if has_ctx:
            ctx_lbl = "Yes" if ctx_val is True else ("No (blocked)" if ctx_val is False else "-")
            ctx_cls = "dir-up" if ctx_val is True else "muted"
            ctx_cell = f'<td class="{ctx_cls}">{ctx_lbl}</td>'
        fp_cell = ""
        if has_row_fp:
            fa, fb = row.get("arm_a_fp"), row.get("arm_b_fp")
            if fa is not None and fb is not None:
                fcls = "dir-up" if fb < fa else ("dir-down" if fb > fa else "muted")
                fp_cell = f'<td class="{fcls}">{fa} &rarr; {fb}</td>'
            else:
                fp_cell = '<td class="muted">-</td>'
        cost_cell = ""
        if has_row_cost:
            ca, cb = row.get("arm_a_cost"), row.get("arm_b_cost")
            if ca is not None and cb is not None:
                ccls = "dir-up" if cb < ca else ("dir-down" if cb > ca else "muted")
                cost_cell = f'<td class="{ccls}">{_esc(_fmt_cost(ca, pcc_unit))} &rarr; {_esc(_fmt_cost(cb, pcc_unit))}</td>'
            else:
                cost_cell = '<td class="muted">-</td>'
        ens_cell = ""
        if has_ens:
            ens_cell = f'<td>{_pct(row.get("arm_a_p_2plus"))} &rarr; <strong>{_pct(row.get(ens_b_key))}</strong></td>'
        defect_rows.append(
            f'<tr data-split="{_esc(row["split"])}" data-dir="{_esc(row["direction"])}" '
            f'data-lang="{_esc(lang_val)}" data-obs="{"1" if ctx_val is True else "0"}" '
            f'data-fpfixed="{"1" if fp_fixed else "0"}" data-costsaved="{"1" if cost_saved else "0"}" '
            f'data-search="{_esc((row["case"] + " " + row["defect"] + " " + lang_val).lower())}">'
            f'<td><code>{_esc(row["case"])}</code></td>'
            f'<td>{_esc(row["defect"])}</td>'
            f'{lang_cell}'
            f'<td><span class="pill pill-{_esc(row["split"])}">{split_human}</span></td>'
            f'{ctx_cell}'
            f'<td>{_esc(row["arm_a"])} ({_pct(row["arm_a_rate"])})</td>'
            f'<td>{_esc(row["arm_b"])} ({_pct(row["arm_b_rate"])})</td>'
            f'<td class="{dir_cls}">{_signed_pct(row["delta"])}</td>'
            f'{fp_cell}'
            f'{cost_cell}'
            f'<td>{row["fisher_p"] * 100:.1f}% <span class="muted">(p={row["fisher_p"]:.3f})</span></td>'
            f'{ens_cell}'
            f'</tr>'
        )

    fp_totals_known = prec.get("fp_totals_known", True)
    lang_options = "".join(f'<option value="{_esc(k)}">{_esc(k)} ({by_lang[k]["n_cases"]})</option>' for k in sorted(by_lang))
    fp_kpi_sub = (
        f"FP/run: {gr['arm_a_fp_per_trial']:.3f} &rarr; {gr['arm_b_fp_per_trial']:.3f}"
        if fp_totals_known
        else "FP/run: n/a (incomplete)"
    )
    if prec.get("clean_fisher_p") is not None:
        fp_kpi_sub += f" (clean p={prec['clean_fisher_p']:.4f})"
    fp_total_html = (
        f'{gr["arm_a_false_positives"]} &rarr; {gr["arm_b_false_positives"]}'
        if fp_totals_known
        else "n/a (incomplete)"
    )
    obs_kpi_html = ""
    if obs_s and obs_s.get("n_defects", 0) > 0:
        obs_kpi_html = (
            f'<div class="kpi">'
            f'<div class="k">Observable Bugs Only</div>'
            f'<div class="v">{_pct(obs_s["arm_a_rate"])} &rarr; {_pct(obs_s["arm_b_rate"])}</div>'
            f'<div class="s">{_signed_pct(obs_s["delta"])} across {obs_s["n_defects"]} context-sufficient bugs</div>'
            f'</div>'
        )
    cb = scored.get("cost_breakdown")
    cb_html = _render_cost_breakdown_table(cb) if cb else ""
    mp_html = _render_model_provenance_html(scored.get("model_provenance"))
    pf_html = _render_preflight_html(scored.get("preflight"))
    pcc_kpi_html = ""
    pcc_section_html = ""
    if pcc and pcc.get("all", {}).get("n_cases", 0) > 0:
        pa = pcc["all"]
        pho = pcc.get("heldout") or {}
        red_pct_s = f"{-pa['mean_reduction_pct'] * 100:+.1f}%" if pa.get("mean_reduction_pct") is not None else "n/a"
        sf_s = f"sign-flip p={pa['sign_flip']['p_two_sided']:.4f} (1-sided {pa['sign_flip']['p_positive']:.4f})"
        if cb and not cb.get("complete", True):
            sf_s += " | incomplete (unpriced provider)"
        pcc_kpi_html = (
            f'<div class="kpi">'
            f'<div class="k">Per-Case {_esc(pcc_metric)} (Mean)</div>'
            f'<div class="v">{_esc(_fmt_cost(pa["arm_a_mean"], pcc_unit))} &rarr; {_esc(_fmt_cost(pa["arm_b_mean"], pcc_unit))}</div>'
            f'<div class="s">{_esc(red_pct_s)} | {_esc(sf_s)}</div>'
            f'</div>'
        )
        pcc_section_html = (
            '<div class="card" style="margin-top:16px;">'
            f'<h2>4e. Did {_esc(pcc_metric)} Drop Across Cases, or Just One Outlier?</h2>'
            '<div class="howto"><strong>How to read this:</strong> Every distinct case gets an equal scale-invariant vote on cost so high-baseline outliers cannot fake an average cost drop. '
            'Green bars pointing right mean New used less cost; red bars pointing left mean New cost more. '
            f'Mean: <strong>{_esc(_fmt_cost(pa["arm_a_mean"], pcc_unit))} &rarr; {_esc(_fmt_cost(pa["arm_b_mean"], pcc_unit))}</strong> '
            f'(median: {_esc(_fmt_cost(pa["arm_a_median"], pcc_unit))} &rarr; {_esc(_fmt_cost(pa["arm_b_median"], pcc_unit))}; '
            f'all two-sided p={pa["sign_flip"]["p_two_sided"]:.4f}, one-sided p={pa["sign_flip"]["p_positive"]:.4f}'
            + (
                f'; held-out two-sided p={pho["sign_flip"]["p_two_sided"]:.4f}, one-sided p={pho["sign_flip"]["p_positive"]:.4f}'
                if pho.get("n_cases", 0) > 0
                else ""
            )
            + ').</div>'
            f'{_render_per_case_cost_svg(pcc)}'
            f'{cb_html}'
            '</div>'
        )
    elif cb_html:
        all_cb = cb.get("all") or {}
        a_sub = _fmt_cost(all_cb.get("arm_a_priced_usd_mean"), "USD")
        b_sub = _fmt_cost(all_cb.get("arm_b_priced_usd_mean"), "USD")
        status_note = "complete" if cb.get("complete", True) else "incomplete (unpriced provider)"
        pcc_kpi_html = (
            f'<div class="kpi">'
            f'<div class="k">Multi-Provider Cost (Priced Subtotal)</div>'
            f'<div class="v">{_esc(a_sub)} &rarr; {_esc(b_sub)}</div>'
            f'<div class="s">{_esc(status_note)}</div>'
            f'</div>'
        )
        pcc_section_html = (
            '<div class="card" style="margin-top:16px;">'
            '<h2>4e. Multi-Provider Cost &amp; Token Breakdown</h2>'
            '<div class="howto"><strong>How to read this:</strong> Breaks down per-provider spend and token counts across arms. '
            'Combined USD efficiency wins require all active providers to have explicit USD or <code>cost.pricing</code> rates.</div>'
            f'{cb_html}'
            '</div>'
        )
    gr_ni = gr.get("non_inferiority")
    ni_banner_html = ""
    if gr_ni:
        ni_m_pts = float(gr_ni.get("margin", 0.0)) * 100
        ni_status = "Passed" if gr_ni.get("passed") else "Failed"
        ni_tol_list = gr_ni.get("tolerated") or []
        ni_tol_txt = f" (tolerated: {', '.join(str(x) for x in ni_tol_list)})" if ni_tol_list else ""
        ni_cls = "dir-up" if gr_ni.get("passed") else "dir-down"
        ni_banner_html = (
            f'<p class="sub" style="margin-top:8px;">Guardrail non-inferiority margin: '
            f'<strong>{ni_m_pts:.1f} pts (one-sided)</strong> &mdash; '
            f'<span class="{ni_cls}">{_esc(ni_status)}</span>{_esc(ni_tol_txt)}.</p>'
        )

    precision_section_html = (
        '<div class="grid2" style="margin-top:16px;">'
        '<div class="card" style="margin-bottom:0;">'
        '<h2>3b. Did False Alarms Drop? (Precision &amp; Clean-Code Restraint)</h2>'
        '<div class="howto"><strong>How to read this:</strong> Catching bugs is useless if New cries wolf on clean code. '
        'For <strong>Clean-Code Accuracy</strong>, a longer green bar is better. For <strong>False Alarms</strong>, a shorter green bar is better.</div>'
        f'{_render_precision_svg(scored)}'
        f'{ni_banner_html}'
        '</div>'
        + (
            '<div class="card" style="margin-bottom:0;">'
            '<h2>3c. How Did It Perform By Language?</h2>'
            '<div class="howto"><strong>How to read this:</strong> Breaks down bug-catching and false-alarm changes by language so you immediately see where New wins vs. where blind spots remain.</div>'
            f'{_render_lang_breakdown_svg(by_lang)}'
            '</div>'
            if by_lang
            else '<div class="card" style="margin-bottom:0;"><h2>3c. Safety &amp; False-Alarm Summary</h2>'
                 '<div class="howto"><strong>How to read this:</strong> Add optional <code>"lang"</code> tags on defect rows to unlock a per-language breakdown chart here.</div>'
                 f'<p class="sub">Total false positives: <strong>{fp_total_html}</strong> '
                 f'| Harmful fixes: <strong>{gr["arm_a_harmful_fixes"]} &rarr; {gr["arm_b_harmful_fixes"]}</strong> '
                 f'| Clean-code specificity: <strong>{_esc(gr["arm_a_clean_specificity"])} &rarr; {_esc(gr["arm_b_clean_specificity"])}</strong>.</p></div>'
        )
        + '</div>'
    )

    slider_max_cases = max(60, all_s["n_cases"] + 10)
    sim_init = {
        "p0": max(0.05, min(0.90, round(all_s["arm_a_rate"], 2))),
        "lift": max(0.02, min(0.40, round(max(0.05, abs(all_s["delta"])), 2))),
        "cases": max(2, min(slider_max_cases, all_s["n_cases"])),
        "reps": max(1, min(20, min(scored["observed_min_replicates"]["arm_a"], scored["observed_min_replicates"]["arm_b"]))),
        "icc": 0.30,
    }
    raw_payload = {"scored": scored, "sanity_gate": sanity_gate, "fisher_dist": fisher_dist}

    e_proc_all = (
        (scored.get("efficiency") or {}).get("e_process_noninferiority")
        or all_s.get("e_process")
    )
    eff_block = scored.get("efficiency")
    seq_eff_cards = [
        '<div class="card" style="margin-bottom:0;">'
        '<h2>4c. Anytime-Valid Sequential Evidence (Safe Early Stopping)</h2>'
        '<div class="howto"><strong>How to read this:</strong> Unlike regular p-values, you can check this curve after every single case without p-hacking (Ville\'s inequality). '
        'If <strong>green</strong> crosses the dashed gold stop bar, you can stop early and declare a win; if <strong>red</strong> crosses, abort a regression early.</div>'
        f'{_render_e_process_svg(e_proc_all)}'
        '</div>'
    ]
    if eff_block is not None:
        seq_eff_cards.append(
            '<div class="card" style="margin-bottom:0;">'
            '<h2>4d. Non-Inferiority &amp; Cost Efficiency (Newcombe / Tango)</h2>'
            '<div class="howto"><strong>How to read this:</strong> Proves a cheaper/simpler Arm B stays safely to the right of the red cutoff line (no meaningful recall loss) while cutting cost.</div>'
            f'{_render_efficiency_svg(eff_block, scored)}'
            '</div>'
        )
    seq_eff_html = (
        f'<div class="grid2" style="margin-top:16px;">{"".join(seq_eff_cards)}</div>'
        if len(seq_eff_cards) == 2
        else f'<div style="margin-top:16px;">{seq_eff_cards[0]}</div>'
    )

    mt = scored.get("multiple_testing") or {}
    rel = all_s.get("reliability") or {}
    diag = scored.get("item_diagnostics") or {}
    adv_cards = []
    if mt or rel:
        mt_rows = []
        p_vals_mt = mt.get("p_values") or {}
        e_vals_mt = mt.get("e_values") or {}
        bh_mt = mt.get("bh") or {}
        ebh_mt = mt.get("e_bh") or {}
        bh_adj = bh_mt.get("adjusted_p") or {}
        bh_rej = set(bh_mt.get("rejected") or ())
        ebh_adj = ebh_mt.get("adjusted_e_p") or {}
        ebh_rej = set(ebh_mt.get("rejected") or ())
        for mname, mp in p_vals_mt.items():
            ev_s = f"{e_vals_mt[mname]:.2f}x" if mname in e_vals_mt else "n/a"
            bh_p_s = f"{bh_adj[mname]:.4f}" if mname in bh_adj else "n/a"
            ebh_s = f"{ebh_adj[mname]:.4f}" if mname in ebh_adj else "n/a"
            bh_flag = '<span class="dir-up">Yes</span>' if mname in bh_rej else '<span class="muted">No</span>'
            ebh_flag = (
                ('<span class="dir-up">Yes</span>' if mname in ebh_rej else '<span class="muted">No</span>')
                if mname in ebh_adj
                else '<span class="muted">-</span>'
            )
            mt_rows.append(
                f'<tr><td><code>{_esc(mname)}</code></td><td>{mp:.4f}</td><td>{bh_p_s} ({bh_flag})</td>'
                f'<td>{ev_s}</td><td>{ebh_s} ({ebh_flag})</td></tr>'
            )
        rel_rows = []
        for kv in rel.get("k_values") or []:
            ks = str(kv)
            pa_k = (rel.get("arm_a_pass_pow_k") or {}).get(ks)
            pb_k = (rel.get("arm_b_pass_pow_k") or {}).get(ks)
            ata_k = (rel.get("arm_a_pass_at_k") or {}).get(ks)
            atb_k = (rel.get("arm_b_pass_at_k") or {}).get(ks)
            if pa_k is not None and pb_k is not None:
                rel_rows.append(
                    f'<tr><td>k={kv}</td><td>{_pct(pa_k)} &rarr; <strong>{_pct(pb_k)}</strong></td>'
                    f'<td>{_pct(ata_k)} &rarr; <strong>{_pct(atb_k)}</strong></td></tr>'
                )
        mt_tbl = (
            '<table><thead><tr><th>Family</th><th>Raw p</th><th>BH Adj p</th><th>e-val</th><th>e-BH p</th></tr></thead>'
            f'<tbody>{"".join(mt_rows)}</tbody></table>'
            if mt_rows
            else ""
        )
        rel_tbl = (
            '<div class="sub" style="margin-top:10px;"><strong>Multi-Trial Consistency (pass^k &amp; pass@k):</strong></div>'
            '<table><thead><tr><th>Trials (k)</th><th>pass^k (All Pass)</th><th>pass@k (&ge;1 Pass)</th></tr></thead>'
            f'<tbody>{"".join(rel_rows)}</tbody></table>'
            if rel_rows
            else ""
        )
        adv_cards.append(
            '<div class="card" style="margin-bottom:0;">'
            '<h2>4f. Multi-Metric FDR (BH / e-BH) &amp; Reliability</h2>'
            '<div class="howto"><strong>How to read this:</strong> Testing recall, precision, FPs, and cost together inflates false discoveries unless adjusted with BH (p-values) and e-BH (optional-stopping e-values). <code>pass^k</code> measures all-k consistency.</div>'
            f'{mt_tbl}{rel_tbl}'
            '</div>'
        )
    if diag:
        dsum = diag.get("summary") or {}
        flagged_items = [
            it for it in (diag.get("items") or [])
            if it.get("status") in ("ceiling_item", "floor_item", "noisy_tie", "discriminating_regressed")
        ][:8]
        item_rows = "".join(
            f'<tr><td><code>{_esc(it["case"])}</code></td><td>{_esc(it["defect"])}</td>'
            f'<td>{_esc(it["status"])}</td><td>{it["difficulty"]:.2f}</td><td>{it["mean_jitter"]:.3f}</td></tr>'
            for it in flagged_items
        )
        item_tbl = (
            '<table><thead><tr><th>Case</th><th>Bug</th><th>Status</th><th>Diff</th><th>Jitter</th></tr></thead>'
            f'<tbody>{item_rows}</tbody></table>'
            if item_rows
            else '<p class="sub">No ceiling, floor, noisy-tie, or regressed items flagged across items.</p>'
        )
        prec_line = ""
        if prec.get("arm_a_precision") is not None and prec.get("arm_b_precision") is not None:
            fbeta_part = (
                f' | Weighted F<sub>{_esc(prec.get("f_beta_beta", 1.0))}</sub>: '
                f'<strong>{prec["arm_a_f_beta"] * 100:.1f}% &rarr; {prec["arm_b_f_beta"] * 100:.1f}%</strong>'
                if prec.get("arm_a_f_beta") is not None and prec.get("arm_b_f_beta") is not None
                else ""
            )
            prec_line = (
                f'<p class="sub">Precision (TP/(TP+FP)): <strong>{prec["arm_a_precision"] * 100:.1f}% &rarr; {prec["arm_b_precision"] * 100:.1f}%</strong>'
                f'{fbeta_part}</p>'
            )
        adv_cards.append(
            '<div class="card" style="margin-bottom:0;">'
            '<h2>4g. Item Difficulty, Jitter &amp; Weighted Score Diagnostics</h2>'
            '<div class="howto"><strong>How to read this:</strong> Separates saturated ceiling items, zero-pass floor items, and high-jitter ties from discriminating items.</div>'
            f'<p class="sub">Items: <strong>{diag.get("n_items", 0)}</strong> (mean jitter={diag.get("mean_jitter", 0.0):.3f}) &middot; '
            f'Ceiling={dsum.get("ceiling_item", 0)}, Floor={dsum.get("floor_item", 0)}, '
            f'Noisy tie={dsum.get("noisy_tie", 0)}, Discrim(+/-)={dsum.get("discriminating_improved", 0)}/{dsum.get("discriminating_regressed", 0)}</p>'
            f'{prec_line}{item_tbl}'
            '</div>'
        )
    adv_section_html = (
        f'<div class="grid2" style="margin-top:16px;">{"".join(adv_cards)}</div>'
        if len(adv_cards) == 2
        else (f'<div style="margin-top:16px;">{adv_cards[0]}</div>' if adv_cards else "")
    )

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
  .wrap {{ max-width: 1160px; margin: 0 auto; padding: 24px 20px 64px; }}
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
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-top: 16px; }}
  .kpi {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 12px; }}
  .kpi .k {{ font-size: 0.78rem; color: #cbd5e1; font-weight: 600; }}
  .kpi .v {{ font-size: 1.22rem; font-weight: 700; margin-top: 4px; color: #f8fafc; }}
  .kpi .s {{ font-size: 0.78rem; color: var(--muted); margin-top: 3px; }}
  .grid2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(440px, 1fr)); gap: 16px; margin-bottom: 16px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }}
  .chart-svg {{ width: 100%; height: auto; display: block; }}
  ul.audit {{ list-style: none; padding: 0; margin: 0; display: grid; gap: 8px; }}
  ul.audit li {{ padding: 10px 12px; border-radius: 8px; font-size: 0.9rem; }}
  .audit-ok {{ background: rgba(52,211,153,0.1); border-left: 3px solid var(--good); }}
  .audit-warn {{ background: rgba(245,158,11,0.1); border-left: 3px solid var(--warn); }}
  .audit-fail {{ background: rgba(244,63,94,0.12); border-left: 3px solid var(--bad); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.86rem; }}
  th, td {{ text-align: left; padding: 7px 9px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.76rem; text-transform: uppercase; }}
  .dir-up {{ color: var(--good); font-weight: 600; }}
  .dir-down {{ color: var(--bad); font-weight: 600; }}
  .dir-tie {{ color: var(--muted); }}
  .pill {{ padding: 2px 7px; border-radius: 6px; font-size: 0.74rem; font-weight: 600; }}
  .pill-dev {{ background: rgba(56,189,248,0.15); color: var(--accent); }}
  .pill-heldout {{ background: rgba(167,139,250,0.18); color: #c4b5fd; }}
  .pill-lang {{ background: rgba(148,163,184,0.16); color: #e2e8f0; }}
  .controls {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; align-items: center; }}
  button.btn, select.ctrl, input.ctrl {{ background: #1e293b; color: var(--text); border: 1px solid #334155; border-radius: 6px; padding: 6px 10px; font-size: 0.82rem; }}
  button.btn {{ cursor: pointer; }}
  button.btn.active, button.btn:hover {{ background: #334155; border-color: var(--accent); }}
  label.chk {{ display: inline-flex; align-items: center; gap: 5px; font-size: 0.82rem; color: #cbd5e1; cursor: pointer; padding: 4px 8px; border: 1px solid #334155; border-radius: 6px; background: #1e293b; }}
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
      {obs_kpi_html}
      <div class="kpi">
        <div class="k">Score on Unseen Tests</div>
        <div class="v">{_signed_pct(ho_s.get("delta"))}</div>
        <div class="s">{ho_s.get("n_cases", 0)} unseen cases / {ho_s.get("n_defects", 0)} bugs &mdash; did it generalize?</div>
      </div>
      <div class="kpi">
        <div class="k">Recall Luck Chance (All / Per Case)</div>
        <div class="v">{all_s["pooled_fisher_p"] * 100:.1f}% / {case_sf["p_two_sided"] * 100:.1f}%</div>
        <div class="s">Fisher p = {all_s["pooled_fisher_p"]:.4f} | {_esc(sf_method_label)} Case-Level Sign-Flip p = {case_sf["p_two_sided"]:.4f}</div>
      </div>
      <div class="kpi">
        <div class="k">False-Alarm Check (Clean Code)</div>
        <div class="v">{_esc(gr["arm_a_clean_specificity"])} &rarr; {_esc(gr["arm_b_clean_specificity"])}</div>
        <div class="s">{fp_kpi_sub}</div>
      </div>
      {pcc_kpi_html}
    </div>
    {mp_html}
    {pf_html}
  </div>

  <div class="card">
    <h2>1. Could This Test Be Tricking Us? (Presumptions &amp; Safety Audit)</h2>
    <div class="howto"><strong>How to read this:</strong> Even a big score jump can be fake if the test was too easy, if one lucky case drove everything, if New memorized the practice cases, if many packets lacked context, or if New just started complaining about everything.</div>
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
      <div class="howto"><strong>How to read this:</strong> Each dot is the measured catch rate; the horizontal line is the 95% uncertainty range (shorter line = more certainty). If <strong>New beats Old on Practice (Dev)</strong> but falls back on <strong>Unseen (Held-out)</strong>, you overfit.</div>
      {_render_forest_plot_svg(scored)}
    </div>
  </div>

  {precision_section_html}

  <div class="grid2" style="margin-top:16px;">
    <div class="card" style="margin-bottom:0;">
      <h2>4a. How Likely Is This Recall Gap From Pure Luck?</h2>
      <div class="howto"><strong>How to read this:</strong> Pretend Old and New were identical twins. Each bar shows how likely a score is by coin-flip luck. <strong>Grey</strong> = ordinary luck. <strong>Yellow + Red</strong> = results at least as lopsided as ours. Add up all colored bars to get the luck % (goal: <strong>under 5%</strong>).</div>
      {_render_fisher_histogram_svg(fisher_dist)}
    </div>
    <div class="card" style="margin-bottom:0;">
      <h2>4b. Did It Help Across Different Cases, or Just One?</h2>
      <div class="howto"><strong>How to read this:</strong> One easy case tested 20 times can fool Chart 4a. Here, every distinct test case gets <strong>one equal vote</strong>. Green bars pointing right mean New won; red bars pointing left mean Old won. ({_esc(sf_method_label)} Case-Level Sign-Flip p = {case_sf["p_two_sided"]:.4f}, one-sided p = {case_sf["p_positive"]:.4f}.)</div>
      {_render_case_deltas_svg(scored)}
    </div>
  </div>

  {seq_eff_html}
  {pcc_section_html}
  {adv_section_html}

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
        <input id="sl-cases" type="range" min="2" max="{slider_max_cases}" step="1">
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
    <p class="sub">Slice by split, outcome, language, or search term to inspect exact per-case catches and false-alarm fixes. <strong id="row-count"></strong></p>
    <div class="controls">
      <button class="btn split-btn active" type="button" onclick="setSplit('all', this)">All ({all_s["n_defects"]})</button>
      <button class="btn split-btn" type="button" onclick="setSplit('dev', this)">Practice / Dev ({scored["splits"]["dev"]["n_defects"]})</button>
      <button class="btn split-btn" type="button" onclick="setSplit('heldout', this)">Unseen / Held-out ({ho_s["n_defects"]})</button>
      <select id="flt-outcome" class="ctrl" onchange="applyTableFilters()">
        <option value="all">Outcome: Any</option>
        <option value="improved">Recall Improved</option>
        <option value="tied">Recall Tied</option>
        <option value="regressed">Recall Regressed</option>
        {'<option value="fpfixed">False Alarms Reduced</option>' if has_row_fp else ''}
        {'<option value="costsaved">Cost Reduced</option>' if has_row_cost else ''}
      </select>
      {f'<select id="flt-lang" class="ctrl" onchange="applyTableFilters()"><option value="all">Language: All</option>{lang_options}</select>' if has_lang else ''}
      {'<label class="chk"><input id="flt-obs" type="checkbox" onchange="applyTableFilters()"> Observable only</label>' if has_ctx else ''}
      <input id="flt-search" class="ctrl" type="search" placeholder="Search case or bug..." oninput="applyTableFilters()">
    </div>
    <div style="overflow-x:auto;">
      <table id="defect-table">
        <thead>
          <tr>
            <th>Test Case</th><th>Bug</th>
            {'<th>Lang</th>' if has_lang else ''}
            <th>Split</th>
            {'<th>Observable</th>' if has_ctx else ''}
            <th>Old Caught</th><th>New Caught</th><th>Change</th>
            {'<th>False Alarms</th>' if has_row_fp else ''}
            {f'<th>{_esc(pcc_metric)}</th>' if has_row_cost else ''}
            <th>Luck Chance</th>
            {f"<th>{_esc(ens_label)}</th>" if has_ens else ""}
          </tr>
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
let ACTIVE_SPLIT = 'all';

function setSplit(split, btn) {{
  ACTIVE_SPLIT = split;
  document.querySelectorAll('.split-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyTableFilters();
}}

function applyTableFilters() {{
  const outcome = document.getElementById('flt-outcome').value;
  const langEl = document.getElementById('flt-lang');
  const lang = langEl ? langEl.value : 'all';
  const obsEl = document.getElementById('flt-obs');
  const obsOnly = obsEl ? obsEl.checked : false;
  const q = (document.getElementById('flt-search').value || '').trim().toLowerCase();
  const rows = document.querySelectorAll('#defect-table tbody tr');
  let shown = 0;
  rows.forEach(tr => {{
    let ok = true;
    if (ACTIVE_SPLIT !== 'all' && tr.dataset.split !== ACTIVE_SPLIT) ok = false;
    if (outcome === 'fpfixed') {{
      if (tr.dataset.fpfixed !== '1') ok = false;
    }} else if (outcome === 'costsaved') {{
      if (tr.dataset.costsaved !== '1') ok = false;
    }} else if (outcome !== 'all' && tr.dataset.dir !== outcome) {{
      ok = false;
    }}
    if (lang !== 'all' && tr.dataset.lang !== lang) ok = false;
    if (obsOnly && tr.dataset.obs !== '1') ok = false;
    if (q && !(tr.dataset.search || '').includes(q)) ok = false;
    tr.style.display = ok ? '' : 'none';
    if (ok) shown++;
  }});
  document.getElementById('row-count').textContent = `Showing ${{shown}} of ${{rows.length}} rows.`;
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
  else if (name === 'works') cfg = {{ p0: 0.35, lift: 0.20, cases: 40, reps: 6, icc: 0.30 }};
  document.getElementById('sl-p0').value = cfg.p0;
  document.getElementById('sl-lift').value = cfg.lift;
  document.getElementById('sl-cases').value = cfg.cases;
  document.getElementById('sl-reps').value = cfg.reps;
  document.getElementById('sl-icc').value = cfg.icc;
  updateSim();
}}

function normCdf(x) {{
  const sign = x < 0 ? -1 : 1;
  const ax = Math.abs(x) / Math.SQRT2;
  const t = 1.0 / (1.0 + 0.3275911 * ax);
  const y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-ax * ax);
  return 0.5 * (1.0 + sign * y);
}}

function computePower(p0, lift, cases, reps, icc) {{
  const p1 = Math.min(0.99, p0 + lift);
  const deff = 1.0 + (reps - 1) * icc;
  const nEff = (cases * reps) / deff;
  const pBar = (p0 + p1) / 2.0;
  const seNull = Math.sqrt(2.0 * pBar * (1.0 - pBar) / nEff);
  const seAlt = Math.sqrt((p0 * (1.0 - p0) + p1 * (1.0 - p1)) / nEff);
  if (seAlt <= 0) return 1.0;
  const zCrit = 1.959963984540054;
  const zPow = (Math.abs(p1 - p0) - zCrit * seNull) / seAlt;
  return Math.max(0.0, Math.min(1.0, normCdf(zPow)));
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
applyTableFilters();
['sl-p0', 'sl-lift', 'sl-cases', 'sl-reps', 'sl-icc'].forEach(id => document.getElementById(id).addEventListener('input', updateSim));
</script>
</body>
</html>
"""
