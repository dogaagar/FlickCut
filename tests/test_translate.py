"""English captions (2026-12-05): words in another language become English captions over the same time spans;
English stays as it is, and without the AI model the captions stay in the spoken language."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home(prefix="fc_tr_")
import bot  # noqa: E402
import llm  # noqa: E402
import translate  # noqa: E402
from layout_types import Word  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


ws = [Word(0.0, 0.3, "hola"), Word(0.35, 0.7, "amigo."), Word(2.0, 2.4, "corre"), Word(2.45, 2.9, "corre")]
s = translate.sentences(ws)
check("sentences split at punctuation and pauses", [len(x) for x in s] == [2, 2])
sp = translate.spread("run run run", 2.0, 2.9)
check("English words cover the sentence's time", sp[0].start == 2.0 and abs(sp[-1].end - 2.9) < 0.01
      and all(a.end <= b.start + 1e-6 for a, b in zip(sp, sp[1:])))
check("English is left alone", translate.to_english(ws, "en") is None)

calls = []
llm.available = lambda: True
llm.chat_json = lambda system, user, schema, **k: (calls.append(user), {"lines": ["hello friend.", "run run"]})[1]
out = translate.to_english(ws, "es")
check("translated words", out is not None and " ".join(w.text for w in out) == "hello friend. run run")
check("second sentence keeps its time", out is not None and out[2].start == 2.0)

llm.chat_json = lambda *a, **k: None
check("model gives no answer -> stays in the spoken language", translate.to_english(ws, "es") is None)
llm.available = lambda: False
check("no model -> stays in the spoken language", translate.to_english(ws, "es") is None)
check("setting exists, off by default", bot.USER_SETTINGS.get("CAPTIONS_ENGLISH") is bool
      and bot.CAPTIONS_ENGLISH is False)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
