"""Titles, on-screen hooks and ranking-list labels that fit what a clip is actually about.

Split on purpose: the small local model (llm.py) only *understands* the clip and answers in fixed fields (topic, what
happens, mood, the best line, scores). Code then builds the copy from those fields with fixed patterns, and checks the
model's words against the clip first (a quote must really be in the transcript, a topic must use words that occur in
the clip), so a small model can't put invented facts or broken English in a title. Everything fails soft: None means
"keep the old titles".
"""
from __future__ import annotations

import logging

import re

import llm

log = logging.getLogger("flickcut.clipcopy")

MOODS = {"funny": "😂", "shocked": "😳", "scared": "😱", "angry": "😤", "hyped": "🔥", "emotional": "🥹",
         "wholesome": "❤️", "awkward": "💀", "chill": "😌", "sad": "😢", "competitive": "🏆"}

def _schema(n_lines: int, topics: list[str]) -> dict:
    # choices instead of free text where possible: a small model picks well, but invents when it has to write
    return {
        "type": "object",
        "properties": {
            "event": {"type": "string"},
            "mood": {"type": "string", "enum": list(MOODS)},
            "best_line": {"type": "integer", "minimum": 0, "maximum": n_lines},
            "topic": {"type": "string", "enum": topics + [""]},
            "label": {"type": "string"},
            "title": {"type": "string"},
            "standalone": {"type": "integer", "minimum": 0, "maximum": 10},
            "interest": {"type": "integer", "minimum": 0, "maximum": 10},
        },
        "required": ["event", "mood", "best_line", "topic", "label", "title", "standalone", "interest"],
    }


_SYSTEM = """You look at one short clip cut from a livestream and describe it as data. Be literal: use only what is
in the input, never guess. The speech is speech-to-text, split into numbered lines, and may contain small errors.

Fields:
- event: what the streamer does in the clip. Start with a verb in present tense ending in -s, no subject, no
  pronouns, 3 to 8 words, only using things that are said or shown. "" if unclear.
- mood: the main feeling of the clip.
- best_line: the number of the line a viewer would quote, the punchline or the key statement. 0 if none.
- topic: pick the word from the topic list that the clip is mainly about, or "" if none fits.
- label: 2 to 4 words naming the moment for a numbered top-5 list, using words from the clip.
- title: a short-video title, at most 60 characters: the streamer's name, the concrete thing that happens, and the
  twist if there is one. Plain words a viewer would type, true to the clip, no hashtags. "" if nothing happens.
- standalone: 0-10, how well someone who never saw the stream understands the clip on its own.
- interest: 0-10, how likely a stranger scrolling short videos stops and watches to the end. High: a complete
  setup, turn and payoff; a surprise; a strong reaction; another well-known person; a real feeling. Low: plain
  gameplay or talk where nothing changes, or a clip that only makes sense with the stream's context."""


def _lines(text: str) -> list[str]:
    """The transcript as short sentences (long run-ons split at commas), at most 30."""
    out = []
    for s in re.split(r"(?<=[.?!])\s+", text):
        s = s.strip()
        while len(s.split()) > 22 and "," in s:
            head, s = s.split(",", 1)
            out.append(head.strip())
            s = s.strip()
        while len(s.split()) > 22:                    # captions without punctuation: cut into readable pieces
            w = s.split()
            out.append(" ".join(w[:12]))
            s = " ".join(w[12:])
        if s:
            out.append(s)
    return [s for s in out if len(s.split()) >= 2][:30]


def _topic_choices(text: str, stream_title: str, name: str | None) -> list[str]:
    """Words the clip could be about: repeated words, names said mid-sentence, web addresses, the stream title's
    words. The model only picks from these, so a topic is always something that was really there."""
    from collections import Counter
    skip = {w.lower() for w in (name or "").split()} | {"y'all", "yall", "gonna", "thing", "things", "people",
                                                         "something", "anything", "everything", "know", "think",
                                                         "want", "said", "says", "right", "well", "time"}
    def contraction(w: str) -> bool:                  # it's, don't, I'm, we'll: never a topic
        return bool(re.search(r"'(m|ll|re|ve|d|t)$", w, re.I)) or w.lower() in _SHORT_FORMS

    cnt: Counter = Counter()
    for w in _content(text):
        if len(w) >= 4 and w not in skip and not contraction(w):
            cnt[w] += 1
    picks = [w for w, c in cnt.most_common(12) if c >= 2]
    for m in re.finditer(r"(?<=[a-z,] )([A-Z][\w']{2,})", text):
        w = m.group(1)
        if (w.lower() in skip or w.lower() in _STOP or contraction(w) or (w.isupper() and len(w) > 4)
                or w.lower() in {p.lower() for p in picks}):
            continue                                  # shouting, repeats in other case, small words
        picks.append(w)
    for m in re.finditer(r"\b[\w-]+\.(?:com|gg|tv|net|org|io)\b", text, re.I):
        if m.group(0).lower() not in picks:
            picks.insert(0, m.group(0).lower())
    return picks[:12]                                 # (the stream title is the same for every clip: not a topic)

