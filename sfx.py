"""
sfx.py - Real meme sound effects catalog + custom SFX upload manager + optional auto-effects planner.

Sound library layout:
  assets/sfx/catalog.json   112 curated meme SFX (Vine Boom #1, Modern Meme pack, 100+ Meme pack)
  assets/sfx/<id>.wav       48 kHz stereo peak-normalized WAVs (silence-trimmed for exact timing)
  assets/sfx/custom/        User-uploaded custom SFX (.mp3/.wav/.ogg/.m4a normalized to WAV)

Public API:
  list_sfx() -> list[dict]
  sfx_path(sfx_id: str) -> Path | None
  save_custom_sfx(filename: str, data: bytes) -> dict
  delete_custom_sfx(sfx_id: str) -> bool
  ensure_sfx() -> dict[str, Path]
  plan_effects(clip_duration, *, peak_rel=None, hype_kind="", transcript=None,
               audio_path=None, mode="off") -> dict
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import wave
import zipfile
from pathlib import Path

import numpy as np

log = logging.getLogger("flickcut.sfx")

import paths  # noqa: E402

ROOT = paths.DATA_DIR
SFX_DIR = paths.ASSETS_DIR / "sfx"
CUSTOM_DIR = SFX_DIR / "custom"
STARTER_DIR = SFX_DIR / "starter"
CATALOG_FILE = SFX_DIR / "catalog.json"
SR = 48000
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

EFFECTS_MODES = ("off", "zoom", "viral")
ALLOWED_SFX_EXTS = {".wav", ".mp3", ".ogg", ".m4a", ".webm", ".flac", ".aac"}
STARTER_SPECS: list[tuple[str, str, str]] = [
    ("vine_boom", "Vine Boom (Deep Sub)", "Impact"),
    ("cinematic_riser", "Cinematic Tension Riser", "Riser"),
    ("fast_whoosh", "Fast Transition Whoosh", "Transition"),
    ("camera_shutter", "Camera Flash Shutter", "UI"),
    ("record_scratch", "Record Scratch Freeze", "Comedy"),
    ("cash_ding", "Cash Register Ding", "Reward"),
    ("error_buzz", "Wrong Answer Buzzer", "Fail"),
    ("sad_slide", "Sad Trombone Slide", "Fail"),
    ("heartbeat_thump", "Clutch Heartbeat Thump", "Tension"),
    ("comic_boing", "Cartoon Spring Boing", "Comedy"),
    ("sub_drop", "808 Sub Drop", "Impact"),
    ("glitch_stutter", "Digital Glitch Stutter", "Transition"),
    ("bell_ding", "Notification Bell Ding", "UI"),
    ("censor_beep", "1kHz Censor Beep", "Comedy"),
    ("level_up", "8-Bit Level Up Chime", "Reward"),
    ("laser_zap", "Arcade Laser Zap", "Action"),
]


def _wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wf:
            return round(wf.getnframes() / float(wf.getframerate() or SR), 2)
    except Exception:
        return 0.0


def _write_wav(path: Path, stereo: np.ndarray, sr: int = SR) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    x = np.clip(stereo, -0.99, 0.99)
    pcm = (x * 32767.0).astype("<i2")
    import threading
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.wav")
    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())
        for _ in range(10):
            try:
                os.replace(tmp, path)
                return path
            except PermissionError:
                if path.exists() and path.stat().st_size >= 1000:
                    tmp.unlink(missing_ok=True)
                    return path
                import time
                time.sleep(0.05)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        if path.exists() and path.stat().st_size >= 1000:
            return path
        raise
    return path


def _fallback_vine_boom(sr: int = SR) -> np.ndarray:
    """Fallback deep boom if assets/sfx/vine_boom.wav is missing on a fresh checkout."""
    dur = 1.35
    n = int(sr * dur)
    t = np.arange(n, dtype=np.float64) / sr
    env_sub = (1.0 - np.exp(-t / 0.004)) * np.exp(-t / 0.42)
    env_hit = (1.0 - np.exp(-t / 0.0015)) * np.exp(-t / 0.065)
    f_sub = 34.0 + 91.0 * np.exp(-t / 0.09)
    phase = 2.0 * np.pi * np.cumsum(f_sub) / sr
    sub = np.sin(phase)
    body = 0.55 * np.sin(2.0 * phase + 0.15) + 0.25 * np.sin(3.0 * phase)
    mono = np.tanh(1.65 * (0.95 * sub * env_sub + 0.42 * body * env_hit)) * 0.90
    fade = int(0.06 * sr)
    mono[-fade:] *= np.linspace(1.0, 0.0, fade)
    return np.stack([mono, np.roll(mono, 3) * 0.98], axis=1)


def _synth_starter_sound(sid: str, sr: int = SR) -> np.ndarray:
    """Synthesize clean, 100% royalty-free starter production SFX so every clone works out-of-the-box."""
    if sid == "vine_boom":
        return _fallback_vine_boom(sr)
    rng = np.random.default_rng(abs(hash(sid)) % (2**32))
    if sid == "cinematic_riser":
        dur = 1.6
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 90.0 * (4.5 ** (t / dur))
        noise = rng.normal(0, 0.25, len(t))
        sig = (0.7 * np.sin(2 * np.pi * np.cumsum(f) / sr) + noise) * ((t / dur) ** 2.2)
    elif sid == "fast_whoosh":
        dur = 0.42
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        env = np.sin(np.pi * (t / dur)) ** 1.8
        f = 220.0 + 950.0 * np.sin(np.pi * (t / dur))
        sig = (0.65 * np.sin(2 * np.pi * np.cumsum(f) / sr) + 0.35 * rng.normal(0, 1, len(t))) * env
    elif sid == "camera_shutter":
        dur = 0.22
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        click1 = np.exp(-t / 0.008) * rng.normal(0, 1, len(t))
        t2 = np.maximum(0.0, t - 0.055)
        click2 = (t >= 0.055) * np.exp(-t2 / 0.012) * rng.normal(0, 1, len(t))
        sig = 0.85 * (click1 + 0.9 * click2)
    elif sid == "record_scratch":
        dur = 0.55
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 520.0 + 380.0 * np.sin(2 * np.pi * 11.0 * t) * (1.0 - t / dur)
        sig = np.tanh(2.2 * np.sin(2 * np.pi * np.cumsum(f) / sr)) * np.exp(-t / 0.45)
    elif sid == "cash_ding":
        dur = 0.85
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        sig = (0.6 * np.sin(2 * np.pi * 1567.98 * t) + 0.4 * np.sin(2 * np.pi * 3135.96 * t)) * np.exp(-t / 0.28)
    elif sid == "error_buzz":
        dur = 0.52
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        saw = 2.0 * ((t * 145.0) - np.floor(0.5 + t * 145.0))
        sig = np.tanh(1.8 * saw) * (1.0 - 0.25 * (t / dur))
    elif sid == "sad_slide":
        dur = 1.25
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 310.0 - 130.0 * (t / dur) + 6.0 * np.sin(2 * np.pi * 5.5 * t)
        ph = 2 * np.pi * np.cumsum(f) / sr
        sig = (0.65 * np.sin(ph) + 0.35 * np.sin(2 * ph)) * np.exp(-t / 0.95)
    elif sid == "heartbeat_thump":
        dur = 0.78
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        b1 = np.sin(2 * np.pi * 52.0 * t) * np.exp(-t / 0.055)
        t2 = np.maximum(0.0, t - 0.22)
        b2 = (t >= 0.22) * np.sin(2 * np.pi * 46.0 * t2) * np.exp(-t2 / 0.075)
        sig = np.tanh(1.9 * (b1 + 0.85 * b2))
    elif sid == "comic_boing":
        dur = 0.65
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 210.0 + 180.0 * np.sin(2 * np.pi * 13.0 * t) * np.exp(-t / 0.35)
        sig = np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-t / 0.32)
    elif sid == "sub_drop":
        dur = 1.15
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 130.0 * np.exp(-t / 0.35) + 32.0
        sig = np.tanh(1.6 * np.sin(2 * np.pi * np.cumsum(f) / sr)) * np.exp(-t / 0.65)
    elif sid == "glitch_stutter":
        dur = 0.36
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        gate = (np.sin(2 * np.pi * 28.0 * t) > 0).astype(np.float64)
        sig = gate * np.sin(2 * np.pi * 640.0 * t + 3.0 * np.sin(2 * np.pi * 90.0 * t))
    elif sid == "bell_ding":
        dur = 0.75
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        sig = (0.7 * np.sin(2 * np.pi * 1046.5 * t) + 0.3 * np.sin(2 * np.pi * 2093.0 * t)) * np.exp(-t / 0.24)
    elif sid == "censor_beep":
        dur = 0.45
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        sig = 0.85 * np.sin(2 * np.pi * 1000.0 * t)
    elif sid == "level_up":
        dur = 0.48
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        notes = np.select([t < 0.12, t < 0.24, t < 0.36], [523.25, 659.25, 783.99], default=1046.5)
        sig = 0.8 * np.sign(np.sin(2 * np.pi * np.cumsum(notes) / sr)) * np.exp(-t / 0.55)
    else:  # laser_zap
        dur = 0.34
        t = np.linspace(0, dur, int(sr * dur), endpoint=False)
        f = 1400.0 * np.exp(-t / 0.085) + 110.0
        sig = 0.85 * np.sin(2 * np.pi * np.cumsum(f) / sr) * np.exp(-t / 0.22)

    pk = float(np.max(np.abs(sig))) or 1.0
    mono = (sig / pk) * 0.85
    fade = min(int(0.03 * sr), max(1, len(mono) // 6))
    mono[-fade:] *= np.linspace(1.0, 0.0, fade)
    return np.stack([mono, np.roll(mono, 2) * 0.98], axis=1)


def ensure_starter_sfx() -> dict[str, Path]:
    """Ensure all 16 synthesized royalty-free starter SFX exist on disk."""
    SFX_DIR.mkdir(parents=True, exist_ok=True)
    STARTER_DIR.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for sid, _label, _cat in STARTER_SPECS:
        p = (SFX_DIR / "vine_boom.wav") if sid == "vine_boom" else (STARTER_DIR / f"{sid}.wav")
        if not p.exists() or p.stat().st_size < 1000:
            _write_wav(p, _synth_starter_sound(sid))
        out[sid] = p
    return out


def ensure_sfx() -> dict[str, Path]:
    """Ensure starter SFX pack exists and return all available SFX id -> Path."""
    ensure_starter_sfx()
    out: dict[str, Path] = {}
    for item in list_sfx():
        p = sfx_path(item["id"])
        if p:
            out[item["id"]] = p
    return out


_BUILTIN_SFX_CACHE: tuple[tuple[int, int, int], list[dict]] | None = None


def _dir_mtime_ns(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


def _builtin_sfx_items() -> list[dict]:
    global _BUILTIN_SFX_CACHE
    ensure_starter_sfx()
    sig = (_dir_mtime_ns(CATALOG_FILE), _dir_mtime_ns(SFX_DIR), _dir_mtime_ns(STARTER_DIR))
    cached = _BUILTIN_SFX_CACHE
    if cached is not None and cached[0] == sig:
        return cached[1]

    built: list[dict] = []
    seen: set[str] = set()

    # 2. Curated real SFX catalog (112 meme sounds, Vine Boom #1)
    if CATALOG_FILE.exists():
        try:
            raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
            for e in raw:
                sid = str(e.get("id") or "")
                fn = str(e.get("file") or f"{sid}.wav")
                p = SFX_DIR / fn
                if not sid or sid in seen or not p.exists():
                    continue
                built.append({
                    "id": sid, "label": str(e.get("label") or sid),
                    "category": str(e.get("category") or "Meme"),
                    "duration_s": float(e.get("duration_s") or _wav_duration(p)),
                    "pinned": bool(e.get("pinned", False)),
                    "custom": False,
                    "url": f"/api/sfx/{sid}/audio",
                })
                seen.add(sid)
        except Exception as e:
            log.warning("Could not read sfx catalog: %s", e)

    # 3. Any extra .wav placed directly in assets/sfx/
    if SFX_DIR.exists():
        for p in sorted(SFX_DIR.glob("*.wav")):
            sid = p.stem
            if sid in seen:
                continue
            built.append({
                "id": sid, "label": sid.replace("_", " ").title(), "category": "Essential" if sid == "vine_boom" else "Meme",
                "duration_s": _wav_duration(p), "pinned": sid == "vine_boom", "custom": False,
                "url": f"/api/sfx/{sid}/audio",
            })
            seen.add(sid)

    # 4. Built-in 16 royalty-free Starter SFX pack (always available on fresh clones)
    for sid, label, cat in STARTER_SPECS:
        if sid in seen:
            continue
        p = (SFX_DIR / "vine_boom.wav") if sid == "vine_boom" else (STARTER_DIR / f"{sid}.wav")
        if p.exists():
            built.append({
                "id": sid, "label": label, "category": cat,
                "duration_s": _wav_duration(p), "pinned": sid in ("vine_boom", "cinematic_riser", "fast_whoosh", "sub_drop"),
                "custom": False, "url": f"/api/sfx/{sid}/audio",
            })
            seen.add(sid)

    _BUILTIN_SFX_CACHE = (sig, built)
    return built


def list_sfx(*, custom_dir: Path | None = None) -> list[dict]:
    """Return every built-in + user-uploaded custom SFX with label, category, duration, and preview URL."""
    items: list[dict] = []
    seen: set[str] = set()
    c_dir = Path(custom_dir) if custom_dir is not None else CUSTOM_DIR

    # 1. User-uploaded custom SFX (always surfaced cleanly so users find their uploads immediately)
    if c_dir.exists():
        def _safe_mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        for p in sorted(c_dir.glob("*.wav"), key=_safe_mtime, reverse=True):
            if not p.exists():
                continue
            sid = f"custom_{p.stem}"
            label = p.stem.replace("_", " ").strip().title()
            items.append({
                "id": sid, "label": label, "category": "Custom",
                "duration_s": _wav_duration(p), "pinned": True, "custom": True,
                "url": f"/api/sfx/{sid}/audio",
            })
            seen.add(sid)

    for entry in _builtin_sfx_items():
        if entry["id"] not in seen:
            items.append(dict(entry))

    # Keep Vine Boom #1, then Custom, then Pinned, then rest
    items.sort(key=lambda e: (
        0 if e["id"] == "vine_boom" else (1 if e["custom"] else (2 if e["pinned"] else 3)),
        e["label"].lower(),
    ))
    return items


def sfx_path(sfx_id: str, *, custom_dir: Path | None = None) -> Path | None:
    sid = (sfx_id or "").strip().lower()
    if not sid or not re.fullmatch(r"[a-z0-9_\-]+", sid):
        return None
    if sid.startswith("custom_"):
        c_dir = Path(custom_dir) if custom_dir is not None else CUSTOM_DIR
        p = c_dir / f"{sid[7:]}.wav"
        return p if p.exists() else None
    for candidate in (SFX_DIR / f"{sid}.wav", STARTER_DIR / f"{sid}.wav"):
        if candidate.exists():
            return candidate
    if any(k == sid for k, _, _ in STARTER_SPECS):
        ensure_starter_sfx()
        for candidate in (SFX_DIR / f"{sid}.wav", STARTER_DIR / f"{sid}.wav"):
            if candidate.exists():
                return candidate
    return None


_WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def save_custom_sfx(filename: str, data: bytes, *, custom_dir: Path | None = None) -> dict:
    """Convert any uploaded audio file (.mp3/.wav/.ogg/.m4a) into a normalized 48 kHz WAV in custom_dir."""
    import render

    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_SFX_EXTS:
        raise ValueError(f"Unsupported audio format ({ext or 'none'}). Use MP3, WAV, M4A, or OGG.")
    if not data or len(data) < 256:
        raise ValueError("Uploaded sound effect file is empty.")
    stem = re.sub(r"[^a-z0-9]+", "_", Path(filename).stem.lower()).strip("_")[:40] or "custom_sfx"
    if stem in _WIN_RESERVED:
        stem = f"sfx_{stem}"
    c_dir = Path(custom_dir) if custom_dir is not None else CUSTOM_DIR
    c_dir.mkdir(parents=True, exist_ok=True)

    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="flickcut_sfx_") as td:
        src = Path(td) / f"in{ext}"
        src.write_bytes(data)
        cmd = [ff, "-hide_banner", "-v", "error", "-i", str(src), "-t", "16", "-vn",
               "-ac", "2", "-ar", str(SR), "-f", "s16le", "-"]
        r = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, timeout=30)
        pcm_raw = r.stdout[:(len(r.stdout) // 4) * 4]
        if r.returncode != 0 or len(pcm_raw) < 400:
            raise ValueError("Could not decode that audio file.")
        x = np.frombuffer(pcm_raw, dtype="<i2").reshape(-1, 2).astype(np.float32) / 32768.0
        if len(x) > int(15.0 * SR):
            x = x[:int(15.0 * SR)]
        mono = np.max(np.abs(x), axis=1)
        nz = np.nonzero(mono > 0.008)[0]
        if len(nz) >= 120:
            x = x[max(0, int(nz[0]) - int(0.01 * SR)):min(len(x), int(nz[-1]) + int(0.07 * SR))].copy()
        pk = float(np.max(np.abs(x)))
        if pk > 1e-5:
            x = np.clip(x * ((10 ** (-1.5 / 20.0)) / pk), -0.99, 0.99)

        i = 1
        while True:
            cand = c_dir / (f"{stem}.wav" if i == 1 else f"{stem}_{i}.wav")
            try:
                fd = os.open(cand, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                dst = cand
                break
            except FileExistsError:
                i += 1
        try:
            _write_wav(dst, x, SR)
        except Exception:
            dst.unlink(missing_ok=True)
            raise

    sid = f"custom_{dst.stem}"
    return {
        "id": sid, "label": dst.stem.replace("_", " ").strip().title(),
        "category": "Custom", "duration_s": _wav_duration(dst),
        "pinned": True, "custom": True, "url": f"/api/sfx/{sid}/audio",
    }


def import_sfx_pack(filename: str, data: bytes, *, max_files: int = 80, custom_dir: Path | None = None) -> list[dict]:
    """Import either a single audio file or a .zip sound-effects pack into custom_dir."""
    ext = Path(filename or "").suffix.lower()
    if ext != ".zip":
        return [save_custom_sfx(filename, data, custom_dir=custom_dir)]
    if not data or len(data) < 64:
        raise ValueError("Uploaded ZIP pack is empty.")
    imported: list[dict] = []
    max_entry_bytes = 15 * 1024 * 1024
    max_total_bytes = 80 * 1024 * 1024
    total_read = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            for info in zf.infolist():
                if len(imported) >= max_files or total_read >= max_total_bytes:
                    break
                if info.is_dir():
                    continue
                name = Path(info.filename).name
                if not name or name.startswith(".") or "__MACOSX" in info.filename:
                    continue
                if Path(name).suffix.lower() not in ALLOWED_SFX_EXTS:
                    continue
                if info.file_size <= 256 or info.file_size > max_entry_bytes:
                    continue
                try:
                    with zf.open(info, "r") as zfh:
                        raw = zfh.read(max_entry_bytes + 1)
                    if len(raw) <= 256 or len(raw) > max_entry_bytes:
                        continue
                    total_read += len(raw)
                    if total_read > max_total_bytes:
                        break
                    imported.append(save_custom_sfx(name, raw, custom_dir=custom_dir))
                except Exception as e:
                    log.warning("Skipping %s in SFX pack: %s", name, e)
    except zipfile.BadZipFile:
        raise ValueError("Invalid or corrupted ZIP archive.") from None
    if not imported:
        raise ValueError("No valid audio files (.mp3, .wav, .m4a, .ogg) found inside the ZIP pack.")
    return imported


def delete_custom_sfx(sfx_id: str, *, custom_dir: Path | None = None) -> bool:
    sid = (sfx_id or "").strip().lower()
    if not sid.startswith("custom_") or not re.fullmatch(r"[a-z0-9_\-]+", sid):
        return False
    c_dir = Path(custom_dir) if custom_dir is not None else CUSTOM_DIR
    p = c_dir / f"{sid[7:]}.wav"
    if p.exists():
        p.unlink()
        return True
    return False


# =====================================================================================
# Optional automatic effects planner (OFF by default — users can opt in or use Live Edit)
# =====================================================================================

_FAIL_SINGLE = {"bruh", "wait", "what", "ayo", "ayoo", "pause", "cooked", "rip", "dead", "wtf", "oops"}
_FAIL_BIGRAMS = {
    ("no", "way"), ("oh", "no"), ("uh", "oh"), ("hold", "on"), ("hold", "up"),
    ("hell", "no"), ("my", "bad"), ("i'm", "dead"), ("im", "dead"), ("we're", "cooked"),
    ("aint", "no"), ("ain't", "no"), ("what", "the"), ("wait", "what"),
}


def _norm_w(s: str) -> str:
    return re.sub(r"[^a-z0-9']+", "", (s or "").lower())


def _find_awkward_word_time(transcript, lo: float, hi: float) -> float | None:
    words = list(getattr(transcript, "words", None) or [])
    if not words:
        return None
    for i in range(len(words) - 1):
        t = float(words[i].start)
        if not (lo <= t <= hi):
            continue
        if (_norm_w(words[i].text), _norm_w(words[i + 1].text)) in _FAIL_BIGRAMS:
            return t
    for w in words:
        t = float(w.start)
        if lo <= t <= hi and _norm_w(w.text) in _FAIL_SINGLE:
            return t
    return None


def _find_sudden_silence(audio_path: Path | str | None, lo: float, hi: float,
                         *, audio_start: float = 0.0, clip_duration: float = 120.0) -> float | None:
    if not audio_path:
        return None
    p = Path(audio_path)
    if not p.exists():
        return None
    try:
        import render
        ff = render._find_tool("ffmpeg")
        ss_args = ["-ss", f"{max(0.0, float(audio_start)):.3f}"] if audio_start and audio_start > 0 else []
        dur_s = max(1.0, min(120.0, float(clip_duration)))
        cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", *ss_args, "-i", str(p),
               "-t", f"{dur_s:.3f}", "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-acodec", "pcm_s16le", "-"]
        r = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, timeout=20)
        if r.returncode != 0 or len(r.stdout) < 8000:
            return None
        raw_pcm = r.stdout[:len(r.stdout) & ~1]
        x = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
        step = 1600  # 0.2s frames
        n_frames = len(x) // step
        if n_frames < 15:
            return None
        rms = np.sqrt(np.mean(x[:n_frames * step].reshape(n_frames, step) ** 2, axis=1) + 1e-10)
        db = 20.0 * np.log10(rms)
        med = float(np.median(db))
        best_t, best_drop = None, 0.0
        for i in range(4, n_frames - 5):
            t = i * 0.2
            if not (lo <= t <= hi):
                continue
            pre_hi = float(np.max(db[i - 4:i]))
            post_lo = float(np.median(db[i:i + 5]))
            drop = pre_hi - post_lo
            if pre_hi >= med + 5.0 and post_lo <= med - 7.0 and drop >= 15.0 and drop > best_drop:
                best_drop = drop
                best_t = t
        return best_t
    except Exception:
        return None


def plan_effects(clip_duration: float, *, peak_rel: float | None = None, hype_kind: str = "",
                 transcript=None, audio_path: Path | str | None = None, mode: str = "off",
                 audio_start: float = 0.0) -> dict:
    """Optional auto zoom + SFX cues. Default mode is 'off' (clean clips; add exact zooms/SFX in Live Edit).

    When explicitly enabled ('zoom' or 'viral'), ONLY triggers on clear high-confidence fail/awkward beats
    (never sprinkles random effects onto unrelated clips).
    """
    m = (mode or "off").strip().lower()
    if m not in ("zoom", "viral") or not math.isfinite(clip_duration) or clip_duration < 4.0:
        return {"zooms": [], "sfx": []}

    want_sfx = (m == "viral")
    anchor = (clip_duration * 0.48 if (peak_rel is None or not math.isfinite(float(peak_rel))
                                       or not (0.5 <= float(peak_rel) <= clip_duration - 1.5))
              else max(1.8, min(clip_duration - 2.6, float(peak_rel))))
    lo = max(1.5, anchor - 5.0)
    hi = min(clip_duration - 2.5, anchor + 5.0)
    silence_t = _find_sudden_silence(audio_path, lo, hi, audio_start=audio_start, clip_duration=clip_duration)
    word_t = _find_awkward_word_time(transcript, lo, hi)

    zooms: list[dict] = []
    sfx_cues: list[dict] = []

    if silence_t is not None or word_t is not None:
        t_hit = round(max(1.5, min(clip_duration - 2.4, float(silence_t if silence_t is not None else word_t))), 2)
        zooms.append({"t": t_hit, "zoom": 1.26, "in_s": 0.18, "hold_s": 1.4, "out_s": 0.55,
                      "fx": 0.5, "fy": 0.42, "target": "cam"})
        if want_sfx:
            sfx_cues.append({"t": t_hit, "id": "vine_boom", "name": "vine_boom", "gain_db": -6.0})
    elif m == "zoom":
        t_hit = round(anchor, 2)
        zooms.append({"t": t_hit, "zoom": 1.18, "in_s": 0.45, "hold_s": 1.5, "out_s": 0.65,
                      "fx": 0.5, "fy": 0.42, "target": "cam"})

    return {"zooms": zooms, "sfx": sfx_cues}


_AUTO_HYPE_WORDS = frozenset(
    "insane crazy wild way wow omg bro clutch win won winner dead died kill killed headshot ace gg ez lets "
    "goal huge massive never always best worst impossible unbelievable perfect love hate scary help run stop "
    "wait boom fire money free first last everyone nobody literally seriously real broken bruh wtf".split()
)


def _audio_rms_bars(audio_path: Path | str | None, clip_duration: float, *, audio_start: float = 0.0,
                    bar_s: float = 0.25) -> list[float]:
    if not audio_path:
        return []
    p = Path(audio_path)
    if not p.exists():
        return []
    try:
        import render
        ff = render._find_tool("ffmpeg")
        ss_args = ["-ss", f"{max(0.0, float(audio_start)):.3f}"] if audio_start and audio_start > 0 else []
        dur_s = max(1.0, min(180.0, float(clip_duration)))
        cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", *ss_args, "-i", str(p),
               "-t", f"{dur_s:.3f}", "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-acodec", "pcm_s16le", "-"]
        r = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, timeout=20)
        if r.returncode != 0 or len(r.stdout) < 4000:
            return []
        raw_pcm = r.stdout[:len(r.stdout) & ~1]
        x = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
        step = max(400, int(8000 * bar_s))
        n = len(x) // step
        if n < 4:
            return []
        rms = np.sqrt(np.mean(x[:n * step].reshape(n, step) ** 2, axis=1) + 1e-10)
        mx = float(np.max(rms))
        return [round(float(v / mx), 4) for v in rms] if mx > 1e-6 else []
    except Exception:
        return []


def plan_auto_edit(clip_duration: float, *, peak_rel: float | None = None, layout: str = "gameplay",
                   transcript=None, audio_path: Path | str | None = None, audio_start: float = 0.0,
                   with_sfx: bool = False) -> dict:
    """Automatic clip polish matching Live Studio's Auto edit: snap punch-in zooms on loudness/keyword peaks
    and the moment climax, plus optional peak SFX when viral effects are enabled."""
    if not math.isfinite(clip_duration) or clip_duration < 3.5:
        return {"zooms": [], "sfx": []}
    dur = float(clip_duration)
    bars = _audio_rms_bars(audio_path, dur, audio_start=audio_start)
    cand: list[tuple[float, float, bool]] = []   # (t, score, is_peak)
    if len(bars) > 2:
        s_bars = sorted(bars)
        med = s_bars[len(s_bars) // 2]
        thr = med + 0.45 * (s_bars[-1] - med)
        for i in range(1, len(bars) - 1):
            if bars[i] >= thr and bars[i] >= bars[i - 1] and bars[i] >= bars[i + 1]:
                cand.append(((i + 0.5) / len(bars) * dur, float(bars[i]), False))
    for w in list(getattr(transcript, "words", None) or []):
        core = _norm_w(getattr(w, "text", "")).replace("'", "")
        if not core:
            continue
        t_w = float(getattr(w, "start", 0.0))
        if core in _AUTO_HYPE_WORDS:
            cand.append((t_w, 0.9, False))
        elif any(ch.isdigit() for ch in core) or len(core) >= 8:
            cand.append((t_w, 0.45, False))
    pk = (float(peak_rel) if (peak_rel is not None and math.isfinite(float(peak_rel))
                              and 0.8 <= float(peak_rel) <= dur - 1.0) else None)
    if pk is not None:
        cand.append((pk, 3.0, True))
    usable = [(t, sc, is_pk) for (t, sc, is_pk) in cand if 0.8 <= t <= dur - 1.0]
    if not usable:
        usable = [(min(max(0.8, dur * 0.45), dur - 1.0), 1.0, True)]
    usable.sort(key=lambda c: -c[1])
    gap = 3.6
    max_n = min(5, max(1, int(dur // gap)))
    chosen: list[tuple[float, float, bool]] = []
    for c in usable:
        if len(chosen) >= max_n:
            break
        if any(abs(x[0] - c[0]) < gap for x in chosen):
            continue
        chosen.append(c)
    chosen.sort(key=lambda c: c[0])
    fy = {"split": 0.25, "camb": 0.75, "dualcam": 0.25, "fullcam": 0.38}.get((layout or "").lower(), 0.42)
    in_s = 0.2
    zooms = [
        {
            "t": round(max(0.0, min(dur - 1.0, t - in_s)), 2),
            "zoom": 1.4 if is_pk else 1.3,
            "in_s": in_s,
            "hold_s": 1.1,
            "out_s": 0.45,
            "ease": "snap",
            "fx": 0.5,
            "fy": fy,
            "target": "canvas",
        }
        for (t, _, is_pk) in chosen
    ]
    sfx_cues: list[dict] = []
    if with_sfx and chosen:
        best_t = pk if pk is not None else max(chosen, key=lambda c: c[1])[0]
        sfx_cues.append({"t": round(best_t, 2), "id": "vine_boom", "name": "vine_boom", "gain_db": -5.0})
    return {"zooms": zooms, "sfx": sfx_cues}


__all__ = ["EFFECTS_MODES", "SFX_DIR", "CUSTOM_DIR", "STARTER_DIR", "ensure_sfx", "ensure_starter_sfx",
           "list_sfx", "sfx_path", "save_custom_sfx", "import_sfx_pack", "delete_custom_sfx", "plan_effects",
           "plan_auto_edit"]
