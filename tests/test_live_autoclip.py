"""
tests/test_live_autoclip.py - what auto-clip does when followed channels go live (app.poll_once), offline.

Five followed Twitch/Kick channels go live at once; checks the "live streams at once" limit, that a waiting stream
starts when a slot frees up, that a stream the user stopped by hand is left alone, that a live job which died is
restarted (after the cool-down), and the low-disk warning.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_autoclip_")

import app  # noqa: E402
import bot  # noqa: E402
import db  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok &= bool(cond)


SLUGS = ["alpha", "bravo", "charlie", "delta", "echo"]
app.save_channels([{"id": f"kick:{s}", "name": s.title(), "auto_clip": True, "notify": True} for s in SLUGS])
check("channels saved with auto-clip on", all(c.get("auto_clip") for c in app.load_channels()))


OFFLINE: set[str] = set()


def fake_poll(ch, _ydl):
    slug = ch["id"].split(":", 1)[1]
    if slug in OFFLINE:
        return {"live": [], "recent": []}
    url = f"https://kick.com/{slug}"
    return {"live": [{"video_id": f"kk_{slug}", "source": url, "url": url, "channel_id": ch["id"],
                      "channel": ch["name"], "title": "Live", "live_key": f"{ch['id']}:b1", "status": "is_live",
                      "clip_supported": True}], "recent": []}


class FakeProc:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


started, notes = [], []


def fake_start(source, title="", channel="", auto=False, user_id=db.DEFAULT_USER_ID, clip_start=None,
               clip_end=None, *, allow_local=False, live_key=None):
    vid = "kk_" + source.rsplit("/", 1)[-1]
    started.append(vid)
    j = {"proc": FakeProc(), "video_id": vid, "job_key": vid, "live_key": live_key, "stopped": False,
         "user_id": user_id, "job_id": None, "started": 0.0, "log": None}
    app.JOBS.jobs[app.JOBS._k(user_id, vid)] = j
    return j


app.platforms.poll = fake_poll
app.JOBS.start = fake_start
app.notify = lambda title, msg, url=None: notes.append(f"{title} | {msg}")
app._kill_process_tree = lambda proc: setattr(proc, "code", -9)
bot.disk_free_gb = lambda path=None: 500.0
app._first_poll = False

app.poll_once()
check("only 3 live streams clipped at once (default)", len(started) == 3 and app.JOBS.live_count() == 3)
waiting = [v for v in (f"kk_{s}" for s in SLUGS) if v not in started]
check("the other 2 get one 'already clipping' notice each",
      sum("Not auto-clipping" in n for n in notes) == 2)

app.poll_once()
check("nothing new while all slots are busy", len(started) == 3 and sum("Not auto-clipping" in n for n in notes) == 2)

app.JOBS.jobs[app.JOBS._k(db.DEFAULT_USER_ID, started[0])]["proc"].code = 0      # a stream ends ...
OFFLINE.add(started[0][3:])                                                        # ... and goes offline
app.poll_once()
check("a waiting stream starts when a slot frees up", len(started) == 4 and started[3] in waiting)

app.JOBS.stop(started[1])                                                          # the user stops one by hand
app.LIVE_RESTART_SECONDS = 0
app.poll_once()
check("a stream the user stopped is not restarted", started.count(started[1]) == 1)
check("its slot went to the last waiting stream", len(started) == 5 and set(started) == {f"kk_{s}" for s in SLUGS})

crashed = started[2]
app.JOBS.jobs[app.JOBS._k(db.DEFAULT_USER_ID, crashed)]["proc"].code = 1          # died (network)
app.poll_once()
check("a live job that died is restarted", started.count(crashed) == 2)

app.LIVE_RESTART_SECONDS = 10_000
app.JOBS.jobs[app.JOBS._k(db.DEFAULT_USER_ID, crashed)]["proc"].code = 1
n = len(started)
app.poll_once()
check("...but not more often than the cool-down allows", len(started) == n and app.JOBS.live_count() == 2)

bot.disk_free_gb = lambda path=None: 3.2
app.poll_once()
app.poll_once()
check("low disk space warns once", sum("Disk space is running low" in x for x in notes) == 1)

# "Clip that" (Ctrl+Alt+C / tray): clips the newest live job, or says there's nothing live
import json as _json  # noqa: E402

for j in app.JOBS.jobs.values():
    j["proc"].code = 0                                   # nothing running
notes.clear()
app.clip_that(60)
check("shortcut with nothing live says so", any("Nothing to clip" in n for n in notes))

st_dir = app.paths.local_paths(base_dir=app.BASE).state_dir
j = fake_start("https://kick.com/alpha", channel="Alpha", live_key="kick:alpha:b2")
j["channel"] = "Alpha"
(st_dir / "kk_alpha.json").write_text(_json.dumps({"clips": {}, "live_mode": True}), encoding="utf-8")
notes.clear()
app.clip_that(30)
reqs = list(st_dir.glob("kk_alpha.clipnow.*.json"))
check("shortcut drops a clip request for the live job", len(reqs) == 1
      and _json.loads(reqs[0].read_text(encoding="utf-8"))["seconds"] == 30)
check("...and tells the user which stream", any("Clipping Alpha" in n for n in notes))
# "Widen" a clip: live recording / original video / recording gone
client = app.app.test_client()
rdir = app.current_paths(db.DEFAULT_USER_ID).review_dir
rdir.mkdir(parents=True, exist_ok=True)


def meta(name, **m):
    (rdir / f"{name}.json").write_text(_json.dumps(m), encoding="utf-8")


H = {"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}
meta("live_clip", video_id="kk_alpha", source_type="kick", source_url="https://kick.com/alpha", start=500.0,
     end=530.0, created=__import__("time").time())
for f in st_dir.glob("kk_alpha.clipnow.*.json"):
    f.unlink()                                          # only the widen request below
r = client.post("/api/review/live_clip/widen", json={"before": 8, "after": 8}, headers=H)
reqs = sorted(st_dir.glob("kk_alpha.clipnow.*.json"))
got = _json.loads(reqs[-1].read_text(encoding="utf-8")) if reqs else {}
check("widen a live clip -> range request to the running job", r.status_code == 200 and r.get_json()["how"] == "live"
      and got.get("start") == 492.0 and got.get("end") == 538.0)

started_src = []
real_start = app.JOBS.start
app.JOBS.start = lambda src, *a, **k: started_src.append((src, k.get("clip_start"), k.get("clip_end"))) or {}
meta("vod_clip", video_id="abc", source_type="twitch", source_url="https://www.twitch.tv/videos/1", start=100.0,
     end=130.0)
r = client.post("/api/review/vod_clip/widen", json={"before": 8, "after": 8}, headers=H)
check("widen a past-broadcast clip -> re-cut from the original", r.status_code == 200 and started_src
      == [("https://www.twitch.tv/videos/1", 92.0, 138.0)])
meta("gone_clip", video_id="kk_bravo", source_type="kick", source_url="https://kick.com/bravo", start=10.0, end=40.0)
r = client.post("/api/review/gone_clip/widen", json={}, headers=H)
check("a finished live clip can't be widened (recording gone)", r.status_code == 409 and "gone" in r.get_json()["error"])
meta("long_clip", video_id="abc", source_type="twitch", source_url="https://www.twitch.tv/videos/1", start=0.0,
     end=175.0)
r = client.post("/api/review/long_clip/widen", json={"before": 8, "after": 8}, headers=H)
check("clips can't grow past 3 minutes", r.status_code == 409)
app.JOBS.start = real_start
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
