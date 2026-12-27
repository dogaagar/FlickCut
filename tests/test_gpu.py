"""
tests/test_gpu.py - optional "faster subtitles" set-up (gpu.py), offline.

A local fake PyPI serves two tiny fake NVIDIA wheels. Checks: newest matching version is picked, progress is
reported, checksums are enforced, only libraries are unpacked, and - because the fake libraries can't really run
anything - the graphics-card test fails and Flickcut stays on the processor (ready() is False, so captions never
loads them).
"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

HOME = _isolate.temp_home("af_gpu_")
TAG = "win_amd64" if os.name == "nt" else "manylinux_2_27_x86_64"
LIB = "fake.dll" if os.name == "nt" else "libfake.so.12"


def wheel(pkg_dir: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr(f"nvidia/{pkg_dir}/{'bin' if os.name == 'nt' else 'lib'}/{LIB}", b"\0" * 2000)
        z.writestr(f"nvidia/{pkg_dir}/include/header.h", "x")
        z.writestr("../evil.dll", "x")                                     # must be ignored
    return b.getvalue()


WHEELS = {"cublas.whl": wheel("cublas"), "cudnn.whl": wheel("cudnn")}
BAD_SHA = {"value": False}


def release(name: str, ver_ok: str) -> dict:
    data = WHEELS[name]
    sha = "0" * 64 if BAD_SHA["value"] else hashlib.sha256(data).hexdigest()
    f = {"filename": f"x-{ver_ok}-py3-none-{TAG}.whl", "packagetype": "bdist_wheel", "url": f"URL/{name}",
         "digests": {"sha256": sha}, "size": len(data)}
    return {"releases": {ver_ok: [f], "13.0.0": [dict(f, filename=f"x-13.0.0-py3-none-{TAG}.whl")],
                         "12.0.0": [dict(f, filename="x-12.0.0-py3-none-macosx_arm64.whl")]}}


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        base = f"http://127.0.0.1:{PORT}/dl"
        if self.path == "/nvidia-cublas-cu12/json":
            body = json.dumps(release("cublas.whl", "12.9.2.10")).replace("URL", base).encode()
        elif self.path == "/nvidia-cudnn-cu12/json":
            body = json.dumps(release("cudnn.whl", "9.28.1.4")).replace("URL", base).replace("13.0.0", "10.0.0").encode()
        elif self.path.startswith("/dl/"):
            body = WHEELS[self.path[4:]]
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["FLICKCUT_PYPI"] = f"http://127.0.0.1:{PORT}"

import gpu  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok &= bool(cond)


v, url, sha, size = gpu._pick_wheel("nvidia-cublas-cu12", "12.")
check("picks newest 12.x for this OS (not 13.x, not another OS)", v == "12.9.2.10")
gpu.gpu_name = lambda: "Fake GPU"                       # pretend there's a card


def run_install() -> dict:
    gpu.start()
    t0 = time.time()
    while gpu.status()["running"] and time.time() - t0 < 300:
        time.sleep(0.3)
    return gpu.status()


st = run_install()
check("libraries unpacked, nothing else", sorted(p.name for p in gpu.LIB_DIR.iterdir()) == [LIB])
check("nothing outside the gpu folder", not (gpu.GPU_DIR.parent / "evil.dll").exists())
check("progress reached the total", st["total_bytes"] > 0 and st["have_bytes"] == st["total_bytes"])
check("fake libraries fail the graphics-card test -> stays on the processor",
      not st["installed"] and "processor" in (st["error"] or "") and not gpu.ready() and gpu.lib_dir_if_ready() is None)
check("downloads folder cleaned up", not (gpu.GPU_DIR / "_downloads").exists())

gpu.remove()
BAD_SHA["value"] = True
st = run_install()
check("damaged download is rejected", "damaged" in (st["error"] or "") and not gpu.ready())

gpu.remove()
check("remove deletes everything", not gpu.GPU_DIR.exists())
srv.shutdown()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
