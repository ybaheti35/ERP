#!/usr/bin/env python3
"""
Package the rendered deck as a PowerPoint file.

    python3 pitch-deck/src/export_pptx.py

Each slide carries its 3840 × 2160 render full-bleed on a 16:9 page, plus an
off-canvas speaker-notes-style title so the deck is navigable in the slide sorter.

This is a *presentation container*, not the editable source. Text and layout are
edited in src/deck.html + src/deck.css and rebuilt with src/build.js; PowerPoint
cannot round-trip back into the HTML. Use this file to present, to annotate, or
to hand to someone who only has PowerPoint.
"""

from __future__ import annotations

import os
import re

from pptx import Presentation
from pptx.util import Emu, Inches

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PREVIEW = os.path.join(ROOT, "build", "preview")
OUT = os.path.join(ROOT, "build", "ForgeOS-Deck.pptx")
DECK_HTML = os.path.join(HERE, "deck.html")

W_IN, H_IN = 13.333, 7.5  # 16:9


def slide_titles() -> list[str]:
    """Pull each slide's headline out of deck.html so the sorter is readable."""
    html = open(DECK_HTML, encoding="utf-8").read()
    sections = re.findall(r'<section class="slide[^"]*" id="[^"]*">(.*?)</section>', html, re.S)
    titles = []
    for i, body in enumerate(sections, start=1):
        m = re.search(r'<h1 class="title[^"]*">(.*?)</h1>', body, re.S) or \
            re.search(r'<h2>(.*?)</h2>', body, re.S)
        if m:
            txt = re.sub(r"<[^>]+>", " ", m.group(1))
            txt = re.sub(r"\s+", " ", txt).strip()
        else:
            txt = f"Slide {i}"
        titles.append(txt[:120])
    return titles


def main() -> None:
    files = sorted(f for f in os.listdir(PREVIEW) if f.endswith(".png"))
    if not files:
        raise SystemExit("No slide renders found — run `node pitch-deck/src/build.js` first.")

    titles = slide_titles()

    prs = Presentation()
    prs.slide_width = Inches(W_IN)
    prs.slide_height = Inches(H_IN)
    blank = prs.slide_layouts[6]

    for i, name in enumerate(files):
        slide = prs.slides.add_slide(blank)
        slide.shapes.add_picture(
            os.path.join(PREVIEW, name),
            Emu(0), Emu(0), width=Inches(W_IN), height=Inches(H_IN),
        )
        title = titles[i] if i < len(titles) else name
        notes = slide.notes_slide.notes_text_frame
        notes.text = (
            f"{title}\n\n"
            "Edit this slide in pitch-deck/src/deck.html, then rebuild with "
            "`node pitch-deck/src/build.js` and re-export with "
            "`python3 pitch-deck/src/export_pptx.py`."
        )

    prs.save(OUT)
    size_kb = os.path.getsize(OUT) / 1024
    print(f"Wrote {OUT} ({size_kb:.0f} KB, {len(files)} slides)")


if __name__ == "__main__":
    main()
