"""
tests/test_render_bugs.py - regression tests for the Stage C render fixes (hits NaN, speed-ramp timeout fallback,
apply_finish with unknown duration, NaN text/SFX staging, font fallback keeping work/fonts).
Uses tiny synthetic clips, so it runs offline in under a minute.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

home = _isolate.temp_home("af_rbugs_")

import render  # noqa: E402
import render_effects  # noqa: E402
from layout_types import LayoutPlan  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


work = Path(home) / "rbugs_work"
work.mkdir(parents=True, exist_ok=True)
ff = render._find_tool("ffmpeg")
clip = work / "clip.mp4"
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                "testsrc2=size=216x384:rate=30:duration=4", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(clip)], check=True)


def leftovers(folder):
    return [p.name for p in Path(folder).iterdir() if ".part" in p.name]


# (a) hits on an exact 30 fps frame boundary: t=1.2 + 0.6 s = 1.8 s is frame 54 -> used to give pow(-eps, 1.6) = NaN
hf = render._hits_filter(216, 384, render.clean_hits([{"t": 1.2, "kind": "shake"}, {"t": 2.0, "kind": "impact"}], 4))
check("hit envelopes clamp the pow base at 0", "pow(max(0,1-(t-1.200)/0.600),1.6)" in hf and "pow(max(0,1-(t-2.000)/0.400),2.4)" in hf, hf[:200])
hits_out = work / "hits.mp4"
try:
    render.apply_hits(clip, hits_out, [{"t": 1.2, "kind": "shake"}, {"t": 2.0, "kind": "impact"},
                                       {"t": 0.6, "kind": "shakeflash", "dur": 0.6}], encoder="cpu", preset="ultrafast")
    check("shake on a frame boundary renders", hits_out.exists() and hits_out.stat().st_size > 1000
          and abs(float(render.probe(hits_out)["v_duration"]) - 4.0) < 0.2)
except Exception as e:  # noqa: BLE001
    check("shake on a frame boundary renders", False, repr(e))

# (b) speed ramp: a timeout on the first (GPU) encoder falls back to x264 and leaves no .part files
real_run, real_chain = render._run, render._resolve_encoder_chain
calls: list[str] = []


def fake_run(cmd, **kw):
    if "-/filter_complex" not in cmd:                     # ffprobe etc. run for real
        return real_run(cmd, **kw)
    enc = "nvenc" if "h264_nvenc" in cmd else "x264"
    calls.append(enc)
    if len(calls) == 1:
        Path(cmd[-1]).write_bytes(b"x" * 5000)            # a half-written output from the timed-out encode
        raise subprocess.TimeoutExpired(cmd, 1)
    return real_run(cmd, **kw)


render._run = fake_run
render._resolve_encoder_chain = lambda enc: ["nvenc", "x264"]
spd_out = work / "spd.mp4"
spd_info: dict = {}
try:
    render_effects.apply_speed_segments(clip, spd_out, [{"t": 1.0, "dur": 1.5, "rate": 0.5}], info=spd_info, preset="ultrafast")
    check("speed ramp: timeout on nvenc falls back to x264", spd_out.exists() and spd_info.get("speed_encoder") == "x264"
          and len(calls) == 2, (calls, spd_info))
except Exception as e:  # noqa: BLE001
    check("speed ramp: timeout on nvenc falls back to x264", False, repr(e))
finally:
    render._run, render._resolve_encoder_chain = real_run, real_chain
check("speed ramp leaves no .part files", not leftovers(work), leftovers(work))

# (c) apply_finish when probe() knows no duration: copies cleanly instead of feeding 0.000 to ffmpeg
real_probe = render.probe
render.probe = lambda p: {"w": 216, "h": 384, "duration": None, "v_duration": None, "fps": 30.0, "has_audio": True}
fin_out = work / "fin0.mp4"
try:
    render_effects.apply_finish(clip, fin_out, adjust={"brightness": 0.3}, fade_out=1.0, encoder="cpu")
    check("apply_finish with unknown duration copies the clip", fin_out.read_bytes() == clip.read_bytes())
except Exception as e:  # noqa: BLE001
    check("apply_finish with unknown duration copies the clip", False, repr(e))
finally:
    render.probe = real_probe

# (d) NaN in text overlays and SFX
tw = work / "tw"
tw.mkdir(exist_ok=True)
check("text overlay with NaN time is dropped", render._stage_text({"text": "hi", "t": float("nan")}, 0, tw, 4.0) is None)
check("text overlay with NaN duration is dropped", render._stage_text({"text": "hi", "t": 1, "dur": float("inf")}, 0, tw, 4.0) is None)
spec = render._stage_text({"text": "hi", "t": 1, "dur": 2, "x": float("nan"), "y": float("nan"), "size": float("nan")}, 1, tw, 4.0)
check("NaN x/y/size fall back to defaults", spec is not None and spec["xc"] == render.W // 2 and math.isfinite(spec["yc"]), spec)
spec = render._stage_text({"text": "hi", "t": 1, "dur": 2,
                           "path": [[1.0, 0.2, 0.3], [1.5, float("nan"), 0.4], [2.0, 0.6, float("inf")], [2.5, 0.7, 0.5],
                                    [3.0, 0.8, 0.5]]}, 2, tw, 4.0)
check("NaN path points are filtered out", spec is not None and spec["path"] and all(
    math.isfinite(v) for q in spec["path"] for v in q), spec and spec.get("path"))

import sfx as sfx_mod  # noqa: E402

fake_sfx_dir = work / "sfx_lib"
fake_sfx_dir.mkdir(exist_ok=True)
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=880:duration=0.3",
                str(fake_sfx_dir / "ding.wav")], check=True)
real_sfx_dir = sfx_mod.SFX_DIR
sfx_mod.SFX_DIR = fake_sfx_dir
sfx_files = sorted(p for p in fake_sfx_dir.rglob("*") if p.is_file())
if sfx_files:
    sw = work / "sw"
    sw.mkdir(exist_ok=True)
    winfo: dict = {}
    staged = render._stage_sfx([{"path": str(sfx_files[0]), "t": float("nan")},
                                {"path": str(sfx_files[0]), "t": 1.0, "gain_db": float("nan")},
                                {"path": str(sfx_files[0]), "t": 1.0, "gain_db": -3.0},
                                "garbage"], sw, None, winfo)
    check("SFX with NaN time/gain are skipped, valid one kept", len(staged) == 1 and staged[0][1:] == (1.0, -3.0), staged)
else:
    print("SKIP sfx staging (no bundled sfx files)")
check("SFX staging survives bad items", render._stage_sfx([{"id": object(), "t": "x"}], work, None, {}) == [])
sfx_mod.SFX_DIR = real_sfx_dir

# (e) font fallback keeps work/fonts for the remaining attempts (uses a separate fonts_fb dir)
ass = work / "caps.ass"
ass.write_text("""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Microsoft JhengHei,80,&H00FFFFFF,&H000000FF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,8,4,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:03.00,Cap,,0,0,0,,{\\an5\\pos(540,1000)}HELLO WORLD
""", encoding="utf-8")
real_check = render._check_fonts
render._check_fonts = lambda stderr, expected: ["forced font problem"]
os.environ["FLICKCUT_KEEP_RENDER_TMP"] = "1"
finfo: dict = {}
try:
    plan = LayoutPlan("gameplay", 216, 384, content_focus_x=108, confidence=0.5)
    render.render_short(clip, plan, work / "fb.mp4", ass_path=ass, start=0.0, duration=2.0, info=finfo,
                        preset="ultrafast", encoder="x264", font_retries=0)
    wd = Path(finfo["workdir"])
    fonts_n = len(list((wd / "fonts").iterdir())) if (wd / "fonts").is_dir() else -1
    fb_n = len(list((wd / "fonts_fb").iterdir())) if (wd / "fonts_fb").is_dir() else -1
    check("font fallback was used", finfo.get("font_fallback") == render.SAFE_CAPTION_FONT, finfo.get("font_fallback"))
    check("fallback leaves work/fonts staged and uses an empty fonts_fb", fonts_n > 0 and fb_n == 0, (fonts_n, fb_n))
    check("fallback attempt reads fontsdir=fonts_fb", "fontsdir=fonts_fb" in finfo.get("graph", ""), finfo.get("graph", "")[-300:])
except Exception as e:  # noqa: BLE001
    check("font fallback render", False, repr(e))
finally:
    render._check_fonts = real_check
    os.environ.pop("FLICKCUT_KEEP_RENDER_TMP", None)
    if finfo.get("workdir"):
        import shutil
        shutil.rmtree(finfo["workdir"], ignore_errors=True)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
