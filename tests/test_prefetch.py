"""
tests/test_prefetch.py - a VOD job downloads the next clips while it makes the current one.

Up to bot.PREFETCH_DEPTH (2) downloads run ahead, never past --max-clips, never for a live stream or a local file,
and each clip is downloaded only once. Fake downloads, no network; runs in ~3 s.

    .venv/Scripts/python.exe -X utf8 tests/test_prefetch.py
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_prefetch_")

import bot  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


class FakeStream:
    local_path = None
    live_status = "was_live"


def worker(n_events: int, *, max_clips=None, live=False, slow=0.4):
    w = object.__new__(bot.ClipWorker)
    w.stop_evt = threading.Event()
    w.stream = FakeStream()
    if live:
        w.stream.live_status = "is_live"
    w.scheduler = type("S", (), {})()
    w.scheduler.q = queue.PriorityQueue()
    for i in range(n_events):
        w.scheduler.q.put(bot.ClipEvent(offset=100.0 * (i + 1), seq=i + 1))
    w.prefetch = {}
    w.max_clips = max_clips
    w.done = 0
    w.downloads = []
    lock = threading.Lock()

    def prepare(ev):
        raw = Path(f"raw_{ev.seq}.mp4")
        return ev, ev.offset - 10, ev.offset + 10, str(ev.seq), raw, None, None

    def download(start, end, raw):
        with lock:
            w.downloads.append((raw.name, time.monotonic()))
        time.sleep(slow)

    w._prepare = prepare
    w._download = download
    return w


# 1. a VOD with 5 moments: the next two start together, not one after the other
w = worker(5)
w.scheduler.q.get()                       # clip 1 is being made now
w._start_prefetch()
time.sleep(0.05)
names = [n for n, _ in w.downloads]
check("two clips download ahead at once", names == ["raw_2.mp4", "raw_3.mp4"], names)
check("they run at the same time", len(w.downloads) == 2 and abs(w.downloads[0][1] - w.downloads[1][1]) < 0.2)
w._start_prefetch()
time.sleep(0.05)
check("no third one while two are running", len(w.downloads) == 2, len(w.downloads))
for p in w.prefetch.values():
    p["thread"].join()
check("both finished fine", all(p["ok"] for p in w.prefetch.values()))
w._start_prefetch()
time.sleep(0.05)
check("finished but unused downloads still count: nothing more starts", len(w.downloads) == 2, len(w.downloads))
# clip 2's turn: it takes its early download, then the worker looks ahead again
ev2 = w.scheduler.q.get()
w.prefetch.pop(ev2.seq)
w._start_prefetch()
time.sleep(0.05)
names = [n for n, _ in w.downloads]
check("when one is used the next one starts", names == ["raw_2.mp4", "raw_3.mp4", "raw_4.mp4"], names)
check("each clip downloads only once", len(set(names)) == len(names))
w._drop_prefetch()

# 2. --max-clips 2: clip 1 is being made, so only clip 2 is worth downloading
w = worker(5, max_clips=2)
w.scheduler.q.get()
w._start_prefetch()
time.sleep(0.05)
check("never downloads past --max-clips", [n for n, _ in w.downloads] == ["raw_2.mp4"], w.downloads)
w._drop_prefetch()

# 3. live streams and local files: no early downloads
w = worker(3, live=True)
w._start_prefetch()
check("live stream: nothing early", not w.downloads)
w = worker(3)
w.stream.local_path = Path("x.mp4")
w._start_prefetch()
check("local file: nothing early", not w.downloads)

print("ALL PASS" if ok else "SOME CHECKS FAILED")
sys.exit(0 if ok else 1)
