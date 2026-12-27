"""
tests/test_job_history.py - the Jobs page after a restart (app.Jobs.restore_recent) and the still frame on
uploaded-video jobs (/api/jobs/<vid>/frame), offline.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_jobhist_")

import app  # noqa: E402
import db  # noqa: E402
import paths  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


db.init_db()
uid = db.DEFAULT_USER_ID
logs = paths.local_paths(base_dir=app.BASE).ensure_dirs().logs_dir
state_dir = paths.local_paths(base_dir=app.BASE).state_dir


def job(jid, vid, status, *, title="Stream", key=None, manual=False, age=60):
    cfg = {"_job": {"key": key or vid, "manual": manual, "clip_start": 10.0 if manual else None,
                    "clip_end": 40.0 if manual else None}}
    db.record_job(jid, video_id=vid, title=title, channel="Chan", status=status, config=cfg, user_id=uid)
    with db.transaction() as con:
        con.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (time.time() - age, jid))


job("j1", "vidA", "finished")
(logs / "bot_vidA.log").write_text("12:00:00 [INFO] flickcut: 🎬 Making a 30 s clip from 0:01:00 to 0:01:30\n",
                                   encoding="utf-8")
(state_dir / "vidA.json").write_text(json.dumps({"clips": {"60.0": {"status": "review"}, "200.0": {"status": "review"},
                                                           "400.0": {"status": "skipped"}}}), encoding="utf-8")
job("j2", "vidB", "interrupted")
job("j3", "vidC", "stopped")
job("j4", "vidD", "finished", key="vidD_c10_40", manual=True, title="✂️ Stream (0:00:10–0:00:40)")
job("j5", "vidE", "finished", age=3 * 86400)                # older than a day: not shown
job("j6", "vidF", "running")                                # still marked running: never restored as ended

n = app.JOBS.restore_recent()
s = {j["video_id"]: j for j in app.JOBS.summary()}
check("jobs of the last day come back after a restart", n == 4 and set(s) == {"vidA", "vidB", "vidC", "vidD_c10_40"},
      (n, sorted(s)))
check("finished job says how many clips are ready", s.get("vidA", {}).get("activity", "").startswith("Done: 2 clips ready"),
      s.get("vidA", {}).get("activity"))
check("...and how many moments were left out", "1 moment left out" in s.get("vidA", {}).get("activity", ""))
check("job cut off by the restart says so", s.get("vidB", {}).get("activity", "").startswith("Cut off when Flickcut closed"),
      s.get("vidB", {}).get("activity"))
check("stopped job stays 'stopped'", s.get("vidC", {}).get("status") == "stopped", s.get("vidC", {}).get("status"))
check("time-range job keeps its range", s.get("vidD_c10_40", {}).get("manual") is True
      and s["vidD_c10_40"].get("clip_start") == 10.0)
check("nothing restored is running", all(j["status"] != "running" for j in s.values()))
check("restoring twice adds nothing", app.JOBS.restore_recent() == 0)

app.JOBS.remove("vidC", user_id=uid)
app.JOBS.jobs.clear()
app.JOBS.restore_recent()
check("a removed job stays removed after the next restart", "vidC" not in {j["video_id"] for j in app.JOBS.summary()})

c = app.app.test_client()
check("no frame -> 404", c.get("/api/jobs/vidA/frame").status_code == 404)
f = app._frame_path(uid, "loc_abc")
f.parent.mkdir(parents=True, exist_ok=True)
f.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
r = c.get("/api/jobs/loc_abc/frame")
check("frame of an uploaded video is served", r.status_code == 200 and r.mimetype == "image/jpeg", r.status_code)
check("odd ids can't leave the frames folder", app._frame_path(uid, "../../x").parent == f.parent)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
