"""
tests/test_caption_tools.py - remembered subtitle fixes, sentence-aware clip edges and cutting parts out (offline).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_captools_")

import bot  # noqa: E402
import captions as C  # noqa: E402
import render  # noqa: E402
from layout_types import Word  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


def words(*items):
    return [Word(start=a, end=b, text=t, prob=0.9) for a, b, t in items]


fixes = C.parse_word_fixes("west call => Westcol; art => ART\nbroken line\nkai => Kai Cenat")
check("parses fixes and skips broken lines", len(fixes) == 3, fixes)
out = C.apply_word_fixes(words((0, .4, " West"), (.4, .8, "call,"), (1, 1.3, "party"), (1.4, 1.8, "kai!")), fixes)
check("phrase becomes one word with its punctuation", out[0].text == "Westcol," and out[0].end == .8, out[0])
check("whole words only", out[1].text == "party", out[1])
check("a fix can be two words", [w.text for w in out[2:]] == ["Kai", "Cenat!"], out[2:])
check("no fixes = unchanged", C.apply_word_fixes(out, "") == out)

w = words((0.1, 0.5, "and"), (0.5, 1.0, "then."), (1.1, 1.5, "Watch"), (1.5, 2, "this"), (9, 10, "NO"), (10, 11, "WAY!"),
          (18, 18.6, "That"), (18.6, 19, "was"), (19, 19.6, "crazy."), (19.7, 20, "So"), (20, 20.4, "anyway"))
t0, t1 = bot._snap_window_to_words(w, 20.5, peak_rel=10)
check("starts at the next sentence", t0 == 0.98, t0)
check("ends after the last full sentence", t1 == 19.85, t1)
t0, t1 = bot._snap_window_to_words(words((0.1, 1, "talking"), (1.1, 12, "without"), (12.1, 19.9, "pause")), 20, peak_rel=2)
check("no clean break: clip left alone", (t0, t1) == (0.0, 20), (t0, t1))
t0, t1 = bot._snap_window_to_words(w, 20.5, peak_rel=2)
check("never trims away the peak", t0 <= 2 - 0.5 and t1 > 4, (t0, t1))

check("cuts merge and sort", render.clean_cuts([{"t": 5, "dur": 1}, {"t": 2, "dur": 1}, {"t": 5.5, "dur": 1}], 10) == [(2.0, 3.0), (5.0, 6.5)])
check("a cut can't remove the whole clip", render.clean_cuts([{"t": 0, "dur": 10}], 10) == [])
check("time mapping", render.time_after_cuts(7, [(2, 3), (5, 6)]) == 5 and render.time_after_cuts(2.5, [(2, 3)]) == 2)

with tempfile.TemporaryDirectory(prefix="af_cut_") as td:
    src, dst = Path(td) / "a.mp4", Path(td) / "b.mp4"
    subprocess.run([render._find_tool("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=270x480:r=30:d=8",
                    "-f", "lavfi", "-i", "sine=f=440:d=8", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(src)], check=True)
    render.apply_cuts(src, dst, [{"t": 2, "dur": 1.5}, {"t": 5, "dur": 1}], encoder="libx264")
    pr = render.probe(dst)
    got = float(pr.get("v_duration") or pr["duration"])
    check("real video gets shorter by the cut parts", abs(got - 5.5) < 0.12, got)
    check("sound is kept", bool(pr.get("has_audio")))

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
