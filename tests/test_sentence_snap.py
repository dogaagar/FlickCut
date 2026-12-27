"""
tests/test_sentence_snap.py - auto clips are downloaded with extra footage (bot.SENTENCE_PAD_PRE/POST) and
bot._snap_to_sentences widens the chosen window to whole sentences. Fast, no audio needed.

    .venv/Scripts/python.exe -X utf8 tests/test_sentence_snap.py
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402,F401

import bot  # noqa: E402

FAILS = 0


def check(ok: bool, msg: str) -> None:
    global FAILS
    print(("  ok    " if ok else "  FAIL  ") + msg)
    FAILS += 0 if ok else 1


def words(*spec):
    return [types.SimpleNamespace(start=s, end=e, text=t) for s, e, t in spec]


def sentence(t0: float, n: int, last: str = "end.", step: float = 0.4):
    """n words, one every `step` s from t0, the last one ending the sentence."""
    out = [(t0 + i * step, t0 + i * step + step - 0.05, "word") for i in range(n - 1)]
    out.append((t0 + (n - 1) * step, t0 + (n - 1) * step + step - 0.05, last))
    return out


def main() -> int:
    # 8 s extra before + 30 s window + 5 s extra after = 43 s of footage; window is 8..38
    core, raw = (8.0, 38.0), 43.0

    # 1) a sentence started at 4.0 s (after a full stop at 3.0) and is still running at 8.0 -> start at ~3.9
    w = words(*sentence(1.0, 5), *sentence(4.0, 20), *sentence(12.5, 60, step=0.4))
    t0, t1 = bot._snap_to_sentences(w, raw, core, peak_rel=20.0)
    check(3.7 <= t0 <= 4.0, f"starts where the running sentence starts (got {t0})")

    # 2) the window ends mid-sentence; that sentence ends at ~40.6 s -> let it finish
    w = words(*sentence(8.2, 20), *sentence(17.0, 60))           # 17.0 + 60*0.4 = 41.0
    t0, t1 = bot._snap_to_sentences(w, raw, core, peak_rel=20.0)
    check(40.5 <= t1 <= 41.4, f"ends when the sentence ends (got {t1})")

    # 3) window starts at a clean break (sentence starts at 8.3 after silence) -> nothing widened, nothing cut
    w = words(*sentence(8.3, 30), *sentence(21.0, 40))
    t0, t1 = bot._snap_to_sentences(w, raw, core, peak_rel=20.0)
    check(abs(t0 - 8.0) < 0.5, f"clean start stays put (got {t0})")

    # 4) widening never makes the clip longer than max_len
    w = words(*sentence(4.0, 20), *sentence(12.0, 73))            # runs past 38 to ~41.2
    t0, t1 = bot._snap_to_sentences(w, raw, core, peak_rel=20.0, max_len=31.0)
    check(t1 - t0 <= 31.0 + 1e-6, f"respects max length (got {t1 - t0:.2f} s)")

    # 5) the sentence began before the extra footage -> no clean start; old behaviour (never before the window)
    w = words(*sentence(0.0, 40), *sentence(16.5, 50))           # 0.0..16.0 one long sentence
    t0, t1 = bot._snap_to_sentences(w, raw, core, peak_rel=20.0)
    check(t0 >= 8.0 - 0.01, f"no clean start in the extra footage -> doesn't go earlier (got {t0})")

    # 6) no words at all -> exactly the chosen window
    check(bot._snap_to_sentences([], raw, core, peak_rel=20.0) == core, "no speech -> the chosen window")

    # 7) old callers (no extra footage) unchanged
    w = words(*sentence(2.0, 20), *sentence(11.0, 20))
    check(bot._snap_window_to_words(w, 20.5, peak_rel=10) == bot._snap_window_to_words(w, 20.5, peak_rel=10,
                                                                                    keep_start=False, keep_end=False),
          "plain _snap_window_to_words unchanged")

    print(f"\n{7 - FAILS} checks ok, {FAILS} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
