"""
tests/test_studio_redo_subs.py - Live Studio "Redo subtitles" in another language must reach the preview video.

The Studio plays edit_dir/base.mp4 (the clip with its subtitles burned in, without zooms / sounds / text) while you
edit. "Redo subtitles" saves the new words at once; if the clip is then saved later (after closing the Studio, or
with a trim / zoom), base.mp4 must be made again with the new words, not keep the old ones.

Whisper is replaced by a fixed English transcript, so this runs offline in ~20 s.

    .venv/Scripts/python.exe -X utf8 tests/test_studio_redo_subs.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_redo_subs_")      # never touch the real Clips list

import app as flickcut_app  # noqa: E402
import bot  # noqa: E402
import captions  # noqa: E402
import render  # noqa: E402
from layout_types import LayoutPlan, Transcript, Word  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


# --- fakes: Whisper gives English words; every render records the subtitles it burned in -----------------------
EN = [("how", 0.4, 0.8), ("did", 0.8, 1.2), ("it", 1.2, 1.5), ("go", 1.5, 2.0)]
TR = [("bu", 0.4, 0.8), ("iş", 0.8, 1.2), ("bitti", 1.2, 2.0)]


def fake_transcribe(media, **kw):
    return Transcript(language="en", script="latin", words=[Word(s, e, t, 0.99) for t, s, e in EN])


captions.transcribe = fake_transcribe
renders: list[tuple[str, str]] = []          # (output file name, burned subtitle text)
_lock = threading.Lock()
_real_render = render.render_short


SLOW_BASE = [0.0]                            # seconds a preview (base.mp4) render is held back


def recording_render(src, plan, out, *, ass_path=None, **kw):
    text = Path(ass_path).read_text(encoding="utf-8", errors="replace") if ass_path else ""
    kw["preset"] = "ultrafast"
    if Path(out).name.startswith("base.") and SLOW_BASE[0]:
        time.sleep(SLOW_BASE[0])
    res = _real_render(src, plan, out, ass_path=ass_path, **kw)
    with _lock:
        renders.append((Path(out).name, text))
    return res


render.render_short = recording_render


def base_renders():
    with _lock:
        return [t for n, t in renders if n.startswith("base.")]


def wait_for_base(n: int, timeout: float = 60.0) -> list[str]:
    t0 = time.time()
    while time.time() - t0 < timeout:
        got = base_renders()
        if len(got) >= n:
            return got
        time.sleep(0.2)
    return base_renders()


def has_words(ass: str, words) -> bool:
    low = ass.lower()
    return all(w in low for w in words)


# --- a clip with raw footage, a plan and Turkish subtitles, like one the bot made -------------------------------
client = flickcut_app.app.test_client()
ff = render._find_tool("ffmpeg")


def make_clip(name: str) -> Path:
    rdir = flickcut_app.current_paths().review_dir
    rdir.mkdir(parents=True, exist_ok=True)
    edit_dir = rdir / f"{name}_edit"
    edit_dir.mkdir(parents=True, exist_ok=True)
    raw = edit_dir / "raw.mp4"
    subprocess.run([ff, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=#223344:s=1280x720:d=3:r=30",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3", "-shortest", "-c:v", "libx264",
                    "-preset", "ultrafast", "-c:a", "aac", str(raw)], check=True)
    plan = LayoutPlan(mode="gameplay", src_w=1280, src_h=720)
    _real_render(raw, plan, rdir / f"{name}.mp4", duration=3.0, preset="ultrafast")
    (edit_dir / "plan.json").write_text(json.dumps(bot.plan_to_dict(plan)), encoding="utf-8")
    (edit_dir / "transcript.json").write_text(json.dumps({
        "language": "tr", "script": "latin", "profile": {},
        "words": [{"start": s, "end": e, "text": t, "prob": 0.95} for t, s, e in TR]}), encoding="utf-8")
    (edit_dir / "edits.json").write_text(json.dumps({"zooms": [], "sfx": [], "caption_style": "classic",
                                                     "layout": "auto"}), encoding="utf-8")
    (rdir / f"{name}.json").write_text(json.dumps({
        "body": {"snippet": {"title": "Redo test #Shorts", "description": "test"}},
        "layout": "gameplay", "caption_style": "classic", "language": "tr", "created": 1700000000.0}), encoding="utf-8")
    return edit_dir


ZOOM = [{"t": 0.9, "zoom": 1.3, "in_s": 0.15, "hold_s": 0.5, "out_s": 0.2, "fx": 0.5, "fy": 0.5, "target": "canvas"}]

# 1. Redo in English, close the Studio without saving, open it again, trim + zoom, save
edit_dir = make_clip("_redo_later")
check("Studio opens with the Turkish words", [w["text"] for w in client.get("/api/review/_redo_later/edit")
                                             .get_json()["words"]] == [t for t, _, _ in TR])
r = client.post("/api/review/_redo_later/transcribe", json={"language": "en"})
check("redo subtitles gives the English words", r.status_code == 200 and r.get_json()["language"] == "en", r.get_json())
info = client.get("/api/review/_redo_later/edit").get_json()          # Studio opened again, nothing edited
check("reopened Studio shows the English words", [w["text"] for w in info["words"]] == [t for t, _, _ in EN])
renders.clear()
r = client.post("/api/review/_redo_later/render", json={"trim_start": 0.3, "trim_end": 2.6, "zooms": ZOOM,
                                                        "captions_enabled": True, "layout": "auto"})
check("save works", r.status_code == 200, r.get_json())
saved = [t for n, t in renders if n.startswith("_redo_later")]
check("the saved clip has the English subtitles", saved and has_words(saved[0], ("how", "did", "go"))
      and "bitti" not in saved[0].lower())
got = wait_for_base(1)
check("the preview video is made again with the English subtitles",
      bool(got) and has_words(got[-1], ("how", "did", "go")) and "bitti" not in got[-1].lower(),
      [g[-300:] for g in got])

# ...and the next save, with nothing changed, does not make it again for no reason
renders.clear()
r = client.post("/api/review/_redo_later/render", json={"trim_start": 0.3, "trim_end": 2.6, "zooms": ZOOM,
                                                        "captions_enabled": True, "layout": "auto"})
time.sleep(3)
check("a second save with nothing changed does not remake the preview", r.status_code == 200 and not base_renders(),
      len(base_renders()))

# 2. Redo in English and save right away (what the Studio sends: the words + burn_extra_captions), with a trim
edit_dir = make_clip("_redo_now")
client.get("/api/review/_redo_now/edit")
words = client.post("/api/review/_redo_now/transcribe", json={"language": "en"}).get_json()["words"]
renders.clear()
r = client.post("/api/review/_redo_now/render", json={"trim_start": 0.3, "trim_end": 2.6, "zooms": ZOOM, "words": words,
                                                      "burn_extra_captions": True, "captions_enabled": True})
got = wait_for_base(1)
check("redo + save right away: preview has the English subtitles",
      r.status_code == 200 and bool(got) and has_words(got[-1], ("how", "did", "go")), [g[-300:] for g in got])

# 3. Redo, then save the whole clip with no trim or effects: the preview is the saved clip itself
edit_dir = make_clip("_redo_plain")
client.get("/api/review/_redo_plain/edit")
client.post("/api/review/_redo_plain/transcribe", json={"language": "en"})
client.get("/api/review/_redo_plain/edit")
renders.clear()
r = client.post("/api/review/_redo_plain/render", json={"captions_enabled": True, "clean_audio": False})
rdir = flickcut_app.current_paths().review_dir
check("plain save: preview equals the saved clip",
      r.status_code == 200 and (edit_dir / "base.mp4").read_bytes() == (rdir / "_redo_plain.mp4").read_bytes())

# 3b. Companion check: saving with default clean_audio=True succeeds and keeps base.mp4 pre-finish with English subs
edit_dir = make_clip("_redo_clean")
client.get("/api/review/_redo_clean/edit")
old_base = (edit_dir / "base.mp4").read_bytes()
client.post("/api/review/_redo_clean/transcribe", json={"language": "en"})
renders.clear()
r = client.post("/api/review/_redo_clean/render", json={"captions_enabled": True})
saved = [t for n, t in renders if n.startswith("_redo_clean")]
edits = json.loads((edit_dir / "edits.json").read_text(encoding="utf-8"))
base_bytes = (edit_dir / "base.mp4").read_bytes()
saved_bytes = (rdir / "_redo_clean.mp4").read_bytes()
check("default clean_audio=True: succeeds and keeps base.mp4 pre-finish with English subs",
      r.status_code == 200 and edits.get("clean_audio") is True and edits.get("finished") is True
      and saved and has_words(saved[0], ("how", "did", "go")) and "bitti" not in saved[0].lower()
      and base_bytes != old_base and base_bytes != saved_bytes,
      (r.status_code, edits.get("clean_audio"), edits.get("finished"), base_bytes == old_base, base_bytes == saved_bytes))

# 4. Studio asks for the preview right after saving, while the new one is still being made: it gets the new one
edit_dir = make_clip("_redo_wait")
client.get("/api/review/_redo_wait/edit")
old_base = (edit_dir / "base.mp4").read_bytes()
words = client.post("/api/review/_redo_wait/transcribe", json={"language": "en"}).get_json()["words"]
SLOW_BASE[0] = 3.0
renders.clear()
r = client.post("/api/review/_redo_wait/render", json={"trim_start": 0.3, "trim_end": 2.6, "zooms": ZOOM, "words": words,
                                                       "burn_extra_captions": True, "captions_enabled": True})
check("save answers before the preview is made again", r.status_code == 200 and not base_renders())
v = client.get("/api/review/_redo_wait/base_video")
body = v.get_data()
v.close()
SLOW_BASE[0] = 0.0
check("the preview it gets is the new one, not the old subtitles",
      v.status_code == 200 and len(base_renders()) == 1 and body != old_base
      and body == (edit_dir / "base.mp4").read_bytes(), (v.status_code, len(base_renders()), body == old_base))
check("nothing is left waiting", not flickcut_app.BASE_BUSY)
t0 = time.time()
v = client.get("/api/review/_redo_wait/base_video")
v.get_data()
v.close()
check("later requests don't wait", time.time() - t0 < 1.0, round(time.time() - t0, 2))

print("ALL PASS" if ok else "SOME CHECKS FAILED")
sys.exit(0 if ok else 1)
