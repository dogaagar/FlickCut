"""
screentext.py - reads the big words that games and stream overlays put on screen at a moment ("VICTORY",
"ELIMINATED", "YOU DIED", a donation or sub alert), as one more sign that something happened.

    hit = screentext.screen_events("preview.mp4", peak_t=7.0)
    -> {"ocr": 0..1, "words": ["victory"], "what": "win"} or None (no text models / unreadable video)

How: a few frames around the peak and two "before" frames from the start of the preview are read with OpenCV's
text models (PP-OCRv3 detector + CRNN English recognizer, OpenCV Zoo, Apache-2.0, downloaded on first use like
the face models). Only words that APPEAR near the peak count - a HUD that always says "WINS: 3", or chat scrolling
past with "gg", does not. Words are matched against a short list of game / alert events.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

import numpy as np

import facecam

try:
    import cv2  # type: ignore
except Exception:  # pragma: no cover
    cv2 = None

log = logging.getLogger("screentext")

# event word -> (what it is, strength). Matched on whole recognized words (lowercase, digits kept).
EVENTS = {
    # wins / rounds
    "victory": ("win", 1.0), "winner": ("win", 1.0), "champion": ("win", 1.0), "champions": ("win", 1.0),
    "victoryroyale": ("win", 1.0), "royale": ("win", 0.8), "won": ("win", 0.7), "clutch": ("win", 0.9),
    "ace": ("win", 0.8), "mvp": ("win", 0.6), "flawless": ("win", 0.9), "legendary": ("win", 0.6),
    # kills / deaths
    "eliminated": ("kill", 0.9), "elimination": ("kill", 0.8), "killed": ("kill", 0.7), "knocked": ("kill", 0.7),
    "headshot": ("kill", 0.8), "doublekill": ("kill", 0.9), "triplekill": ("kill", 1.0), "quadrakill": ("kill", 1.0),
    "pentakill": ("kill", 1.0), "multikill": ("kill", 0.9), "killstreak": ("kill", 0.8), "rampage": ("kill", 0.8),
    "wasted": ("death", 0.9), "died": ("death", 0.7), "defeat": ("death", 0.8), "defeated": ("death", 0.7),
    "gameover": ("death", 0.8), "busted": ("death", 0.8),
    # stream alerts
    "donated": ("alert", 0.6), "donation": ("alert", 0.6), "tipped": ("alert", 0.6), "gifted": ("alert", 0.6),
    "subscribed": ("alert", 0.5), "resubscribed": ("alert", 0.5), "raid": ("alert", 0.6), "raiding": ("alert", 0.6),
    "cheered": ("alert", 0.5), "bits": ("alert", 0.4),
}
PAIRS = {("you", "died"): ("death", 0.9), ("game", "over"): ("death", 0.8), ("double", "kill"): ("kill", 0.9),
         ("triple", "kill"): ("kill", 1.0), ("victory", "royale"): ("win", 1.0), ("you", "win"): ("win", 1.0),
         ("you", "won"): ("win", 1.0), ("round", "won"): ("win", 0.8), ("new", "record"): ("win", 0.8)}
CHARSET = "0123456789abcdefghijklmnopqrstuvwxyz"

_lock = threading.Lock()
_models = None


def _load():
    global _models
    with _lock:
        if _models is None:
            got = facecam.ensure_models(("textdet", "textrec"))
            if cv2 is None or got.get("textdet") is None or got.get("textrec") is None:
                _models = False
            else:
                det = cv2.dnn_TextDetectionModel_DB(str(got["textdet"]))
                det.setBinaryThreshold(0.3)
                det.setPolygonThreshold(0.5)
                det.setMaxCandidates(60)
                det.setUnclipRatio(2.0)
                det.setInputParams(1.0 / 255.0, (736, 736), (122.67891434, 116.66876762, 104.00698793))
                rec = cv2.dnn.readNet(str(got["textrec"]))
                _models = (det, rec)
        return _models or None


def _straighten(img: np.ndarray, quad: np.ndarray) -> np.ndarray:
    """The text box straightened to 32 px high, keeping its width/height ratio."""
    src = np.asarray(quad, np.float32)
    # order: bottom-left, top-left, top-right, bottom-right (as the DB detector returns them)
    bw = float(np.linalg.norm(src[2] - src[1]))
    bh = max(1.0, float(np.linalg.norm(src[0] - src[1])))
    w = int(max(8, min(1200, round(32 * bw / bh))))
    dst = np.array([[0, 31], [0, 0], [w - 1, 0], [w - 1, 31]], np.float32)
    return cv2.warpPerspective(img, cv2.getPerspectiveTransform(src, dst), (w, 32))


def _split_words(line: np.ndarray) -> list[np.ndarray]:
    """The recognizer reads a fixed 100x32 box (~3 letters per box height), so a wide line is cut at the gaps
    between words first; a still too wide word is cut into even pieces."""
    _, bw = cv2.threshold(line, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    if bw.mean() > 127:
        bw = 255 - bw                            # text pixels white
    ink = (bw[4:28] > 0).sum(axis=0)
    empty = ink <= 1
    pieces, start, gap = [], None, 0
    for x, e in enumerate(list(empty) + [True] * 12):
        if not e:
            if start is None:
                start = x
            gap = 0
        elif start is not None:
            gap += 1
            if gap >= 10:                        # >= ~1/3 of the height empty: a gap between words
                pieces.append((max(0, start - 3), min(line.shape[1], x - gap + 4)))
                start, gap = None, 0
    out = []
    for a, b in pieces or [(0, line.shape[1])]:
        word = line[:, a:b]
        n = max(1, int(round(word.shape[1] / 32 / 4.2)))
        step = int(np.ceil(word.shape[1] / n))
        out += [word[:, k * step:(k + 1) * step + 4] for k in range(n) if word[:, k * step:].shape[1] >= 8]
    return out


def _recognize(rec, gray: np.ndarray, quad) -> str:
    return " ".join(t for t in (_recognize_word(rec, w) for w in _split_words(_straighten(gray, quad))) if t)


def _recognize_word(rec, crop: np.ndarray) -> str:
    blob = cv2.dnn.blobFromImage(crop, 1.0 / 127.5, (100, 32), 127.5)
    rec.setInput(blob)
    out = rec.forward()                          # (T, 1, 37): CTC, index 0 = blank
    idx = np.argmax(out[:, 0, :], axis=1)
    txt, prev = [], 0
    for c in idx:
        if c != 0 and c != prev:
            txt.append(CHARSET[c - 1])
        prev = c
    return "".join(txt)


def _read_frame(models, frame: np.ndarray) -> list[str]:
    det, rec = models
    h, w = frame.shape[:2]
    quads, conf = det.detect(frame)
    words = []
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    for q in quads[:40]:
        q = np.asarray(q, np.float32)
        bw = np.linalg.norm(q[2] - q[1])
        bh = np.linalg.norm(q[0] - q[1])
        if bh < 0.025 * h or bw < 2 * bh:        # tiny text (chat, HUD numbers) is not an announcement
            continue
        for t in _recognize(rec, gray, q).split():
            if len(t) >= 2:
                words.append(t)
    return words


def _near(a: str, b: str) -> bool:
    """Same word give or take one misread letter (OCR of stylised game fonts)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1 or len(b) < 5:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    return any(l[:i] + l[i + 1:] == s for i in range(len(l)))


