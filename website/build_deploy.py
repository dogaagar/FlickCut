"""
website/build_deploy.py - stage ONLY the public website files into build/site-deploy for Cloudflare Pages.

Uses an allowlist so helper scripts (.py), __pycache__ and anything else in website/ never get published.
Used by .github/workflows/website.yml and runnable by hand:
    python website/build_deploy.py
Then upload build/site-deploy (Cloudflare dashboard -> Workers & Pages -> flickcut -> Create deployment).
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SITE = Path(__file__).resolve().parent
OUT = SITE.parent / "build" / "site-deploy"

FILES = (
    "index.html", "hero3d.html", "hero3d.css", "icon.png", "og.png", "favicon.ico", "legal.css",
    "privacy.html", "terms.html", "third-party-notices.txt",
    "404.html", "robots.txt", "sitemap.xml", "_headers", "_redirects", "updates.html",
)
# animated demos on the home page (real app screens, copyright-free stock clip)
MEDIA = (
    "studio-mic-0.webp", "studio-mic-1.webp", "studio-mic-2.webp",
    "studio-final.mp4", "studio-polish.mp4", "live-stream.mp4",
)


def _commit() -> str:
    sha = os.environ.get("GITHUB_SHA", "")
    if not sha:
        try:
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=SITE, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            sha = ""
    return sha[:40]


def _effective(html: Path) -> str:
    m = re.search(r"Effective\s*(?:<[^>]+>)?\s*([0-9]{1,2} [A-Z][a-z]+ [0-9]{4})", html.read_text(encoding="utf-8"))
    return m.group(1) if m else ""


def _as_site(text: str, name: str) -> str:
    """The app copy with the same link changes sync_legal.py makes for the website."""
    if not name.endswith(".html"):
        return text
    return (text.replace('href="/static/legal/legal.css"', 'href="legal.css"').replace('href="/static/legal/', 'href="')
                .replace('<a href="/">', '<a href="./">'))


def _norm(text: str) -> str:
    return text.replace(chr(13), "").strip()


def site_info() -> dict:
    """site-info.json: read by the admin panel (Site ve içerik) to show what is live and whether the legal pages
    on the site match the copies inside the app (static/legal)."""
    app_legal = SITE.parent / "static" / "legal"
    legal = {}
    for name in ("terms.html", "privacy.html", "third-party-notices.txt"):
        site_f, app_f = SITE / name, app_legal / name
        same = app_f.is_file() and _norm(site_f.read_text(encoding="utf-8")) == _norm(_as_site(app_f.read_text(encoding="utf-8"), name))
        legal[name] = {"effective": _effective(site_f) if name.endswith(".html") else "", "same_as_app": same}
    return {"built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "commit": _commit(), "legal": legal,
            "pages": ["/", "/terms", "/privacy", "/updates", "/third-party-notices.txt",
                      "/robots.txt", "/sitemap.xml"]}


def main() -> int:
    missing = [f for f in FILES if not (SITE / f).is_file()]
    missing += [f"media/{f}" for f in MEDIA if not (SITE / "media" / f).is_file()]
    fonts = sorted((SITE / "fonts").glob("*.woff2"))
    if missing or not fonts:
        print(f"missing website files: {missing or 'fonts/*.woff2'}", file=sys.stderr)
        return 1
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "fonts").mkdir(parents=True)
    (OUT / "media").mkdir()
    for f in FILES:
        shutil.copy2(SITE / f, OUT / f)
    for f in MEDIA:
        shutil.copy2(SITE / "media" / f, OUT / "media" / f)
    for f in fonts:
        shutil.copy2(f, OUT / "fonts" / f.name)
    (OUT / "site-info.json").write_text(json.dumps(site_info(), indent=1), encoding="utf-8")
    staged = sorted(p.relative_to(OUT).as_posix() for p in OUT.rglob("*") if p.is_file())
    bad = [p for p in staged if p.endswith((".py", ".pyc")) or "__pycache__" in p]
    if bad:
        print(f"refusing to deploy non-static files: {bad}", file=sys.stderr)
        return 1
    print(f"staged {len(staged)} files in {OUT}")
    for p in staged:
        print("  " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