_STOP = set("""a an the and or but of to in on at for with from by is are was were be been it its this that these those
i you he she we they me him her us them my your his our their what which who whom whose not no yes so just very really
about into over out up down off then than too also only even still now here there when where why how all any some more
most other such own same can will would should could do does did done have has had get got go going gonna wanna yeah
okay ok oh like um uh chat guys bro""".split())
_SHORT_FORMS = {"it's", "that's", "what's", "he's", "she's", "there's", "here's", "let's", "who's", "where's", "how's",
                "huh", "damn", "gotta", "ain't"}


def _words(s: str) -> list[str]:
    return re.findall(r"[\w.']+", (s or "").lower())


def _content(s: str) -> list[str]:
    return [w.strip(".'") for w in _words(s) if w.strip(".'") and w.strip(".'") not in _STOP
            and (len(w) >= 3 or w.isdigit())]


def _grounded(phrase: str, corpus: str, share: float = 1.0) -> bool:
    """At least `share` of the phrase's content words occur in the clip (first 5 letters match, so
    "launch"/"launching" agree)."""
    words = _content(phrase)
    if not words:
        return False
    have = {w[:5] for w in _content(corpus)}
    return sum(w[:5] in have for w in words) >= share * len(words) - 1e-9


def _norm(s: str) -> str:
    return " ".join(_words(s)).replace("'", "")


_PRONOUN = re.compile(r"\b(he|she|his|her|him|he's|she's|himself|herself)\b", re.I)


def _clean_event(ev: str, name: str | None) -> str:
    ev = re.sub(r"\s+", " ", ev or "").strip(" .!,;:")
    if name:
        ev = re.sub(rf"^{re.escape(name)}('s)?\s+", "", ev, flags=re.I)
    ev = re.sub(r"^(the streamer|streamer|he|she|they)\s+", "", ev, flags=re.I)
    ev = re.sub(r"\b(his|her|their)\b", "the", ev, flags=re.I)
    ev = re.sub(r"\b(himself|herself|themselves)\b", "", ev, flags=re.I)
    ev = re.sub(r"\s+", " ", ev).strip()
    if _PRONOUN.search(ev) or not (2 <= len(ev.split()) <= 9) or not re.match(r"^[a-z]", ev, re.I):
        return ""
    first = ev.split()[0].lower()
    second = (ev.split() + [""])[1].lower()
    if second in ("is", "are", "was", "were", "be", "being", "been", "get", "gets"):
        return ""                                     # "shoes are shown": a noun, not a verb
    if first in _STOP or not first.endswith("s") or re.search(r"\b(i|i'm|my|me|we|our|you|your)\b", ev, re.I):
        return ""                                     # not "<verb>s ...": "the shoe is shown", "i know how..."
    return ev[0].lower() + ev[1:]


def _clean_topic(t: str) -> str:
    t = re.sub(r"\s+", " ", t or "").strip(" .!,;:\"'")
    t = re.sub(r"^(the|a|an|his|her|their|its|this|that)\s+", "", t, flags=re.I)
    if _PRONOUN.search(t) or not (1 <= len(t.split()) <= 5) or len(t) > 40:
        return ""
    return t


