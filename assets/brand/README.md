# FlickCut logo

Dot-matrix wordmark built from Doto (weight 900), the app's own display font in `static/fonts/`.

- `flickcut-wordmark.svg` (light background), `flickcut-wordmark-dark.svg` (dark background), `flickcut-wordmark-mono.svg` (one colour, `currentColor`)
- `flickcut-icon.svg` (dark app icon), `flickcut-icon-light.svg`
- `spec.json`: every measurement, in Doto font units (1000 per em)

Rules:
- Every dot sits on one 100-unit grid and fills its whole cell (100 x 100), so neighbouring dots join into solid
  pixel letters (Doto's own dots are 90 x 90 with gaps; the logo closes them).
- Lowercase "flickcut", with exactly one empty grid column between letters.
- The i's own dot stays a normal matrix dot in its own cell (stem column, one empty row above the stem), only coloured red.
- Icon: the i alone, 56% of the canvas height, centred both ways; corner radius 22.37%.
- Colours: ink #0A0A0A / #F2F2F2, red #D71921 (light) / #FF2D37 (dark).

Rebuild (needs `fontTools` in the venv):

```
python assets/brand/tools/logo_build.py static/fonts/doto-latin-wght-normal.woff2 assets/brand
```

App and site icons (`static/icon.png`, `static/icon.ico`, copied to `website/icon.png`, `website/favicon.ico`):

```
python assets/brand/tools/logo_raster.py assets/brand/flickcut-icon.svg static/icon.png static/icon.ico
```

Sizes up to 48 px are drawn pixel by pixel (each dot a whole number of pixels) so they stay sharp; larger ones are smoothed.
On screen the wordmark (7 cells tall) is sized so one dot is a whole number of pixels and drawn with
`shape-rendering: crispEdges`: 28 px tall in the app header (4 px), 21 px on the site header (3 px), 14 px in the site
footer (2 px), 344 px wide on the first-run screen (8 px).
