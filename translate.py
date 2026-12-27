"""English captions for clips in other languages (2026-12-05).

Clipping campaigns usually want English subtitles, on-screen text and post captions. Whisper's large-v3-turbo model
was not trained to translate, so the words are first written in the language that was spoken (with their times),
then the offline language model (llm.py) translates them sentence by sentence, and each English sentence gets the
time span of the sentence it came from, spread over its words by length. The words keep showing while that part is
being said, only not word-for-word in sync (languages put words in a different order anyway).

    to_english(words, language) -> list[Word] | None     None = no translation (English already, or no model)
"""
from __future__ import annotations

import logging
import re

from layout_types import Word

log = logging.getLogger("flickcut.translate")

MAX_SENT_WORDS = 14          # a caption sentence is cut after this many words ...
MAX_SENT_S = 5.0             # ... or this many seconds
PAUSE_S = 0.6                # or at a pause this long
BATCH = 12                   # sentences per model request

_END = re.compile(r"[.!?…。！？]$")


def is_english(language: str | None) -> bool:
    return str(language or "").lower().startswith("en")


def sentences(words: list[Word]) -> list[list[Word]]:
    """Group words into short sentences: at end punctuation, a pause, or the size limits."""
    out: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        if cur and (w.start - cur[-1].end >= PAUSE_S or len(cur) >= MAX_SENT_WORDS
                    or w.end - cur[0].start > MAX_SENT_S):
            out.append(cur)
            cur = []
        cur.append(w)
        if _END.search(w.text.strip()):
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def spread(text: str, start: float, end: float) -> list[Word]:
    """English words over [start, end], each getting time by its length (+1 for the gap)."""
    toks = [t for t in text.split() if t.strip()]
    if not toks:
        return []
    end = max(end, start + 0.12 * len(toks))
    weights = [len(t) + 1 for t in toks]
    total = float(sum(weights))
    out, t = [], float(start)
    for tok, wgt in zip(toks, weights):
        d = (end - start) * wgt / total
        out.append(Word(start=round(t, 3), end=round(t + d, 3), text=tok, prob=1.0))
        t += d
    return out


_SYSTEM = ("You translate livestream speech into natural, casual English for short-video subtitles. "
           "Keep the meaning, slang and energy; keep names, game words and swear words as they are meant. "
           "Translate each numbered line on its own, give exactly one English line per input line, same order. "
           "Never add anything that wasn't said.")


def _translate_lines(lines: list[str], language: str, context: str = "") -> list[str] | None:
    import llm
    schema = {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "string"},
                                                         "minItems": len(lines), "maxItems": len(lines)}},
              "required": ["lines"]}
    user = (f"Spoken language: {language or 'unknown'}." + (f" Stream: {context[:120]}." if context else "")
            + "\nLines:\n" + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(lines)))
    d = llm.chat_json(_SYSTEM, user, schema, temperature=0.2, max_tokens=60 + 40 * len(lines))
    got = (d or {}).get("lines")
    if not isinstance(got, list) or len(got) != len(lines):
        return None
    return [re.sub(r"^\s*\d+[.)]\s*", "", str(x)).strip() for x in got]


def to_english(words: list[Word], language: str | None, *, context: str = "") -> list[Word] | None:
    """The words as English captions, or None when nothing should change (already English, no words, or the
    language model isn't there / didn't answer - then the captions stay in the spoken language)."""
    if is_english(language) or not words:
        return None
    try:
        import llm
        if not llm.available():
            log.warning("English captions need Flickcut's AI model, which isn't installed - captions stay in %s",
                        language)
            return None
    except Exception as e:
        log.warning("English captions skipped: %s", e)
        return None
    sents = sentences(words)
    texts = [" ".join(w.text.strip() for w in s) for s in sents]
    english: list[str] = []
    for i in range(0, len(texts), BATCH):
        part = texts[i:i + BATCH]
        tr = _translate_lines(part, language or "", context)
        if tr is None and len(part) > 1:                  # one line at a time when a batch comes back wrong
            tr = []
            for line in part:
                one = _translate_lines([line], language or "", context)
                tr.append(one[0] if one else "")
        if tr is None:
            tr = [""]
        english += tr
    out: list[Word] = []
    done = 0
    for s, en in zip(sents, english):
        if en:
            out += spread(en, s[0].start, s[-1].end)
            done += 1
    if not out or done < 0.6 * len(sents):
        log.warning("English captions: the AI model translated only %d of %d sentences - captions stay in %s",
                    done, len(sents), language)
        return None
    log.info("English captions: translated %d sentences from %s", done, language)
    return out
