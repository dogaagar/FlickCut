"""
tests/test_updater.py - automatic updates.

Offline checks (always): version comparison, installer picking per OS, release feed via a local fake GitHub API,
404 handling, checksum rejection.
Network check (`python tests/test_updater.py network`): real yt-dlp download from PyPI into a temp data folder,
then a fresh process must import yt-dlp from the downloaded copy.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="af_updater_"))
os.environ["FLICKCUT_HOME"] = str(TMP)
sys.path.insert(0, str(ROOT))

RELEASE = {"tag_name": "v9.9.9", "body": "Faster clips", "html_url": "https://example.invalid/r",
           "assets": [{"name": f"Flickcut-9.9.9-{n}", "size": 1234, "browser_download_url": f"URL/{n}"}
                      for n in ("windows-x64-setup.exe", "macos-arm64.dmg", "macos-x64.dmg", "linux-x86_64.AppImage")]}
PAYLOAD = b"not really an installer"


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/repos/good/Flickcut/releases/latest":
            body = json.dumps(RELEASE).replace("URL", f"http://127.0.0.1:{PORT}/dl").encode()
        elif self.path.startswith("/dl/"):
            body = PAYLOAD
        else:
            self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["FLICKCUT_UPDATE_API"] = f"http://127.0.0.1:{PORT}"

import updater as U  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok &= bool(cond)


# versions
check("newer date version", U.is_newer("2026.11.3", "2026.10.26"))
check("same version not newer", not U.is_newer("2026.10.26", "2026.10.26"))
check("leading-zero PEP440 date version equal", U._vtuple("2026.12.06") == U._vtuple("2026.12.6"))
check("release newer than dev build", U.is_newer("0.1.0", "0.1.0-dev"))
check("v-prefix", U.is_newer("v0.2.0", "0.1.9"))
check("dev never beats release", not U.is_newer("0.0.0-dev", "0.1.0"))

# asset per OS
for key, end in [("windows", "setup.exe"), ("macos-arm64", "arm64.dmg"), ("macos-x64", "x64.dmg"),
                 ("linux", "AppImage")]:
    check(f"asset for {key}", (U.pick_asset(RELEASE["assets"], key) or {}).get("name", "").endswith(end))
check("no asset -> None", U.pick_asset([{"name": "notes.txt"}], "windows") is None)

# feed
check("no update repo by default", U.UPDATE_REPO == "" and U.check_app_update() == {"available": False})
U.UPDATE_REPO = "good/Flickcut"
r = U.check_app_update()
check("update found", r.get("available") and r["version"] == "9.9.9" and r["asset_url"].startswith("http://127.0.0.1"))
st = U.status()
check("status exposes it", st["app"]["available"] and st["app"]["version"] == "9.9.9" and st["platform"])

U.UPDATE_REPO = "missing/Flickcut"
r = U.check_app_update()
check("404 handled quietly", r.get("available") is False and "No published releases" in r.get("error", ""))

# downloads
dest = TMP / "x.bin"
U._download(f"http://127.0.0.1:{PORT}/dl/a", dest, __import__("hashlib").sha256(PAYLOAD).hexdigest())
check("download with matching checksum", dest.read_bytes() == PAYLOAD)
try:
    U._download(f"http://127.0.0.1:{PORT}/dl/a", TMP / "y.bin", "0" * 64)
    check("bad checksum rejected", False)
except ValueError:
    check("bad checksum rejected", not (TMP / "y.bin").exists())

# real yt-dlp update (needs internet)
if "network" in sys.argv:
    env = dict(os.environ, FLICKCUT_YTDLP_UPDATE="1")
    code = "import updater; print(updater.update_ytdlp(force=True))"
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    check("yt-dlp downloaded + verified", "'updated': True" in p.stdout)
    p = subprocess.run([sys.executable, "-c", "import paths, yt_dlp; print(yt_dlp.__file__)"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    check("new process uses downloaded yt-dlp", str(TMP / "updates") in p.stdout)
    env["FLICKCUT_NO_YTDLP_UPDATE"] = "1"
    p = subprocess.run([sys.executable, "-c", "import paths, yt_dlp; print(yt_dlp.__file__)"], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    check("kill switch falls back to bundled copy", str(TMP) not in p.stdout)

srv.shutdown()
shutil.rmtree(TMP, ignore_errors=True)
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
