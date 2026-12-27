"""
taste.py - FlickCut learns which moments a user actually wants, from what they do with their clips.

Signals (recorded by app.py when the user acts on a clip in the review list):
    keep     downloading, uploading, editing/re-rendering or widening a clip
    discard  deleting a clip they never kept (deleting after a download is just tidying up and is ignored)

From those it learns, per streamer (falling back to all streamers while a streamer has few choices yet):
    * which kinds of moments get kept (laugh / scream / action / loud / chat / audio)
    * whether talking moments or quiet gameplay moments get kept
and gives every candidate moment a factor around 1.0 (0.6 .. 1.5). hype.find_moments uses it to re-order a wider
pool of candidates - the stream's own score still decides how many clips there are. Live clipping only uses it to
skip moments of a kind the user keeps throwing away (never strong ones).

Stored as taste.json next to the user's job state (one file per user). Small, private, local.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import paths

FILE_NAME = "taste.json"
KINDS = ("laugh", "scream", "action", "loud", "chat", "audio")
KEEP_WEIGHT = {"download": 1.0, "upload": 1.0, "edit": 0.7, "widen": 0.5}
MAX_CLIPS = 600                 # remembered choices per user (oldest dropped)
MIN_CHOICES = 5                 # below this nothing is learned (factor 1.0 everywhere)
CHANNEL_HALF = 8                # a streamer's own choices count half at 8, mostly beyond ~25
FACTOR_RANGE = (0.6, 1.5)
LIVE_SKIP_BELOW = 0.8

_lock = threading.Lock()


def _file(state_dir) -> Path:
    return Path(state_dir) / FILE_NAME


def _load(state_dir) -> dict:
    d = paths.read_json(_file(state_dir), {})
    return d if isinstance(d, dict) else {}


def _save(state_dir, d: dict) -> None:
    paths.write_json(_file(state_dir), d, indent=None)


def _channel_key(name) -> str:
    return str(name or "").strip().casefold()


def record(state_dir, clip_name: str, meta: dict, action: str) -> None:
    """Remember what the user did with one clip. action: download/upload/edit/widen (keep) or reject (discard).
    Manual clips (time ranges the user picked) teach nothing about moment finding and are ignored."""
    if not state_dir or not clip_name or not isinstance(meta, dict):
        return
    if meta.get("source") in ("manual", "local") or meta.get("kind") in ("manual", None, ""):
        return
    with _lock:
        d = _load(state_dir)
        clips = d.setdefault("clips", {})
        prev = clips.get(clip_name) or {}
        if action == "reject":
            if prev.get("label", 0) > 0:
                return                      # kept first, deleted later = tidying up, not a "no"
            label = -1.0
        elif action in KEEP_WEIGHT:
            label = max(float(prev.get("label", 0) or 0), KEEP_WEIGHT[action])
        else:
            return
        f = meta.get("features") or {}
        clips[clip_name] = {
            "channel": _channel_key(meta.get("channel")),
            "kind": str(meta.get("kind") or ""),
            "speech": float(f.get("speech", -1) if f.get("speech") is not None else -1),
            "label": label, "at": round(time.time()),
        }
        if len(clips) > MAX_CLIPS:
            for k, _ in sorted(clips.items(), key=lambda kv: kv[1].get("at", 0))[: len(clips) - MAX_CLIPS]:
                clips.pop(k, None)
        _save(state_dir, d)


def reset(state_dir) -> None:
    with _lock:
        try:
            _file(state_dir).unlink()
        except OSError:
            pass


@dataclass
class _Stats:
    n: float = 0.0
    keep: float = 0.0
    kind_n: dict = field(default_factory=dict)
    kind_keep: dict = field(default_factory=dict)
    speech_keep: list = field(default_factory=list)
    speech_drop: list = field(default_factory=list)


def _stats(entries) -> _Stats:
    s = _Stats()
    for e in entries:
        lab = float(e.get("label", 0) or 0)
        if lab == 0:
            continue
        w = abs(lab)
        kept = w if lab > 0 else 0.0
        k = e.get("kind") or "audio"
        s.n += w
        s.keep += kept
        s.kind_n[k] = s.kind_n.get(k, 0.0) + w
        s.kind_keep[k] = s.kind_keep.get(k, 0.0) + kept
        sp = float(e.get("speech", -1))
        if sp >= 0:
            (s.speech_keep if lab > 0 else s.speech_drop).append(sp)
    return s


def _kind_mult(s: _Stats) -> dict[str, float]:
    base = (s.keep + 1.0) / (s.n + 2.0)
    out = {}
    for k in KINDS:
        n_k = s.kind_n.get(k, 0.0)
        rate = (s.kind_keep.get(k, 0.0) + base * 2.0) / (n_k + 2.0)       # shrunk toward the user's overall rate
        conf = n_k / (n_k + 4.0)
        out[k] = 1.0 + 1.6 * (rate - base) * conf
    return out


def _speech_pref(s: _Stats) -> float:
    """> 0: talking moments get kept more; < 0: quiet gameplay moments do. -0.5 .. 0.5."""
    if len(s.speech_keep) < 2 or len(s.speech_drop) < 2:
        return 0.0
    diff = sum(s.speech_keep) / len(s.speech_keep) - sum(s.speech_drop) / len(s.speech_drop)
    return max(-0.5, min(0.5, diff))


class Taste:
    """What one user likes for one streamer. factor(reasons) -> 0.6..1.5 (1.0 = no opinion)."""

    def __init__(self, kind_mult: dict[str, float], speech_pref: float, choices: int, channel_choices: int):
        self.kind_mult = kind_mult
        self.speech_pref = speech_pref
        self.choices = choices
        self.channel_choices = channel_choices

    @property
    def active(self) -> bool:
        return self.choices >= MIN_CHOICES and (any(abs(v - 1.0) > 0.03 for v in self.kind_mult.values())
                                                 or abs(self.speech_pref) > 0.05)

    def factor(self, reasons: dict | None) -> float:
        r = reasons or {}
        f = self.kind_mult.get(str(r.get("kind") or "audio"), 1.0)
        sp = r.get("speech")
        if sp is not None and self.speech_pref:
            f *= 1.0 + 0.8 * self.speech_pref * (float(sp) - 0.5)
        return max(FACTOR_RANGE[0], min(FACTOR_RANGE[1], f))

    def describe(self) -> str:
        names = {"laugh": "laughs", "scream": "scares/screams", "action": "action", "loud": "loud moments",
                 "chat": "chat explosions", "audio": "other moments"}
        more = [names[k] for k, v in sorted(self.kind_mult.items(), key=lambda kv: -kv[1]) if v >= 1.08]
        fewer = [names[k] for k, v in sorted(self.kind_mult.items(), key=lambda kv: kv[1]) if v <= 0.92]
        bits = []
        if more:
            bits.append("more " + ", ".join(more[:2]))
        if fewer:
            bits.append("fewer " + ", ".join(fewer[:2]))
        if self.speech_pref >= 0.1:
            bits.append("more talking moments")
        elif self.speech_pref <= -0.1:
            bits.append("more gameplay moments")
        return "; ".join(bits) or "no clear preference yet"


def for_channel(state_dir, channel) -> Taste | None:
    """The learned taste for a streamer, or None when there is not enough to go on yet."""
    if not state_dir:
        return None
    entries = list((_load(state_dir).get("clips") or {}).values())
    if len(entries) < MIN_CHOICES:
        return None
    key = _channel_key(channel)
    mine = [e for e in entries if key and e.get("channel") == key]
    g, c = _stats(entries), _stats(mine)
    gm, cm = _kind_mult(g), _kind_mult(c)
    w = c.n / (c.n + CHANNEL_HALF)
    kind_mult = {k: w * cm[k] + (1 - w) * gm[k] for k in KINDS}
    speech = w * _speech_pref(c) + (1 - w) * _speech_pref(g)
    t = Taste(kind_mult, speech, int(round(g.n)), int(round(c.n)))
    return t if t.active else None


def summary(state_dir) -> dict:
    """For the app: how many choices were learned from, and what the overall taste looks like."""
    entries = list((_load(state_dir).get("clips") or {}).values()) if state_dir else []
    kept = sum(1 for e in entries if float(e.get("label", 0) or 0) > 0)
    t = for_channel(state_dir, None) if entries else None
    return {"choices": len(entries), "kept": kept, "discarded": len(entries) - kept,
            "learning": len(entries) >= MIN_CHOICES, "min_choices": MIN_CHOICES,
            "taste": t.describe() if t else ""}
