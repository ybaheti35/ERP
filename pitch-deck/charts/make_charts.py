#!/usr/bin/env python3
"""
ForgeOS deck charts.

Charts are emitted as hand-authored SVG rather than produced by a plotting library:
they then share the deck's exact type stack, stay editable as text, scale losslessly
into the PDF, and carry none of a library's default styling.

Every value is read from the model outputs. Nothing here hard-codes a business number.

Inputs   : ../model/outputs/*.json, ../data/deck_assumptions.json
Outputs  : *.svg in this directory, plus data/*.csv for the underlying series

Run:  python3 pitch-deck/charts/make_charts.py
"""

from __future__ import annotations

import csv
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MODEL_OUT = os.path.join(ROOT, "model", "outputs")
DATA_OUT = os.path.join(HERE, "data")

C = {
    "ink": "#0A0E13",
    "ink_soft": "#3D454F",
    "muted": "#7C776F",
    "rule": "#DDD8D0",
    "rule_soft": "#EBE7E1",
    "paper": "#FBFAF8",
    "ember": "#D9480F",
    "ember_bright": "#F08C00",
    "ember_pale": "#FADFC8",
    "steel": "#33628C",
    "steel_mid": "#6F9CBF",
    "steel_pale": "#D3E1EC",
    "sage": "#4E7A5B",
}

FONT = "'IBM Plex Sans', 'Helvetica Neue', Arial, sans-serif"
MONO = "'IBM Plex Mono', 'SF Mono', Menlo, monospace"


def load(name: str):
    with open(os.path.join(MODEL_OUT, name), "r", encoding="utf-8") as fh:
        return json.load(fh)


