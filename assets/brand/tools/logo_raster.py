"""Rasterise assets/brand/flickcut-icon.svg into the app's PNG + ICO (Pillow, 8x supersampled).

The icon is only a rounded square plus axis-aligned squares, so it is drawn straight from the SVG numbers.

Usage: python logo_raster.py <flickcut-icon.svg> <out.png> <out.ico>
"""
import re
import sys

from PIL import Image, ImageDraw

svg = open(sys.argv[1], encoding="utf-8").read()
S = 1024
rx = float(re.search(r'<rect width="1024" height="1024" rx="([\d.]+)" fill="(#\w+)"', svg).group(1))
bg = re.search(r'<rect width="1024" height="1024" rx="[\d.]+" fill="(#\w+)"', svg).group(1)
tx, ty, sc = map(float, re.search(r'translate\(([\d.]+) ([\d.]+)\) scale\(([\d.]+)\)', svg).groups())
ink = re.search(r'<g fill="(#\w+)">', svg).group(1)
squares = []
for m in re.finditer(r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)"( fill="(#\w+)")?/>', svg):
    x, y, w, h = map(float, m.group(1, 2, 3, 4))
    squares.append((x, y, w, h, m.group(6) or ink))


def render_small(px):
    """Small sizes: every grid cell becomes a whole number of pixels, so the i stays sharp.
    u = pixels per grid cell; dots fill their whole cell (solid pixel letters)."""
    im = render_bg(px)
    cells = [(round(x / 100), round(y / 100), col) for x, y, w, h, col in squares]
    cols = max(c for c, _, _ in cells) + 1
    rows = max(r for _, r, _ in cells) + 1
    u = {16: 1, 20: 2, 24: 2, 32: 3, 40: 3, 48: 4}[px]  # hand-picked: the i fills 44-66% of the height
    gap = 0
    ox = (px - (cols * u - gap)) // 2
    oy = (px - (rows * u - gap)) // 2
    d = ImageDraw.Draw(im)
    for c, r, col in cells:
        x0, y0 = ox + c * u, oy + r * u
        d.rectangle([x0, y0, x0 + u - 1 - gap, y0 + u - 1 - gap], fill=col)
    return im


def render_bg(px):
    k = 8
    big = Image.new("RGBA", (px * k, px * k), (0, 0, 0, 0))
    ImageDraw.Draw(big).rounded_rectangle([0, 0, px * k - 1, px * k - 1], radius=rx * px * k / S, fill=bg)
    return big.resize((px, px), Image.LANCZOS)


def render(px):
    if px <= 48:
        return render_small(px)
    k = 8
    big = px * k
    f = big / S
    im = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, big - 1, big - 1], radius=rx * f, fill=bg)
    for x, y, w, h, col in squares:
        x0, y0 = (tx + x * sc) * f, (ty + y * sc) * f
        d.rectangle([x0, y0, x0 + w * sc * f - 1, y0 + h * sc * f - 1], fill=col)
    return im.resize((px, px), Image.LANCZOS)


render(512).save(sys.argv[2])
sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
imgs = [render(s) for s in sizes]
imgs[-1].save(sys.argv[3], sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
print("ok", sys.argv[2], sys.argv[3])
