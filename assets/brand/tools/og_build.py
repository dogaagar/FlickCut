"""Build website/og.png, the 1200x630 picture shown when someone shares a flickcut.app link (Discord, X, WhatsApp...).

Draws an HTML card with the site's own fonts, the dot-matrix wordmark and a frame from the demo clip, then has
Edge (or Chrome) take a headless screenshot. Run: .venv\\Scripts\\python.exe assets\\brand\\tools\\og_build.py
"""
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "website"
OUT = WEB / "og.png"
BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"]

HTML = """<!doctype html><meta charset="utf-8"><style>
@font-face { font-family: Doto; font-weight: 100 900; src: url("{fonts}/doto-latin-wght-normal.woff2"); }
@font-face { font-family: Inter; font-weight: 100 900; src: url("{fonts}/inter-latin-wght-normal.woff2"); }
@font-face { font-family: "Space Mono"; font-weight: 400; src: url("{fonts}/space-mono-latin-400-normal.woff2"); }
html, body { margin: 0; width: 1200px; height: 630px; overflow: hidden; }
body { background: #000 radial-gradient(circle at center, rgba(242,242,242,.10) 0.9px, transparent 1.3px);
  background-size: 16px 16px; color: #f2f2f2; font-family: Inter, sans-serif; position: relative; }
.copy { position: absolute; left: 72px; top: 70px; width: 690px; }
.mark { width: 250px; display: block; }
.label { margin-top: 58px; font: 15px "Space Mono", monospace; letter-spacing: .14em; text-transform: uppercase; color: #8c8c8c; }
.label::before { content: ""; display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #8c8c8c;
  margin-right: 12px; vertical-align: 2px; }
h1 { margin: 64px 0 0; font: 800 104px/0.92 Doto, monospace; text-transform: uppercase; letter-spacing: .01em; }
h1 em { font-style: normal; color: #ff2d37; display: block; }
p { margin: 30px 0 0; font-size: 27px; line-height: 1.38; color: #c4c4c4; max-width: 640px; }
.phone { position: absolute; right: 92px; top: 52px; width: 296px; height: 526px; border-radius: 40px; padding: 10px;
  background: #151515; box-shadow: 0 0 0 1.5px #2c2c2c, 0 30px 80px rgba(255,45,55,.18); transform: rotate(4deg); }
.phone img { width: 100%; height: 100%; object-fit: cover; border-radius: 31px; display: block; }
.live { position: absolute; left: 26px; top: 26px; font: 700 13px "Space Mono", monospace; letter-spacing: .1em;
  background: #f2f2f2; color: #000; border-radius: 99px; padding: 4px 11px; }
</style>
<div class="copy">
  <img class="mark" src="{mark}">
  <h1>Clipping <em>Unlimited</em></h1>
  <p>Live streams in, viral clips out.<br>All local.</p>
</div>
<div class="phone"><img src="{frame}"><span class="live">9:16</span></div>
"""


def main():
    browser = next((b for b in BROWSERS if Path(b).exists()), None)
    if not browser:
        raise SystemExit("Edge or Chrome not found")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        frame = tmp / "frame.png"
        subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-y", "-ss", "1.6", "-i",
                        str(WEB / "media" / "studio-final.mp4"), "-frames:v", "1", str(frame)], check=True)
        page = tmp / "og.html"
        page.write_text(HTML.replace("{fonts}", (WEB / "fonts").as_uri())
                        .replace("{mark}", (ROOT / "assets" / "brand" / "flickcut-wordmark-dark.svg").as_uri())
                        .replace("{frame}", frame.as_uri()), encoding="utf-8")
        shot = tmp / "og.png"
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        f"--user-data-dir={tmp / 'profile'}", "--window-size=1200,630", "--virtual-time-budget=4000",
                        f"--screenshot={shot}", page.as_uri()], check=True, capture_output=True, timeout=120)
        shutil.copyfile(shot, OUT)
    print("wrote", OUT, OUT.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