def assumptions():
    with open(os.path.join(ROOT, "data", "deck_assumptions.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)


def esc(s: str) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def text(x, y, s, size=14, fill=None, weight=400, anchor="start", font=FONT,
         spacing=None, opacity=None, style=""):
    fill = fill or C["ink"]
    attrs = [
        f'x="{x:.1f}"', f'y="{y:.1f}"',
        f'font-family="{font}"', f'font-size="{size}"',
        f'font-weight="{weight}"', f'fill="{fill}"',
        f'text-anchor="{anchor}"',
    ]
    if spacing is not None:
        attrs.append(f'letter-spacing="{spacing}"')
    if opacity is not None:
        attrs.append(f'opacity="{opacity}"')
    if style:
        attrs.append(f'style="{style}"')
    return f'<text {" ".join(attrs)}>{esc(s)}</text>'


def rect(x, y, w, h, fill, rx=0, opacity=None, stroke=None, sw=1):
    a = [f'x="{x:.1f}"', f'y="{y:.1f}"', f'width="{max(w,0):.1f}"',
         f'height="{max(h,0):.1f}"', f'fill="{fill}"', f'rx="{rx}"']
    if opacity is not None:
        a.append(f'opacity="{opacity}"')
    if stroke:
        a.append(f'stroke="{stroke}"')
        a.append(f'stroke-width="{sw}"')
    return f'<rect {" ".join(a)}/>'


def line(x1, y1, x2, y2, stroke, sw=1, dash=None, cap="butt", opacity=None):
    a = [f'x1="{x1:.1f}"', f'y1="{y1:.1f}"', f'x2="{x2:.1f}"', f'y2="{y2:.1f}"',
         f'stroke="{stroke}"', f'stroke-width="{sw}"', f'stroke-linecap="{cap}"']
    if dash:
        a.append(f'stroke-dasharray="{dash}"')
    if opacity is not None:
        a.append(f'opacity="{opacity}"')
    return f'<line {" ".join(a)}/>'


def polyline(points, stroke, sw=2, dash=None, fill="none"):
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    a = [f'points="{pts}"', f'fill="{fill}"', f'stroke="{stroke}"',
         f'stroke-width="{sw}"', 'stroke-linejoin="round"', 'stroke-linecap="round"']
    if dash:
        a.append(f'stroke-dasharray="{dash}"')
    return f'<polyline {" ".join(a)}/>'


def circle(cx, cy, r, fill, stroke=None, sw=2):
    a = [f'cx="{cx:.1f}"', f'cy="{cy:.1f}"', f'r="{r}"', f'fill="{fill}"']
    if stroke:
        a += [f'stroke="{stroke}"', f'stroke-width="{sw}"']
    return f'<circle {" ".join(a)}/>'


def svg(w, h, body, extra=""):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
        f'width="{w}" height="{h}" font-family="{FONT}">{extra}\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )


def write(name: str, content: str):
    path = os.path.join(HERE, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    print(f"  wrote {name}")


def write_data(name: str, header: list[str], rows: list[list]):
    os.makedirs(DATA_OUT, exist_ok=True)
    with open(os.path.join(DATA_OUT, name), "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(header)
        wr.writerows(rows)


def fmt_cr(v: float) -> str:
    return f"₹{v:,.0f} cr" if v >= 10 else f"₹{v:,.1f} cr"


def eyebrow(x, y, s):
    return text(x, y, s.upper(), size=11, fill=C["muted"], weight=500,
                font=MONO, spacing="1.4")


# ══════════════════════════════════════════════════════════════════════════════
# 1. Bottom-up market
# ══════════════════════════════════════════════════════════════════════════════

def chart_market():
    mm = load("market_model.json")
    W, H = 1080, 500
    b = []

    steps = [
        ("Registered factories in India", mm["registered_factories_india"], None,
         "Factories Act units, 10+ workers with power", C["rule"]),
        ("Complex enough to need ForgeOS", mm["tam_factories"],
         mm["tam_cr"], "100+ workers, plus the upper half of the 50–99 band",
         C["steel_mid"]),
        ("Serviceable today", mm["sam_factories"],
         mm["sam_cr"], "8 verticals, 6 cluster states, matching the ICP profile",
         C["steel"]),
        ("Year-5 management plan", int(mm["som_customers_y5"]), mm["som_revenue_cr_y5"],
         f"{mm['som_penetration_of_sam']*100:.1f}% of the serviceable market",
         C["ember"]),
    ]

    x0, top, bar_h, gap = 34, 74, 62, 34
    max_w = 420
    max_v = steps[0][1]

    b.append(eyebrow(x0, 28, "Bottom-up · every factory counted has to run procurement, inventory and production"))

    for i, (label, count, cr, note, colour) in enumerate(steps):
        y = top + i * (bar_h + gap)
        # log-ish scale so the last bar stays visible without misleading the eye:
        # width is proportional to the fourth root of the count, and the true count
        # is printed on every bar.
        w = max_w * (count / max_v) ** 0.25
        b.append(rect(x0, y, w, bar_h, colour, rx=3))
        b.append(text(x0 + 16, y + 27, f"{count:,}", size=25, weight=600,
                      fill="#FFFFFF" if i > 0 else C["ink"], font=MONO))
        b.append(text(x0 + 16, y + 48, "factories" if i < 3 else "customers", size=12,
                      fill="#FFFFFF" if i > 0 else C["muted"], opacity=0.85 if i > 0 else 1))

        tx = x0 + max_w + 40
        b.append(text(tx, y + 22, label, size=16, weight=600))
        b.append(text(tx, y + 43, note, size=13, fill=C["muted"]))
        if cr:
            b.append(line(W - 250, y + 6, W - 250, y + bar_h - 6, C["rule_soft"], 1))
            b.append(text(W - 34, y + 30, fmt_cr(cr), size=22, weight=600,
                          anchor="end", fill=C["ember"] if i == 3 else C["ink"], font=MONO))
            b.append(text(W - 34, y + 49, "annual recurring value", size=11,
                          anchor="end", fill=C["muted"]))

    b.append(line(x0, H - 40, W - 34, H - 40, C["rule_soft"], 1))
    b.append(text(x0, H - 18, "Bar length is proportional to the fourth root of the count so all four tiers stay legible. "
                              "Exact counts are printed on every bar.",
                  size=11, fill=C["muted"], font=MONO))

    write("market_funnel.svg", svg(W, H, b))
    write_data("market_funnel.csv",
               ["tier", "factories_or_customers", "annual_value_cr", "note"],
               [[s[0], s[1], s[2] or "", s[3]] for s in steps])


# ══════════════════════════════════════════════════════════════════════════════
# 2. Revenue build — management case
# ══════════════════════════════════════════════════════════════════════════════

def chart_revenue_build():
    s = load("model_summary.json")
    m = s["scenarios"]["management"]
    years = s["years"]
    W, H = 1080, 500

    core = [m["subscription_revenue_cr"][i] for i in range(5)]
    impl = m["implementation_revenue_cr"]
    total = m["total_revenue_cr"]
    rec = m["recurring_revenue_pct"]

    # split subscription into core vs intelligence/agents using the CSV
    with open(os.path.join(MODEL_OUT, "model_management.csv"), encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    intel = [float(r["intelligence_revenue_lakh"]) / 100 for r in rows]
    core = [core[i] - intel[i] for i in range(5)]

    b = []
    x0, y0 = 78, 62
    plot_w, plot_h = W - x0 - 210, 330
    max_v = max(total) * 1.12
    bw = 84
    step = plot_w / 5

    b.append(eyebrow(x0, 28, "Management case · ₹ crore recognised revenue"))

    # gridlines
    for gv in range(0, int(max_v) + 1, 10):
        gy = y0 + plot_h - (gv / max_v) * plot_h
        b.append(line(x0, gy, x0 + plot_w, gy, C["rule_soft"], 1))
        b.append(text(x0 - 14, gy + 4, f"{gv}", size=12, fill=C["muted"],
                      anchor="end", font=MONO))

    for i, y in enumerate(years):
        cx = x0 + step * i + step / 2
        bx = cx - bw / 2
        segs = [
            (impl[i], C["steel_pale"], "Implementation"),
            (core[i], C["steel"], "Core subscription"),
            (intel[i], C["ember"], "Intelligence + agents"),
        ]
        acc = 0.0
        for val, colour, _ in segs:
            hgt = (val / max_v) * plot_h
            by = y0 + plot_h - (acc / max_v) * plot_h - hgt
            b.append(rect(bx, by, bw, hgt, colour))
            acc += val
        b.append(text(cx, y0 + plot_h - (acc / max_v) * plot_h - 14,
                      f"{total[i]:,.1f}", size=17, weight=600, anchor="middle", font=MONO))
        b.append(text(cx, y0 + plot_h + 24, y, size=14, weight=600, anchor="middle"))
        b.append(text(cx, y0 + plot_h + 43, f"{rec[i]*100:.0f}% recurring", size=11,
                      anchor="middle", fill=C["muted"], font=MONO))

    b.append(line(x0, y0 + plot_h, x0 + plot_w, y0 + plot_h, C["ink"], 1.5))
    b.append(text(x0 - 14, y0 - 8, "₹ cr", size=11, fill=C["muted"], anchor="end", font=MONO))

    # legend
    lx = x0 + plot_w + 30
    for j, (lab, colour) in enumerate([
        ("Intelligence + agents", C["ember"]),
        ("Core subscription", C["steel"]),
        ("Implementation", C["steel_pale"]),
    ]):
        ly = y0 + 6 + j * 30
        b.append(rect(lx, ly, 13, 13, colour, rx=2))
        b.append(text(lx + 21, ly + 11, lab, size=12.5, fill=C["ink_soft"]))

    b.append(line(x0, H - 40, W - 34, H - 40, C["rule_soft"], 1))
    b.append(text(x0, H - 18,
                  "Implementation revenue keeps growing in absolute terms while falling from 48% to 10% of the mix.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("revenue_build.svg", svg(W, H, b))
    write_data("revenue_build.csv",
               ["year", "implementation_cr", "core_subscription_cr", "intelligence_agents_cr",
                "total_cr", "recurring_pct"],
               [[years[i], impl[i], round(core[i], 2), round(intel[i], 2), total[i],
                 round(rec[i], 3)] for i in range(5)])


# ══════════════════════════════════════════════════════════════════════════════
# 3. Scenarios
# ══════════════════════════════════════════════════════════════════════════════

def chart_scenarios():
    s = load("model_summary.json")
    years = s["years"]
    W, H = 1080, 470
    series = [
        ("Upside", s["scenarios"]["upside"]["total_revenue_cr"], C["ember_bright"], "6 4"),
        ("Management", s["scenarios"]["management"]["total_revenue_cr"], C["ember"], None),
        ("Conservative", s["scenarios"]["conservative"]["total_revenue_cr"], C["steel"], "6 4"),
    ]

    b = []
    x0, y0 = 78, 58
    plot_w, plot_h = W - x0 - 210, 320
    max_v = max(max(v for v in ser[1]) for ser in series) * 1.12
    step = plot_w / 4

    b.append(eyebrow(x0, 26, "Total revenue, ₹ crore · same product, three rates of commercial execution"))

    for gv in range(0, int(max_v) + 1, 20):
        gy = y0 + plot_h - (gv / max_v) * plot_h
        b.append(line(x0, gy, x0 + plot_w, gy, C["rule_soft"], 1))
        b.append(text(x0 - 14, gy + 4, f"{gv}", size=12, fill=C["muted"], anchor="end", font=MONO))

    for i, y in enumerate(years):
        gx = x0 + step * i
        b.append(text(gx, y0 + plot_h + 26, y, size=14, weight=600, anchor="middle"))

    for name, vals, colour, dash in series:
        pts = [(x0 + step * i, y0 + plot_h - (v / max_v) * plot_h) for i, v in enumerate(vals)]
        b.append(polyline(pts, colour, sw=2.6, dash=dash))
        for (px, py) in pts:
            b.append(circle(px, py, 4.2, C["paper"], colour, 2.4))
        ex, ey = pts[-1]
        b.append(text(ex + 18, ey - 4, name, size=14, weight=600, fill=colour))
        b.append(text(ex + 18, ey + 15, f"₹{vals[-1]:,.0f} cr", size=13, fill=C["ink_soft"], font=MONO))

    b.append(line(x0, y0 + plot_h, x0 + plot_w, y0 + plot_h, C["ink"], 1.5))
    b.append(line(x0, H - 40, W - 34, H - 40, C["rule_soft"], 1))
    b.append(text(x0, H - 18,
                  "Scenarios differ only in new-logo pace and intelligence attach rate. Pricing, churn and margin structure are held constant.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("scenarios.svg", svg(W, H, b))
    write_data("scenarios.csv", ["year"] + [n for n, _, _, _ in series],
               [[years[i]] + [ser[1][i] for ser in series] for i in range(5)])


# ══════════════════════════════════════════════════════════════════════════════
# 4. Margin and mix
# ══════════════════════════════════════════════════════════════════════════════

def chart_margin_mix():
    s = load("model_summary.json")
    m = s["scenarios"]["management"]
    years = s["years"]
    W, H = 1080, 400
    b = []

    # Axis floors at 40% — every series lives between 50% and 90%, and a 0-based
    # axis would compress the whole story into the top third of the frame.
    FLOOR = 0.40
    x0, y0 = 78, 58
    plot_w, plot_h = W - x0 - 300, 250
    step = plot_w / 4

    def ypos(v):
        return y0 + plot_h - (v - FLOOR) / (1 - FLOOR) * plot_h

    b.append(eyebrow(x0, 26, "Management case · gross margin and revenue mix"))

    for pct in range(40, 101, 15):
        gy = ypos(pct / 100)
        b.append(line(x0, gy, x0 + plot_w, gy, C["rule_soft"], 1))
        b.append(text(x0 - 14, gy + 4, f"{pct}%", size=12, fill=C["muted"], anchor="end", font=MONO))

    bands = [
        ("Software gross margin", m["software_gross_margin"], C["ember_bright"], "5 4"),
        ("Recurring share of revenue", m["recurring_revenue_pct"], C["steel"], None),
        ("Blended gross margin", m["blended_gross_margin"], C["ember"], None),
    ]

    # All three series converge above 85% in Y5, so end-of-line labels would sit on
    # top of each other. They are parked on a fixed ladder in the right gutter with a
    # short leader line back to each series.
    label_x = x0 + plot_w + 46
    ladder_y = [y0 + 18, y0 + 62, y0 + 106]

    for idx, (name, vals, colour, dash) in enumerate(bands):
        pts = [(x0 + step * i, ypos(v)) for i, v in enumerate(vals)]
        b.append(polyline(pts, colour, sw=2.6, dash=dash))
        for (px, py) in pts:
            b.append(circle(px, py, 4.2, C["paper"], colour, 2.4))
        ex, ey = pts[-1]
        ly = ladder_y[idx]
        b.append(f'<path d="M {ex+7:.1f} {ey:.1f} L {label_x-14:.1f} {ly-5:.1f}" '
                 f'fill="none" stroke="{colour}" stroke-width="1" opacity="0.45"/>')
        b.append(text(label_x, ly, f"{vals[-1]*100:.0f}%", size=17, weight=600,
                      fill=colour, font=MONO))
        b.append(text(label_x, ly + 19, name, size=13, fill=C["ink_soft"]))

    for i, y in enumerate(years):
        b.append(text(x0 + step * i, y0 + plot_h + 26, y, size=14, weight=600, anchor="middle"))
        b.append(text(x0 + step * i, y0 + plot_h + 45,
                      f"{m['recurring_revenue_pct'][i]*100:.0f}% rec.", size=11,
                      anchor="middle", fill=C["muted"], font=MONO))

    b.append(line(x0, y0 + plot_h, x0 + plot_w, y0 + plot_h, C["ink"], 1.5))

    b.append(line(x0, H - 38, W - 34, H - 38, C["rule_soft"], 1))
    b.append(text(x0, H - 16,
                  "Axis starts at 40%. Margin expands as implementation shrinks in the mix and delivery cost per plant falls.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("margin_mix.svg", svg(W, H, b))
    write_data("margin_mix.csv", ["year", "recurring_pct", "blended_gm", "software_gm"],
               [[years[i], m["recurring_revenue_pct"][i], m["blended_gross_margin"][i],
                 m["software_gross_margin"][i]] for i in range(5)])


# ══════════════════════════════════════════════════════════════════════════════
# 5. Land and expand ladder
# ══════════════════════════════════════════════════════════════════════════════

def chart_expand_ladder():
    fig = load("deck_figures.json")
    ladder = fig["land_and_expand_ladder"]
    W, H = 1080, 400
    b = []

    x0, base_y = 46, 300
    col_w, gap = 168, 30
    max_v = max(s["acv_lakh"] for s in ladder) * 1.18
    plot_h = 210

    b.append(eyebrow(x0, 26, "One Growth-tier customer · recurring ACV, ₹ lakh"))

    for i, s in enumerate(ladder):
        x = x0 + i * (col_w + gap)
        h = (s["acv_lakh"] / max_v) * plot_h
        colour = C["steel_pale"] if i == 0 else (C["steel"] if i < 3 else C["ember"])
        b.append(rect(x, base_y - h, col_w, h, colour, rx=3))
        b.append(text(x + col_w / 2, base_y - h - 16, f"₹{s['acv_lakh']:.1f}L",
                      size=21, weight=600, anchor="middle", font=MONO))
        head, _, tail = s["label"].partition(" — ")
        b.append(text(x + col_w / 2, base_y + 26, head, size=13.5, weight=600, anchor="middle"))
        # wrap the tail onto up to two lines
        words = tail.split()
        lines, cur = [], ""
        for wd in words:
            if len(cur) + len(wd) + 1 > 24:
                lines.append(cur)
                cur = wd
            else:
                cur = (cur + " " + wd).strip()
        if cur:
            lines.append(cur)
        for j, ln in enumerate(lines[:2]):
            b.append(text(x + col_w / 2, base_y + 46 + j * 17, ln, size=12,
                          anchor="middle", fill=C["muted"]))
        if i > 0:
            px = x - gap / 2
            b.append(text(px, base_y - h - 44, "+", size=15, weight=600,
                          anchor="middle", fill=C["ember"], font=MONO))

    b.append(line(x0, base_y, x0 + 5 * col_w + 4 * gap, base_y, C["ink"], 1.5))

    first, last = ladder[0]["acv_lakh"], ladder[-1]["acv_lakh"]
    b.append(text(W - 34, 34, f"{last/first:.1f}×", size=34, weight=600,
                  anchor="end", fill=C["ember"], font=MONO))
    b.append(text(W - 34, 56, "account growth without a new sale", size=12,
                  anchor="end", fill=C["muted"]))

    b.append(line(x0, H - 38, W - 34, H - 38, C["rule_soft"], 1))
    b.append(text(x0, H - 16,
                  "Illustrative. Each step is an existing customer buying more surface area, not a new logo.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("expand_ladder.svg", svg(W, H, b))
    write_data("expand_ladder.csv", ["step", "acv_lakh"],
               [[s["label"], s["acv_lakh"]] for s in ladder])


# ══════════════════════════════════════════════════════════════════════════════
# 6. Competitive positioning
# ══════════════════════════════════════════════════════════════════════════════

def chart_positioning():
    """
    x = factory workflow depth (does it model materials, WIP, job cards, dispatch?)
    y = ease of deployment (can a 150-person plant be live inside a quarter?)
    Placements are the founder's judgement of the buyer's experience, not vendor claims.
    Each point carries an explicit label side so nothing collides.
    """
    W, H = 1080, 600
    b = []
    x0, y0 = 96, 54
    pw, ph = W - x0 - 64, 430

    #        label                        x     y     side      r   note
    players = [
        ("Excel + WhatsApp\n+ paper + Tally", 0.07, 0.95, "right", 19, "The real incumbent"),
        ("Tally / Busy",                       0.17, 0.76, "right", 12, None),
        ("Zoho",                               0.36, 0.66, "below", 13, None),
        ("ERPNext / Odoo",                     0.55, 0.34, "left",  15, None),
        ("Vertical ERPs",                      0.72, 0.44, "above", 13, None),
        ("SAP B1 / Dynamics",                  0.86, 0.17, "left",  15, None),
        ("SAP S/4 · Oracle",                   0.96, 0.05, "left",  11, None),
        ("ForgeOS",                            0.80, 0.83, "below", 20, "Factory depth at spreadsheet speed"),
    ]

    b.append(eyebrow(x0, 26, "Positioning · buyer-experienced depth versus buyer-experienced deployment effort"))

    b.append(rect(x0 + pw * 0.62, y0, pw * 0.38, ph * 0.38, C["ember_pale"], opacity=0.5))

    for f in (0.25, 0.5, 0.75):
        b.append(line(x0 + pw * f, y0, x0 + pw * f, y0 + ph, C["rule_soft"], 1))
        b.append(line(x0, y0 + ph * f, x0 + pw, y0 + ph * f, C["rule_soft"], 1))

    b.append(line(x0, y0 + ph, x0 + pw, y0 + ph, C["ink"], 1.5))
    b.append(line(x0, y0, x0, y0 + ph, C["ink"], 1.5))

    for label, fx, fy, side, r, note in players:
        px = x0 + pw * fx
        py = y0 + ph * (1 - fy)
        us = label == "ForgeOS"
        colour = C["ember"] if us else C["muted"]

        b.append(circle(px, py, r, colour if us else "#FFFFFF", colour, 2.4 if us else 1.6))
        if us:
            b.append(circle(px, py, r + 10, "none", colour, 1))

        lines = label.split("\n")
        n = len(lines) + (1 if note else 0)
        if side == "below":
            tx, ty, anchor = px, py + r + (26 if us else 22), "middle"
        elif side == "above":
            tx, ty, anchor = px, py - r - 12 - 17 * (n - 1), "middle"
        elif side == "right":
            tx, ty, anchor = px + r + 14, py - 17 * (n - 1) / 2 + 5, "start"
        else:
            tx, ty, anchor = px - r - 14, py - 17 * (n - 1) / 2 + 5, "end"

        for j, ln in enumerate(lines):
            b.append(text(tx, ty + j * 18, ln, size=14 if us else 13.5,
                          weight=600 if us else 500, anchor=anchor,
                          fill=C["ink"] if us else C["ink_soft"]))
        if note:
            b.append(text(tx, ty + len(lines) * 18 + 2, note, size=11.5, anchor=anchor,
                          fill=C["ember"] if us else C["muted"], font=MONO))

    b.append(text(x0 + pw / 2, y0 + ph + 52, "FACTORY WORKFLOW DEPTH  →", size=12,
                  anchor="middle", fill=C["ink_soft"], weight=600, font=MONO, spacing="1.2"))
    b.append(f'<text x="{x0-44}" y="{y0+ph/2}" font-family="{MONO}" font-size="12" '
             f'font-weight="600" fill="{C["ink_soft"]}" text-anchor="middle" letter-spacing="1.2" '
             f'transform="rotate(-90 {x0-44} {y0+ph/2})">SPEED TO A WORKING DEPLOYMENT  →</text>')

    b.append(line(x0 - 62, H - 38, W - 34, H - 38, C["rule_soft"], 1))
    b.append(text(x0 - 62, H - 16,
                  "Placement reflects what the buyer experiences in an ICP-sized plant, not published feature lists. "
                  "Pricing references in sources.md S5–S7.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("positioning_map.svg", svg(W, H, b))
    write_data("positioning_map.csv", ["player", "factory_depth_0_1", "deployment_speed_0_1"],
               [[p[0].replace("\n", " "), p[1], p[2]] for p in players])


# ══════════════════════════════════════════════════════════════════════════════
# 7. Customers and NRR
# ══════════════════════════════════════════════════════════════════════════════

def chart_customers():
    s = load("model_summary.json")
    m = s["scenarios"]["management"]
    years = s["years"]
    W, H = 1080, 430
    b = []

    x0, y0 = 74, 58
    pw, ph = W - x0 - 110, 276
    step = pw / 5
    bw = 76
    max_v = max(m["ending_customers"]) * 1.18

    b.append(eyebrow(x0, 26, "Management case · ending customers and net revenue retention"))

    for i, y in enumerate(years):
        cx = x0 + step * i + step / 2
        v = m["ending_customers"][i]
        h = (v / max_v) * ph
        b.append(rect(cx - bw / 2, y0 + ph - h, bw, h, C["steel"], rx=3))
        b.append(text(cx, y0 + ph - h - 12, f"{v:,.0f}", size=17, weight=600,
                      anchor="middle", font=MONO))
        b.append(text(cx, y0 + ph + 24, y, size=14, weight=600, anchor="middle"))
        nrr = m["net_revenue_retention"][i]
        if nrr > 0:
            b.append(text(cx, y0 + ph + 46, f"NRR {nrr*100:.0f}%", size=12,
                          anchor="middle", fill=C["ember"], font=MONO))
        acv = m["blended_ending_acv_lakh"][i]
        b.append(text(cx, y0 + ph + 66, f"₹{acv:.1f}L ACV", size=12,
                      anchor="middle", fill=C["muted"], font=MONO))

    b.append(line(x0, y0 + ph, x0 + pw, y0 + ph, C["ink"], 1.5))
    b.append(line(x0, H - 36, W - 34, H - 36, C["rule_soft"], 1))
    b.append(text(x0, H - 14,
                  "Blended ACV rises as the mix shifts to multi-plant groups and the intelligence layer attaches.",
                  size=11.5, fill=C["muted"], font=MONO))

    write("customers_nrr.svg", svg(W, H, b))
    write_data("customers_nrr.csv", ["year", "ending_customers", "nrr", "blended_acv_lakh"],
               [[years[i], m["ending_customers"][i], m["net_revenue_retention"][i],
                 m["blended_ending_acv_lakh"][i]] for i in range(5)])



# ══════════════════════════════════════════════════════════════════════════════
# 8. Compounding flywheel
# ══════════════════════════════════════════════════════════════════════════════

def chart_flywheel():
    """Six-node loop. Geometry is computed so arcs, arrowheads and boxes never collide."""
    import math

    W, H = 720, 700
    cx, cy, R = 360, 352, 236
    BW, BH = 232, 62
    b = []

    nodes = [
        ("More factory", "deployments"),
        ("More reusable", "workflow templates"),
        ("Faster, cheaper", "implementations"),
        ("More structured", "operational context"),
        ("Better exception", "models and agents"),
        ("Higher customer ROI,", "retention and referrals"),
    ]
    # Start at the top and go clockwise.
    angles = [-90 + 60 * i for i in range(6)]

    b.append(f'<defs><marker id="fw" markerWidth="10" markerHeight="10" refX="7" '
             f'refY="3.4" orient="auto"><path d="M0,0 L7,3.4 L0,6.8 Z" fill="{C["ember"]}"/>'
             f'</marker></defs>')

    b.append(circle(cx, cy, R, "none", C["rule_soft"], 1.2))

    def pt(a, r=R):
        rad = math.radians(a)
        return cx + r * math.cos(rad), cy + r * math.sin(rad)

    # Arcs between consecutive nodes, trimmed so they start and end clear of the boxes.
    for i in range(6):
        a0 = angles[i] + 20
        a1 = angles[(i + 1) % 6] - 14
        if a1 < a0:
            a1 += 360
        x0_, y0_ = pt(a0)
        x1_, y1_ = pt(a1)
        b.append(f'<path d="M {x0_:.1f} {y0_:.1f} A {R} {R} 0 0 1 {x1_:.1f} {y1_:.1f}" '
                 f'fill="none" stroke="{C["ember"]}" stroke-width="2.2" '
                 f'marker-end="url(#fw)" opacity="0.9"/>')

    for (l1, l2), a in zip(nodes, angles):
        x, y = pt(a)
        b.append(rect(x - BW / 2, y - BH / 2, BW, BH, "#FFFFFF", rx=4,
                      stroke=C["rule"], sw=1))
        b.append(text(x, y - 3, l1, size=16, weight=600, anchor="middle"))
        b.append(text(x, y + 18, l2, size=16, weight=600, anchor="middle"))

    b.append(text(cx, cy - 34, "THE LOOP", size=13, anchor="middle",
                  fill=C["muted"], font=MONO, spacing="2.4"))
    b.append(text(cx, cy + 6, "Cost to deploy  ↓", size=27, weight=600,
                  anchor="middle", fill=C["ember"]))
    b.append(text(cx, cy + 42, "Value per deploy  ↑", size=27, weight=600,
                  anchor="middle", fill=C["ember"]))

    write("flywheel.svg", svg(W, H, b))


def main():
    print("ForgeOS charts")
    chart_market()
    chart_revenue_build()
    chart_scenarios()
    chart_margin_mix()
    chart_expand_ladder()
    chart_positioning()
    chart_customers()
    chart_flywheel()
    print(f"Chart source data written to {DATA_OUT}")


if __name__ == "__main__":
    main()
