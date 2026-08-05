#!/usr/bin/env python3
"""
Native, editable PowerPoint for ForgeOS Deck Lite v2.

    python3 pitch-deck/src/export_pptx_v2.py

Unlike export_pptx.py (which embeds flattened PNG renders of deck.html),
every slide here is built from real PowerPoint text boxes, shapes and
pictures — titles, bullets and labels can be edited directly in PowerPoint,
Keynote or Google Slides. Content mirrors src/deck-lite-v2.html slide for
slide; icons are simplified to colored circle markers since PowerPoint has
no equivalent to the custom SVG icons there. Screenshots are the same real
PNGs used in the HTML/PDF version (pitch-deck/assets/screenshots).
"""

from __future__ import annotations

import os

from pptx import Presentation
from pptx.util import Inches, Pt, Emu
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.enum.shapes import MSO_SHAPE
from pptx.oxml.ns import qn

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ASSETS = os.path.join(ROOT, "assets", "screenshots")
OUT = os.path.join(ROOT, "build", "ForgeOS-Deck-Lite-v2.pptx")

W, H = Inches(13.333), Inches(7.5)
PAD_X, PAD_Y = Inches(0.65), Inches(0.45)

DARK = RGBColor(0x0B, 0x0C, 0x10)
DARK_PANEL = RGBColor(0x15, 0x16, 0x1C)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
OFF = RGBColor(0xF2, 0xF3, 0xF6)
INK = RGBColor(0x10, 0x12, 0x18)
INK_SOFT = RGBColor(0x52, 0x57, 0x6B)
PAPER_INK = RGBColor(0xEC, 0xED, 0xF4)
PAPER_SOFT = RGBColor(0x95, 0x99, 0xAE)
BLUE = RGBColor(0x3A, 0x5C, 0xFF)
BLUE_SOFT = RGBColor(0x7C, 0x93, 0xFF)

FONT = "Arial"


def _no_line(shape):
    shape.line.fill.background()


def add_slide(prs, bg):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    rect = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, W, H)
    rect.fill.solid()
    rect.fill.fore_color.rgb = bg
    _no_line(rect)
    rect.shadow.inherit = False
    return slide


def add_progress(slide, frac, dark):
    track = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, H - Inches(0.05), W, Inches(0.05))
    track.fill.solid()
    track.fill.fore_color.rgb = RGBColor(0x2A, 0x2A, 0x30) if dark else RGBColor(0xE4, 0xE6, 0xEE)
    _no_line(track)
    track.shadow.inherit = False
    fill_w = Emu(int(W * frac))
    if fill_w > 0:
        bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, H - Inches(0.05), fill_w, Inches(0.05))
        bar.fill.solid()
        bar.fill.fore_color.rgb = BLUE
        _no_line(bar)
        bar.shadow.inherit = False


def add_text(slide, x, y, w, h, text, *, size=18, bold=False, color=INK, align=PP_ALIGN.LEFT,
             anchor=MSO_ANCHOR.TOP, font=FONT, line_spacing=1.15):
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    p = tf.paragraphs[0]
    p.alignment = align
    p.line_spacing = line_spacing
    r = p.add_run()
    r.text = text
    r.font.size = Pt(size)
    r.font.bold = bold
    r.font.color.rgb = color
    r.font.name = font
    return box


def add_rich(slide, x, y, w, h, runs, *, size=18, color=INK, accent=BLUE, align=PP_ALIGN.LEFT,
             anchor=MSO_ANCHOR.TOP, font=FONT, line_spacing=1.2):
    """runs: list of (text, is_bold) tuples forming one paragraph."""
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    p = tf.paragraphs[0]
    p.alignment = align
    p.line_spacing = line_spacing
    for text, is_bold in runs:
        r = p.add_run()
        r.text = text
        r.font.size = Pt(size)
        r.font.bold = is_bold
        r.font.color.rgb = accent if is_bold else color
        r.font.name = font
    return box


def add_icon(slide, x, y, d, color):
    """Icon placeholder: a simple ring, standing in for the custom SVG icons
    in the HTML/PDF version — genuinely editable (recolor/resize/replace)."""
    ring = slide.shapes.add_shape(MSO_SHAPE.DONUT, x, y, d, d)
    ring.fill.solid()
    ring.fill.fore_color.rgb = color
    _no_line(ring)
    ring.shadow.inherit = False
    try:
        ring.adjustments[0] = 0.16
    except Exception:
        pass
    return ring


