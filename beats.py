"""Beats of a song, for the Studio's "music on the beat" (zooms and cuts land on the beat).

Offline and light: FFmpeg decodes the song to mono 11 kHz, numpy finds the onsets (spectral flux), the tempo
(autocorrelation, 70-180 BPM, a gentle preference around 120) and the beat grid that best fits the onsets.
No model, no download. Good enough for pop / EDM / hip-hop; a song without a steady beat gives a low `confidence`.
"""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import numpy as np

log = logging.getLogger("flickcut.beats")

SR = 11025
HOP = 256                      # ~23 ms per onset frame
WIN = 1024
MAX_SECONDS = 240.0
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _decode(path: Path, max_seconds: float) -> np.ndarray:
    import render
    cmd = [render._find_tool("ffmpeg"), "-v", "error", "-nostdin", "-i", str(path), "-t", f"{max_seconds:.1f}",
           "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[-300:])
    return np.frombuffer(p.stdout, dtype=np.float32).copy()


def onset_envelope(y: np.ndarray) -> np.ndarray:
    """Spectral flux: how much new energy appears in each ~23 ms frame (log magnitude, positive changes only)."""
    if len(y) < WIN * 2:
        return np.zeros(0)
    n = 1 + (len(y) - WIN) // HOP
    idx = np.arange(WIN)[None, :] + HOP * np.arange(n)[:, None]
    frames = y[idx] * np.hanning(WIN)[None, :]
    mag = np.log1p(30.0 * np.abs(np.fft.rfft(frames, axis=1)))
    flux = np.maximum(0.0, np.diff(mag, axis=0)).sum(axis=1)
    flux = np.concatenate([[0.0], flux])
    # remove the slow trend so loud passages don't swamp quiet ones
    k = 16
    trend = np.convolve(flux, np.ones(2 * k + 1) / (2 * k + 1), mode="same")
    env = np.maximum(0.0, flux - trend)
    m = env.max()
    return env / m if m > 0 else env


def tempo_lag(env: np.ndarray, fps: float) -> tuple[float, float]:
    """Best beat period in frames (fractional: a whole-frame period drifts off the beat within seconds), and how
    clear it is (0..1)."""
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 70)
    if len(env) < hi * 4:
        return 0, 0.0
    x = env - env.mean()
    ac = np.correlate(x, x, mode="full")[len(x) - 1:]
    if ac[0] <= 0:
        return 0, 0.0
    ac = ac / ac[0]
    lags = np.arange(lo, hi + 1)
    bpm = 60.0 * fps / lags
    prior = np.exp(-0.5 * (np.log2(bpm / 120.0) / 0.9) ** 2)
    score = ac[lags] * prior
    best = int(lags[int(np.argmax(score))])
    conf = float(np.clip(ac[best] * 2.0, 0.0, 1.0))
    # the longer lags pin the period down: average the peaks at 2x..8x the period (each refined by a parabola)
    est = []
    for m in range(1, 9):
        c = best * m
        if c + 2 >= len(ac):
            break
        w = max(1, m)
        k = c - w + int(np.argmax(ac[c - w:c + w + 1]))
        a, b, d = ac[k - 1], ac[k], ac[k + 1]
        den = a - 2 * b + d
        off = 0.5 * (a - d) / den if den < 0 else 0.0
        est.append((k + float(np.clip(off, -0.5, 0.5))) / m)
    lag = float(np.median(est[-4:])) if est else float(best)
    return lag, conf


def beat_times(env: np.ndarray, lag: float, fps: float) -> list[float]:
    """The beat grid (one phase, fixed period) that hits the most onsets, each beat nudged onto its nearby peak."""
    if lag <= 1:
        return []
    n = len(env)
    grid = lambda ph: np.round(ph + lag * np.arange(int((n - 1 - ph) / lag) + 1)).astype(int)
    scores = [env[grid(ph)].sum() for ph in range(int(lag))]
    ph = int(np.argmax(scores))
    out = []
    r = max(1, int(lag) // 10)
    for b in grid(ph):
        a, z = max(0, b - r), min(n, b + r + 1)
        k = a + int(np.argmax(env[a:z])) if env[a:z].max() > 0.05 else b
        out.append(round((k * HOP + 0.73 * WIN) / SR, 3))     # frame -> time of the hit (the window lags it)
    return out


def analyze(path, *, max_seconds: float = MAX_SECONDS) -> dict:
    """{bpm, beats: [s...], confidence 0..1, duration}. Empty beats when the song can't be read or has no beat."""
    path = Path(path)
    try:
        y = _decode(path, max_seconds)
    except Exception as e:
        log.warning("Could not read %s for beats: %s", path.name, e)
        return {"bpm": 0, "beats": [], "confidence": 0.0, "duration": 0.0}
    fps = SR / HOP
    env = onset_envelope(y)
    lag, conf = tempo_lag(env, fps)
    beats = beat_times(env, lag, fps) if conf >= 0.08 else []
    bpm = round(60.0 * fps / lag, 1) if lag else 0
    return {"bpm": bpm if beats else 0, "beats": beats, "confidence": round(conf, 3),
            "duration": round(len(y) / SR, 2)}


__all__ = ["analyze", "onset_envelope", "tempo_lag", "beat_times"]
