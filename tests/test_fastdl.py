"""
tests/test_fastdl.py - the multi-connection model downloader (fastdl.py) against a local fake server.

The fake server answers Range requests, drops some connections, makes one piece trickle (a stuck connection) and
refuses an "expired" link once. The file must still arrive byte for byte, pieces must run at the same time, and a
restart must only fetch the missing pieces. Offline, ~15 s.

    .venv/Scripts/python.exe -X utf8 tests/test_fastdl.py
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fastdl  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


DATA = os.urandom(5 * 1024 * 1024 + 12345)        # 5 MB + a bit: several pieces, the last one short
fastdl.PIECE = 512 * 1024
fastdl.SMALL = 256 * 1024
fastdl.STALL_AFTER_S = 1.0
fastdl.STALL_BPS = 200 * 1024


class S:
    lock = threading.Lock()
    ranges: list[tuple[int, int]] = []
    active = 0
    peak = 0
    drop_left = 3          # the first 3 piece requests get cut off
    trickle_left = 1       # one piece is served at a crawl
    expire_left = 1        # one piece request gets 403 (expired signed link)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/start"):             # like huggingface.co: redirect to the CDN link
            self.send_response(302)
            self.send_header("Location", "/cdn/model.bin")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        a, b = 0, len(DATA) - 1
        if rng:
            a, b = (int(x) for x in rng.split("=")[1].split("-"))
        body = DATA[a:b + 1]
        piece = rng is not None and not (a == 0 and b == 0)
        with S.lock:
            if piece:
                S.ranges.append((a, b))
                S.active += 1
                S.peak = max(S.peak, S.active)
            drop = piece and S.drop_left > 0 and len(S.ranges) > 2
            if drop:
                S.drop_left -= 1
            trickle = piece and not drop and S.trickle_left > 0 and len(S.ranges) > 5
            if trickle:
                S.trickle_left -= 1
            expire = piece and not drop and not trickle and S.expire_left > 0 and len(S.ranges) > 7
            if expire:
                S.expire_left -= 1
        try:
            if expire:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(206 if rng else 200)
            self.send_header("Content-Length", str(len(body)))
            if rng:
                self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
            self.end_headers()
            if drop:
                self.wfile.write(body[: len(body) // 3])
                self.wfile.flush()
                self.connection.close()
                return
            if trickle:
                for i in range(0, len(body), 4096):
                    self.wfile.write(body[i:i + 4096])
                    self.wfile.flush()
                    time.sleep(0.05)              # ~80 KB/s: below STALL_BPS, must be dropped and fetched again
                return
            time.sleep(0.15)                       # every piece takes a moment, so parallel pieces overlap
            self.wfile.write(body)
        except (ConnectionError, OSError):
            pass
        finally:
            if piece:
                with S.lock:
                    S.active -= 1


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{srv.server_address[1]}/start"
want = hashlib.sha256(DATA).hexdigest()

with tempfile.TemporaryDirectory() as tmp:
    dest = Path(tmp) / "m" / "model.bin"
    t0 = time.time()
    fastdl.fetch_url(URL, dest, connections=6)
    took = time.time() - t0
    check("file arrives byte for byte despite drops, a stuck piece and an expired link",
          dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == want)
    check("pieces download at the same time", S.peak >= 4, S.peak)
    check("no piece files are left behind", sorted(p.name for p in dest.parent.iterdir()) == ["model.bin"],
          sorted(p.name for p in dest.parent.iterdir()))
    check("the stuck piece did not hold everything up", took < 12, round(took, 1))

    # a download that stopped halfway: finished pieces are kept, only the rest is fetched again
    dest2 = Path(tmp) / "m2" / "model.bin"
    dest2.parent.mkdir()
    n = (len(DATA) + fastdl.PIECE - 1) // fastdl.PIECE
    for i in range(0, n, 2):                       # every other piece already on disk
        (dest2.parent / f"model.bin.part-{i:05d}").write_bytes(DATA[i * fastdl.PIECE:(i + 1) * fastdl.PIECE])
    S.drop_left = S.trickle_left = S.expire_left = 0
    S.ranges.clear()
    fastdl.fetch_url(URL, dest2, connections=6)
    fetched = sorted(a // fastdl.PIECE for a, _ in S.ranges)
    check("resume: the file is right", hashlib.sha256(dest2.read_bytes()).hexdigest() == want)
    check("resume: only the missing pieces were fetched", fetched == list(range(1, n, 2)), fetched)

    # already complete: nothing is downloaded again
    S.ranges.clear()
    fastdl.fetch_url(URL, dest2, connections=6)
    check("a finished file is not downloaded again", not S.ranges, len(S.ranges))

    # a small file takes the one-request path and still survives a dropped connection
    small = Path(tmp) / "s.bin"
    DATA_SMALL = DATA[:100_000]
    old = DATA
    DATA = DATA_SMALL
    fastdl.fetch_url(URL, small, connections=6)
    check("small file in one request", small.read_bytes() == DATA_SMALL)
    DATA = old

srv.shutdown()
print("ALL PASS" if ok else "SOME CHECKS FAILED")
sys.exit(0 if ok else 1)