def add_picture_card(slide, path, x, y, w, h):
    """Insert a real product screenshot, letterboxed inside (x, y, w, h)."""
    from PIL import Image
    iw, ih = Image.open(path).size
    ar = iw / ih
    box_ar = w / h
    if ar > box_ar:
        pw = w
        ph = Emu(int(w / ar))
    else:
        ph = h
        pw = Emu(int(h * ar))
    px = Emu(int(x + (w - pw) / 2))
    py = Emu(int(y + (h - ph) / 2))
    pic = slide.shapes.add_picture(path, px, py, pw, ph)
    line = pic.line
    line.color.rgb = RGBColor(0xE4, 0xE6, 0xEE)
    line.width = Pt(0.75)
    return pic


def split_panel(slide, dark, image_left):
    """Draw the image-panel background block for a split-layout slide.
    Returns (content_x, content_w, image_x, image_w)."""
    panel_w = Inches(13.333 * 0.42)
    content_w = W - panel_w
    panel_bg = DARK_PANEL if dark else OFF
    if image_left:
        panel_x = 0
        content_x = panel_w
    else:
        panel_x = content_w
        content_x = 0
    panel = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, panel_x, 0, panel_w, H)
    panel.fill.solid()
    panel.fill.fore_color.rgb = panel_bg
    _no_line(panel)
    panel.shadow.inherit = False
    return content_x, content_w, panel_x, panel_w


def title_block(slide, x, w, title, color, kicker=None, kicker_color=BLUE):
    y = PAD_Y
    if kicker:
        add_text(slide, x + PAD_X, y, w - 2 * PAD_X, Inches(0.4), kicker, size=16, bold=True, color=kicker_color)
        y += Inches(0.42)
    add_text(slide, x + PAD_X, y, w - 2 * PAD_X, Inches(0.7), title, size=32, bold=True, color=color)
    return y + Inches(0.85)


