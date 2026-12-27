"""
website/sync_legal.py - copy the app's Terms, Privacy Policy and fonts into the website folder.

The app's legal pages (static/legal) are the single source. Run this after changing them:
    python website/sync_legal.py
"""

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = Path(__file__).resolve().parent

(SITE / "fonts").mkdir(exist_ok=True)
for f in ("doto-latin-wght-normal.woff2", "space-mono-latin-400-normal.woff2", "space-mono-latin-700-normal.woff2",
          "inter-latin-wght-normal.woff2"):
    shutil.copy2(ROOT / "static" / "fonts" / f, SITE / "fonts" / f)
shutil.copy2(ROOT / "static" / "icon.png", SITE / "icon.png")
shutil.copy2(ROOT / "static" / "icon.ico", SITE / "favicon.ico")
shutil.copy2(ROOT / "static" / "legal" / "third-party-notices.txt", SITE / "third-party-notices.txt")

css = (ROOT / "static" / "legal" / "legal.css").read_text(encoding="utf-8")
(SITE / "legal.css").write_text(css.replace("/static/fonts/", "fonts/"), encoding="utf-8")

for name in ("terms.html", "privacy.html"):
    html = (ROOT / "static" / "legal" / name).read_text(encoding="utf-8")
    html = (html.replace('href="/static/legal/legal.css"', 'href="legal.css"')
                .replace('href="/static/legal/', 'href="')
                .replace('<a href="/">', '<a href="./">'))
    (SITE / name).write_text(html, encoding="utf-8")
print("website legal pages, fonts and icon are up to date")
