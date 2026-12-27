"""
tests/test_studio_finish.py - Studio finishing pass (render.apply_finish: colour, clip volume, music, fades) and the
app's music library / settings sanitizer. Renders a tiny synthetic clip, so it runs offline in a few seconds.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

home = _isolate.temp_home("af_finish_")

import render  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


work = Path(home) / "finish_work"
work.mkdir(parents=True, exist_ok=True)
ff = render._find_tool("ffmpeg")
clip, song = work / "clip.mp4", work / "song.mp3"
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=216x384:rate=30:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=2",
                str(song)], check=True)


def mean_luma(path, at):
    r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
                        "-vf", "scale=16:16,format=gray", "-f", "rawvideo", "-"], capture_output=True)
    return sum(r.stdout) / max(1, len(r.stdout))


check("nothing chosen = no re-encode", render.finish_is_noop({"filter": "none"}, 1.0, None, 0, 0))
out = work / "same.mp4"
render.apply_finish(clip, out)
check("...and the clip is just copied", out.read_bytes() == clip.read_bytes())

info: dict = {}
fin = work / "fin.mp4"
render.apply_finish(clip, fin, adjust={"brightness": 0.3, "filter": "warm"}, volume=0.5,
                    music={"path": str(song), "volume": 0.4, "duck": True}, fade_in=0.5, fade_out=0.8,
                    info=info, encoder="cpu", preset="ultrafast")
p, p0 = render.probe(fin), render.probe(clip)
check("finished clip keeps size, sound and length", p["w"] == p0["w"] and p["h"] == p0["h"] and p["has_audio"]
      and abs(float(p["v_duration"]) - float(p0["v_duration"])) < 0.15, (p, p0))
check("a 2 s song loops under a 4 s clip", info.get("music") == "song.mp3" and info.get("finish"), info)
check("fade in starts from black", mean_luma(fin, 0.0) < 12, mean_luma(fin, 0.0))
check("the middle is brighter than the original", mean_luma(fin, 2.0) > mean_luma(clip, 2.0) + 5,
      (mean_luma(fin, 2.0), mean_luma(clip, 2.0)))
bw = work / "bw.mp4"
render.apply_finish(clip, bw, adjust={"filter": "bw"}, encoder="cpu", preset="ultrafast")
r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-ss", "2", "-i", str(bw), "-frames:v", "1",
                    "-vf", "scale=8:8,format=rgb24", "-f", "rawvideo", "-"], capture_output=True).stdout
check("black & white has no colour", max(max(r[i:i + 3]) - min(r[i:i + 3]) for i in range(0, len(r), 3)) <= 6)
render.apply_finish(clip, clip, fade_out=1.0, encoder="cpu", preset="ultrafast")
check("finishing in place works", render.probe(clip)["has_audio"])

import app  # noqa: E402

f = app._sanitize_finish({"adjust": {"brightness": 9, "contrast": "x", "filter": "hack;rm"}, "volume": -3,
                          "music": {"id": "../../etc/pass wd", "volume": 9, "offset": -5}, "fade_in": 99}, {})
check("finish settings are clamped and cleaned", f["adjust"] == {"brightness": 1.0, "contrast": 0.0, "saturation": 0.0,
                                                                  "filter": "none"} and f["volume"] == 0.0
      and f["music"] == {"id": "etcpasswd", "volume": 1.5, "offset": 0.0, "duck": True} and f["fade_in"] == 3.0, f)
check("earlier settings are kept when not sent", app._sanitize_finish({}, {"volume": 1.4, "fade_out": 0.8})["volume"] == 1.4)
check("an unknown song id resolves to nothing", app.music_path("../app") is None and app.music_path("") is None)

check("subtitle size: slider numbers and old names", app._cap_size_px(130) == 130 and app._cap_size_px("big") == 116
      and app._cap_size_px(999) == 160 and app._cap_size_px(None) == 100)
check("subtitle height: slider numbers and old names", app._cap_offset_px(-250) == -250 and app._cap_offset_px("lower") == 190
      and app._cap_offset_px("x") == 0)
z = app._sanitize_zooms([{"t": 1, "zoom": 1.5, "ease": "snap"}, {"t": 2, "zoom": 1.5, "ease": "evil"}], 10)
check("zoom motion is kept, unknown motion becomes smooth", [c["ease"] for c in z] == ["snap", "smooth"], z)
for ease in ("smooth", "snap", "linear"):
    f = render._zoom_filter("a", "b", 1080, 1920, [{"t": 1, "zoom": 1.5, "in_s": 0.5, "ease": ease}], targets={"canvas"})
    check(f"zoom filter builds with '{ease}' motion", f and ("cos(PI*(t-1.000)/0.500)" in f) == (ease == "smooth"), f[:200])
check("text presets are cleaned", app._clean_text_presets([{"text": "  hi   there ", "style": "x"}, {"text": ""}, 5])
      == [{"text": "hi there", "style": "impact", "pos": "top"}])

tx = app._sanitize_texts([{"t": 1, "text": "hi", "x": 2, "y": 0.3, "size": 9, "color": "#ff00aa", "anim": "pop"},
                          {"t": 2, "text": "old", "pos": "bottom", "color": "red", "anim": "spin"}], 10)
check("text: free position, size, colour, pop are kept and clamped",
      tx[0]["x"] == 1.0 and tx[0]["y"] == 0.3 and tx[0]["size"] == 2.6 and tx[0]["color"] == "#FF00AA"
      and tx[0]["anim"] == "pop", tx[0])
check("text: old position-only items stay as they were", tx[1] == {"t": 2.0, "dur": 2.2, "text": "old", "pos": "bottom",
                                                                   "style": "impact"}, tx[1])
tclip = work / "texts.mp4"
render.apply_canvas_edits(clip, tclip, text_overlays=[
    {"t": 1, "dur": 2, "text": "BIG", "x": 0.3, "y": 0.25, "size": 2.0, "color": "#22D3EE", "anim": "pop"},
    {"t": 1, "dur": 2, "text": "fade", "anim": "fade"}, {"t": 1, "dur": 2, "text": "plain", "pos": "bottom"}],
    encoder="cpu")
check("texts with position / size / animation render", render.probe(tclip)["has_audio"]
      and abs(float(render.probe(tclip)["v_duration"]) - 4.0) < 0.2)
big = render.render_text_callout_png("SIZE", work / "a.png", scale=2.0)
small = render.render_text_callout_png("SIZE", work / "b.png", scale=0.6)
check("bigger size = bigger text image", big[1] > small[1] * 2, (big, small))

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
