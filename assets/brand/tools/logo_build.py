"""Build the FlickCut dot-matrix wordmark + app icon from Doto (wght 900), the app's display font.

Rules (Doto font units, UPM 1000):
- Every dot sits on one 100-unit grid. Doto 900 dots are 90 x 90 squares (10-unit gaps); the logo draws
  each dot as the full 100 x 100 cell, so neighbouring dots join into solid pixel letters.
- Letters are lowercase "flickcut", each glyph's dots taken from the font, then spaced so there is
  exactly one empty grid column between neighbouring letters.
- The i's own dot stays exactly where Doto puts it (same cell), only coloured red.

Usage: python logo_build.py <doto-woff2> <out_dir>
"""
import json
import sys
from pathlib import Path

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

PITCH, DOT = 100, 90
DRAW = PITCH          # drawn square: the whole cell (solid pixel letters, no gaps)
TEXT = "flickcut"

font = instancer.instantiateVariableFont(TTFont(sys.argv[1]), {"wght": 900})
out = Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
gs, cmap = font.getGlyphSet(), font.getBestCmap()


def cells(ch):
    """Grid cells (col, row) of a glyph's dots; checks every dot is a 90x90 square on the grid."""
    rp = DecomposingRecordingPen(gs)
    gs[cmap[ord(ch)]].draw(rp)
    res, cur = [], []
    for op, a in rp.value:
        cur.append((op, a))
        if op in ("closePath", "endPath"):
            bp = BoundsPen(gs)
            for o, aa in cur:
                getattr(bp, o)(*aa)
            x0, y0, x1, y1 = bp.bounds
            c, r = (x0 - 5) / PITCH, (y0 - 5) / PITCH
            assert abs(x1 - x0 - DOT) < 1e-6 and abs(y1 - y0 - DOT) < 1e-6, (ch, bp.bounds)
            assert c == int(c) and r == int(r), (ch, bp.bounds)
            res.append((int(c), int(r)))
            cur = []
    return res


glyph = {ch: cells(ch) for ch in set(TEXT)}

# the i: its top dot (highest row) is the red one
i_cells = glyph["i"]
tittle = max(i_cells, key=lambda cr: cr[1])
stem_top = max(r for c, r in i_cells if (c, r) != tittle)
assert tittle[1] - stem_top == 2, "expected one empty row between the i's dot and its stem"

# place letters: one empty column between neighbours
dots, red, col, letter_cols = [], None, 0, []
for ch in TEXT:
    cs = glyph[ch]
    c0, c1 = min(c for c, _ in cs), max(c for c, _ in cs)
    shift = col - c0
    letter_cols.append([c0 + shift, c1 + shift])
    for c, r in cs:
        if ch == "i" and (c, r) == tittle:
            red = (c + shift, r)
        else:
            dots.append((c + shift, r))
    col = c1 + shift + 2

ncols = col - 1
top_row = max(r for _, r in dots + [red])
W = ncols * PITCH - (PITCH - DRAW)                 # first dot's left edge to last dot's right edge
H = top_row * PITCH + DRAW                         # bottom row to top row


def y_of(r):                                     # top edge of a dot in row r (y down)
    return (top_row - r) * PITCH


def sq(c, r, extra=""):
    return f'<rect x="{c * PITCH}" y="{y_of(r)}" width="{DRAW}" height="{DRAW}"{extra}/>'


def wordmark(fg, rc):
    body = "".join(sq(c, r) for c, r in sorted(dots))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" shape-rendering="crispEdges" role="img" aria-label="Flickcut">'
            f'<g fill="{fg}">{body}</g>{sq(*red, extra=f" fill=\"{rc}\"")}</svg>\n')


(out / "flickcut-wordmark.svg").write_text(wordmark("#0A0A0A", "#D71921"), encoding="utf-8")
(out / "flickcut-wordmark-dark.svg").write_text(wordmark("#F2F2F2", "#FF2D37"), encoding="utf-8")
(out / "flickcut-wordmark-mono.svg").write_text(wordmark("currentColor", "currentColor"), encoding="utf-8")

# app icon: the i alone (its dots, the top one red), centred in a 1024 square
S = 1024
ic0, ic1 = min(c for c, _ in i_cells), max(c for c, _ in i_cells)
i_w = (ic1 - ic0) * PITCH + DRAW
i_h = tittle[1] * PITCH + DRAW
scale = S * 0.56 / i_h
ox = (S - i_w * scale) / 2
oy = (S - i_h * scale) / 2
stem_cx_units = (tittle[0] - ic0) * PITCH + DRAW / 2
assert abs(stem_cx_units - i_w / 2) < 1e-9, "i must be symmetric around its stem column"


def icon(bg, fg, rc, radius=0.2237):
    def isq(c, r, extra=""):
        return f'<rect x="{(c - ic0) * PITCH}" y="{(tittle[1] - r) * PITCH}" width="{DRAW}" height="{DRAW}"{extra}/>'
    body = "".join(isq(c, r) for c, r in sorted(i_cells) if (c, r) != tittle)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {S} {S}" shape-rendering="crispEdges" role="img" aria-label="Flickcut">'
            f'<rect width="{S}" height="{S}" rx="{S * radius:.4f}" fill="{bg}"/>'
            f'<g transform="translate({ox:.4f} {oy:.4f}) scale({scale:.6f})">'
            f'<g fill="{fg}">{body}</g>{isq(*tittle, extra=f" fill=\"{rc}\"")}</g></svg>\n')


(out / "flickcut-icon.svg").write_text(icon("#0A0A0A", "#F2F2F2", "#FF2D37"), encoding="utf-8")
(out / "flickcut-icon-light.svg").write_text(icon("#F2F2F2", "#0A0A0A", "#D71921"), encoding="utf-8")

spec = {
    "font": "Doto wght 900 (UPM 1000)", "grid_pitch": PITCH, "dot": DRAW, "dot_gap": PITCH - DRAW, "font_dot": DOT,
    "letter_spacing": "one empty grid column between letters", "letter_columns": letter_cols,
    "red_dot": {"size": DRAW, "cell": list(red), "gap_to_stem_top": y_of(stem_top) - (y_of(red[1]) + DRAW)},
    "wordmark_box": {"w": W, "h": H, "ratio": round(W / H, 4)},
    "icon": {"canvas": S, "i_height_share": 0.56, "scale": scale, "left": ox, "right": ox + i_w * scale,
             "top": oy, "bottom": oy + i_h * scale, "stem_centre_x": ox + stem_cx_units * scale},
}
(out / "spec.json").write_text(json.dumps(spec, indent=1), encoding="utf-8")
print(json.dumps({k: spec[k] for k in ("red_dot", "wordmark_box", "icon")}, indent=1))