def prompt(transcript: str, *, name: str | None = None, stream_title: str = "", kind: str = "",
           cues: list[str] | None = None, chat: list[str] | None = None, n_frames: int = 0) -> dict:
    """The exact model input for one clip: {"system", "user", "schema", "lines", "topics", "corpus", "words",
    "stream_title"}.
    Shared by understand() and the fine-tuning tools (tools/train_llm/), so training sees the app's format."""
    text = re.sub(r"\s+", " ", transcript or "").strip()
    chat = [re.sub(r"\s+", " ", c).strip()[:120] for c in (chat or []) if c and c.strip()][:30]
    words = len(text.split())
    parts = []
    if name:
        parts.append(f"Streamer: {name}")
    if stream_title:
        parts.append(f"Stream title: {stream_title}")
    if kind in ("laugh", "scream", "action"):
        parts.append(f"Detected in the audio: a {kind} moment.")
    for c in cues or []:
        parts.append(f"Detected: {c}")
    text = _tidy_quote(text.replace(" .com", ".com").replace(" dot com", ".com"))
    lines = _lines(text)
    topics = _topic_choices(text, stream_title, name)
    if lines:
        parts.append("Speech in the clip, line by line:\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(lines, 1)))
    else:
        parts.append("Speech in the clip: (nobody speaks)")
    parts.append("Topic list: " + (", ".join(topics) if topics else "(empty)"))
    if chat:
        parts.append("Chat messages during the clip:\n" + "\n".join(chat))
    if n_frames:
        parts.append(f"The {n_frames} images are frames from the start, middle and end of the clip.")
    return {"system": _SYSTEM, "user": "\n\n".join(parts), "schema": _schema(len(lines), topics), "lines": lines,
            "topics": topics, "corpus": " ".join([text, stream_title or "", name or "", " ".join(chat)]),
            "words": words, "stream_title": stream_title or ""}


def understand(transcript: str, *, name: str | None = None, stream_title: str = "", kind: str = "",
               cues: list[str] | None = None, chat: list[str] | None = None, frames: list[bytes] | None = None,
               temperature: float = 0.3) -> dict | None:
    """What the clip is about, as checked fields: {topic, event, mood, best_line, label, standalone, interest,
    model}. Fields that fail the checks come back empty. None when there is no model or nothing to go on."""
    frames = frames if frames and llm.has_vision() else None
    p = prompt(transcript, name=name, stream_title=stream_title, kind=kind, cues=cues, chat=chat,
               n_frames=len(frames or []))
    if not llm.available() or (p["words"] < 4 and not chat and not frames):
        return None
    raw = llm.chat_json(p["system"], p["user"], p["schema"], temperature=temperature, max_tokens=250, images=frames)
    if not raw:
        return None
    return {**check(raw, p, name=name, seen_frames=bool(frames)), "model": llm.model_path().stem}


def _plain_title(t: str) -> str:
    t = re.sub(r"#\w+", " ", t)
    t = re.sub(r"[^\w\s'’&:,.!?\"-]", " ", t)              # emoji and symbols
    return re.sub(r"\s+", " ", t).strip(" .,:;-\"")


def _clean_title(t: str, corpus: str, name: str | None, seen_frames: bool = False, stream_title: str = "") -> str:
    """The model's own title, kept only if it is short, about the clip (most of its words occur in the clip), not in
    first person, not a copy of the stream's title, and clean. Emoji and hashtags are stripped: the code adds the
    mood's emoji itself."""
    from difflib import SequenceMatcher
    t = _plain_title(t)
    if not (12 <= len(t) <= 70) or len(t.split()) < 3:
        return ""
    if stream_title and SequenceMatcher(None, t.lower(), _plain_title(stream_title).lower()).ratio() >= 0.7:
        log.info("Clip copy: title %r only repeats the stream title, dropped", t)
        return ""
    if re.search(r"\b(i|i'm|my|me|we|our|us)\b", t, re.I) or llm_slur(t):
        return ""
    if not seen_frames and not _grounded(t, corpus, 0.6):
        log.info("Clip copy: title %r is not in the clip, dropped", t)
        return ""
    return t


def _score(raw: dict, k: str) -> int:
    try:
        return max(0, min(10, int(raw.get(k) or 0)))
    except (TypeError, ValueError):
        return 0


def check(raw: dict, p: dict, *, name: str | None = None, seen_frames: bool = False) -> dict:
    """A raw model answer checked against the clip (p = prompt(...)): fields that fail the checks come back empty."""
    lines, topics, corpus, frames = p["lines"], p["topics"], p["corpus"], seen_frames
    topic = str(raw.get("topic") or "")
    topic = topic if topic in topics else ""
    event = _clean_event(str(raw.get("event") or ""), name)
    if event and not frames and not _grounded(" ".join(event.split()[1:]), corpus, 0.5):
        log.info("Clip copy: event %r is not in the clip, dropped", event)
        event = ""
    try:
        bi = int(raw.get("best_line") or 0)
    except (TypeError, ValueError):
        bi = 0
    line = _tidy_quote(lines[bi - 1]) if 1 <= bi <= len(lines) else ""
    if line and (not (3 <= len(line.split()) <= 10) or llm_slur(line)):
        line = ""                                     # a quote title needs a short, clean sentence
    label = _clean_topic(str(raw.get("label") or ""))
    if label and ((not frames and not _grounded(label, corpus))
                  or (name and name.lower() in label.lower())
                  or re.search(r"\b(i|i'm|my|me|we|you)\b", label, re.I)):
        label = ""
    mood = str(raw.get("mood") or "")
    return {"topic": topic, "event": event, "mood": mood if mood in MOODS else "",
            "best_line": line, "best_line_no": bi if line else 0, "label": label,
            "title": _clean_title(str(raw.get("title") or ""), corpus, name, seen_frames, p.get("stream_title", "")),
            "standalone": _score(raw, "standalone"), "interest": _score(raw, "interest")}


def _tidy_quote(s: str) -> str:
    """Whisper's spelling of speech, made readable: "y 'all" -> "y'all", "this is this is a" -> "this is a"."""
    s = re.sub(r"\s+", " ", s).strip(" \"'")
    s = re.sub(r"(\w) '(\w)", r"\1'\2", s)
    for _ in range(3):
        s = re.sub(r"\b((?:\w+'?\w* ){1,3})\1", r"\1", s + " ", flags=re.I).strip()
    return s.rstrip(".")


def llm_slur(s: str) -> bool:
    try:
        import captions
        return bool(captions.has_slur(s))
    except Exception:
        return False


# ------------------------------------------------------------------------------------------- copy from understanding

_HOOKS = {
    "funny": "wait for the end", "shocked": "nobody expected this", "scared": "watch closely",
    "angry": "this escalated fast", "hyped": "wait for it", "emotional": "this one hits different",
    "wholesome": "this is so wholesome", "awkward": "this got awkward", "chill": "listen to this",
    "sad": "this got real", "competitive": "it all comes down to this",
}


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _key(t: str) -> str:
    return re.sub(r"[^\w\s]", "", t.lower()).strip()


def titles(u: dict, name: str | None, *, used: set | None = None, n: int = 3) -> list[str]:
    """Up to n different titles built from the checked understanding, most specific first: what the streamer does,
    the quoted line, and (for clips nobody speaks in) the moment's label. Titles already used are skipped. Callers
    fill the remaining options with their usual ones."""
    who = name or "bro"
    emo = MOODS.get(u.get("mood"), "🔥")
    event, line, lab = u.get("event") or "", u.get("best_line") or "", u.get("label") or ""
    cand: list[str] = []
    own = u.get("title") or ""
    if own and (not name or name.lower() in own.lower() or own.lower().startswith("bro ")):
        cand.append(f"{_cap(own)} {emo}")
    if event:
        cand.append(f"{who} {event} {emo}")
    if line:
        cand.append(f'{name}: "{_cap(line)}" {emo}' if name else f'"{_cap(line)}" {emo}')
    if not cand and lab:
        cand.append(f"{name}'s {lab} moment {emo}" if name else f"the {lab} moment {emo}")
    out, seen = [], {_key(x) for x in (used or ())}
    for t in cand:
        t = re.sub(r"\s+", " ", t).strip()
        if len(t) > 80 or _key(t) in seen:
            continue
        seen.add(_key(t))
        out.append(t)
    return out[:n]


def hook(u: dict) -> str:
    line = u.get("best_line") or ""
    if line and len(line) <= 40:
        return f'"{_cap(line)}"'
    return _HOOKS.get(u.get("mood"), "")


def label(u: dict) -> str:
    emo = MOODS.get(u.get("mood"), "🔥")
    base = u.get("label") or u.get("topic") or ""
    if not base:
        return ""
    base = base if len(base) <= 22 else base[:22].rsplit(" ", 1)[0]
    return f"{base} {emo}"


def for_clip(transcript: str, *, name: str | None = None, used: set | None = None, **kw) -> dict | None:
    """{"titles", "hook", "label", "about"} for one clip, or None (keep the old titles)."""
    u = understand(transcript, name=name, **kw)
    if not u:
        return None
    ts = titles(u, name, used=used)
    if len(ts) < 2:
        # a second, looser look often finds what the first missed; empty fields are filled from it
        u2 = understand(transcript, name=name, **{**kw, "temperature": 0.7})
        if u2:
            for k in ("event", "best_line", "label", "topic", "mood"):
                if not u.get(k) and u2.get(k):
                    u[k] = u2[k]
            ts = ts + [t for t in titles(u2, name, used=set(used or ()) | set(ts)) if t not in ts]
            ts = ts[:3]
    if not ts:
        log.info("Clip copy: nothing usable in %s", u)
        return None
    return {"titles": ts, "hook": hook(u), "label": label(u), "about": u}