def _match(w: str):
    if w in EVENTS:
        return w, EVENTS[w]
    for k, v in EVENTS.items():
        if _near(w, k) or (len(k) >= 6 and k in w and len(w) <= len(k) + 8):
            return k, v
    return None


def _grab(path: Path, times: list[float]) -> list[np.ndarray]:
    W, H, _ = facecam._probe(path)
    s = min(1.0, 960 / max(W, H))
    aw, ah = max(2, int(W * s) // 2 * 2), max(2, int(H * s) // 2 * 2)
    out = []
    for t in times:
        p = facecam._run([facecam._ffmpeg_exe(), "-v", "error", "-nostdin", "-ss", f"{max(0.0, t):.2f}", "-i", str(path),
                          "-frames:v", "1", "-vf", f"scale={aw}:{ah}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                         timeout=60)
        if len(p.stdout) >= aw * ah * 3:
            out.append(np.frombuffer(p.stdout, np.uint8, count=aw * ah * 3).reshape(ah, aw, 3))
    return out


def _events(words: set[str], seq: list[str]) -> list[tuple[str, str, float]]:
    hits = []
    for w in words:
        got = _match(w)
        if got:
            hits.append((got[0], *got[1]))
    for a, b in zip(seq, seq[1:]):
        if (a, b) in PAIRS:
            hits.append((f"{a} {b}", *PAIRS[(a, b)]))
    if any(re.fullmatch(r"\d{1,3}(00|50)", w) for w in words) and any(w in ("bits", "donated", "tipped") for w in words):
        hits.append(("donation", "alert", 0.7))
    return hits


def screen_events(video_path, *, peak_t: float = 7.0) -> dict | None:
    """Event words that appear on screen around peak_t (seconds into the video). None = can't read text here."""
    models = _load()
    if models is None:
        return None
    path = Path(video_path)
    try:
        before = _grab(path, [0.3, 1.5])
        around = _grab(path, [peak_t - 1.5, peak_t, peak_t + 1.5, peak_t + 3.0, peak_t + 4.5])
        if not around:
            return None
        old = set()
        for f in before:
            old.update(_read_frame(models, f))
        new_seq: list[str] = []
        for f in around:
            for w in _read_frame(models, f):
                if w not in old:
                    new_seq.append(w)
        hits = _events(set(new_seq), new_seq)
        if not hits:
            return {"ocr": 0.0, "words": [], "what": ""}
        best = max(hits, key=lambda h: h[2])
        return {"ocr": round(best[2], 2), "words": sorted({h[0] for h in hits})[:5], "what": best[1]}
    except Exception as e:
        log.debug("screen_events failed on %s: %s", path, e)
        return None
