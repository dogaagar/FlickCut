"""
tests/test_clipcopy.py - content titles (clipcopy.py): the checks that keep a small model's answers honest, and the
title / hook / label patterns. Offline: the model itself is never started.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_clipcopy_")

import clipcopy as cc  # noqa: E402
import llm  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


check("tests run without the model", not llm.available())
check("no model -> None (old titles stay)", cc.for_clip("this is a long enough sentence to read", name="Kai") is None)

# Whisper's spelling made readable
check("y 'all and stutters tidied", cc._tidy_quote("This is this is a genuine moment for y 'all.")
      == "This is a genuine moment for y'all", cc._tidy_quote("This is this is a genuine moment for y 'all."))

# what the streamer does: "<verb>s ...", no he/she, no first person, no passive noun phrase
check("event: subject and pronouns removed", cc._clean_event("Kai thanks his chat for the love", "Kai")
      == "thanks the chat for the love", cc._clean_event("Kai thanks his chat for the love", "Kai"))
check("event: passive noun phrase rejected", cc._clean_event("shoes are shown", "Kai") == "")
check("event: first person rejected", cc._clean_event("says I love chat", "Kai") == "")
check("event: not starting with a verb rejected", cc._clean_event("the shoe is shown", "Kai") == "")

# grounding: words must occur in the clip
check("grounded: word forms match", cc._grounded("launching", "we are launching it today"))
check("not grounded: invented word", not cc._grounded("new car", "go to balloon.com and sign up"))

# topics are only ever words that were really there
tp = cc._topic_choices("Go to balloon .com now. balloon.com is live. Sign up on balloon.com, sign up today.".replace(
    " .com", ".com"), "HUGE ANNOUNCEMENT", "Kai")
check("topic choices: web address first, stream title words left out", tp[:1] == ["balloon.com"]
      and "huge" not in tp, tp)

# titles / hook / label from an understanding
u = {"event": "tells viewers to sign up on balloon.com", "best_line": "It's coming quick", "label": "balloon.com drop",
     "mood": "hyped", "topic": "balloon.com"}
ts = cc.titles(u, "Kai")
check("titles: event first, then the quote", ts == ["Kai tells viewers to sign up on balloon.com 🔥",
                                                   'Kai: "It\'s coming quick" 🔥'], ts)
check("titles: already used ones skipped", cc.titles(u, "Kai", used={ts[0]}) == ts[1:])
check("hook: short quote", cc.hook(u) == '"It\'s coming quick"', cc.hook(u))
check("label: label + mood emoji", cc.label(u) == "balloon.com drop 🔥", cc.label(u))
silent = {"event": "", "best_line": "", "label": "shoe reveal", "mood": "shocked"}
check("silent clip: label title", cc.titles(silent, "Kai") == ["Kai's shoe reveal moment 😳"], cc.titles(silent, "Kai"))
check("nothing understood: no titles", cc.titles({"mood": "hyped"}, "Kai") == [])

# the model's own title: kept only when it is about the clip; emoji and hashtags stripped, then put first
corp = "Kai pulls four black ice in a row oh my god yes"
check("own title: hashtags and emoji stripped", cc._clean_title("Kai Pulls 4 Black Ice In A Row 🧊 #fyp", corp, "Kai")
      == "Kai Pulls 4 Black Ice In A Row", cc._clean_title("Kai Pulls 4 Black Ice In A Row 🧊 #fyp", corp, "Kai"))
check("own title: invented story dropped", cc._clean_title("Kai wins the lottery jackpot tonight", corp, "Kai") == "")
check("own title: first person dropped", cc._clean_title("I pull black ice in a row", corp, "Kai") == "")
st = "BLACK ICE GRIND DAY 3 | !discord"
check("own title: copy of the stream title dropped",
      cc._clean_title("Black Ice Grind Day 3", corp + " " + st, "Kai", stream_title=st) == "")
check("own title: different from the stream title kept",
      cc._clean_title("Kai Pulls 4 Black Ice In A Row", corp + " " + st, "Kai", stream_title=st) != "")
ts2 = cc.titles({"title": "Kai Pulls 4 Black Ice In A Row", "event": "pulls black ice", "mood": "hyped"}, "Kai")
check("own title comes first", ts2[0] == "Kai Pulls 4 Black Ice In A Row 🔥", ts2)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