def main() -> None:
    prs = Presentation()
    prs.slide_width = W
    prs.slide_height = H

    # 1 · COVER ------------------------------------------------------------
    s = add_slide(prs, DARK)
    add_text(s, PAD_X, Inches(3.0), Inches(9), Inches(1.3), "ForgeOS", size=72, bold=True, color=WHITE)
    add_text(s, PAD_X, Inches(4.1), Inches(9), Inches(0.6), "The Operating System for Factories",
             size=20, color=PAPER_SOFT)
    add_progress(s, 1 / 13, True)

    # 2 · PROBLEM ------------------------------------------------------------
    s = add_slide(prs, WHITE)
    cx, cw, px, pw = split_panel(s, dark=False, image_left=False)
    y = title_block(s, cx, cw, "Problem", INK)
    add_icon(s, cx + PAD_X, y, Inches(0.5), INK)
    add_rich(s, cx + PAD_X + Inches(0.7), y - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9),
             [("Procurement, inventory, production", True), (" don't talk to each other.", False)], size=19)
    y2 = y + Inches(1.4)
    add_icon(s, cx + PAD_X, y2, Inches(0.5), INK)
    add_rich(s, cx + PAD_X + Inches(0.7), y2 - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9),
             [("Owners find out about stockouts ", False), ("after", True), (" it costs them.", False)], size=19)
    y3 = y2 + Inches(1.4)
    add_icon(s, cx + PAD_X, y3, Inches(0.5), INK)
    add_rich(s, cx + PAD_X + Inches(0.7), y3 - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9),
             [("\"AI ERP\" pitches are ", False), ("black boxes", True), (" nobody can trace.", False)], size=19)
    add_picture_card(s, os.path.join(ASSETS, "inventory.png"), px, 0, pw, H)
    add_progress(s, 2 / 13, False)

    # 3 · SOLUTION ------------------------------------------------------------
    s = add_slide(prs, DARK)
    y = title_block(s, 0, W, "Solution", WHITE)
    cells = [
        ([("ForgeOS Concept:", True), (" one connected spine, order to dispatch.", False)]),
        ([("Suggest, then ", False), ("approve", True), (" — nothing posts on its own.", False)]),
        ([("AI reads", True), (" every PDF and phone photo automatically.", False)]),
        ([("Tenant isolation", True), (" enforced in the database, not the app.", False)]),
    ]
    col_w = (W - 2 * PAD_X - Inches(0.8)) / 2
    positions = [(PAD_X, y), (PAD_X + col_w + Inches(0.8), y),
                 (PAD_X, y + Inches(2.0)), (PAD_X + col_w + Inches(0.8), y + Inches(2.0))]
    for (cx0, cy0), runs in zip(positions, cells):
        add_icon(s, cx0, cy0, Inches(0.5), WHITE)
        add_rich(s, cx0, cy0 + Inches(0.65), col_w, Inches(1.1), runs, size=18, color=PAPER_INK, accent=BLUE_SOFT)
    add_progress(s, 3 / 13, True)

    # 4 · HOW IT WORKS -------------------------------------------------------
    s = add_slide(prs, WHITE)
    cx, cw, px, pw = split_panel(s, dark=False, image_left=True)
    y = title_block(s, cx, cw, "How it Works", INK)
    steps = [
        [("Any factory ", False), ("can start", True), (" — no rip-and-replace of Tally.", False)],
        [("Not typed in", True), (" — read straight off the PDF or photo.", False)],
        [("Human-approved", True), (", every time — unlike a black box.", False)],
    ]
    for i, runs in enumerate(steps):
        yy = y + Inches(i * 1.4)
        add_icon(s, cx + PAD_X, yy, Inches(0.5), INK)
        add_rich(s, cx + PAD_X + Inches(0.7), yy - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9), runs, size=19)
    add_picture_card(s, os.path.join(ASSETS, "invoice-extract.png"), px, 0, pw, H)
    add_progress(s, 4 / 13, False)

    # 5 · KEY DIFFERENTIATORS -------------------------------------------------
    s = add_slide(prs, WHITE)
    y = title_block(s, 0, W, "Key Differentiators", INK)
    items = [
        ("Working & Deployed", "Live today, not a slide"),
        ("Suggest, Not Autopilot", "Human always approves"),
        ("DB-Enforced Isolation", "Force-RLS, 40 tables"),
        ("Coexists with Tally", "No rip-and-replace"),
        ("Drift Detection", "Record vs. document, flagged"),
        ("19 Weeks, 56K Lines", "Built with a real customer"),
    ]
    col_w = (W - 2 * PAD_X - Inches(1.2)) / 3
    for i, (title, cap) in enumerate(items):
        col, row = i % 3, i // 3
        cx0 = PAD_X + col * (col_w + Inches(0.6))
        cy0 = y + row * Inches(1.9)
        add_icon(s, cx0, cy0, Inches(0.45), INK)
        add_text(s, cx0, cy0 + Inches(0.6), col_w, Inches(0.45), title, size=17, bold=True, color=BLUE)
        add_text(s, cx0, cy0 + Inches(1.05), col_w, Inches(0.4), cap, size=14, color=INK_SOFT)
    add_progress(s, 5 / 13, False)

    # 6 · PRODUCT -------------------------------------------------------------
    s = add_slide(prs, WHITE)
    cx, cw, px, pw = split_panel(s, dark=False, image_left=True)
    y = title_block(s, cx, cw, "Product", INK)
    add_icon(s, cx + PAD_X, y, Inches(0.5), INK)
    bullets = [
        "One connected spine from customer order to dispatch.",
        "Real-time inventory, production and warehouse tracking.",
        "Easy & fast — approve from a phone in one tap.",
    ]
    box = s.shapes.add_textbox(cx + PAD_X, y + Inches(0.8), cw - 2 * PAD_X, Inches(2.5))
    tf = box.text_frame
    tf.word_wrap = True
    for i, b in enumerate(bullets):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(14)
        r = p.add_run()
        r.text = "•  " + b
        r.font.size = Pt(18)
        r.font.color.rgb = INK
        r.font.name = FONT
    add_picture_card(s, os.path.join(ASSETS, "zone-plan.png"), px, 0, pw, H)
    add_progress(s, 6 / 13, False)

    # 7 · USE CASES -------------------------------------------------------------
    s = add_slide(prs, DARK)
    y = title_block(s, 0, W, "Use Cases", WHITE)
    cells = [
        [("Receiving stock", True), (" — snap a photo of the supplier invoice.", False)],
        [("Month-end", True), (" reconciliation without a spreadsheet marathon.", False)],
        [("Dispatch day", True), (" — track what shipped against which order.", False)],
        [("Owner check-in", True), (" — real stock levels from a phone, anywhere.", False)],
    ]
    col_w = (W - 2 * PAD_X - Inches(0.8)) / 2
    positions = [(PAD_X, y), (PAD_X + col_w + Inches(0.8), y),
                 (PAD_X, y + Inches(2.0)), (PAD_X + col_w + Inches(0.8), y + Inches(2.0))]
    for (cx0, cy0), runs in zip(positions, cells):
        add_icon(s, cx0, cy0, Inches(0.5), WHITE)
        add_rich(s, cx0, cy0 + Inches(0.65), col_w, Inches(1.1), runs, size=18, color=PAPER_INK, accent=BLUE_SOFT)
    add_progress(s, 7 / 13, True)

    # 8 · USER BENEFITS -----------------------------------------------------
    s = add_slide(prs, WHITE)
    cx, cw, px, pw = split_panel(s, dark=False, image_left=False)
    y = title_block(s, cx, cw, "User Benefits", INK)
    steps = [
        [("Spreadsheets ", False), ("don't catch", True), (" errors until it's too late.", False)],
        [("Tally ", False), ("isn't built", True), (" for factory floor operations.", False)],
        [("Manual re-entry ", False), ("wastes", True), (" hours every single week.", False)],
    ]
    for i, runs in enumerate(steps):
        yy = y + Inches(i * 1.4)
        add_icon(s, cx + PAD_X, yy, Inches(0.5), INK)
        add_rich(s, cx + PAD_X + Inches(0.7), yy - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9), runs, size=19)
    add_picture_card(s, os.path.join(ASSETS, "export-tracker-narrow.png"), px, 0, pw, H)
    add_progress(s, 8 / 13, False)

    # 9 · TECHNOLOGY -----------------------------------------------------------
    s = add_slide(prs, OFF)
    cx, cw, px, pw = split_panel(s, dark=False, image_left=True)
    y = title_block(s, cx, cw, "Technology", INK)
    steps = [
        [("Claude vision", True), (" + anti-hallucination prompts.", False)],
        [("Row-level security", True), (", forced at the database.", False)],
        [("Drift detection", True), (" between records and documents.", False)],
    ]
    for i, runs in enumerate(steps):
        yy = y + Inches(i * 1.4)
        add_icon(s, cx + PAD_X, yy, Inches(0.5), INK)
        add_rich(s, cx + PAD_X + Inches(0.7), yy - Inches(0.05), cw - 2 * PAD_X - Inches(0.7), Inches(0.9), runs, size=19)
    add_picture_card(s, os.path.join(ASSETS, "invoice-extract.png"), px, 0, pw, H)
    add_progress(s, 9 / 13, False)

    # 10 · MARKET SIZE -----------------------------------------------------------
    s = add_slide(prs, DARK)
    y = title_block(s, 0, W, "Market Size", WHITE)
    bars = [("TAM", "~93,622 factories", "Rs 5,617 Cr", 1.0, BLUE),
            ("SAM", "~27,000 factories", "Rs 1,755 Cr", 0.31, BLUE_SOFT),
            ("SOM (Y5)", "~547 customers", "Rs 51 Cr", 0.05, WHITE)]
    base_y = Inches(6.3)
    max_h = Inches(3.6)
    bar_w = Inches(1.1)
    for i, (label, sub, val, frac, color) in enumerate(bars):
        bx = PAD_X + Inches(i * 1.6)
        bh = Emu(int(max_h * frac))
        by = base_y - bh
        add_text(s, bx - Inches(0.2), by - Inches(0.4), bar_w + Inches(0.4), Inches(0.35), val,
                 size=13, bold=True, color=WHITE, align=PP_ALIGN.CENTER)
        bar = s.shapes.add_shape(MSO_SHAPE.RECTANGLE, bx, by, bar_w, bh)
        bar.fill.solid(); bar.fill.fore_color.rgb = color; _no_line(bar); bar.shadow.inherit = False
        add_text(s, bx - Inches(0.3), base_y + Inches(0.08), bar_w + Inches(0.6), Inches(0.7), f"{label}\n{sub}",
                 size=12, color=PAPER_SOFT, align=PP_ALIGN.CENTER)
    add_text(s, Inches(6.2), Inches(3.2), Inches(6.3), Inches(2.0),
             "Factories with 20+ workers - too complex for a notebook, too small for enterprise ERP pricing. "
             "Sized bottom-up at a Rs 6-6.5L average contract value.",
             size=16, color=PAPER_SOFT)
    add_text(s, PAD_X, Inches(7.0), Inches(10), Inches(0.3),
             "Source: Annual Survey of Industries factory counts - see sources.md.", size=10, color=PAPER_SOFT)
    add_progress(s, 10 / 13, True)

    # 11 · LOOKING FORWARD -----------------------------------------------------
    s = add_slide(prs, WHITE)
    y = title_block(s, 0, W, "Potential Outcomes", INK, kicker="LOOKING FORWARD")
    scenarios = [
        ("Best Case", "Upside case - Rs 74 Cr revenue by Year 5, category leader position."),
        ("Realistic Case", "Management case - Rs 51 Cr revenue, ~547 customers by Year 5."),
        ("Worst Case", "Conservative case - Rs 22 Cr revenue, still profitable at scale."),
    ]
    col_w = (W - 2 * PAD_X - Inches(1.2)) / 3
    for i, (title, cap) in enumerate(scenarios):
        cx0 = PAD_X + i * (col_w + Inches(0.6))
        add_icon(s, Emu(int(cx0 + col_w / 2 - Inches(0.3) / 2)), y + Inches(1.0), Inches(0.6), INK)
        add_text(s, cx0, y + Inches(1.8), col_w, Inches(0.4), title, size=19, bold=True, color=BLUE, align=PP_ALIGN.CENTER)
        add_text(s, cx0, y + Inches(2.3), col_w, Inches(1.2), cap, size=15, color=INK_SOFT, align=PP_ALIGN.CENTER)
    add_text(s, PAD_X, Inches(7.0), Inches(11), Inches(0.3),
             "Source: pitch-deck/model - three modeled scenarios, not measured results.", size=10, color=INK_SOFT)
    add_progress(s, 11 / 13, False)

    # 12 · GO-TO-MARKET ---------------------------------------------------------
    s = add_slide(prs, DARK)
    cx, cw, px, pw = split_panel(s, dark=True, image_left=False)
    y = title_block(s, cx, cw, "Go-To-Market Plan", WHITE)
    steps = [
        [("Anchor-led", True), (" - prove it deep on one factory first.", False)],
        [("Land & expand", True), (" - modules added as trust grows.", False)],
    ]
    for i, runs in enumerate(steps):
        yy = y + Inches(i * 1.8)
        add_icon(s, cx + PAD_X, yy, Inches(0.5), WHITE)
        add_rich(s, cx + PAD_X, yy + Inches(0.65), cw - 2 * PAD_X, Inches(0.9), runs, size=19, color=PAPER_INK, accent=BLUE_SOFT)
    add_picture_card(s, os.path.join(ASSETS, "export-tracker.png"), px, 0, pw, H)
    add_progress(s, 12 / 13, True)

    # 13 · TRACTION ---------------------------------------------------------
    s = add_slide(prs, WHITE)
    y = title_block(s, 0, W, "Progress to Date", INK, kicker="TRACTION")
    milestones = [
        ("March", "Project starts - first commit.", False),
        ("April", "First AI document pipeline ships - Claude vision goes live.", True),
        ("July", "Multi-tenant isolation + demo environment ship for YC review.", False),
        ("August", "Order bundle + real export dispatch tracking ship.", True),
    ]
    line_y = Inches(4.6)
    line = s.shapes.add_connector(1, PAD_X, line_y, W - PAD_X, line_y)
    line.line.color.rgb = INK
    line.line.width = Pt(1.5)
    n = len(milestones)
    span = W - 2 * PAD_X - Inches(1.6)
    for i, (label, text, above) in enumerate(milestones):
        dx = PAD_X + Inches(0.8) + Emu(int(span * i / (n - 1))) - Inches(0.08)
        dot = s.shapes.add_shape(MSO_SHAPE.OVAL, dx, line_y - Inches(0.08), Inches(0.16), Inches(0.16))
        dot.fill.solid(); dot.fill.fore_color.rgb = INK; _no_line(dot); dot.shadow.inherit = False
        card_w, card_h = Inches(2.7), Inches(1.35)
        card_x = dx - card_w / 2 + Inches(0.08)
        card_y = (line_y - Inches(0.35) - card_h) if above else (line_y + Inches(0.35))
        card = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, card_x, card_y, card_w, card_h)
        card.fill.solid(); card.fill.fore_color.rgb = DARK; _no_line(card); card.shadow.inherit = False
        try:
            card.adjustments[0] = 0.08
        except Exception:
            pass
        tf = card.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = Pt(12)
        tf.margin_top = tf.margin_bottom = Pt(10)
        p0 = tf.paragraphs[0]
        r0 = p0.add_run(); r0.text = label; r0.font.bold = True; r0.font.size = Pt(15); r0.font.color.rgb = WHITE; r0.font.name = FONT
        p1 = tf.add_paragraph()
        r1 = p1.add_run(); r1.text = text; r1.font.size = Pt(11); r1.font.color.rgb = PAPER_SOFT; r1.font.name = FONT
    add_text(s, PAD_X, Inches(7.0), Inches(12), Inches(0.35),
             "56,061 lines of code . 57,113 real operational rows migrated . 90 API endpoints "
             "- 19 weeks, one anchor customer.", size=11, color=INK_SOFT)
    add_progress(s, 13 / 13, False)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    prs.save(OUT)
    print(f"Wrote {OUT} ({os.path.getsize(OUT) / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
