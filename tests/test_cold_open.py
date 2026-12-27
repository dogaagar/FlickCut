"""Start with the peak (2026-12-05): the teaser at the start of a clip begins and ends on word boundaries, not in the
middle of a word, and stays about 1.2-2.4 s long."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home(prefix="fc_cold_")
import bot  # noqa: E402
import render  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


def inside(t, ws):
    return any(a + 0.03 < t < b - 0.03 for a, b in ws)


# no speech: the plain window
check("no words -> plain 0.9 s before, 0.7 s after", render.cold_open_window([], 10.0, 30.0) == (0.9, 0.7))

# words that the plain cut points fall into
ws = [(8.6, 9.4), (9.45, 10.2), (10.3, 11.0), (11.05, 11.6)]
b, a = render.cold_open_window(ws, 10.0, 30.0)
s, e = 10.0 - b, 10.0 + a
check("start is not inside a word", not inside(s, ws))
check("end is not inside a word", not inside(e, ws))
check("teaser length 1.2-2.4 s", 1.2 <= b + a <= 2.4)
check("starts before the peak, ends after it", b >= 0.45 and a >= 0.35)

# one long word over the whole range: keep the plain window (no boundary nearby), never longer than 2.4 s
b, a = render.cold_open_window([(7.0, 13.0)], 10.0, 30.0)
check("long word -> plain window", (b, a) == (0.9, 0.7))

# end of the clip limits the teaser
b, a = render.cold_open_window([], 10.0, 10.5)
check("never runs past the clip end", 10.0 + a <= 10.5)

check("on by default for new users", bot.COLD_OPEN is True)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
