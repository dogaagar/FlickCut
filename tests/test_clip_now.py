"""
tests/test_clip_now.py - "Clip 30s / 60s" on a live stream (bot.ClipNowWatcher), offline.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_clipnow_")

import bot  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


state = bot.State("kk_live")
sched = bot.ClipScheduler(state, cooldown_seconds=60)
stream = bot.Stream("kk_live", url="https://kick.com/x", source_type="kick")
edge = {"v": 5000.0}
stop = threading.Event()
w = bot.ClipNowWatcher(stream, sched, state, stop, lambda: edge["v"])


def request(seconds, at=None):
    f = state.path.parent / f"kk_live.clipnow.{int(time.time() * 1e6)}.json"
    f.write_text(json.dumps({"seconds": seconds, "at": at or time.time()}), encoding="utf-8")
    return f


w.start()
f1 = request(30)
time.sleep(3)
ev = sched.q.get_nowait() if not sched.q.empty() else None
check("a request becomes a clip of the last 30 s", ev is not None and abs(ev.end - 5000) < 3 and abs((ev.end - ev.start) - 30) < 0.01,
      ev and (ev.start, ev.end))
check("it's marked as a manual clip", ev is not None and ev.kind == "manual" and ev.source == "manual")
check("the request file is consumed", not f1.exists())
check("the detector won't clip the same moment again", any(abs(o - ev.offset) < 0.01 for o in sched.accepted))
check("the clip shows as queued in the job's state", state.clip_status(ev.offset) == "queued")

request(60, at=time.time() - 20)                   # pressed 20 s ago (job was busy): ends where the user pressed
time.sleep(3)
ev2 = sched.q.get_nowait() if not sched.q.empty() else None
check("a delayed request still ends when the button was pressed", ev2 is not None and abs(ev2.end - 4980) < 3,
      ev2 and ev2.end)

request(30, at=time.time() - 3600)                  # an hour old: ignored
edge["v"] = 0.0
request(30)                                         # recording hasn't started: ignored
time.sleep(3)
check("stale or too-early requests are ignored", sched.q.empty() and not w.requests())
edge["v"] = 9000.0
request(500)
time.sleep(3)
ev3 = sched.q.get_nowait() if not sched.q.empty() else None
check("an over-long request is capped at 120 s", ev3 is not None and abs((ev3.end - ev3.start) - 120) < 0.01)
stop.set()

# a request reaching back before the recording started is trimmed to what was recorded
stop2 = threading.Event()
sched2 = bot.ClipScheduler(state, cooldown_seconds=60)
w2 = bot.ClipNowWatcher(stream, sched2, state, stop2, lambda: 1000.0, first_fn=lambda: 980.0)
w2.handle(30, time.time())
e1 = sched2.q.get_nowait() if not sched2.q.empty() else None
check("clip trimmed to the recorded part", e1 is not None and abs(e1.start - 980) < 0.01 and abs(e1.end - 1000) < 1,
      e1 and (e1.start, e1.end))
w3 = bot.ClipNowWatcher(stream, sched2, state, stop2, lambda: 1000.0, first_fn=lambda: 998.0)
w3.handle(30, time.time())
check("nothing queued when almost nothing is recorded yet", sched2.q.empty())
w2.handle_range(960.0, 1000.0)
e2 = sched2.q.get_nowait() if not sched2.q.empty() else None
check("an exact range (Widen) is queued, clamped to the recording", e2 is not None and abs(e2.start - 980) < 0.01
      and abs(e2.end - 1000) < 0.01, e2 and (e2.start, e2.end))
stop2.set()

# live hype meter data (dot-matrix meter in the app)
import numpy as np  # noqa: E402


class FakeLH:
    min_score = 3.2
    score = np.zeros(200, np.float32)
    score[150:154] = 4.0                     # a clip-worthy peak
    score[-6:] = np.nan                      # newest seconds not scored yet
    last_scores = {"t0": 8800, "score": score, "z_audio": np.where(np.arange(200) > 120, 1.5, 0.0)}


sched.accepted[:] = [8952.0]                 # only this clip in the window
bot.write_live_meter(sched, FakeLH(), 9000)
m = state.get("live_meter")
check("meter has 45 columns", m and len(m["cols"]) == 45 == len(m["hot"]) == len(m["clips"]))
check("meter ends at the last scored second", m["end"] == 8800 + 194, m["end"])
check("clip-worthy seconds show red", sum(m["hot"]) >= 1 and max(m["cols"]) == 1.0)
check("a taken clip is marked", sum(m["clips"]) == 1 and m["clips"][24])
check("excited audio lights dots even below the threshold", 0.4 < m["cols"][-3] < 1.0, m["cols"][-3])
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
