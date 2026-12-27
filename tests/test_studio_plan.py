"""
tests/test_studio_plan.py - Live Studio plan (docs/STUDIO_PLAN.md, 2026-12-05): caption layouts + key words,
Bounce zooms with motion blur, handheld / impact shake, word-by-word text, texts that follow the face, clean voice +
steady loudness, song beats, more speed segments. Renders tiny synthetic clips, so it runs offline in seconds.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

home = _isolate.temp_home("af_studio_plan_")

import beats  # noqa: E402
import captions  # noqa: E402
import facecam  # noqa: E402
import render  # noqa: E402
from layout_types import Transcript, Word  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


work = Path(home) / "plan_work"
work.mkdir(parents=True, exist_ok=True)
ff = render._find_tool("ffmpeg")
clip = work / "clip.mp4"
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=270x480:rate=30:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)


def frame(path, at, size="54x96"):
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
                        "-vf", f"scale={size},format=gray", "-f", "rawvideo", "-"], capture_output=True)
    return np.frombuffer(r.stdout, np.uint8).astype(np.float32)


# ---------- 1. captions: words at a time + key words ----------
ws = [Word(i * 0.4, i * 0.4 + 0.35, t) for i, t in enumerate("that was the most insane clutch I have ever seen in 100 games".split())]
tr = Transcript(language="en", words=ws, script="latin")
ch = {lay: captions.make_chunks(tr, style={"layout": lay}) for lay in captions.CAPTION_LAYOUTS}
check("1 word layout shows one word at a time", all(len(c.words) == 1 for c in ch["word"]) and len(ch["word"]) == len(ws),
      [c.text for c in ch["word"]])
check("full line layout makes fewer, longer lines than 2-3 words",
      len(ch["line"]) < len(ch["short"]) and max(len(c.words) for c in ch["line"]) >= 4,
      ([c.text for c in ch["line"]], [c.text for c in ch["short"]]))
check("unknown layout = the normal 2-3 words", [c.text for c in captions.make_chunks(tr, style={"layout": "x"})]
      == [c.text for c in ch["short"]])
check("key word: the big word, never a small one", captions.keyword_index(["THE", "MOST", "INSANE"]) == 2
      and captions.keyword_index(["I", "HAVE"]) == -1 and captions.keyword_index(["IN", "100", "GAMES"]) == 1)
check("no key words for Chinese / Japanese", captions.keyword_index(["我", "的"], "zh") == -1)
from layout_types import Geometry  # noqa: E402
geo = render.layout_geometry(__import__("layout_types").LayoutPlan(mode="fullcam", src_w=1080, src_h=1920))
a_kw = captions.build_ass(tr, work / "kw.ass", geo, style={"keywords": True}).read_text(encoding="utf-8-sig")
a_no = captions.build_ass(tr, work / "no.ass", geo, style={}).read_text(encoding="utf-8-sig")
check("key words get a bigger pop in the subtitles", "\\fscy118" in a_kw and "\\fscy118" not in a_no)
a_line = captions.build_ass(tr, work / "line.ass", geo, style={"layout": "line"}).read_text(encoding="utf-8-sig")
fs = lambda a: int(re.search(r"Style: Caption,[^,]+,(\d+),", a).group(1))
check("full line uses a smaller font (scaled once, not twice)", 0.70 * fs(a_no) <= fs(a_line) <= 0.78 * fs(a_no),
      (fs(a_line), fs(a_no)))

# ---------- 2. zooms: Bounce ease + motion blur ----------
zf = render._zoom_filter("a", "b", 270, 480, [{"t": 0.5, "zoom": 1.4, "in_s": 0.25, "hold_s": 1, "out_s": 0.5, "ease": "bounce"}],
                         targets={"canvas"})
check("Bounce zoom overshoots (back-out curve) and gets motion blur", "2.70158" in zf and "tmix=frames=3" in zf, zf[-160:])
zs = render._zoom_filter("a", "b", 270, 480, [{"t": 0.5, "zoom": 1.2, "in_s": 0.8, "hold_s": 1, "out_s": 0.8, "ease": "smooth"}],
                         targets={"canvas"})
check("a slow smooth zoom has no blur", "tmix" not in zs)
zb = render._zoom_filter("a", "b", 270, 480, [{"t": 0.5, "zoom": 1.4, "in_s": 0.2, "hold_s": 1, "out_s": 0.5, "ease": "snap",
                                               "blur": False}], targets={"canvas"})
check("motion blur can be switched off per zoom", "tmix" not in zb)

# ---------- 3. canvas edits with the new zoom + word-by-word text that follows a path ----------
out = work / "canvas.mp4"
info: dict = {}
render.apply_canvas_edits(clip, out, zooms=[{"t": 0.4, "zoom": 1.5, "in_s": 0.25, "hold_s": 1.0, "out_s": 0.3,
                                             "ease": "bounce", "fx": 0.5, "fy": 0.5, "target": "canvas"}],
                          text_overlays=[{"text": "ONE TWO THREE", "t": 0.2, "dur": 3.0, "anim": "words", "style": "yellow",
                                          "x": 0.3, "y": 0.3, "path": [[0.2, 0.3, 0.3], [3.2, 0.7, 0.7]]}],
                          encoder="cpu", info=info)
p = render.probe(out)
check("Bounce zoom + moving word-by-word text render", out.exists() and p["has_audio"] and abs(float(p["v_duration"]) - 4) < 0.2,
      (p, info.get("warnings")))
spec = render._stage_text({"text": "ONE TWO THREE", "t": 0.2, "dur": 2.0, "anim": "words",
                           "path": [[0.2, 0.3, 0.3], [2.2, 0.7, 0.7]]}, 0, work, 4.0)
n_frames = len(list(work.glob("txt_0_*.png")))
check("word-by-word text = 5 frames per word", spec and spec["anim"] == "words" and n_frames == 15, (spec, n_frames))
flt = render._text_overlay_filter(1, 0, "v", spec, 1080, 1920)
check("a text with a path moves (x and y change over time)", "clip(t-" in flt and "overlay=x='clip(" in flt, flt[:200])

# ---------- 4. hits: handheld + impact ----------
hf = render._hits_filter(270, 480, render.clean_hits([{"t": 0.2, "kind": "handheld", "dur": 3}, {"t": 2.0, "kind": "impact"}], 4))
check("handheld wiggle mixes two frequencies, impact has a hard fall-off", "1.1*t" in hf and "1.7*t" in hf and ",2.4)" in hf, hf[:300])
hits_out = work / "hits.mp4"
render.apply_hits(clip, hits_out, [{"t": 0.2, "kind": "handheld", "dur": 3}, {"t": 2.0, "kind": "impact"}], encoder="cpu")
d_hit = np.abs(frame(hits_out, 2.1) - frame(clip, 2.1)).mean()
check("impact moves the picture", hits_out.exists() and d_hit > 2.0, d_hit)
check("new hit kinds have default lengths", render.HIT_KINDS["handheld"] == 3.0 and render.HIT_KINDS["impact"] == 0.4)

# ---------- 5. clean voice + steady loudness ----------
check("clean voice alone is not a no-op", not render.finish_is_noop(None, 1.0, None, 0, 0, True)
      and render.finish_is_noop(None, 1.0, None, 0, 0, False))
quiet = work / "quiet.mp4"
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip), "-c:v", "copy", "-af", "volume=0.08",
                "-c:a", "aac", str(quiet)], check=True)
cleaned = work / "clean.mp4"
cinfo: dict = {}
render.apply_finish(quiet, cleaned, clean_audio=True, info=cinfo, encoder="cpu")


def lufs(path):
    r = subprocess.run([ff, "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    return float(m[-1]) if m else None


l0, l1 = lufs(quiet), lufs(cleaned)
check("steady loudness brings a quiet clip to about -14 LUFS", l1 is not None and -16.5 <= l1 <= -11.5 and l1 > l0 + 6,
      (l0, l1))
check("only the sound changed: the picture is copied, not re-encoded",
      cinfo.get("clean_audio") and np.abs(frame(cleaned, 1.5) - frame(quiet, 1.5)).mean() < 0.01)

# ---------- 6. beats ----------
sr, dur, bpm = 44100, 20, 120
t = np.arange(int(sr * dur)) / sr
y = 0.05 * np.sin(2 * np.pi * 110 * t)
for k in range(int((dur - 0.5) / (60 / bpm))):
    a, n = int((0.25 + k * 60 / bpm) * sr), int(0.05 * sr)
    y[a:a + n] += 0.8 * np.exp(-np.arange(n) / (0.01 * sr)) * np.sin(2 * np.pi * 60 * np.arange(n) / sr)
raw = work / "beat.f32"
song = work / "beat.wav"
y.astype(np.float32).tofile(raw)
subprocess.run([ff, "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", str(raw), str(song)], check=True)
b = beats.analyze(song)
bt = np.array(b["beats"])
err = np.abs(bt - (0.25 + np.arange(len(bt)) * 0.5)).max() if len(bt) else 9
check("a 120 BPM song: tempo and every beat found (within 30 ms)", abs(b["bpm"] - 120) < 1.5 and len(bt) >= 35 and err < 0.03,
      (b["bpm"], len(bt), err))
check("a song that can't be read gives no beats (no crash)", beats.analyze(work / "nope.mp3")["beats"] == [])

# ---------- 7. face path (no face in a test pattern -> empty, no crash) ----------
check("no face in the picture = empty face path", facecam.face_path(clip) == [])

# ---------- 8. app: settings flow ----------
import app  # noqa: E402

tx = app._sanitize_texts([{"text": "HI", "t": 1, "dur": 2, "anim": "words", "follow": True, "x": 0.5, "y": 0.2},
                          {"text": "X", "t": 2, "dur": 1, "anim": "hack"}], 10)
check("texts keep word-by-word and follow-the-face", tx[0].get("anim") == "words" and tx[0].get("follow") is True
      and "anim" not in tx[1] and "follow" not in tx[1], tx)
ed = Path(home) / "fake_edit"
ed.mkdir(parents=True, exist_ok=True)
(ed / "base.mp4").write_bytes(clip.read_bytes())
st = (ed / "base.mp4").stat()
(ed / "face_path.json").write_text(json.dumps({"key": f"{st.st_size}:{int(st.st_mtime)}",
                                               "points": [[0, 0.5, 0.4, 0.1], [1, 0.5, 0.4, 0.1], [2, 0.6, 0.5, 0.1],
                                                          [3, 0.7, 0.6, 0.1], [4, 0.7, 0.6, 0.1]]}))
ft = app._attach_face_paths(tx, ed)
pth = ft[0].get("path") or []
check("a following text keeps its distance to the face", len(pth) >= 3 and pth[0][1:] == [0.5, 0.2]
      and abs(pth[-1][1] - 0.7) < 1e-6 and abs(pth[-1][2] - 0.4) < 1e-6 and "path" not in ft[1], pth)
sh = app._shift_texts_for_trim(ft, 0.5, 4.0)
check("trimming moves the face path with the text", sh[0]["t"] == 0.5 and abs(sh[0]["path"][0][0] - 0.5) < 1e-6, sh[0])
spd = app._sanitize_speeds([{"t": i * 1.0, "dur": 0.8, "rate": 1.5} for i in range(10)], 20)
check("up to 8 speed changes (room for ramps)", len(spd) == 8, len(spd))
check("caption layout is cleaned", app._cap_layout("WORD") == "word" and app._cap_layout("evil") == "short"
      and app._cap_layout(None) == "short")
check("clean voice is on unless switched off", app._sanitize_finish({}, {})["clean_audio"] is True
      and app._sanitize_finish({"clean_audio": False}, {})["clean_audio"] is False
      and app._sanitize_finish({}, {"clean_audio": False})["clean_audio"] is False)
zz = app._sanitize_zooms([{"t": 1, "zoom": 1.3, "ease": "bounce", "blur": False}, {"t": 2, "ease": "evil"}], 10)
check("zoom ease Bounce allowed, unknown -> smooth, blur switch kept", zz[0]["ease"] == "bounce" and zz[0].get("blur") is False
      and zz[1]["ease"] == "smooth" and "blur" not in zz[1], zz)

client = app.app.test_client()
mdir = app.music_dir()
mdir.mkdir(parents=True, exist_ok=True)
(mdir / "beat_song.wav").write_bytes(song.read_bytes())
r = client.get("/api/music/beat_song/beats")
j = r.get_json() or {}
check("beats API answers and caches", r.status_code == 200 and abs(j.get("bpm", 0) - 120) < 1.5
      and (mdir / "beat_song.beats.json").exists(), (r.status_code, j.get("bpm")))
check("beats cache is not listed as a song", all(not i["file"].endswith(".json") for i in app.list_music()))
check("beats of an unknown song = 404", client.get("/api/music/nope/beats").status_code == 404)
check("face path of an unknown clip = 404", client.get("/api/review/nope_short/face_path").status_code == 404)

print("\nALL PASS" if ok else "\nSOME CHECKS FAILED")
sys.exit(0 if ok else 1)
