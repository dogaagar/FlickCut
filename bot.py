"""
Flickcut clipper
================

Watches a stream or video (Twitch, Kick, TikTok, X or a local file; finished or live), finds its hype
moments and turns each into a vertical 1080x1920 clip with subtitles, sent to the app's approval screen. Nothing is
posted anywhere: the user downloads the clips and posts them.

Pipeline
  1. WHEN   hype.py      audio-first hype scoring (laughs/screams/reactions via a free YAMNet model, loudness
                         vs the streamer's own baseline) + chat + YouTube "most replayed" heatmap as boosters.
                         Finished stream: the whole stream is scored at once and the best moments are picked.
                         Live stream: the part that already happened is scanned from the DVR audio, then
                         LiveHype follows the live DVR audio + live chat.
  2. CLIP   yt-dlp --download-sections (finished) or direct DVR fragment fetch (live; sq=N == second N)
  3. WHERE  facecam.py   finds the streamer cam (human or VTuber) -> split / fullcam / gameplay layout,
                         kept consistent across all clips of a stream
  4. WHAT   captions.py  faster-whisper (local) with a per-stream caption profile (language, Traditional
                         Chinese for Taiwanese streams, model, style) -> karaoke-style .ass subtitles
  5. RENDER render.py    one ffmpeg filter graph: cam on top, gameplay below, subtitles on the seam
  6. SHIP   approval screen (--review) or output/rendered; temp files deleted

Usage:
  python bot.py VIDEO_ID_OR_URL --review     # what the app runs: finished clips go to the approval screen
  python bot.py VIDEO_ID_OR_URL              # render only, keep files in output/rendered
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import dataclasses
import hashlib
import ipaddress
import itertools
import json
import logging
import logging.handlers
import math
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# =====================================================================================
# CONFIG (the app's Settings screen overrides the ones listed in USER_SETTINGS)
# =====================================================================================

import paths  # noqa: E402  (per-OS data folder)
import loadctl  # noqa: E402  (low priority + shared heavy-work slots across clipping jobs)
import translate  # noqa: E402  (English captions for other languages)

BASE_DIR = paths.DATA_DIR                 # writable data root (project folder when run from source)

# --- Hype detection (hype.py) ---
HYPE_MIN_SCORE = 3.2            # lower = more clips. 2.4 = lots, 3.2 = normal, 4.2 = only the best
MAX_CLIPS_PER_HOUR = 8          # cap per hour of stream (weak moments never fill it)
COOLDOWN_SECONDS = 60           # min distance between two clip peaks
CLIP_MIN_SECONDS = 20
CLIP_MAX_SECONDS = 60
CLIP_LENGTH = "short"           # "short" (15-45s: the setup and the whole reaction) | "standard" (20-60s)
CLIP_LENGTH_PRESETS: dict[str, tuple[int, int]] = {
    "short": (15, 45),
    "standard": (20, 60),
}
# settings saved by older versions that no longer exist -> what they become now
_LEGACY_SETTINGS = {("CLIP_LENGTH", "tiktok_60plus"): "standard", ("CLIP_SHORTCUT", "70"): "60"}


def _migrate_legacy(cfg: dict) -> dict:
    for (k, old), new in _LEGACY_SETTINGS.items():
        if str(cfg.get(k, "")) == old:
            cfg[k] = new
    return cfg


def clip_length_bounds(mode: str | None) -> tuple[int, int]:
    return CLIP_LENGTH_PRESETS.get(str(mode or "").strip().lower(), (CLIP_MIN_SECONDS, CLIP_MAX_SECONDS))
AUDIO_CATCHUP_ENABLED = True    # live streams: also scan the part that happened before the bot started
LIVE_AUDIO_POLL_SECONDS = 10
CATCHUP_BLOCK_SECONDS = 600

# --- Clip download ---
MAX_SOURCE_HEIGHT = 1080
# Closer look (face / motion / on-screen text) is OFF by default: on 29 benchmark streams it changed ~35 picks but
# not their quality (-0.002 Audience Percentile, CI [-0.017, +0.012]; benchmark/closer_look.py, 2026-12-02) and it
# downloads ~14 previews per video. Set the env vars to 1 to try it again.
FACE_REACTIONS = os.environ.get("FLICKCUT_FACE_REACTIONS", "0").strip() == "1"   # VODs: check the streamer's face
MOTION_SIGNAL = os.environ.get("FLICKCUT_MOTION_SIGNAL", "0").strip() == "1"     # VODs: sudden picture changes
OCR_SIGNAL = os.environ.get("FLICKCUT_OCR_SIGNAL", "0").strip() == "1"   # on-screen words (VICTORY, ELIMINATED...)
LIVE_LOOK = os.environ.get("FLICKCUT_LIVE_LOOK", "1").strip() == "1"   # live: face/picture check before clipping
LIVE_NEAR_MARGIN = float(os.environ.get("FLICKCUT_LIVE_NEAR_MARGIN", "0.8"))  # near-misses this far under the bar
FACE_CHECK_MAX = int(os.environ.get("FLICKCUT_FACE_CHECK_MAX", "14"))     # candidates looked at per stream
SENTENCE_PAD_PRE = float(os.environ.get("FLICKCUT_SENTENCE_PAD_PRE", "8"))    # s of extra footage before an auto
SENTENCE_PAD_POST = float(os.environ.get("FLICKCUT_SENTENCE_PAD_POST", "10"))  # clip / after it (whole sentences)
LIVE_EDGE_MARGIN_SECONDS = 4   # extra wait past the clip end so the DVR fragments definitely exist

# --- Captions (captions.py) ---
CAPTION_MODEL = "large-v3-turbo"   # "large-v3-turbo" (best) or "small" (faster on slow PCs)
CAPTIONS_ENGLISH = False           # captions/titles in English: other languages are translated by the offline AI model
CAPTION_LANGUAGE = ""              # "" = detect once per stream; or force e.g. "zh", "en"
CAPTION_STYLE = "classic"          # "classic" | "viral_pop" | "bold_fire" | "clean_minimal"
CUSTOM_VOCAB = ""                  # optional comma-separated streamer names / slang boosted in Whisper
CAPTION_FIXES = ""                 # remembered subtitle corrections, one "wrong => right" per line
HOOK_ENABLED = True                # gameplay layout: show the title in a box at the top
GAMEPLAY_FULLSCREEN = False        # clips without a camera: the game fills the whole Short instead of a framed band
COLD_OPEN = True                   # "start with the peak": the clip opens with ~1.5-2 s of its best moment, then plays
EFFECTS_MODE = "off"               # "off" (clean default; add exact zooms/SFX in Live Edit) | "zoom" | "viral"
WATERMARK_TEXT = ""                # optional badge overlay (set automatically for Free SaaS plan)
SPLIT_BG_VIDEO = ""                # optional satisfying bottom split-screen video loop ID
PERFORMANCE_MODE = "balanced"      # "light" (play games while it clips) | "balanced" | "max" (fastest) - loadctl.py
OUTPUT_QUALITY = "1080p60"         # "720p30" (Free) | "1080p30" | "1080p60" (Pro/Max/Personal)
RETENTION_HOURS = 0                # 12 (Free) | 168 (Pro 7d) | 336 (Max 14d) | 0 (Personal unlimited)

# --- Titles / description (shown in the app for the user to copy when they post) ---
TAGS = ["Shorts", "Livestream", "Highlights", "Gaming", "Clips"]
HYPE_TITLES = [
    "Nobody expected this 💀",
    "Best moment of the stream 🔥",
    "The most chaotic moment of the stream 😂",
    "This stream never disappoints 😳",
    "Wait for it... 👀",
    "I can't believe this happened 😭",
]
HYPE_TITLES_ZH = [
    "這段直接笑死 😂",
    "直播名場面 🔥",
    "沒有人想到會這樣 💀",
    "全場傻眼 😳",
    "等等…這是什麼操作 👀",
    "直接崩潰了 😭",
]
TITLE_SUFFIX = " #Shorts"
PROMO_TEXT = """🔥 Subscribe for more daily stream highlights!"""
CREDIT_SOURCE = True            # add "Clipped from <stream link at timestamp>" to description

# --- Files ---
WORK_DIR = BASE_DIR / "work"                             # temporary downloads / renders
AUDIO_CACHE_DIR = WORK_DIR / "audio"                     # full-stream audio for hype analysis (deleted after)
RENDERED_DIR = BASE_DIR / "output" / "rendered"         # command-line runs without --review
REVIEW_DIR = BASE_DIR / "output" / "review"             # --review: clips waiting for approval in the app
STATE_DIR = BASE_DIR / "state"
BACKGROUNDS_DIR = BASE_DIR / "assets" / "backgrounds"   # optional split-screen bottom loops (.mp4/.webm/.mov)
LOG_FILE = BASE_DIR / "bot.log"
USER_CONFIG_FILE = BASE_DIR / "config.json"             # written by the app's Settings screen

SMART_TITLES = True             # auto-generate a punchy title from the best spoken line in the clip
MAX_LIVE_JOBS = 3               # followed channels clipped live at the same time (each is a full video download)
CLIP_SHORTCUT = "60"            # Ctrl+Alt+C anywhere clips the last N seconds of the live stream ("30", "60", "off")

# Disk space (GB): a live recording stops below LOW_DISK_GB, clips are skipped below MIN_CLIP_DISK_GB
LOW_DISK_GB = 2.0
MIN_CLIP_DISK_GB = 1.0

# Settings the app may override via config.json (name -> type)
USER_SETTINGS = {
    "HYPE_MIN_SCORE": float, "MAX_CLIPS_PER_HOUR": float, "COOLDOWN_SECONDS": int, "CLIP_LENGTH": str,
    "AUDIO_CATCHUP_ENABLED": bool, "CAPTION_MODEL": str, "CAPTION_LANGUAGE": str, "CAPTIONS_ENGLISH": bool, "CAPTION_STYLE": str,
    "CUSTOM_VOCAB": str, "CAPTION_FIXES": str, "EFFECTS_MODE": str, "SPLIT_BG_VIDEO": str,
    "HOOK_ENABLED": bool, "COLD_OPEN": bool, "GAMEPLAY_FULLSCREEN": bool, "SMART_TITLES": bool,
    "PROMO_TEXT": str, "HYPE_TITLES": list, "HYPE_TITLES_ZH": list, "TAGS": list,
    "CREDIT_SOURCE": bool, "MAX_LIVE_JOBS": int, "CLIP_SHORTCUT": str, "PERFORMANCE_MODE": str,
}

_DEFAULTS = {k: (list(globals()[k]) if isinstance(globals()[k], list) else globals()[k]) for k in USER_SETTINGS}

# --- legacy chat-only detector (kept for tests/test_hype.py's baseline comparison) ---
CHAT_WINDOW_SECONDS = 15
HYPE_THRESHOLD = 25
HYPE_MULTIPLIER = 3.0
BASELINE_SECONDS = 600
REACTION_DELAY_SECONDS = 6


def _coerce_setting(val, typ):
    if typ is bool:
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(val)
    if typ is list:
        if isinstance(val, str):
            val = val.splitlines()
        return [str(x).strip() for x in val if str(x).strip()]
    if typ in (int, float):
        try:
            v = typ(val)
        except OverflowError as e:
            raise ValueError("number out of range") from e
        if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
            raise ValueError("NaN/inf")
        return v
    return typ(val)


def load_user_config(config_file: Path | None = None) -> dict:
    """Apply config.json overrides to the module-level settings (or return an isolated dict for a per-user
    config_file without mutating module globals)."""
    cfg_path = Path(config_file) if config_file is not None else USER_CONFIG_FILE
    if config_file is not None and cfg_path.resolve() != USER_CONFIG_FILE.resolve():
        out = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULTS.items()}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                for k, typ in USER_SETTINGS.items():
                    if k in data and data[k] is not None and (data[k] != "" or typ is str):
                        try:
                            v = _coerce_setting(data[k], typ)
                            if typ is list and not v:
                                continue
                            out[k] = v
                        except Exception:
                            pass
            except Exception as e:
                print(f"{cfg_path.name} ignored: {e}")
        return _migrate_legacy(out)
    g = globals()
    for k, v in _DEFAULTS.items():
        g[k] = list(v) if isinstance(v, list) else v
    if USER_CONFIG_FILE.exists():
        try:
            data = json.loads(USER_CONFIG_FILE.read_text(encoding="utf-8"))
            for k, typ in USER_SETTINGS.items():
                if k in data and data[k] is not None and (data[k] != "" or typ is str):
                    try:
                        v = _coerce_setting(data[k], typ)
                        if typ is list and not v:
                            continue
                        g[k] = v
                    except Exception:
                        pass
        except Exception as e:
            print(f"config.json ignored: {e}")
    for (k, old), new in _LEGACY_SETTINGS.items():
        if str(g.get(k, "")) == old:
            g[k] = new
    return {k: g[k] for k in USER_SETTINGS}


def is_youtube_url(url) -> bool:
    u = str(url or "").strip().lower()
    return ("youtube.com" in u or "youtu.be" in u or u.startswith("ytsearch")
            or bool(re.fullmatch(r"[a-z0-9_-]{11}", u)))


def yt_gate(stop=None) -> None:
    """Before one request to YouTube: wait our turn (ytguard.pace), or raise ytguard.YouTubePaused while YouTube
    has paused this connection (asking anyway would only make the pause longer)."""
    import ytguard
    if ytguard.status()["paused"]:
        raise ytguard.YouTubePaused()
    ytguard.pace(stop)


def guarded_ydl(opts: dict, stop=None):
    """yt_dlp.YoutubeDL whose YouTube lookups go through yt_gate, and which starts the pause when YouTube answers
    with its bot check. Other sites are untouched."""
    import yt_dlp
    import ytguard

    class _Guarded(yt_dlp.YoutubeDL):
        def extract_info(self, url, *a, **k):
            if not is_youtube_url(url):
                return super().extract_info(url, *a, **k)
            yt_gate(stop)
            try:
                return super().extract_info(url, *a, **k)
            except Exception as e:
                if ytguard.note_error(e):
                    log.warning("YouTube asked for its bot check - Flickcut pauses YouTube requests for %s",
                                ytguard.left_text(ytguard.status()["left_s"]))
                raise

    return _Guarded(opts)


def net_opts(src: str = "") -> dict:
    """Twitch's and Kick's video servers drop IPv6 connections on some home networks (2026-12-05: 7 of 10 IPv6
    tries were reset, IPv4 10 of 10 fine), so their yt-dlp calls go over IPv4. `src` is a source type or a URL."""
    s = (src or "").lower()
    return {"source_address": "0.0.0.0"} if any(k in s for k in ("twitch", "kick")) else {}


@dataclasses.dataclass(frozen=True)
class JobConfig:
    """Isolated per-job configuration snapshot (removes shared global state for multi-user SaaS jobs)."""
    hype_min_score: float = HYPE_MIN_SCORE
    max_clips_per_hour: float = MAX_CLIPS_PER_HOUR
    cooldown_seconds: int = COOLDOWN_SECONDS
    clip_length: str = CLIP_LENGTH
    clip_min_seconds: int = CLIP_MIN_SECONDS
    clip_max_seconds: int = CLIP_MAX_SECONDS
    audio_catchup_enabled: bool = AUDIO_CATCHUP_ENABLED
    caption_model: str = CAPTION_MODEL
    caption_language: str = CAPTION_LANGUAGE
    captions_english: bool = CAPTIONS_ENGLISH
    caption_style: str = CAPTION_STYLE
    custom_vocab: str = CUSTOM_VOCAB
    caption_fixes: str = CAPTION_FIXES
    effects_mode: str = EFFECTS_MODE
    split_bg_video: str = SPLIT_BG_VIDEO
    output_quality: str = OUTPUT_QUALITY
    retention_hours: int = RETENTION_HOURS
    hook_enabled: bool = HOOK_ENABLED
    cold_open: bool = COLD_OPEN
    gameplay_fullscreen: bool = GAMEPLAY_FULLSCREEN
    watermark_text: str = WATERMARK_TEXT
    smart_titles: bool = SMART_TITLES
    promo_text: str = PROMO_TEXT
    hype_titles: tuple[str, ...] = tuple(HYPE_TITLES)
    hype_titles_zh: tuple[str, ...] = tuple(HYPE_TITLES_ZH)
    tags: tuple[str, ...] = tuple(TAGS)
    credit_source: bool = CREDIT_SOURCE
    user_id: str = "local"
    job_id: str = ""
    scan_from: float = -1.0          # "look only in this part" (seconds into the video); -1 = from the start
    scan_to: float = -1.0            # -1 = to the end

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        for k in ("hype_titles", "hype_titles_zh", "tags"):
            d[k] = list(d[k])
        return d

    @classmethod
    def from_globals(cls, **overrides) -> "JobConfig":
        clip_len_mode = str(overrides.get("clip_length") or CLIP_LENGTH or "standard").strip().lower()
        if clip_len_mode not in CLIP_LENGTH_PRESETS:
            clip_len_mode = "standard"
        def_min, def_max = clip_length_bounds(clip_len_mode)
        base = {
            "hype_min_score": float(HYPE_MIN_SCORE),
            "max_clips_per_hour": float(MAX_CLIPS_PER_HOUR),
            "cooldown_seconds": int(COOLDOWN_SECONDS),
            "clip_length": clip_len_mode,
            "clip_min_seconds": int(def_min if clip_len_mode != "standard" else CLIP_MIN_SECONDS),
            "clip_max_seconds": int(def_max if clip_len_mode != "standard" else CLIP_MAX_SECONDS),
            "audio_catchup_enabled": bool(AUDIO_CATCHUP_ENABLED),
            "caption_model": str(CAPTION_MODEL),
            "caption_language": str(CAPTION_LANGUAGE),
            "captions_english": bool(CAPTIONS_ENGLISH),
            "caption_style": str(CAPTION_STYLE or "classic"),
            "custom_vocab": str(CUSTOM_VOCAB or ""),
            "caption_fixes": str(CAPTION_FIXES or ""),
            "effects_mode": str(EFFECTS_MODE or "off"),
            "split_bg_video": str(SPLIT_BG_VIDEO or ""),
            "output_quality": str(OUTPUT_QUALITY or "1080p60"),
            "retention_hours": int(RETENTION_HOURS or 0),
            "hook_enabled": bool(HOOK_ENABLED),
            "cold_open": bool(COLD_OPEN),
            "gameplay_fullscreen": bool(GAMEPLAY_FULLSCREEN),
            "watermark_text": str(WATERMARK_TEXT or ""),
            "smart_titles": bool(SMART_TITLES),
            "promo_text": str(PROMO_TEXT),
            "hype_titles": tuple(HYPE_TITLES),
            "hype_titles_zh": tuple(HYPE_TITLES_ZH),
            "tags": tuple(TAGS),
            "credit_source": bool(CREDIT_SOURCE),
        }
        base.update({k: v for k, v in overrides.items() if v is not None})
        for k in ("hype_titles", "hype_titles_zh", "tags"):
            if isinstance(base[k], list):
                base[k] = tuple(base[k])
        return cls(**base)

    @classmethod
    def from_dict(cls, data: dict | None) -> "JobConfig":
        if not data:
            return cls.from_globals()
        d = dict(data)
        ftype = {f.name: f.type for f in dataclasses.fields(cls)}
        kw = {}
        # accept either snake_case JobConfig keys or UPPER_CASE USER_SETTINGS keys
        for k, v in d.items():
            lk = k.lower()
            if lk not in ftype or v is None:
                continue
            ts = str(ftype[lk])
            try:
                if lk in ("hype_titles", "hype_titles_zh", "tags"):
                    coerced = tuple(_coerce_setting(v, list))
                    if not coerced:
                        continue
                    kw[lk] = coerced
                elif "bool" in ts:
                    kw[lk] = _coerce_setting(v, bool)
                elif "int" in ts:
                    kw[lk] = _coerce_setting(v, int)
                elif "float" in ts:
                    kw[lk] = _coerce_setting(v, float)
                else:
                    kw[lk] = str(v)
            except Exception:
                pass
        return cls.from_globals(**kw)

    @classmethod
    def from_file(cls, path: str | Path) -> "JobConfig":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


load_user_config()

# =====================================================================================
# Logging / helpers
# =====================================================================================

log = logging.getLogger("shorts")


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates Windows sharing errors when multiple bots share bot.log."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            pass


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = _SafeRotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(fh)
    for noisy in ("urllib3", "faster_whisper", "httpx", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("pytchat").setLevel(logging.CRITICAL)


def resolve_background_path(bg_id: str | None, *, bg_dir: Path | None = None) -> Path | None:
    """Resolve a split-screen background video ID to a safe file inside the user's (or shared) backgrounds folder."""
    bid = re.sub(r"[^a-zA-Z0-9_\-]", "", (bg_id or "").strip())
    if not bid or bid.lower() in ("none", "off"):
        return None
    dirs = [Path(bg_dir)] if bg_dir is not None else []
    if BACKGROUNDS_DIR not in dirs:
        dirs.append(BACKGROUNDS_DIR)
    for d in dirs:
        if not d.exists():
            continue
        for ext in (".mp4", ".webm", ".mov", ".mkv"):
            p = d / f"{bid}{ext}"
            if p.exists() and p.is_file():
                return p
    return None


def cleanup_stale_work(max_age_hours: float = 12.0) -> int:
    """Delete abandoned temporary files in work/, work/audio/, work/uploads/, logs/cfg_*.json,
    and multi-tenant data/users/*/uploads + data/users/*/logs/cfg_*.json."""
    cutoff = time.time() - max_age_hours * 3600.0
    removed = 0
    work_roots = [WORK_DIR, AUDIO_CACHE_DIR, WORK_DIR / "uploads"]
    cfg_dirs = [BASE_DIR / "logs"]
    users_root = BASE_DIR / "data" / "users"
    if users_root.exists():
        for udir in users_root.iterdir():
            if not udir.is_dir():
                continue
            work_roots.append(udir / "uploads")
            cfg_dirs.append(udir / "logs")
    for root in work_roots:
        if not root.exists():
            continue
        for p in root.iterdir():
            if not p.is_file() or p.name.endswith(".lock") or p.name.startswith("."):
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
    for logs_dir in cfg_dirs:
        if not logs_dir.exists():
            continue
        for p in logs_dir.glob("cfg_*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
    import tempfile
    for d in Path(tempfile.gettempdir()).glob("flickcut_render_*"):   # a render cut off by Stop or a crash
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    if WORK_DIR.exists():                       # live recordings left behind by a job that crashed
        for d in WORK_DIR.glob("*_rec"):
            try:
                files = [f for f in d.rglob("*") if f.is_file()]
                newest = max((f.stat().st_mtime for f in files), default=d.stat().st_mtime)
                if newest < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
                    removed += 1
            except OSError:
                pass
    if removed:
        log.info("Cleaned up %d stale temp file(s) from work/", removed)
    return removed


def disk_free_gb(path: Path | None = None) -> float:
    """Free space on the drive that holds Flickcut's data (inf if it can't be read)."""
    p = Path(path or BASE_DIR)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return shutil.disk_usage(p).free / 1e9
    except OSError:
        return float("inf")


def hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def parse_timestamp(text: str | float | int) -> float:
    """Parse flexible timestamps into seconds: '1:23:45', '12:30', '95.5', '1m30s', '1h2m5s'."""
    if isinstance(text, (int, float)):
        v = float(text)
        if not math.isfinite(v) or v < 0:
            raise ValueError("Timestamp must be a finite number >= 0")
        return v
    s = str(text or "").strip().lower()
    if not s:
        raise ValueError("Empty timestamp")
    # 1h2m3s / 2m30s / 45s
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        h = int(m.group(1) or 0)
        mn = int(m.group(2) or 0)
        sc = float(m.group(3) or 0.0)
        return h * 3600 + mn * 60 + sc
    # hh:mm:ss or mm:ss or plain seconds
    parts = s.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid timestamp: {text!r}")
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"Invalid timestamp: {text!r}") from None
    if any(not math.isfinite(v) or v < 0 for v in vals):
        raise ValueError(f"Timestamp must be >= 0: {text!r}")
    if any(v >= 60 for v in vals[1:]):             # 10:75 or 1:99:00 is a typo, not a time
        raise ValueError(f"Invalid timestamp: {text!r}")
    total = 0.0
    for v in vals:
        total = total * 60.0 + v
    if not math.isfinite(total):
        raise ValueError(f"Invalid timestamp: {text!r}")
    return total


def parse_elapsed(text: str) -> float | None:
    """pytchat replay 'elapsedTime' -> seconds. '1:02:03' -> 3723, '-0:05' -> -5."""
    if not text:
        return None
    neg = text.startswith("-")
    try:
        parts = [int(p) for p in text.lstrip("-").split(":")]
    except ValueError:
        return None
    total = 0
    for p in parts:
        total = total * 60 + p
    return -total if neg else float(total)


_ALLOWED_STREAM_DOMAINS = (
    "twitch.tv", "kick.com", "tiktok.com", "x.com", "twitter.com",
)
NO_YOUTUBE = ("YouTube links don't work in Flickcut. Paste a Twitch, Kick, TikTok or X link, or press Upload for a "
              "video on your computer.")
# finished videos only: their lives can't be clipped (no recorder for them)
VOD_ONLY_SOURCES = ("tiktok", "x")
SOURCE_NAMES = {"youtube": "YouTube", "twitch": "Twitch", "kick": "Kick", "tiktok": "TikTok", "x": "X"}


def _validate_public_stream_url(raw_url: str) -> tuple[str, str]:
    """Validate that a remote URL uses http(s), never targets private/loopback/metadata IPs,
    and belongs to an allowed platform (Twitch, Kick, TikTok, X)."""
    if "\\" in raw_url or any(ch.isspace() or ord(ch) < 32 for ch in raw_url):
        raise ValueError("Invalid characters in stream URL")
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http:// and https:// stream links are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Userinfo is not allowed in stream URLs")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid port in stream URL") from None
    if port not in (None, 80, 443):
        raise ValueError("Non-standard ports are not allowed in stream URLs")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in ("localhost", "ip6-localhost"):
        raise ValueError("Localhost and internal URLs are not allowed")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise ValueError("Internal or private IP addresses are not allowed")
    except ValueError as e:
        if "not allowed" in str(e):
            raise

    def on(*ds: str) -> bool:
        return any(host == d or host.endswith("." + d) for d in ds)

    if on("youtube.com", "youtu.be"):
        raise ValueError(NO_YOUTUBE)
    if not on(*_ALLOWED_STREAM_DOMAINS):
        raise ValueError("Only Twitch, Kick, TikTok and X links work here. "
                         "For a video on your computer, press Upload.")

    if on("twitch.tv"):
        return "twitch", "tw"
    if on("kick.com"):
        return "kick", "kk"
    if on("tiktok.com"):
        return "tiktok", "tt"
    return "x", "xx"


def resolve_source(value: str, *, allow_local: bool = True) -> dict:
    """Resolve a Twitch/Kick/TikTok/X link, or (when allow_local=True) a local video file path."""
    raw = (value or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("Enter a Twitch, Kick, TikTok or X link, or choose a local video file")
    # 1. Local file path (ONLY when explicitly permitted, e.g. CLI or /api/jobs/upload)
    if allow_local and not re.match(r"^https?://", raw, re.I):
        try:
            p = Path(raw)
            if p.exists() and p.is_file():
                rp = p.resolve()
                h = hashlib.sha1(str(rp).lower().encode("utf-8")).hexdigest()[:11]
                return {"source_type": "local", "video_id": f"loc_{h}", "url": "", "local_path": rp,
                        "title": rp.stem, "channel": "Local Video"}
        except OSError:
            pass
    # 2. Remote http(s) URL (must pass strict domain & SSRF check first)
    if re.match(r"^https?://", raw, re.I):
        stype, pref = _validate_public_stream_url(raw)
        h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:11]
        return {"source_type": stype, "video_id": f"{pref}_{h}", "url": raw, "local_path": None}
    raise ValueError("That doesn't look like a video link. Paste a Twitch, Kick, TikTok or X link.")


def ffmpeg_exe() -> str:
    return paths.find_tool("ffmpeg", required=True)


def safe_unlink(*paths: Path) -> None:
    for p in paths:
        for _ in range(5):  # Windows may hold a handle for a moment after close()
            try:
                if p and p.exists():
                    p.unlink()
                break
            except PermissionError:
                time.sleep(0.5)
            except OSError as e:
                log.warning("Could not delete %s: %s", p, e)
                break


_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _job_scope(cfg: JobConfig | None) -> str:
    """Unique filesystem prefix per user+job so concurrent users clipping the same stream never collide."""
    uid = re.sub(r"[^A-Za-z0-9_\-]", "_", str(getattr(cfg, "user_id", "") or "local"))[:24]
    jid = re.sub(r"[^A-Za-z0-9_\-]", "_", str(getattr(cfg, "job_id", "") or f"p{os.getpid()}"))[:16]
    return f"{uid}_{jid}"


def decode_audio_16k(path: Path):
    """Any audio/video file -> 16 kHz mono float32 numpy array (via ffmpeg)."""
    import numpy as np

    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
                          "-f", "f32le", "-"], capture_output=True, check=True,
                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=180).stdout
    return np.frombuffer(raw, dtype=np.float32)


# =====================================================================================
# State (so restarts don't re-clip / re-upload the same moments)
# =====================================================================================


class _FileLock:
    """Tiny cross-process lock (the bot and the app both write state files)."""

    def __init__(self, path: Path):
        self.path = path.with_suffix(path.suffix + ".lock")

    def __enter__(self):
        deadline = time.time() + 10
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except (FileExistsError, PermissionError):
                try:   # stale lock from a killed process
                    if time.time() - self.path.stat().st_mtime > 30:
                        os.unlink(self.path)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    return self          # never deadlock the bot over a state file
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            os.close(self.fd)
            os.unlink(self.path)
        except (AttributeError, OSError):
            pass


class State:
    """Per-stream state file. Every write re-reads the file under a cross-process lock and changes only its own
    keys, so a clip the user rejects/approves in the app is never overwritten by the bot (and vice versa)."""

    def __init__(self, video_id: str, *, state_dir: Path | None = None):
        sdir = Path(state_dir) if state_dir is not None else STATE_DIR
        sdir.mkdir(parents=True, exist_ok=True)
        self.path = sdir / f"{video_id}.json"
        self.lock = threading.RLock()
        self.data = {"clips": {}, "vod_analyzed": False, "audio_scanned_to": 0.0}
        self._reload()

    def _reload(self) -> None:
        if self.path.exists():
            try:
                disk = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    self.data.clear()
                    self.data.update(disk)
                self.data.setdefault("clips", {})
            except Exception as e:
                log.warning("State file unreadable (%s)", e)

    def _write(self) -> None:
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
            for _ in range(20):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:      # Windows: the other process is reading it right now
                    time.sleep(0.05)
            os.replace(tmp, self.path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def save(self) -> None:
        with self.lock, _FileLock(self.path):
            local_clips = dict(self.data.get("clips") or {})
            self._reload()
            for k, v in local_clips.items():
                self.data["clips"].setdefault(k, {}).update(v)
            self._write()

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def set(self, key, value) -> None:
        with self.lock, _FileLock(self.path):
            self._reload()
            self.data[key] = value
            self._write()

    def clip_offsets(self) -> list[float]:
        with self.lock:
            self._reload()
            return [float(k) for k in self.data["clips"]]

    def clip_status(self, offset: float) -> str | None:
        with self.lock:
            self._reload()
            return (self.data["clips"].get(f"{offset:.1f}") or {}).get("status")

    def mark_clip(self, offset: float, **info) -> None:
        with self.lock, _FileLock(self.path):
            self._reload()
            c = self.data["clips"].setdefault(f"{offset:.1f}", {})
            for k, v in info.items():
                if v is None:
                    c.pop(k, None)
                else:
                    c[k] = v
            self._write()


# =====================================================================================
# Stream info (yt-dlp) + DVR access
# =====================================================================================


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
_TRANSIENT_NET = ("10054", "10053", "connection aborted", "connection reset", "forcibly closed", "timed out",
                  "temporarily unavailable", "remote end closed", "read timed out", "eof occurred", "503", "502",
                  "closed abruptly", "ssl_error_syscall", "curl: (35)", "curl: (28)", "curl: (56)")


def _is_transient_net_error(e: Exception) -> bool:
    """Network blips worth retrying (connection resets/timeouts, 502/503) - not 'video removed' style errors."""
    m = str(e).lower()
    return any(k in m for k in _TRANSIENT_NET)



def fetch_audio_retrying(url_or_id: str, dest_dir, opts: dict | None, *, cache_key: str, stop_evt=None,
                         tries: int = 4):
    """hype.fetch_audio with patience: a network blip mid-download (yt-dlp keeps the partial file and resumes) is
    retried after 15 / 30 / 45 s instead of ending the whole job with no clips."""
    import hype
    import ytguard

    yt = is_youtube_url(url_or_id)
    for k in range(tries):
        try:
            if yt:
                yt_gate(stop_evt)
            return hype.fetch_audio(url_or_id, dest_dir, opts, cache_key=cache_key)
        except Exception as e:
            if yt and ytguard.note_error(e):
                raise
            if k == tries - 1 or not _is_transient_net_error(e) or (stop_evt is not None and stop_evt.is_set()):
                raise
            wait = 15 * (k + 1)
            log.warning("Audio download was interrupted (%s) - trying again in %d s (%d/%d)",
                        str(e).splitlines()[0][:120], wait, k + 2, tries)
            if stop_evt is not None:
                if stop_evt.wait(wait):
                    raise
            else:
                time.sleep(wait)
    raise RuntimeError("audio download failed")


def network_hint(source_type: str, e: Exception) -> str:
    """Plain-English explanation for connection failures that retries could not get past."""
    if not _is_transient_net_error(e):
        return ""
    site = SOURCE_NAMES.get(source_type, "The video site")
    return (f"{site}'s video server refused the connection. This is usually your network or internet provider "
            f"blocking it. Try again later, or turn on a VPN and retry.")

class Stream:
    """Wraps yt-dlp metadata (YouTube/Twitch/Kick/URL) or a local video file."""

    INFO_TTL = 20 * 60

    def __init__(self, video_id: str, *, url: str | None = None, local_path: Path | None = None,
                 source_type: str = "youtube", cfg: JobConfig | None = None):
        self.video_id = video_id
        self.source_type = source_type
        self.local_path = Path(local_path).resolve() if local_path else None
        self.url = "" if self.local_path else (url or f"https://www.youtube.com/watch?v={video_id}")
        self.cfg = cfg or JobConfig.from_globals()
        self._lock = threading.Lock()
        self._info: dict | None = None
        self._info_at = 0.0
        self.dvr_zero_wall: float | None = None  # wall-clock time of DVR second 0
        self.recorder: "LiveRecorder | None" = None  # Twitch/Kick live: clips are cut from the local recording

    def info(self, force: bool = False) -> dict:
        with self._lock:
            if self.local_path is not None:
                if self._info is None or force:
                    import render
                    pr = render.probe(self.local_path)
                    dur = float(pr.get("v_duration") or pr.get("duration") or 0.0)
                    self._info = {
                        "id": self.video_id, "title": self.local_path.stem, "channel": "Local Video",
                        "duration": dur, "live_status": "not_live", "formats": [], "heatmap": None,
                    }
                    self._info_at = time.time()
                return self._info
            import yt_dlp

            if force or self._info is None or time.time() - self._info_at > self.INFO_TTL:
                opts = {"quiet": True, "no_warnings": True, "retries": 5, "extractor_retries": 3,
                        **net_opts(self.source_type)}
                if self.source_type == "youtube":
                    opts["live_from_start"] = True
                tries = 7 if self.source_type in ("twitch", "kick") else 4
                for attempt in range(tries):
                    try:
                        with guarded_ydl(opts) as ydl:
                            self._info = ydl.extract_info(self.url, download=False)
                        break
                    except Exception as e:
                        # Twitch/Kick servers sometimes drop connections (resets, timeouts): retry those only.
                        # A live stream missed at the start is lost, so try for about a minute before giving up.
                        if attempt == tries - 1 or not _is_transient_net_error(e):
                            raise
                        log.warning("Network hiccup reading %s - retrying", self.source_type)
                        time.sleep(min(15.0, 2.0 * (attempt + 1)))
                self._info_at = time.time()
            return self._info

    @property
    def live_status(self) -> str:
        return self.info().get("live_status") or "not_live"

    @property
    def title(self) -> str:
        return self.info().get("title") or ""

    def is_dvr(self) -> bool:
        return bool(self._dvr_formats())

    def _dvr_formats(self) -> list[dict]:
        return [f for f in self.info().get("formats", [])
                if f.get("url") and f.get("target_duration")
                and f.get("protocol", "").startswith("http_dash_segments")]

    def pick_dvr_formats(self, audio_only_low: bool = False) -> tuple[dict | None, dict]:
        fmts = self._dvr_formats()
        audios = [f for f in fmts if f.get("vcodec") == "none" and str(f.get("acodec", "")).startswith("mp4a")]
        if not audios:
            raise RuntimeError("No DVR audio format available")
        if audio_only_low:
            return None, min(audios, key=lambda f: f.get("abr") or 0)
        audio = max(audios, key=lambda f: f.get("abr") or 0)
        videos = [f for f in fmts if str(f.get("vcodec", "")).startswith("avc1")
                  and (f.get("height") or 0) <= MAX_SOURCE_HEIGHT]
        if not videos:
            raise RuntimeError("No H.264 DVR video format available")
        video = max(videos, key=lambda f: ((f.get("height") or 0), (f.get("fps") or 0)))
        return video, audio

    @staticmethod
    def _request(url: str, headers: dict, method: str = "GET", timeout: int = 30):
        req = urllib.request.Request(url, method=method, headers=headers)
        return urllib.request.urlopen(req, timeout=timeout)

    def head(self) -> dict:
        """Current live edge: returns {'seq', 'seconds', 'wall'} and calibrates dvr_zero_wall."""
        _, audio = self.pick_dvr_formats(audio_only_low=True)
        try:
            with self._request(audio["url"], audio.get("http_headers", {}), "HEAD") as r:
                headers = r.headers
        except urllib.error.HTTPError as e:
            try:
                if e.code < 500 or "X-Head-Seqnum" not in (e.headers or {}):
                    if e.code < 500:
                        self.info(force=True)
                    raise
                headers = e.headers
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        raw_seq = headers.get("X-Head-Seqnum")
        if raw_seq is None:
            raise RuntimeError("Missing X-Head-Seqnum header from DVR head")
        seq = int(raw_seq)
        head_ms = int(headers.get("X-Head-Time-Millis") or seq * audio["target_duration"] * 1000)
        wall = int(headers.get("X-Walltime-Ms") or time.time() * 1000) / 1000
        self.dvr_zero_wall = wall - head_ms / 1000
        return {"seq": seq, "seconds": head_ms / 1000, "wall": wall}

    def fetch_fragments(self, fmt: dict, start_s: float, end_s: float, out_path: Path, append: bool = False) -> float:
        """Download DVR seconds [start_s, end_s) of one DASH format into out_path. Returns actual start_s."""
        from yt_dlp.utils import update_url_query

        td = float(fmt["target_duration"])
        first = max(0, int(start_s // td))
        last = max(first, int((max(start_s, end_s) - 1e-6) // td))
        fmt_lock = threading.Lock()

        def get(sq: int) -> bytes:
            for attempt in range(4):
                with fmt_lock:
                    cur_url = fmt["url"]
                    cur_headers = dict(fmt.get("http_headers", {}))
                try:
                    with self._request(update_url_query(cur_url, {"sq": str(sq)}), cur_headers) as r:
                        ct = (r.headers.get("Content-Type") or "").lower()
                        if ct.startswith(("text/", "application/json")):
                            raise RuntimeError(f"unexpected fragment content-type {ct!r}")
                        data = r.read()
                        if len(data) < 64:
                            raise RuntimeError(f"empty/truncated fragment ({len(data)} bytes)")
                        return data
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403) and attempt < 3:
                        try:
                            with fmt_lock:
                                if fmt["url"] == cur_url:
                                    self.info(force=True)
                                    for nf in self._dvr_formats():
                                        if nf.get("format_id") == fmt.get("format_id"):
                                            fmt["url"] = nf["url"]
                                            if nf.get("http_headers"):
                                                fmt["http_headers"] = nf["http_headers"]
                                            break
                        except Exception:
                            pass
                    if attempt == 3:
                        raise
                    time.sleep(1.5 * (attempt + 1))
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(1.5 * (attempt + 1))
            return b""

        with cf.ThreadPoolExecutor(max_workers=8) as ex:
            parts = list(ex.map(get, range(first, last + 1)))
        with open(out_path, "ab" if append else "wb") as fh:
            for p in parts:
                fh.write(p)
        return first * td


# =====================================================================================
# 1. WHEN - hype moments
# =====================================================================================


@dataclasses.dataclass(order=True)
class ClipEvent:
    offset: float                                         # peak, seconds from stream start
    seq: int = dataclasses.field(compare=True)
    start: float = dataclasses.field(default=-1.0, compare=False)
    end: float = dataclasses.field(default=-1.0, compare=False)
    source: str = dataclasses.field(default="audio", compare=False)
    score: float = dataclasses.field(default=0.0, compare=False)
    kind: str = dataclasses.field(default="", compare=False)
    # seconds of extra footage downloaded before/after the chosen window (auto clips), so the clip can be widened to
    # whole sentences; bounds() then includes them and make_short() treats [pad0, len - pad1] as the chosen window
    pad: tuple = dataclasses.field(default=(0.0, 0.0), compare=False)
    # what the moment finder saw (speech share, laugh/scream/action, quality...): saved with the clip so the user's
    # keep/delete choices can teach taste.py what they like
    features: dict = dataclasses.field(default_factory=dict, compare=False)
    # what viewers wrote around the moment ({"chat": [texts]}), only used to understand the clip (clipcopy.py)
    context: dict = dataclasses.field(default_factory=dict, compare=False)

    def bounds(self) -> tuple[float, float]:
        if self.start >= 0 and self.end > self.start:
            return self.start, self.end
        return max(0.0, self.offset - 30), self.offset + 30


class ClipScheduler:
    """Priority queue (oldest stream moment first) with de-duplication across sources."""

    def __init__(self, state: State, cooldown_seconds: int | None = None):
        self.state = state
        self.cooldown_seconds = COOLDOWN_SECONDS if cooldown_seconds is None else int(cooldown_seconds)
        self.q: queue.PriorityQueue[ClipEvent] = queue.PriorityQueue()
        self.accepted: list[float] = state.clip_offsets()
        self.lock = threading.Lock()
        self.counter = itertools.count()
        self.taste = None                   # taste.Taste for this streamer (live: skip kinds the user throws away)
        self.look = None                    # LiveLook: live moments get a closer look (face / picture) first

    def submit_moment(self, m, source: str, *, looked: bool = False) -> bool:
        """m = layout_types.Moment from hype.py"""
        peak = max(0.0, float(m.peak))
        r = m.reasons or {}
        if source == "live" and not looked and self.look is not None and self.look.add(m, rescue=False):
            return True
        if self.taste is not None and source == "live" and r.get("quality") != "strong":
            f = self.taste.factor(r)
            if f < _taste_mod().LIVE_SKIP_BELOW:
                log.info("Skipping a %s moment at %s - you usually delete these (taste %.2f)",
                         r.get("kind", "?"), hms(peak), f)
                return False
        with self.lock:
            if any(abs(peak - o) < self.cooldown_seconds for o in self.accepted):
                return False
            self.accepted.append(peak)
        feats = {k: r[k] for k in ("speech", "laugh", "scream", "action", "loud_z", "chat_z", "quality", "taste",
                                   "face", "face_emotion", "motion", "ocr", "ocr_words", "audience_peak", "viewers",
                                   "near_miss")
                 if k in r}
        ev = ClipEvent(offset=peak, seq=next(self.counter), start=float(m.start), end=float(m.end),
                       source=source, score=float(m.score), kind=str(r.get("kind", "")), features=feats,
                       context=dict(r.get("context") or {}))
        self.state.mark_clip(peak, status="queued", source=source, score=round(ev.score, 2), kind=ev.kind,
                             start=ev.start, end=ev.end, quality=r.get("quality"))
        self.q.put(ev)
        log.info("🔥 HYPE [%s/%s] at %s (score %.1f, %s) -> clip %s-%s, %d waiting", source, ev.kind or "?",
                 hms(peak), ev.score, r.get("quality", ""), hms(ev.start), hms(ev.end), self.q.qsize())
        return True

    def resubmit(self, ev: ClipEvent) -> None:
        self.q.put(ev)


def _chat_msg(m, t: float) -> dict:
    a = getattr(m, "author", None)
    return {"t": t, "author": getattr(a, "channelId", None), "name": getattr(a, "name", None),
            "text": getattr(m, "message", ""), "type": getattr(m, "type", ""),
            "amount": getattr(m, "amountValue", 0) or 0}


def moment_context(chat: list[dict], comments: list[dict], start: float, end: float, n: int) -> dict:
    """What viewers wrote about one moment, for understanding the clip (clipcopy.py): up to 30 chat lines inside
    [start, end] (longest and most varied first, emote spam last) and up to 8 timestamped comments naming a time
    in it (the time itself removed)."""
    seen, lines = set(), []
    for c in chat or []:
        t = float(c.get("t") or 0.0)
        txt = re.sub(r"\s+", " ", str(c.get("text") or "")).strip()
        if start <= t <= end and txt and txt.lower() not in seen:
            seen.add(txt.lower())
            lines.append(txt[:120])
    lines.sort(key=lambda s: -len(set(s.lower().split())))
    out = {"chat": lines[:30]}
    if comments and n:
        import hype
        com = []
        for c in comments:
            txt = str(c.get("text") or "")
            if any(start - 5 <= t <= end + 5 for t in hype.comment_stamps(txt, n)):
                clean = re.sub(r"\s+", " ", hype._COMMENT_TS_RE.sub("", txt)).strip(" -:")
                if len(clean) >= 3:
                    com.append(clean[:160])
        if com:
            out["comments"] = com[:8]
    return out


CHAT_WINDOW_S = 1800          # a long stream's chat replay is read in parts of this length, side by side
CHAT_WORKERS = 4              # parts read side by side; every request still waits its turn (ytguard.RATE)
CHAT_BUDGET_S = 4 * 60        # never wait longer than this for chat: the clips come from the sound anyway


def _chat_response_check(r) -> None:
    if r.status_code == 429:
        import ytguard
        ytguard.note_error("HTTP Error 429")


def _read_chat_window(video_id: str, start: int, end: float | None, stop: threading.Event,
                      seen: dict, key: int, goal: float = 0.0) -> list[dict]:
    """Chat replay from `start` up to `end` seconds (None = to the end). seen[key] = how far it got. pytchat stops
    quietly when YouTube drops the connection, so a part that ends well before its goal starts again from there."""
    import httpx
    import pytchat
    import ytguard

    msgs: list[dict] = []
    seek = start
    goal = float(end if end is not None else goal or 0.0)
    for attempt in range(8):
        if ytguard.status()["paused"]:
            return msgs
        chat = None
        # pytchat's default HTTP client is ONE object shared by every reader (a default argument), so parallel
        # parts knocked each other's connection down: each part gets its own
        client = httpx.Client(http2=True, event_hooks={"request": [lambda _r: ytguard.pace(stop)],
                                                       "response": [_chat_response_check]})
        try:
            from pytchat.processors.default.processor import DefaultProcessor
            chat = pytchat.create(video_id=video_id, interruptable=False, seektime=seek, client=client,
                                  processor=DefaultProcessor())
            last_item = time.time()
            while chat.is_alive() and not stop.is_set():
                items = getattr(chat.get(), "items", None) or []
                if not items:
                    # streams without chat replay keep pytchat "alive" forever with nothing to give
                    idle_limit = 8.0 if not msgs else 45.0
                    if time.time() - last_item > idle_limit:
                        return msgs
                    time.sleep(0.3)
                    continue
                last_item = time.time()
                for m in items:
                    t = parse_elapsed(getattr(m, "elapsedTime", ""))
                    if t is None or t < start:
                        continue
                    if end is not None and t >= end:
                        seen[key] = end
                        return msgs
                    if t <= seek and msgs and t < msgs[-1]["t"]:
                        continue                 # already have it (a restart begins at the last whole second)
                    msgs.append(_chat_msg(m, t))
                    seek = max(seek, int(t))
                    seen[key] = t
            if stop.is_set() or not goal or seek >= goal - 60 or (not msgs and attempt >= 1):   # no chat replay
                return msgs
            stop.wait(2)                         # dropped early: go on from where it stopped
        except Exception as e:
            log.warning("Chat replay error (%s: %s) - %s", type(e).__name__, e,
                        "retrying" if attempt < 7 else "continuing with what we have")
            stop.wait(3)
        finally:
            if chat is not None:
                try:
                    chat.terminate()
                except Exception:
                    pass
            try:
                client.close()
            except Exception:
                pass
    return msgs


def read_replay_chat(video_id: str, stop: threading.Event, duration: float = 0.0, progress=None,
                     budget_s: float = CHAT_BUDGET_S) -> list[dict]:
    """Whole chat replay of a finished stream (empty list when there is none). A busy chat replays at only ~20x
    speed, so a long stream is read in parts at the same time; progress(frac) reports how much is done, and after
    `budget_s` we go on with what we have instead of keeping the user waiting."""
    import ytguard
    if ytguard.status()["paused"]:
        log.info("Skipping the chat replay: YouTube has paused this connection for a while")
        return []
    duration = float(duration or 0.0)
    n = max(1, min(CHAT_WORKERS, int(math.ceil(duration / CHAT_WINDOW_S)))) if duration > 0 else 1
    edges = [int(duration * k / n) for k in range(n)] + [None]
    seen = {k: float(edges[k]) for k in range(n)}
    quit_evt = threading.Event()

    class _Either:                          # stop on the job's Stop or when the time budget runs out
        def is_set(self):
            return stop.is_set() or quit_evt.is_set()

        def wait(self, s):
            end = time.time() + s
            while time.time() < end and not self.is_set():
                time.sleep(0.2)
            return self.is_set()

    either = _Either()
    t0 = time.time()
    with cf.ThreadPoolExecutor(n) as ex:
        futs = [ex.submit(_read_chat_window, video_id, edges[k], edges[k + 1], either, seen, k, duration)
                for k in range(n)]
        while not all(f.done() for f in futs):
            if progress is not None and duration > 0:
                done = sum(max(0.0, min(seen[k], edges[k + 1] if edges[k + 1] is not None else duration) - edges[k])
                           for k in range(n))
                try:
                    progress(min(1.0, done / duration))
                except Exception:
                    pass
            if time.time() - t0 > budget_s and not quit_evt.is_set():
                log.info("Chat replay is slow - going on with the chat read so far")
                quit_evt.set()
            if stop.wait(1.0):
                quit_evt.set()
        parts = [f.result() for f in futs]
    msgs = [m for part in parts for m in part]
    msgs.sort(key=lambda m: m["t"])
    if progress is not None:
        try:
            progress(1.0)
        except Exception:
            pass
    return msgs



def read_comments(video_id: str, opts: dict | None = None, cap: int = 600) -> list[dict]:
    """Up to `cap` top public comments of a YouTube video as [{text, likes, parent}] - the ones that name a time
    ("12:34 lmao") point at moments viewers liked (hype.comment_signal). Empty list on any failure."""
    import yt_dlp

    o = {"quiet": True, "no_warnings": True, "skip_download": True, "getcomments": True,
         "ignore_no_formats_error": True,
         # top-level comments only: each page of replies is one more request to YouTube
         "extractor_args": {"youtube": {"max_comments": [str(cap), str(cap), "0", "0"], "comment_sort": ["top"]}}}
    o.update(opts or {})
    try:
        with guarded_ydl(o) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False) or {}
    except Exception as e:
        log.info("Comments unavailable (%s) - continuing without them", type(e).__name__)
        return []
    return [{"text": c.get("text") or "", "likes": c.get("like_count") or 0, "parent": c.get("parent") or "root"}
            for c in info.get("comments") or []]


ANALYSIS_VERSION = 2            # 2 = YouTube "most replayed" peaks get first pick


class VodAnalyzer(threading.Thread):
    """Finished stream / VOD / local video: score the whole thing at once and queue the best moments."""

    def __init__(self, stream: Stream, scheduler: ClipScheduler, state: State, stop: threading.Event,
                 max_clips: int | None = None, cfg: JobConfig | None = None):
        super().__init__(name="analyse", daemon=True)
        self.stream, self.scheduler, self.state, self.stop_evt = stream, scheduler, state, stop
        self.max_clips = max_clips
        self.cfg = cfg or stream.cfg
        self.finished = False

    def run(self) -> None:
        import hype

        info = self.stream.info()
        duration = float(info.get("duration") or 0)
        heatmap = info.get("heatmap")
        rng = scan_range(self.cfg, duration)              # "look only in this part": (a, b) seconds, or None
        rng_key = [round(rng[0], 1), round(rng[1], 1)] if rng else None
        if self.state.get("vod_analyzed") and (self.state.get("scan_range") or None) != rng_key:
            log.info("Looking at %s this time - analysing again (clips you already have stay)",
                     f"{hms(rng[0])}-{hms(rng[1])}" if rng else "the whole video")
            self.state.set("vod_analyzed", False)
        # a video analysed before audience peaks led the picks is looked at again; clips it already has are not repeated
        if self.state.get("vod_analyzed") and (not heatmap or int(self.state.get("analysis_version") or 1) >= ANALYSIS_VERSION):
            log.info("This video was analysed before - going on with its clips. To look for moments again from "
                     "the beginning, press Start over on this job.")
            self.finished = True
            return
        audio_path = None
        part_path = None
        chat: list[dict] = []
        comments: list[dict] = []
        clips: list[dict] = []
        delete_audio = True
        prog_last = [0.0, ""]

        def prog(stage: str, frac: float = 0.0) -> None:
            """Where the job is, for the progress bar in the app's Jobs tab (state file -> app.Jobs.summary)."""
            now = time.time()
            if stage == prog_last[1] and now - prog_last[0] < 2.0:
                return
            prog_last[0], prog_last[1] = now, stage
            try:
                self.state.set("progress", {"stage": stage, "frac": round(max(0.0, min(1.0, frac)), 3), "t": now})
            except Exception:
                pass

        dl_frac = {"audio": 0.0, "chat": None}   # YouTube: the sound and the chat download side by side

        def dl_show() -> None:
            a, c = dl_frac["audio"], dl_frac["chat"]
            prog("download", a if c is None else (a + c) / 2)

        def dl_hook(d: dict) -> None:
            if d.get("status") == "finished":
                dl_frac["audio"] = 1.0
                dl_show()
                return
            if d.get("status") != "downloading":
                return
            tot = d.get("total_bytes") or d.get("total_bytes_estimate")
            if tot:
                dl_frac["audio"] = float(d.get("downloaded_bytes") or 0) / float(tot)
            elif d.get("fragment_count"):
                dl_frac["audio"] = float(d.get("fragment_index") or 0) / float(d["fragment_count"])
            else:
                return
            dl_show()

        def chat_prog(f: float) -> None:
            dl_frac["chat"] = f
            dl_show()

        dl_opts = {**net_opts(self.stream.source_type), "progress_hooks": [dl_hook]}
        import platforms as _plats
        is_platform_clip = _plats.is_clip_url(self.stream.url)
        try:
            scope = _job_scope(self.cfg)
            if self.stream.local_path is not None:
                log.info("Listening to the video (%s)...", hms(duration))
                prog("listen", 0.0)
                audio_path = self.stream.local_path
                delete_audio = False
            elif self.stream.source_type != "youtube":
                log.info("Downloading the sound of the %s video (%s)...", self.stream.source_type.title(), hms(duration))
                prog("download", 0.0)
                audio_path = fetch_audio_retrying(self.stream.url, AUDIO_CACHE_DIR, dl_opts,
                                                  cache_key=f"{scope}_{self.stream.video_id}",
                                                  stop_evt=self.stop_evt)
                log.info("Got %.0f MB of audio from %s", audio_path.stat().st_size / 1e6, self.stream.source_type)
            else:
                log.info("Downloading the sound and chat of the whole stream (%s)...", hms(duration))
                prog("download", 0.0)
                with cf.ThreadPoolExecutor(3) as ex:
                    dl_frac["chat"] = 0.0
                    f_chat = ex.submit(read_replay_chat, self.stream.video_id, self.stop_evt, duration, chat_prog)
                    f_com = (ex.submit(read_comments, self.stream.video_id)
                             if hype.RANK_BLEND else None)
                    f_audio = ex.submit(fetch_audio_retrying, self.stream.video_id, AUDIO_CACHE_DIR,
                                        dl_opts, cache_key=f"{scope}_{self.stream.video_id}",
                                        stop_evt=self.stop_evt)
                    chat = f_chat.result()
                    audio_path = f_audio.result()
                    comments = f_com.result() if f_com is not None else []
                log.info("Got %d chat messages, %d comments and %.0f MB of audio; YouTube 'most replayed' data: %s",
                         len(chat), len(comments), audio_path.stat().st_size / 1e6, "yes" if heatmap else "no")
            off = 0.0
            verify = face_verifier(self.stream, self.stop_evt)
            if rng:
                # only the chosen part: cut its sound out and move every signal to the part's own clock
                off = rng[0]
                part_path = cut_audio_part(audio_path, rng[0], rng[1], AUDIO_CACHE_DIR / f"part_{scope}_{self.stream.video_id}")
                audio_path_full, audio_path = audio_path, part_path
                chat, heatmap, clips = shift_signals(chat, heatmap, clips, rng[0], rng[1])
                if comments:
                    comments = []        # their timestamps point into the whole video
                duration = rng[1] - rng[0]
                verify = _shifted_verify(verify, off)
                log.info("Looking for moments only in %s-%s (%s)", hms(rng[0]), hms(rng[1]), hms(duration))
                if delete_audio:
                    safe_unlink(audio_path_full)
            last = [0.0]

            prog("listen", 0.0)

            def progress(t):
                if duration:
                    prog("listen", float(t) / duration)
                if t - last[0] >= 600:
                    last[0] = t
                    log.info("Listening for hype moments... %s / %s", hms(t), hms(duration))

            short_clip_src = (self.stream.local_path is not None or is_platform_clip
                              or self.stream.source_type in VOD_ONLY_SOURCES)
            try:
                feats = hype.file_features(audio_path, progress=progress)
            except RuntimeError as fe:
                low_fe = str(fe).lower()
                if (short_clip_src and 2.0 <= duration <= 90.0
                        and ("no audio" in low_fe or "could not decode any audio" in low_fe
                             or "does not contain any stream" in low_fe)):
                    feats = None
                else:
                    raise
            if feats is None:
                from layout_types import Moment
                end_s = min(duration, 75.0 if is_platform_clip else float(self.cfg.clip_max_seconds))
                log.info("Short silent clip (%.0fs) - auto-editing the entire clip into a vertical Short!", duration)
                moments = [Moment(peak=round(end_s * 0.5, 2), start=0.0, end=round(end_s, 2),
                                  score=5.0, reasons={"kind": "clip" if is_platform_clip else "manual"})]
            elif is_platform_clip and 2.0 <= (duration or float(len(feats.get("rms_db", [])))) <= 75.0:
                import numpy as np
                from layout_types import Moment
                if not duration:
                    duration = float(len(feats.get("rms_db", [])))
                sc = hype.score_timeline(duration=duration, audio=feats)["score"]
                if len(sc) > 2:
                    finite = np.where(np.isfinite(sc), sc, -1e9)
                    lo_i = min(len(sc) - 1, max(0, int(0.8)))
                    hi_i = max(lo_i + 1, min(len(sc), int(max(1.0, duration - 0.8))))
                    pk_idx = lo_i + int(np.argmax(finite[lo_i:hi_i]))
                    peak_t = min(max(0.5, float(pk_idx) + 0.5), max(0.5, duration - 0.5))
                    best_sc = max(5.0, float(finite[pk_idx]))
                else:
                    peak_t, best_sc = duration * 0.5, 5.0
                log.info("Auto-editing %s clip (%.0fs, peak at %s) into a vertical Short!",
                         self.stream.source_type.title(), duration, hms(peak_t))
                moments = [Moment(peak=round(peak_t, 2), start=0.0, end=round(duration, 2),
                                  score=round(best_sc, 2), reasons={"kind": "clip"})]
            else:
                if not duration:
                    duration = float(len(feats.get("rms_db", [])))
                prog("look", 0.0)
                moments = hype.find_moments(duration=duration, chat=chat or None, audio=feats, heatmap=heatmap,
                                            comments=comments or None, clips=clips or None,
                                            max_per_hour=self.cfg.max_clips_per_hour, min_gap=self.cfg.cooldown_seconds,
                                            clip_len=(self.cfg.clip_min_seconds, self.cfg.clip_max_seconds),
                                            min_score=self.cfg.hype_min_score, limit=self.max_clips,
                                            taste=self.scheduler.taste.factor if self.scheduler.taste else None,
                                            verify=verify)
                if not moments and short_clip_src and 2.0 <= duration <= 75.0:
                    from layout_types import Moment
                    end_s = min(duration, 75.0 if is_platform_clip else float(self.cfg.clip_max_seconds))
                    log.info("Short video (%.0fs) - converting the entire clip into a vertical Short!", duration)
                    moments = [Moment(peak=round(end_s * 0.5, 2), start=0.0, end=round(end_s, 2),
                                      score=5.0, reasons={"kind": "clip" if is_platform_clip else "manual"})]
                elif not moments and is_platform_clip and duration > 2.0:
                    import numpy as np
                    from layout_types import Moment
                    sc = hype.score_timeline(duration=duration, audio=feats)["score"]
                    pk_t = float(int(np.nanargmax(sc)) + 0.5) if len(sc) and np.any(np.isfinite(sc)) else duration * 0.5
                    win = min(duration, float(self.cfg.clip_max_seconds))
                    s0 = max(0.0, min(duration - win, pk_t - win * 0.55))
                    moments = [Moment(peak=round(pk_t, 2), start=round(s0, 2), end=round(s0 + win, 2),
                                      score=5.0, reasons={"kind": "clip"})]
                elif not moments:
                    import numpy as np
                    sc = hype.score_timeline(duration=duration, chat=chat or None, audio=feats, heatmap=heatmap)["score"]
                    best_sc = float(np.nanmax(sc)) if len(sc) else 0.0
                    log.warning("No moment reached score %.1f (best %.1f) - try lowering HYPE_MIN_SCORE in Settings",
                                self.cfg.hype_min_score, best_sc)
            log.info("✅ Found %d hype moments in %s of stream", len(moments), hms(duration))
            prog("clips", 0.0)
            ev_src = "clip" if is_platform_clip else ("local" if self.stream.local_path else "stream")
            for m in sorted(moments, key=lambda m: m.peak):
                if chat or comments:
                    m.reasons = {**(m.reasons or {}),
                                 "context": moment_context(chat, comments, float(m.start), float(m.end),
                                                           int(duration or 0))}
                if off:
                    m.peak, m.start, m.end = m.peak + off, m.start + off, m.end + off
                self.scheduler.submit_moment(m, ev_src)
            self.state.set("scan_range", rng_key)
            self.state.set("vod_analyzed", True)
            self.state.set("analysis_version", ANALYSIS_VERSION)
        except Exception as e:
            log.exception("Stream analysis failed: %s", e)
        finally:
            if audio_path is not None and (delete_audio or audio_path == part_path):
                safe_unlink(audio_path)
            self.finished = True


class LiveChat(threading.Thread):
    """Live chat -> LiveHype (stream-time = message wall time - DVR zero)."""

    def __init__(self, stream: Stream, lh, stop: threading.Event):
        super().__init__(name="chat", daemon=True)
        self.stream, self.lh, self.stop_evt = stream, lh, stop
        self.finished = False
        self.messages = 0

    def run(self) -> None:
        import pytchat

        while not self.stop_evt.is_set() and not self.finished:
            chat = None
            try:
                chat = pytchat.create(video_id=self.stream.video_id, interruptable=False)
                log.info("Live chat connected")
                while chat.is_alive() and not self.stop_evt.is_set():
                    items = chat.get().items
                    if not items:
                        time.sleep(1.0)
                        continue
                    zero = self.stream.dvr_zero_wall
                    if zero is None:
                        continue
                    for m in items:
                        self.lh.feed_chat(_chat_msg(m, m.timestamp / 1000 - zero))
                        self.messages += 1
                if self.stream.info(force=True).get("live_status") != "is_live":
                    log.info("Live chat ended - stream is no longer live")
                    self.finished = True
            except Exception as e:
                import ytguard
                ytguard.note_error(e)
                log.warning("Live chat error: %s: %s - retrying in 15s", type(e).__name__, e)
                self.stop_evt.wait(15)
                while ytguard.status()["paused"] and not self.stop_evt.is_set():
                    self.stop_evt.wait(60)
            finally:
                if chat is not None:
                    try:
                        chat.terminate()
                    except Exception:
                        pass


class LiveAudio(threading.Thread):
    """Follows the live DVR audio, feeds LiveHype, and queues moments as LiveHype decides them."""

    WARMUP_SECONDS = 2100     # LiveHype needs ~35 min of history for its baselines

    def __init__(self, stream: Stream, scheduler: ClipScheduler, lh, stop: threading.Event, start_edge: float):
        super().__init__(name="live", daemon=True)
        self.stream, self.scheduler, self.lh, self.stop_evt = stream, scheduler, lh, stop
        self.pos = max(0.0, start_edge - self.WARMUP_SECONDS)
        self.finished = False

    def run(self) -> None:
        tmp = WORK_DIR / f"{_job_scope(self.stream.cfg)}_{self.stream.video_id}_live_audio.m4a"
        log.info("Live hype detection running (warming up on the last %d min)", int(self.WARMUP_SECONDS // 60))
        fails = 0
        while not self.stop_evt.is_set():
            try:
                edge = self.stream.head()["seconds"] - 1
                while edge - self.pos >= 5 and not self.stop_evt.is_set():
                    end = min(edge, self.pos + CATCHUP_BLOCK_SECONDS)
                    _, af = self.stream.pick_dvr_formats(audio_only_low=True)
                    actual_start = self.stream.fetch_fragments(af, self.pos, end, tmp)
                    x = decode_audio_16k(tmp)
                    if len(x):
                        self.lh.feed_audio(actual_start, x)
                        self.pos = actual_start + len(x) / 16000
                    else:
                        self.pos = end
                for m in self.lh.poll(edge):
                    self.scheduler.submit_moment(m, "live")
                if self.scheduler.look is not None:
                    for m in self.lh.take_near():
                        self.scheduler.look.add(m, rescue=True)
                try:
                    write_live_meter(self.scheduler, self.lh, edge)
                except Exception as e:
                    log.debug("live meter: %s", e)
                fails = 0
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code in (403, 404):
                    try:
                        cur_edge = self.stream.head()["seconds"] - 1
                    except Exception:
                        cur_edge = 0.0
                    if cur_edge - self.pos > 120:
                        self.pos = min(max(0.0, cur_edge - 30), self.pos + CATCHUP_BLOCK_SECONDS)
                        log.warning("Live audio %s outside DVR window - advancing to %s", e.code, hms(self.pos))
                        fails = 0
                        continue
                fails += 1
                try:
                    status = self.stream.info(force=True).get("live_status")
                except Exception:
                    status = "is_live"
                if status != "is_live":
                    log.info("Stream ended - deciding the last moments")
                    for m in self.lh.flush():
                        self.scheduler.submit_moment(m, "live")
                    break
                log.warning("Live audio error (%s) - retrying", str(e)[:150])
                if fails > 30:
                    log.error("Live audio keeps failing - giving up")
                    break
            finally:
                safe_unlink(tmp)
            self.stop_evt.wait(LIVE_AUDIO_POLL_SECONDS)
        self.finished = True


METER_SECONDS, METER_COLS = 90, 45


def write_live_meter(scheduler: "ClipScheduler", lh, edge: float) -> None:
    """Save the last 90 s of hype scores (45 columns, max per 2 s) for the app's live hype meter."""
    ls = getattr(lh, "last_scores", None)
    if not ls or ls.get("score") is None or len(ls["score"]) == 0:
        return
    import numpy as np

    raw = np.asarray(ls["score"], dtype=np.float32)
    fin = np.flatnonzero(np.isfinite(raw))
    if not len(fin):
        return
    sc = np.nan_to_num(raw[:fin[-1] + 1], nan=0.0)      # the newest seconds aren't scored yet: end at the last one
    za = ls.get("z_audio")
    za = np.nan_to_num(np.asarray(za, dtype=np.float32)[:len(sc)], nan=0.0) if za is not None else np.zeros_like(sc)
    end = int(ls["t0"]) + len(sc)
    start = end - METER_SECONDS
    step = METER_SECONDS // METER_COLS
    thr = float(getattr(lh, "min_score", 3.2)) or 3.2
    cols, hot, clips = [], [], []
    with scheduler.lock:
        accepted = list(scheduler.accepted)
    for c in range(METER_COLS):
        a, b = start + c * step, start + (c + 1) * step
        i0, i1 = max(0, a - int(ls["t0"])), max(0, b - int(ls["t0"]))
        seg, zseg = sc[i0:i1], za[i0:i1]
        v = float(seg.max()) if len(seg) else 0.0
        z = float(zseg.max()) if len(zseg) else 0.0
        # dot height: the louder of "how clip-worthy" (score vs threshold) and "how excited the audio is" (z vs normal)
        cols.append(round(min(1.0, max((max(0.0, v) / thr) ** 0.5, max(0.0, z) / 3.0)), 2))
        hot.append(v >= thr)
        clips.append(any(a <= o < b for o in accepted))
    scheduler.state.set("live_meter", {"t": time.time(), "cols": cols, "hot": hot, "clips": clips,
                                       "end": end, "edge": round(float(edge), 1)})


from live_recorder import ClipNowWatcher, LiveLook, LiveRecorder, LiveRecordingAudio


class DvrCatchUp(threading.Thread):
    """Live stream: streams the earlier DVR audio in 10-minute blocks through LiveHype so past hype clips
    start appearing within ~30 seconds instead of waiting for hours of audio to download first."""

    MAX_DVR_SECONDS = 11.5 * 3600    # YouTube live DVR keeps at most ~12 hours

    def __init__(self, stream: Stream, scheduler: ClipScheduler, state: State, stop: threading.Event, until: float,
                 cfg: JobConfig | None = None):
        super().__init__(name="catchup", daemon=True)
        self.stream, self.scheduler, self.state, self.stop_evt = stream, scheduler, state, stop
        self.until = until
        self.cfg = cfg or stream.cfg
        self.finished = False

    def run(self) -> None:
        import hype

        tmp = WORK_DIR / f"{_job_scope(self.cfg)}_{self.stream.video_id}_catchup_blk.m4a"
        if self.until < 120 or self.state.get("catchup_done"):
            self.finished = True
            return
        dvr_floor = max(0.0, self.until - self.MAX_DVR_SECONDS)
        pos = max(float(self.state.get("audio_scanned_to", 0.0)), dvr_floor)
        lh = hype.LiveHype(max_per_hour=self.cfg.max_clips_per_hour, min_gap=self.cfg.cooldown_seconds,
                           clip_len=(self.cfg.clip_min_seconds, self.cfg.clip_max_seconds),
                           min_score=self.cfg.hype_min_score)
        found = 0
        decoded_s = 0.0
        max_sc = 0.0
        log.info("Catch-up: scanning %s -> %s in 10-min blocks (clips appear as they are found)",
                 hms(pos), hms(self.until))
        try:
            while pos < self.until and not self.stop_evt.is_set():
                end = min(self.until, pos + CATCHUP_BLOCK_SECONDS)
                try:
                    _, af = self.stream.pick_dvr_formats(audio_only_low=True)
                    actual_start = self.stream.fetch_fragments(af, pos, end, tmp, append=False)
                    x = decode_audio_16k(tmp)
                    if len(x):
                        decoded_s += len(x) / 16000.0
                        lh.feed_audio(actual_start, x)
                        for m in lh.poll(end):
                            if self.scheduler.submit_moment(m, "catch-up"):
                                found += 1
                        if lh.last_scores and len(lh.last_scores.get("score", [])):
                            import numpy as np
                            max_sc = max(max_sc, float(np.nanmax(lh.last_scores["score"])))
                except urllib.error.HTTPError as e:
                    if e.code not in (403, 404):
                        raise
                    log.warning("DVR %s-%s not available (%s) - outside the DVR window", hms(pos), hms(end), e.code)
                finally:
                    safe_unlink(tmp)
                pos = end
                self.state.set("audio_scanned_to", pos)
                log.info("Catch-up scanned %s / %s (%d clips queued)", hms(pos), hms(self.until), found)
            if self.stop_evt.is_set():
                return
            for m in lh.flush():
                if self.scheduler.submit_moment(m, "catch-up"):
                    found += 1
            if found == 0 and (self.until - dvr_floor) >= 3600:
                log.warning("Catch-up found 0 moments across %s (decoded %.0fs, max score %.2f) - will retry on restart",
                            hms(self.until - dvr_floor), decoded_s, max_sc)
            else:
                log.info("✅ Catch-up done: found %d hype moments before the bot started (max score %.2f)", found, max_sc)
                self.state.set("catchup_done", True)
        except Exception as e:
            log.exception("Catch-up failed: %s", e)
        finally:
            safe_unlink(tmp)
            self.finished = True


class HypeDetector:
    """LEGACY chat-velocity detector, kept only as the baseline in tests/test_hype.py."""

    def __init__(self, window: float, threshold: int, cooldown: float):
        self.window, self.threshold, self.cooldown = window, threshold, cooldown
        self.times: collections.deque[float] = collections.deque()
        self.history: collections.deque[float] = collections.deque()
        self.last_trigger = -1e9

    def feed(self, t: float) -> int | None:
        self.times.append(t)
        self.history.append(t)
        while self.times and self.times[0] < t - self.window:
            self.times.popleft()
        while self.history and self.history[0] < t - BASELINE_SECONDS:
            self.history.popleft()
        span = max(self.window, min(BASELINE_SECONDS, t - self.history[0]))
        baseline = len(self.history) / span * self.window
        needed = max(self.threshold, HYPE_MULTIPLIER * baseline)
        if len(self.times) >= needed and t - self.last_trigger >= self.cooldown:
            self.last_trigger = t
            return len(self.times)
        return None


# =====================================================================================
# 2. CLIP
# =====================================================================================


def _download_section(stream: Stream, opts: dict) -> None:
    """yt-dlp download of a part of the stream. YouTube: re-use the video details the job already has (fresh for
    20 minutes) instead of asking YouTube again for every clip, which was 2 extra lookups per clip."""
    if stream.source_type == "youtube":
        import copy
        try:
            info = stream.info()
        except Exception:
            info = None
        if info and info.get("formats") and info.get("live_status") not in ("is_live", "is_upcoming", "post_live"):
            try:
                with guarded_ydl(opts) as ydl:
                    ydl.process_ie_result(copy.deepcopy(info), download=True)
                return
            except Exception as e:
                import ytguard
                if ytguard.note_error(e):
                    raise
                log.info("Saved video details didn't work for this part (%s) - asking YouTube again",
                         str(e).splitlines()[0][:120])
    with guarded_ydl(opts) as ydl:
        ydl.download([stream.url])


def download_preview(stream: Stream, start: float, end: float, out: Path) -> Path:
    """A few seconds of picture only (<=720p, no sound, cut at keyframes) - enough to read a face."""
    if stream.local_path is not None:
        subprocess.run([ffmpeg_exe(), "-hide_banner", "-v", "error", "-y", "-ss", f"{max(0.0, start):.3f}",
                        "-i", str(stream.local_path), "-t", f"{max(1.0, end - start):.3f}", "-an",
                        "-vf", "scale=-2:'min(720,ih)'", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                        str(out)], check=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=120)
        return out
    import yt_dlp
    from yt_dlp.utils import download_range_func
    opts = {
        "quiet": True, "no_warnings": True, "noprogress": True,
        **net_opts(stream.source_type),
        "format": "bv*[height<=720][height>=360]/bv*[height<=720]/b[height<=720]/b",
        "download_ranges": download_range_func(None, [(start, end)]),
        "force_keyframes_at_cuts": False,
        "outtmpl": str(out.with_suffix("")) + ".%(ext)s",
        "ffmpeg_location": ffmpeg_exe(), "overwrites": True, "retries": 2, "fragment_retries": 3,
        "socket_timeout": 20,
        "http_headers": {"User-Agent": BROWSER_UA},
        "external_downloader_args": {"ffmpeg_i": ["-user_agent", BROWSER_UA]},
    }
    _download_section(stream, opts)
    if not out.exists():
        got = [p for p in out.parent.glob(out.stem + ".*") if p.suffix in (".mp4", ".mkv", ".webm", ".ts")]
        if not got:
            raise RuntimeError("no preview downloaded")
        return got[0]
    return out


_LAYOUT_WORDS = {"split": "camera on top, game below", "camb": "game on top, camera below",
                 "dualcam": "two cameras", "fullcam": "full camera", "gameplay": "gameplay only", "fit": "whole frame",
                 "fill": "full screen game"}
_EMOTION_KIND = {"happiness": "laugh", "surprise": "scream", "fear": "scream"}


def scan_range(cfg, duration: float = 0.0) -> tuple[float, float] | None:
    """The part of the video to look in, from the job's "only this part" times, or None for the whole video."""
    a = float(getattr(cfg, "scan_from", -1.0) or 0.0)
    b = float(getattr(cfg, "scan_to", -1.0) if getattr(cfg, "scan_to", -1.0) is not None else -1.0)
    a = max(0.0, a)
    if b <= 0 or (duration and b > duration):
        b = float(duration or 0.0)
    if a <= 0 and (not duration or b >= duration):
        return None                                       # the whole video
    if b <= 0 or b - a < 20.0:
        return None
    return a, b


def cut_audio_part(src: Path, a: float, b: float, out_stem: Path) -> Path:
    """The sound of [a, b] as its own file (stream copy, or WAV when copying doesn't work)."""
    src = Path(src)
    ff = shutil.which("ffmpeg") or "ffmpeg"
    try:
        import render
        ff = render._find_tool("ffmpeg")
    except Exception:
        pass
    out = out_stem.with_suffix(src.suffix or ".m4a")
    base = [ff, "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{a:.3f}", "-to", f"{b:.3f}",
            "-i", str(src), "-vn"]
    for args, path in ((["-c:a", "copy"], out), (["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"],
                                                out_stem.with_suffix(".wav"))):
        try:
            r = subprocess.run([*base, *args, str(path)], capture_output=True,
                               timeout=900, creationflags=_NO_WINDOW)
            if r.returncode == 0 and path.exists() and path.stat().st_size > 1000:
                return path
        except (OSError, subprocess.TimeoutExpired):
            pass
        safe_unlink(path)
    raise RuntimeError("Couldn't cut out the chosen part of the video's sound")


def shift_signals(chat, heatmap, clips, a: float, b: float):
    """Chat, audience peaks and viewer clips inside [a, b], moved so that a = 0."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out_chat = []
    for m in chat or []:
        t = num(m.get("t"))
        if t is not None and a <= t <= b:
            out_chat.append({**m, "t": t - a})
    out_hm = []
    for h in heatmap or []:
        s, e = num(h.get("start_time")), num(h.get("end_time"))
        if s is not None and e is not None and e > a and s < b:
            out_hm.append({**h, "start_time": max(0.0, s - a), "end_time": min(b, e) - a})
    out_clips = []
    for c in clips or []:
        t = num(c.get("offset"))
        if t is not None and a <= t <= b:
            out_clips.append({**c, "offset": t - a})
    return out_chat, (out_hm or None), out_clips


def _shifted_verify(verify, off: float):
    """face_verifier() looks at the real video: give it the moments on the video's clock, then move them back."""
    if verify is None or not off:
        return verify

    def run(pool):
        for m in pool:
            m.peak, m.start, m.end = m.peak + off, m.start + off, m.end + off
        try:
            return verify(pool)
        finally:
            for m in pool:
                m.peak, m.start, m.end = m.peak - off, m.start - off, m.end - off
    return run


def face_verifier(stream: Stream, stop_evt: threading.Event | None = None):
    """hype.find_moments(verify=...) for a finished stream / local video: a closer look at each candidate. Downloads
    ~12 s of picture around it and scores
      * how hard the streamer's face reacts (facecam.reaction_score -> reasons["face"]); gameplay-only streams are
        noticed on the first few candidates and the face part is skipped
      * how suddenly the picture changes - explosions, flashes, fast turns, cuts (facecam.motion_score ->
        reasons["motion"])"""
    if not (FACE_REACTIONS or MOTION_SIGNAL or OCR_SIGNAL) or stream.recorder is not None:
        return None

    def verify(pool):
        import shutil as _sh

        import facecam
        cands = [m for m in pool if "audience_peak" not in m.reasons and "viewers" not in m.reasons][:FACE_CHECK_MAX]
        if not cands:
            return
        tmp = WORK_DIR / f"faces_{stream.video_id}_{os.getpid()}"
        tmp.mkdir(parents=True, exist_ok=True)
        faces_on = [FACE_REACTIONS]

        def one(m):
            if stop_evt is not None and stop_evt.is_set():
                return None, None
            a = max(0.0, m.peak - 7.0)
            try:
                got = download_preview(stream, a, m.peak + 5.0, tmp / f"p{int(m.peak)}.mp4")
            except Exception as e:
                log.debug("closer look at %s failed: %s", hms(m.peak), e)
                return None, None
            face = facecam.reaction_score(got) if faces_on[0] else None
            motion = facecam.motion_score(got) if MOTION_SIGNAL else None
            if OCR_SIGNAL:
                _apply_screen_text(m, got, m.peak - a)
            return face, motion

        t0 = time.time()
        try:
            with cf.ThreadPoolExecutor(3) as ex:
                res = list(ex.map(one, cands[:3]))
                if faces_on[0] and not any(f for f, _ in res):
                    faces_on[0] = False
                    log.info("No facecam face found in the first candidates - skipping facial reactions")
                    if not (MOTION_SIGNAL or OCR_SIGNAL):
                        return
                res += list(ex.map(one, cands[3:]))
        finally:
            _sh.rmtree(tmp, ignore_errors=True)
        if faces_on[0] and sum(1 for f, _ in res if f) < max(2, len(cands) // 2):
            faces_on[0] = False
            log.info("A face showed up in only a few candidates (not a facecam) - ignoring facial reactions")
        n_face = n_motion = 0
        for m, (face, motion) in zip(cands, res):
            if motion:
                n_motion += 1
                m.reasons["motion"] = motion["motion"]
                if motion["motion"] >= 0.6 and m.reasons.get("kind") in ("audio", "loud"):
                    m.reasons["kind"] = "action"
            if face and faces_on[0]:
                n_face += 1
                m.reasons["face"] = face["react"]
                m.reasons["face_emotion"] = face["emotion"]
                if face["react"] >= 0.5 and m.reasons.get("kind") in ("audio", "loud", "chat", "action")                         and face["emotion"] in _EMOTION_KIND:
                    m.reasons["kind"] = _EMOTION_KIND[face["emotion"]]
        texts = [f"{', '.join(m.reasons['ocr_words'])} at {hms(m.peak)}" for m in cands if m.reasons.get("ocr")]
        if texts:
            log.info("On-screen events: %s", "; ".join(texts[:6]))
        best_f = max((m for m in cands if "face" in m.reasons), key=lambda m: m.reasons["face"], default=None)
        best_m = max((m for m in cands if "motion" in m.reasons), key=lambda m: m.reasons["motion"], default=None)
        log.info("Looked closer at %d candidates in %.0fs: face on %d%s, picture on %d%s", len(cands),
                 time.time() - t0, n_face,
                 f" (biggest reaction {best_f.reasons['face']:.2f} {best_f.reasons['face_emotion']} at {hms(best_f.peak)})"
                 if best_f else "", n_motion,
                 f" (most action {best_m.reasons['motion']:.2f} at {hms(best_m.peak)})" if best_m else "")

    return verify


def _apply_screen_text(m, video: Path, peak_t: float) -> None:
    """screentext.screen_events on a candidate preview -> reasons["ocr"] / ["ocr_words"] (+ kind "action" for a
    win / kill / death on screen)."""
    try:
        import screentext
        hit = screentext.screen_events(video, peak_t=peak_t)
    except Exception as e:
        log.debug("screen text at %s failed: %s", hms(m.peak), e)
        return
    if not hit or not hit["ocr"]:
        return
    m.reasons["ocr"] = hit["ocr"]
    m.reasons["ocr_words"] = hit["words"]
    if hit["what"] in ("win", "kill", "death") and m.reasons.get("kind") in ("audio", "loud", "chat"):
        m.reasons["kind"] = "action"


def download_clip(stream: Stream, start: float, end: float, out: Path, *, fast_cut: bool = False) -> Path:
    if stream.recorder is not None:
        stream.recorder.cut(start, end, out)
        if not out.exists() or out.stat().st_size < 10_000:
            raise RuntimeError("Recorded clip is empty")
        return out
    """Download (or locally slice) only [start, end] of the stream into out (.mp4)."""
    if stream.local_path is not None:
        dur = max(1.0, float(end - start))
        cmd = [ffmpeg_exe(), "-hide_banner", "-v", "error", "-y", "-ss", f"{max(0.0, start):.3f}",
               "-i", str(stream.local_path), "-t", f"{dur:.3f}"]
        if not fast_cut:
            r = subprocess.run(cmd + ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                                      "-c:a", "aac", "-b:a", "192k", str(out)],
                               stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=300)
        else:
            r = subprocess.run(cmd + ["-c", "copy", str(out)],
                               stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=300)
        if r.returncode != 0 or not out.exists() or out.stat().st_size < 10_000:
            subprocess.run(cmd + ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
                                  "-c:a", "aac", "-b:a", "160k", str(out)],
                           check=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=300)
    elif stream.is_dvr():
        video_fmt, audio_fmt = stream.pick_dvr_formats()
        v_tmp, a_tmp = out.with_suffix(".v.mp4"), out.with_suffix(".a.m4a")
        try:
            v_start = stream.fetch_fragments(video_fmt, start, end, v_tmp)
            a_start = stream.fetch_fragments(audio_fmt, start, end, a_tmp)
            v_ss = max(0.0, start - v_start)
            a_ss = max(0.0, start - a_start)
            dur_s = max(1.0, end - start)
            subprocess.run([ffmpeg_exe(), "-v", "error", "-y",
                            "-ss", f"{v_ss:.3f}", "-i", str(v_tmp),
                            "-ss", f"{a_ss:.3f}", "-i", str(a_tmp),
                            "-map", "0:v:0", "-map", "1:a:0", "-t", f"{dur_s:.3f}", "-c", "copy", str(out)],
                           check=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, timeout=180)
        finally:
            safe_unlink(v_tmp, a_tmp)
    else:
        import yt_dlp
        from yt_dlp.utils import download_range_func

        try:
            src_dur = float(stream.info().get("duration") or 0.0)
        except Exception:
            src_dur = 0.0
        whole_clip = start <= 0.1 and src_dur > 0 and end >= src_dur - 0.5
        opts = {
            "quiet": True, "no_warnings": True, "noprogress": True,
            **net_opts(stream.source_type),
            "format": (f"bv*[vcodec^=avc1][height<={MAX_SOURCE_HEIGHT}]+ba[ext=m4a]/"
                       f"b[ext=mp4][height<={MAX_SOURCE_HEIGHT}]/bv*[height<={MAX_SOURCE_HEIGHT}]+ba/b"),
            "merge_output_format": "mp4",
            "outtmpl": str(out.with_suffix("")) + ".%(ext)s",
            "ffmpeg_location": ffmpeg_exe(),
            "overwrites": True,
            "retries": 5, "fragment_retries": 10,
            # Kick's video CDN resets connections from non-browser clients; ffmpeg (used for section cuts)
            # otherwise identifies itself as "Lavf"
            "http_headers": {"User-Agent": BROWSER_UA},
            "external_downloader_args": {"ffmpeg_i": ["-user_agent", BROWSER_UA]},
        }
        if not whole_clip:
            opts["download_ranges"] = download_range_func(None, [(start, end)])   # == --download-sections
            opts["force_keyframes_at_cuts"] = not fast_cut
        _download_section(stream, opts)
        if not out.exists():
            cands = [p for p in out.parent.glob(out.stem + ".*") if p.suffix in (".mp4", ".mkv", ".webm")]
            if not cands:
                raise RuntimeError("yt-dlp produced no file")
            cands[0].rename(out)
    if not out.exists() or out.stat().st_size < 10_000:
        raise RuntimeError("Downloaded clip is empty")
    return out


# =====================================================================================
# 3-5. WHERE / WHAT / RENDER
# =====================================================================================


def plan_to_dict(plan) -> dict:
    """Compact, JSON-safe copy of a LayoutPlan for the stream state (used as facecam's `prior`)."""
    box = lambda b: None if b is None else {"x": int(b.x), "y": int(b.y), "w": int(b.w), "h": int(b.h)}
    dbg = plan.debug or {}
    return {"mode": plan.mode, "src_w": plan.src_w, "src_h": plan.src_h, "cam": box(plan.cam),
            "face": box(plan.face), "cam2": box(getattr(plan, "cam2", None)),
            "face2": box(getattr(plan, "face2", None)), "content_focus_x": plan.content_focus_x,
            "confidence": plan.confidence, "face_kind": plan.face_kind,
            "debug": {k: dbg[k] for k in ("stream", "cam_quality", "cam_presence", "dualcam") if k in dbg}}


def plan_from_dict(d: dict | None):
    if not d:
        return None
    from layout_types import Box, LayoutPlan

    box = lambda b: None if not b else Box(int(b["x"]), int(b["y"]), int(b["w"]), int(b["h"]))
    try:
        return LayoutPlan(mode=d["mode"], src_w=int(d["src_w"]), src_h=int(d["src_h"]), cam=box(d.get("cam")),
                          face=box(d.get("face")), cam2=box(d.get("cam2")), face2=box(d.get("face2")),
                          content_focus_x=d.get("content_focus_x"),
                          confidence=float(d.get("confidence") or 0), face_kind=d.get("face_kind") or "none",
                          debug=dict(d.get("debug") or {}))
    except Exception:
        return None


_KIND_EMOJI = {"laugh": "😂", "scream": "😱", "action": "💥", "chat": "🔥", "loud": "🔥", "audio": "🔥"}
_KIND_TITLES_EN = {
    "laugh": ["This had everyone dying 😂", "Couldn't stop laughing at this 😂", "Funniest moment of the stream 😭"],
    "scream": ["That reaction was unreal 😱", "Wait for that scream 😭", "Pure chaos right here 💀"],
    "action": ["Insane timing 💥", "No way that just happened 🔥", "Wait for it... 👀"],
    "chat": ["Chat went absolutely wild 🔥", "Everyone lost it at this moment 😂", "Peak stream energy 💀"],
}
_KIND_TITLES_ZH = {
    "laugh": ["這段直接笑死 😂", "笑到停不下來 😭", "全場笑翻 😂"],
    "scream": ["這反應太真實了 😱", "直接破音尖叫 😭", "現場大失控 💀"],
    "action": ["這操作太扯了 🔥", "等等…發生什麼事 👀", "神轉折名場面 💥"],
    "chat": ["聊天室直接暴動 🔥", "全場傻眼 😳", "沒有人想到會這樣 💀"],
}


_KIND_TITLES_NAMED_EN = {
    "laugh": ["{name} couldn't stop laughing 😂", "{name} lost it at this 😭", "This had {name} crying laughing 😂"],
    "scream": ["{poss} reaction was unreal 😱", "{name} was NOT ready for this 😱", "{name} screamed so loud 💀"],
    "action": ["No way {name} just did this 🔥", "{name} pulled this off 💥", "Wait for {poss} reaction 👀"],
    "chat": ["{poss} chat went wild 🔥", "Everyone lost it at {name} 😂", "Peak {name} moment 💀"],
    "": ["Peak {name} moment 🔥", "{name} never disappoints 😳", "Classic {name} moment 💀"],
}
# Viewer-style commentary ("nah {name} is wild 😭"): how clippers actually caption Shorts. Used for most clips; a
# spoken quote only wins sometimes, and only when it is short and punchy (a whole quoted sentence reads cringe).
_COMMENT_TITLES_EN = {
    "laugh": ["nah {name} is wild 😭", "{name} can't be serious 😂", "{name} had me crying 💀",
              "bro {name} is too funny 😭", "why is {name} like this 😂", "{name} really said that 💀"],
    "scream": ["{name} was not ready 😭", "nah why did {name} scream like that 💀", "{name} almost fell off the chair 😱",
               "{name} got so scared 😭", "{poss} reaction is crazy 😱"],
    "action": ["nah {name} is cracked 🔥", "{name} really did that 😳", "how did {name} pull that off 💀",
               "{name} is different 🔥", "nobody does it like {name} 😤"],
    "chat": ["{name} said WHAT 😭", "chat could not believe this 💀", "nah this is crazy 😭",
             "{poss} chat lost it 💀", "{name} went off 😤"],
    "": ["nah {name} is wild 💀", "{name} never misses 🔥", "only {name} 😭", "{name} is crazy for this 💀",
         "this is peak {name} 😭"],
}
_COMMENT_TITLES_NONAME_EN = {
    "laugh": ["nah this is wild 😭", "i can't stop laughing 😂", "bro what is this 💀"],
    "scream": ["nobody was ready for this 😭", "this scream 💀", "nah that reaction 😱"],
    "action": ["nah this is crazy 🔥", "how is this real 😳", "no way that worked 💀"],
    "chat": ["chat could not believe this 💀", "nah this is crazy 😭", "everyone lost it 😭"],
    "": ["nah this is wild 💀", "bro what 😭", "this is crazy 🔥"],
}
QUOTE_TITLE_SHARE = float(os.environ.get("FLICKCUT_QUOTE_TITLE_SHARE", "0.3"))


def _punchy_quote(quote: str | None) -> bool:
    """A quote that works as a title: short and with a reaction in it ("Are you serious?" 😂)."""
    if not quote:
        return False
    body = re.sub(r"^[\"「]|[\"」]\s*\S*$", "", quote).strip()
    return len(body.split()) <= 6 and bool(re.search(r"[?!？！]", body))


def _title_key(t: str) -> str:
    """A title without emoji, punctuation, case or #Shorts: "nah this is wild 💀" and "Nah this is wild 😭" are the same."""
    t = str(t or "").replace(TITLE_SUFFIX.strip(), "").lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", t)).strip()


def _commentary_title(name: str | None, kind: str, used: set) -> str:
    if name:
        pool = [t.format(name=name, poss=_possessive(name)) for t in _COMMENT_TITLES_EN.get(kind, _COMMENT_TITLES_EN[""])]
    else:
        pool = list(_COMMENT_TITLES_NONAME_EN.get(kind, _COMMENT_TITLES_NONAME_EN[""]))
    used_k = {_title_key(u) for u in used}
    return random.choice([t for t in pool if _title_key(t) not in used_k] or pool)


_FILLER = {"uh", "um", "uhh", "umm", "hmm", "like", "yeah", "okay", "ok", "oh", "ah"}


def streamer_name(stream: Stream) -> str | None:
    """Short, title-friendly creator name for titles and hashtags (None for local files / unwieldy names)."""
    if stream.local_path is not None:
        return None
    try:
        info = stream.info()
    except Exception:
        return None
    name = str(info.get("channel") or info.get("uploader") or "").strip()
    name = re.sub(r"[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F]", "", name).strip(" -|·")
    if not name or len(name) > 20 or name.lower() in ("local video", "youtube", "twitch", "kick", "tiktok", "x"):
        return None
    return name


def _possessive(name: str) -> str:
    return f"{name}'" if name.lower().endswith("s") else f"{name}'s"


def _hashtag(text: str) -> str | None:
    t = re.sub(r"[^0-9A-Za-z_\u00C0-\u024F\u4E00-\u9FFF]", "", text)
    return f"#{t}" if 2 <= len(t) <= 30 else None


def _taste_mod():
    import taste
    return taste


def _captions():
    import captions as C                          # heavy import (Whisper); loaded only when a clip is made
    return C


def generate_smart_title(tr, ev: ClipEvent, *, enabled: bool | None = None) -> str | None:
    """A punchy quote title ("Are you serious?" 😂) from the best clean spoken sentence near the hype peak, or None.

    Skips fragments: phrases cut off by the clip's start/end, phrases that begin mid-sentence (Whisper capitalises
    sentence starts), filler-heavy phrases and unsure words. Prefers complete sentences close to the peak."""
    if not (SMART_TITLES if enabled is None else enabled) or tr is None or not getattr(tr, "words", None):
        return None
    words = tr.words
    is_cjk = getattr(tr, "script", "latin") == "cjk"
    clip_len = max(0.0, float(ev.bounds()[1] - ev.bounds()[0]))
    peak_rel = max(0.0, float(ev.offset - ev.bounds()[0]))
    # group words into short phrases separated by pauses > 0.6 s or sentence punctuation
    phrases: list[list] = []
    cur: list = []
    for w in words:
        if cur and (w.start - cur[-1].end > 0.6 or re.search(r"[.?!。？！]$", cur[-1].text.strip())):
            phrases.append(cur)
            cur = []
        cur.append(w)
    if cur:
        phrases.append(cur)

    best_score, best_txt = -1.0, None
    for idx, ph in enumerate(phrases):
        avg_p = sum(float(getattr(w, "prob", 1.0)) for w in ph) / len(ph)
        if avg_p < 0.55:
            continue
        full = "".join(w.text for w in ph).strip() if is_cjk else " ".join(w.text.strip() for w in ph).strip()
        full = re.sub(r"\s+", " ", full)
        ends_sentence = bool(re.search(r"[.?!。？！]$", full))
        # cut off by the clip: starts right at the clip start / runs into the clip end without finishing
        if idx == 0 and ph[0].start < 0.35:
            continue
        if idx == len(phrases) - 1 and clip_len and clip_len - ph[-1].end < 0.35 and not ends_sentence:
            continue
        raw = full.strip(" ,，、.。")
        if _captions().has_slur(raw):
            continue                              # never title a clip with a slur, even masked
        if re.search(r"(\.\.\.|…)\s*\S", raw):
            continue                              # a thought broken off mid-phrase ("currently won't...oh shit")
        if is_cjk:
            n = len(re.sub(r"\s+", "", raw))
            if not (5 <= n <= 18):
                continue
        else:
            ws = raw.split()
            if not (3 <= len(ws) <= 9) or len(raw) > 54:
                continue
            first = re.sub(r"^[^A-Za-z\u00C0-\u024F]+", "", ws[0])
            if first[:1].islower() and first.lower() != "i":
                continue                          # begins mid-sentence ("are you doing now?" of "what are you...")
            bare = [re.sub(r"[^\w']", "", w.lower()) for w in ws]
            if sum(w in _FILLER for w in bare) / len(bare) > 0.4:
                continue
            if len(set(bare)) / len(bare) < 0.6:
                continue                          # chanting / one word repeated ("activos, activos, activos")
        mid = 0.5 * (ph[0].start + ph[-1].end)
        prox = max(0.0, 1.0 - abs(mid - peak_rel) / 15.0)
        punct = 0.6 if re.search(r"[?!？！]", raw) else 0.0
        complete = 0.4 if ends_sentence else 0.0
        sc = 1.5 * prox + punct + complete + 0.5 * avg_p
        if sc > best_score:
            best_score, best_txt = sc, raw
    if not best_txt:
        return None
    if not is_cjk:
        best_txt = best_txt[0].upper() + best_txt[1:]
    emoji = _KIND_EMOJI.get(ev.kind, "🔥")
    return f"「{best_txt}」{emoji}" if is_cjk else f"\"{best_txt}\" {emoji}"


def title_options(name: str | None, kind: str, current: str, *, quote: str | None = None, is_zh: bool = False,
                  used: set | None = None, n: int = 3) -> list[str]:
    """Up to n different titles to choose from in the Studio: the current one, the spoken quote (when there is a
    clean one) and viewer-style comments. Never with a slur; without the #Shorts suffix."""
    out = [current] if current else []
    if quote:
        q = f"{name}: {quote}" if name and not is_zh else quote
        if q not in out:
            out.append(q)
    if not is_zh:
        taken = set(used or ()) | set(out)
        for _ in range(8):
            if len(out) >= n:
                break
            t = _commentary_title(name, kind, taken)
            if _title_key(t) not in {_title_key(o) for o in out}:
                out.append(t)
            taken.add(t)
    return [_captions().mask_slurs(t)[:100 - len(TITLE_SUFFIX)] for t in out[:n]]


_RECENT_TITLES_LOCK = threading.Lock()


def _recent_titles(state: State | None, add: str | None = None) -> list[str]:
    """Titles of the last clips made on this PC, across all streams (recent_titles.json beside the stream states), so
    two clips in the library don't get the same title. With `add`, remembers one more."""
    if state is None:
        return []
    f = state.path.parent / "recent_titles.json"
    with _RECENT_TITLES_LOCK:
        try:
            got = [str(t) for t in json.loads(f.read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError):
            got = []
        if add and add not in got:
            got = (got + [add])[-60:]
            try:
                f.write_text(json.dumps(got, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return got


def clip_frames(video: Path, n: int = 3, width: int = 384) -> list[bytes]:
    """A few JPEG frames (start, middle, end) of a clip, for the model to look at when nobody speaks."""
    try:
        import render
        dur = float(render.probe(video).get("duration") or 0)
        exe = ffmpeg_exe()
    except Exception:
        return []
    if dur <= 0:
        return []
    out = []
    for k in [(i + 1) / (n + 1) for i in range(n)]:
        try:
            b = subprocess.run([exe, "-v", "error", "-ss", f"{dur * k:.2f}", "-i", str(video), "-frames:v", "1",
                                "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                               capture_output=True, timeout=60, creationflags=_NO_WINDOW).stdout
        except (OSError, subprocess.SubprocessError):
            b = b""
        if b:
            out.append(b)
    return out


def _smart_copy(stream: Stream, ev: ClipEvent, tr, name: str | None, used: set, raw: Path | None) -> dict | None:
    """clipcopy.for_clip for a clip being made, or None (no model, nothing understood, or an error)."""
    try:
        import clipcopy
        import llm
        if not llm.available():
            return None
        text = " ".join(str(w.text).strip() for w in (getattr(tr, "words", None) or []))
        frames = clip_frames(raw) if raw is not None and len(text.split()) < 4 and llm.has_vision() else None
        info = {}
        try:
            info = stream.info() or {}
        except Exception:
            pass
        cues = []
        f = ev.features or {}
        if float(f.get("laugh") or 0) > 0.3:
            cues.append("laughing in the audio")
        if float(f.get("scream") or 0) > 0.3:
            cues.append("screaming in the audio")
        ctx = ev.context or {}
        t0 = time.time()
        out = clipcopy.for_clip(text, name=name, used=used, stream_title=str(info.get("title") or ""), kind=ev.kind,
                                cues=cues, chat=list(ctx.get("chat") or []) + list(ctx.get("comments") or []),
                                frames=frames)
        if out:
            log.info("Clip understood in %.1fs: %s", time.time() - t0, out["titles"][0])
        return out
    except Exception as e:
        log.warning("Content-based titles skipped: %s", e)
        return None


def build_metadata(stream: Stream, ev: ClipEvent, language: str = "en", tr=None, state: State | None = None,
                   cfg: JobConfig | None = None, raw: Path | None = None) -> dict:
    cfg = cfg or stream.cfg
    is_zh = str(language).startswith(("zh", "yue"))
    used = set((state.get("used_titles") or []) if state else []) | set(_recent_titles(state))
    name = streamer_name(stream)
    quote = generate_smart_title(tr, ev, enabled=cfg.smart_titles)
    quote0 = quote
    comment = None
    if cfg.smart_titles and not is_zh and not (_punchy_quote(quote) and random.random() < QUOTE_TITLE_SHARE):
        quote = None
        comment = _commentary_title(name, ev.kind, used)
    hook = quote or comment
    if comment:
        title = comment                     # already names the streamer: "nah {name} is wild 😭"
    elif quote and name:
        title = f"{name}：{quote}" if is_zh else f"{name}: {quote}"     # the clipper format: Streamer: "quote" 😂
    else:
        title = quote
    if not title or _title_key(title) in {_title_key(u) for u in used}:
        kind_pool = list((_KIND_TITLES_ZH if is_zh else _KIND_TITLES_EN).get(ev.kind, []))
        base_pool = list((cfg.hype_titles_zh if is_zh and cfg.hype_titles_zh else cfg.hype_titles)
                         or ("Best moment of the stream 🔥",))
        named = []
        if name and not is_zh:
            named = [t.format(name=name, poss=_possessive(name))
                     for t in _KIND_TITLES_NAMED_EN.get(ev.kind, _KIND_TITLES_NAMED_EN[""])]
        used_k = {_title_key(u) for u in used}
        pool = [t for t in (named + named + kind_pool + base_pool) if _title_key(t) not in used_k] or base_pool
        title = random.choice(pool)
        hook = title if not name or name not in title else random.choice(kind_pool or base_pool)
    # titles that fit what the clip is about (small local model + fixed patterns); the lines above stay as fallback
    smart = _smart_copy(stream, ev, tr, name, used, raw) if cfg.smart_titles and not is_zh and tr is not None else None
    if smart:
        title = smart["titles"][0]
        hook = smart["hook"] or hook
    if state is not None:
        used_list = list(state.get("used_titles") or [])
        if title not in used_list:
            used_list.append(title)
            state.set("used_titles", used_list[-30:])
        _recent_titles(state, add=title)
    try:
        title = title.format(count=int(ev.score), window=15)
    except (KeyError, IndexError, ValueError):
        pass
    title = _captions().mask_slurs((title[: 100 - len(TITLE_SUFFIX)] + TITLE_SUFFIX).strip())
    hook = _captions().mask_slurs(hook or "")
    options = title_options(name, ev.kind, title.replace(TITLE_SUFFIX, "").strip(), quote=quote0, is_zh=is_zh,
                            used=used)
    if smart:                                   # content titles first, the usual ones fill the rest
        mine = [_captions().mask_slurs(t)[:100 - len(TITLE_SUFFIX)] for t in smart["titles"]]
        options = list(dict.fromkeys(mine + options))[:max(3, len(mine))]
    tags = list(cfg.tags)
    extra = []
    if name:
        extra.append(_hashtag(name))
        if name not in tags:
            tags.insert(0, name)
    if stream.source_type in ("twitch", "kick"):
        extra.append(f"#{stream.source_type}")
        if stream.source_type.title() not in tags:
            tags.append(stream.source_type.title())
    desc = cfg.promo_text.strip() + "\n\n"
    if cfg.credit_source and stream.local_path is None:
        if stream.source_type == "youtube":
            desc += f"🎥 Clipped from: https://www.youtube.com/watch?v={stream.video_id}&t={int(ev.bounds()[0])}s\n\n"
        elif stream.url:
            desc += f"🎥 Clipped from: {stream.url}\n\n"
    desc += " ".join(["#Shorts", *[t for t in extra if t], "#Highlights", "#Livestream"])
    return {
        "_hook": (hook or "").replace(TITLE_SUFFIX, "").strip(),     # on-screen text: never the streamer name prefix
        "_title_options": options,                                    # the Studio offers these to pick from
        "_label": (smart or {}).get("label") or "",                   # short name for Ranking lists
        "_about": (smart or {}).get("about") or None,                 # what the model understood (clipcopy)
        # title / description / tags the user can copy when they post the clip themselves
        "snippet": {"title": title, "description": desc[:5000], "tags": tags[:15]},
    }


_SENTENCE_END = re.compile(r"[.?!。？！…][\"'”’)）]*$")


def _snap_window_to_words(words, raw_dur: float, peak_rel: float | None = None,
                          min_len: float = 12.0, keep_start: bool = False,
                          keep_end: bool = False) -> tuple[float, float]:
    """Snap an auto-cut clip to real spoken boundaries: no long dead air, and no starting or ending in the middle of
    a sentence when a clean break is close by. The hype peak always stays inside with room around it.
    Returns (trim_start, trim_end) in clip-relative seconds."""
    if not words or raw_dur < min_len + 1.5:
        return 0.0, raw_dur
    first_t = max(0.0, float(words[0].start))
    last_t = min(raw_dur, float(words[-1].end))
    pk = float(peak_rel) if peak_rel is not None else (raw_dur * 0.5)
    t0 = 0.0
    if keep_start:                            # the caller already put the start on a sentence start
        pass
    elif first_t > 1.25:
        cand0 = max(0.0, first_t - 0.35)
        if cand0 <= max(0.0, pk - 2.0):
            t0 = round(cand0, 2)
    elif first_t <= 0.45:                     # speech was already running when the clip began
        for prev, w in zip(words, words[1:]):
            start = float(w.start)
            if start > min(6.0, pk - 3.0):
                break
            if _SENTENCE_END.search(str(prev.text).strip()) or start - float(prev.end) >= 0.6:
                t0 = round(max(0.0, start - 0.12), 2)
                break
    t1 = raw_dur
    if keep_end:                              # the caller already put the end on a sentence end
        pass
    elif raw_dur - last_t > 1.85:
        cand1 = min(raw_dur, max(last_t + 0.65, pk + 1.8))
        if raw_dur - cand1 >= 0.9:
            t1 = round(cand1, 2)
    elif raw_dur - last_t < 0.5 and not _SENTENCE_END.search(str(words[-1].text).strip()):
        floor = max(pk + 2.0, raw_dur - 6.0)  # the last sentence was cut off: end on the previous clean break
        for w, nxt in zip(reversed(words[:-1]), reversed(words[1:])):
            end = float(w.end)
            if end < floor:
                break
            if _SENTENCE_END.search(str(w.text).strip()) or float(nxt.start) - end >= 0.6:
                t1 = round(min(raw_dur, end + 0.25), 2)
                break
    if t1 - t0 < min_len:
        return 0.0, raw_dur
    return t0, t1


def _snap_to_sentences(words, raw_dur: float, core: tuple[float, float], peak_rel: float | None = None,
                       min_len: float = 12.0, max_len: float | None = None) -> tuple[float, float]:
    """Like _snap_window_to_words, for a clip downloaded with extra footage around the chosen window `core`
    (clip-relative seconds). If a sentence is already running where the window starts, start where that sentence
    starts instead (up to the extra footage before); if the window ends mid-sentence, let it finish (up to the extra
    footage after). Then dead air / broken sentences at the new edges are trimmed as usual. Never longer than max_len
    (widening is dropped, end first, when it would be). Returns (trim_start, trim_end) in clip-relative seconds."""
    import types

    a, b = float(core[0]), float(core[1])
    ws = sorted((w for w in words if float(w.end) > float(w.start)), key=lambda w: float(w.start))
    if not ws:
        return a, b

    def clean_break(prev, w) -> bool:            # a sentence starts at w
        return prev is None or bool(_SENTENCE_END.search(str(prev.text).strip())) or float(w.start) - float(prev.end) >= 0.6

    a2 = a
    # speech running at the window start: a word crossing it, or one that ended < 0.6 s before the next one at it
    running = any(float(w.start) < a - 0.05 < float(w.end) for w in ws) or any(
        float(p.end) <= a + 0.05 and float(w.start) >= a - 0.05 and not clean_break(p, w) for p, w in zip(ws, ws[1:]))
    if a > 0.2 and running:
        for i in range(len(ws) - 1, -1, -1):
            w = ws[i]
            if float(w.start) > a:
                continue
            if float(w.start) < 0.15:            # the sentence began before the extra footage: no clean start
                break
            if clean_break(ws[i - 1] if i else None, w):
                a2 = max(0.0, float(w.start) - 0.12)
                break
    b2 = b
    last = [w for w in ws if float(w.start) < b - 0.05]
    if last and b < raw_dur - 0.2 and float(last[-1].end) > b - 0.5 and not _SENTENCE_END.search(str(last[-1].text).strip()):
        j = ws.index(last[-1])
        for k in range(j, len(ws)):
            w, nxt = ws[k], (ws[k + 1] if k + 1 < len(ws) else None)
            if float(w.end) > raw_dur - 0.1:     # the sentence runs past the extra footage: no clean end
                break
            if _SENTENCE_END.search(str(w.text).strip()) or nxt is None or float(nxt.start) - float(w.end) >= 0.6:
                b2 = min(raw_dur, float(w.end) + 0.25)
                break
    if max_len and b2 - a2 > max_len:
        b2 = b if b - a2 <= max_len else b2
        if b2 - a2 > max_len:
            a2 = a
        if b2 - a2 > max_len:
            b2 = b
    # usual dead-air / broken-sentence trim inside the widened window
    inner = [types.SimpleNamespace(start=max(0.0, float(w.start) - a2), end=min(b2, float(w.end)) - a2, text=w.text)
             for w in ws if float(w.end) > a2 + 0.02 and float(w.start) < b2 - 0.02]
    pk = None if peak_rel is None else max(0.0, float(peak_rel) - a2)
    t0, t1 = _snap_window_to_words(inner, b2 - a2, peak_rel=pk, min_len=min_len, keep_start=a2 < a - 0.01,
                                   keep_end=b2 > b + 0.01)
    return round(a2 + t0, 2), round(a2 + t1, 2)


def make_short(stream: Stream, state: State, raw: Path, ev: ClipEvent, out: Path,
               cfg: JobConfig | None = None) -> dict:
    """Camera detection -> subtitles -> word-boundary snap -> ffmpeg render. Returns metadata about the result."""
    import captions as C
    import facecam
    import render
    from layout_types import Transcript, Word

    cfg = cfg or stream.cfg
    u_paths = paths.local_paths()
    tag = out.stem
    ass = WORK_DIR / f"{_job_scope(cfg)}_{tag}.ass"
    try:
        # WHERE: layout, consistent with earlier clips of this stream
        prior = plan_from_dict(state.get("layout_prior"))
        t0 = time.time()
        plan = facecam.analyze_layout(raw, prior=prior)
        state.set("layout_prior", plan_to_dict(plan))
        used = plan
        dbg = plan.debug or {}
        cam_q = float(dbg.get("cam_quality", 1.0))
        is_corner = bool((dbg.get("face_geom") or {}).get("corner"))
        if plan.mode == "split" and (float(dbg.get("cam_presence", 1.0)) < 0.5 or (cam_q < 0.35 and not is_corner)):
            used = dataclasses.replace(plan, mode="gameplay", cam=None)      # cam only briefly visible or weak non-corner
        bg_path = resolve_background_path(cfg.split_bg_video, bg_dir=u_paths.backgrounds_dir)
        geo = render.layout_geometry(used, split_bg=(bg_path is not None))
        layout_name = geo.mode
        saved_plan = used                       # what the Studio gets: the real plan, so every layout stays possible
        if (cfg.gameplay_fullscreen and geo.mode == "gameplay" and bg_path is None
                and used.src_w and used.src_h and used.src_w > used.src_h):
            used = render.full_screen_game(used)
            geo = render.layout_geometry(used)
            layout_name = "fill"
        log.info("Framing: %s%s (%.0fs)", _LAYOUT_WORDS.get(layout_name, geo.mode),
                 f" (camera {used.cam.w}x{used.cam.h} at {used.cam.x},{used.cam.y})" if used.cam else "", time.time() - t0)

        # WHAT: subtitles with the stream's caption profile + selected preset + streamer hotwords
        t0 = time.time()
        prof = state.get("caption_profile")
        fixes = C.parse_word_fixes(cfg.caption_fixes)
        vocab = ", ".join(x for x in [cfg.custom_vocab, *dict.fromkeys(b for _, b in fixes)] if x)
        with loadctl.heavy_slot("subtitles", logger=log):     # 1-2 heavy steps at once across all jobs
            if not prof:
                prof = C.make_profile(stream.title, raw, language=cfg.caption_language or None,
                                      model=cfg.caption_model).to_dict()
            prof["model"] = cfg.caption_model or prof.get("model")
            tr = C.transcribe(raw, profile=prof, hotwords=vocab or None,
                              context_title=stream.title)      # refines/locks the profile in place
            if loadctl.release_whisper_between_clips():
                C.release_models_when_idle()                # idle jobs keep no Whisper model in RAM/VRAM
        if fixes:
            tr.words = C.apply_word_fixes(tr.words, fixes)     # corrections the user asked to remember
        state.set("caption_profile", prof)

        # the same thing said twice (a replay on stream, the streamer re-telling a story): keep only the first clip
        cw = _clip_words(tr.words)
        if ev.source != "manual":
            dup = duplicate_of(cw, list(state.get("clip_words") or []))
            if dup is not None and abs(float(dup.get("t", -1e9)) - ev.offset) > 1:
                raise DuplicateClip(f"says the same as the clip at {hms(float(dup.get('t', 0)))}")
        if cw:
            prev_cw = [e for e in (state.get("clip_words") or []) if abs(float(e.get("t", -1e9)) - ev.offset) > 1]
            state.set("clip_words", (prev_cw + [{"t": round(ev.offset, 1), "w": cw[:200]}])[-40:])

        # English captions (setting): the words were written in the spoken language; translate them for the captions,
        # titles and hook. Cutting/snapping below keeps using the spoken words and their real times.
        tr_cap = tr
        if cfg.captions_english and tr.words and not translate.is_english(tr.language):
            with loadctl.heavy_slot("translating", logger=log):
                en_words = translate.to_english(tr.words, tr.language, context=stream.title or "")
            if en_words:
                tr_cap = Transcript(language="en", words=en_words, script="latin", debug=tr.debug)

        # Zero-edit word-boundary snap: trim awkward leading/trailing dead air on auto-detected clips
        clip_s0, clip_s1 = ev.bounds()
        raw_dur = max(1.0, float((tr.debug or {}).get("clip_len") or (clip_s1 - clip_s0)))
        peak_rel = max(0.0, float(ev.offset - clip_s0))
        pad0, pad1 = (float(p) for p in (ev.pad or (0.0, 0.0)))
        core = (min(pad0, raw_dur - 1.0), max(min(pad0, raw_dur - 1.0) + 1.0, raw_dur - pad1))   # the chosen window
        snap_start, snap_end = core
        if ev.source == "clip" and tr.words:
            # Viewer-made Twitch/Kick clip: keep the viewer's chosen sentences, only trim >1.5s leading/trailing silence
            first_t, last_t = max(0.0, float(tr.words[0].start)), min(raw_dur, float(tr.words[-1].end))
            s0 = round(max(0.0, first_t - 0.35), 2) if first_t > 1.5 else 0.0
            s1 = round(min(raw_dur, last_t + 0.65), 2) if raw_dur - last_t > 2.0 else raw_dur
            if s1 - s0 >= min(6.0, raw_dur * 0.6):
                snap_start, snap_end = s0, s1
        elif ev.source != "manual" and tr.words:
            snap_min = 61.2 if cfg.clip_min_seconds >= 60 else 12.0
            if pad0 > 0 or pad1 > 0:
                snap_start, snap_end = _snap_to_sentences(tr.words, raw_dur, core, peak_rel=peak_rel, min_len=snap_min,
                                                          max_len=float(cfg.clip_max_seconds))
            else:
                snap_start, snap_end = _snap_window_to_words(tr.words, raw_dur, peak_rel=peak_rel, min_len=snap_min)
        snapped = (snap_start > 0.03) or (snap_end < raw_dur - 0.03)
        snap_dur = max(1.0, snap_end - snap_start)
        if snapped:
            ren_words = []
            for w in tr_cap.words:
                if w.end <= snap_start + 0.02 or w.start >= snap_end - 0.02:
                    continue
                ns = max(0.0, float(w.start) - snap_start)
                ne = min(snap_dur, float(w.end) - snap_start)
                if ne - ns >= 0.04:
                    ren_words.append(Word(start=round(ns, 3), end=round(ne, 3), text=w.text, prob=w.prob))
            tr_render = Transcript(language=tr_cap.language, words=ren_words, script=tr_cap.script, debug=tr.debug)
            log.info("Word-boundary snap: %.2fs -> %.2fs (saved %.1fs dead air)",
                     snap_start, snap_end, raw_dur - snap_dur)
        else:
            tr_render = tr_cap

        preset_name = (cfg.caption_style or "classic").strip().lower()
        ass_style = None
        if preset_name and preset_name != "classic":
            base_st = dict(prof.get("style") or {})
            if "uppercase" in prof:
                base_st.setdefault("uppercase", prof["uppercase"])
            ass_style = {**base_st, **C.style_preset(preset_name)}
        C.build_ass(tr_render, ass, geo, style=ass_style)
        log.info("Subtitles ready: %d words, %s, %s style (%.0fs)", len(tr.words), tr.language, preset_name,
                 time.time() - t0)

        # metadata (title language follows the stream; smart title from speech if enabled)
        body = build_metadata(stream, ev, tr_cap.language, tr=tr_cap, state=state, cfg=cfg, raw=raw)
        hook_text = body.pop("_hook", "")
        title_opts = body.pop("_title_options", [])
        clip_label = body.pop("_label", "")
        clip_about = body.pop("_about", None)
        hook = None
        if cfg.hook_enabled and (geo.mode == "gameplay" or (geo.mode == "fit" and geo.hook_y is not None)):
            hook = hook_text or body["snippet"]["title"].replace(TITLE_SUFFIX, "").strip()

        # DYNAMIC ZOOM + OPTIONAL SFX (Twitch/Kick clips automatically get Studio-style Auto edit zooms)
        fx = {"zooms": [], "sfx": []}
        try:
            import platforms as _plats
            import sfx as sfx_mod
            is_clip_edit = ev.source == "clip" or _plats.is_clip_url(stream.url)
            if is_clip_edit and cfg.effects_mode == "off":
                fx = sfx_mod.plan_auto_edit(snap_dur, peak_rel=max(0.0, peak_rel - snap_start),
                                            layout=layout_name, transcript=tr_render, audio_path=raw,
                                            audio_start=snap_start if snapped else 0.0, with_sfx=False)
            elif is_clip_edit:
                fx = sfx_mod.plan_auto_edit(snap_dur, peak_rel=max(0.0, peak_rel - snap_start),
                                            layout=layout_name, transcript=tr_render, audio_path=raw,
                                            audio_start=snap_start if snapped else 0.0,
                                            with_sfx=(cfg.effects_mode == "viral"))
            else:
                fx = sfx_mod.plan_effects(snap_dur, peak_rel=max(0.0, peak_rel - snap_start), hype_kind=ev.kind,
                                          transcript=tr_render, audio_path=raw, mode=cfg.effects_mode,
                                          audio_start=snap_start if snapped else 0.0)
            if fx["zooms"] or fx["sfx"]:
                log.info("Effects [%s]: %d zoom(s), %d SFX (%s)",
                         "auto-edit" if is_clip_edit else cfg.effects_mode, len(fx["zooms"]),
                         len(fx["sfx"]), ", ".join(s["name"] for s in fx["sfx"]) or "zoom-only")
        except Exception as e:
            log.warning("Effects planner skipped: %s", e)

        # RENDER
        info: dict = {}
        wm = (cfg.watermark_text or "").strip() or None
        with loadctl.heavy_slot("rendering", logger=log):
            t0 = time.time()
            render.render_short(raw, used, out, ass_path=ass if ass.exists() else None, hook_text=hook,
                                watermark=wm, zooms=fx["zooms"] or None, sfx=fx["sfx"] or None,
                                split_bg_path=bg_path, sfx_custom_dir=u_paths.sfx_custom_dir,
                                out_quality=cfg.output_quality,
                                start=snap_start if snapped else 0.0,
                                duration=snap_dur if snapped else None,
                                encoder="auto", track_timebase="source", info=info)
        for w in info.get("warnings", []) or []:
            log.warning("Render: %s", w)
        log.info("Rendered %s Short (%s) in %.0fs", geo.mode, cfg.output_quality, time.time() - t0)
        cold_at = None
        cold_win = None
        plain = None
        peak_in = max(0.0, peak_rel - (snap_start if snapped else 0.0))
        if cfg.cold_open and ev.source != "manual" and 2.0 <= peak_in <= snap_dur - 0.8:
            try:
                plain = out.with_name(out.stem + "_plain" + out.suffix)
                shutil.copyfile(out, plain)
                off = snap_start if snapped else 0.0               # the spoken words (not a translation): real sound
                cold_win = render.cold_open_window([(w.start - off, w.end - off) for w in tr.words], peak_in, snap_dur)
                render.add_cold_open(out, out, at=peak_in, before=cold_win[0], after=cold_win[1],
                                     out_quality=cfg.output_quality)
                cold_at = round(peak_in, 3)
                log.info("Cold open: the clip starts with its peak (%.1fs in)", peak_in)
            except Exception as e:
                log.warning("Cold open skipped: %s", e)
                if plain is not None and plain.exists():
                    shutil.copyfile(plain, out)
                safe_unlink(plain)
                plain, cold_at = None, None
        plan_full = plan_to_dict(saved_plan)
        if used.track:
            plan_full["track"] = [
                [round(max(0.0, float(t) - snap_start), 3), round(float(x), 1), round(float(y), 1)]
                for t, x, y in used.track if not snapped or (snap_start - 0.5 <= float(t) <= snap_end + 0.5)
            ]
        if getattr(used, "track2", None):
            plan_full["track2"] = [
                [round(max(0.0, float(t) - snap_start), 3), round(float(x), 1), round(float(y), 1)]
                for t, x, y in used.track2 if not snapped or (snap_start - 0.5 <= float(t) <= snap_end + 0.5)
            ]
        tr_dict = {
            "language": tr_render.language, "script": tr_render.script,
            "profile": (tr.debug or {}).get("profile") or prof,
            "words": [{"start": round(float(w.start), 3), "end": round(float(w.end), 3),
                       "text": w.text, "prob": round(float(w.prob), 3)} for w in tr_render.words],
        }
        return {"body": body, "layout": layout_name, "language": tr.language, "words": len(tr_render.words),
                "caption_coverage": (tr.debug or {}).get("coverage"),
                "budget_hit": (tr.debug or {}).get("budget_hit"),
                "caption_style": preset_name, "watermark": bool(wm), "watermark_text": wm or "",
                "hook_text": hook or "", "effects_mode": cfg.effects_mode,
                "split_bg_video": cfg.split_bg_video or "", "output_quality": cfg.output_quality,
                "sfx_names": [s.get("id") or s.get("name", "") for s in fx["sfx"]],
                "zoom_count": len(fx["zooms"]), "zooms": fx["zooms"], "sfx": fx["sfx"],
                "snap_start": round(snap_start, 3) if snapped else 0.0,
                "snap_dur": round(snap_dur, 3) if snapped else 0.0,
                "cold_open": cold_at, "cold_open_win": list(cold_win) if cold_at is not None and cold_win else None, "plain_render": str(plain) if plain else "", "title_options": title_opts,
                "label": clip_label, "about": clip_about,
                "plan_full": plan_full, "transcript": tr_dict}
    finally:
        safe_unlink(ass)


# =====================================================================================
# 6. Duplicate check
# =====================================================================================


class DuplicateClip(Exception):
    """The moment says the same thing as a clip already made from this stream (a replay, a re-told story)."""


PREFETCH_NEXT = os.environ.get("FLICKCUT_PREFETCH", "1").strip() == "1"   # VODs: download the next clips early
PREFETCH_DEPTH = max(1, min(4, int(os.environ.get("FLICKCUT_PREFETCH_DEPTH", "2") or 2)))  # how many at once
DUP_SIMILARITY = float(os.environ.get("FLICKCUT_DUP_SIMILARITY", "0.6"))
_DUP_STOP = {"the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "it", "is", "i", "you", "that", "this",
             "what", "he", "she", "we", "they", "my", "me", "so", "like", "just", "oh", "yeah", "no", "yes", "okay",
             "ok", "bro", "uh", "um", "be", "was", "are", "do", "for", "with", "at", "im", "its", "dont", "not"}


def _clip_words(words) -> list[str]:
    out = []
    for w in words or []:
        t = re.sub(r"[^\w]", "", str(getattr(w, "text", w)).lower())
        if len(t) >= 2 and t not in _DUP_STOP:
            out.append(t)
    return out


def duplicate_of(words: list[str], earlier: list[dict], *, threshold: float = DUP_SIMILARITY) -> dict | None:
    """The earlier clip (from state "clip_words") whose speech overlaps this one by >= threshold, else None.
    Compares word pairs (order matters a little), so two clips that merely share common words don't match."""
    if len(words) < 8:
        return None
    pairs = set(zip(words, words[1:]))
    for e in earlier:
        ow = e.get("w") or []
        if len(ow) < 8:
            continue
        op = set(zip(ow, ow[1:]))
        common = len(pairs & op)
        if common / max(1, min(len(pairs), len(op))) >= threshold:
            return e
    return None


# =====================================================================================
# Worker: download -> layout -> captions -> render -> review -> cleanup
# =====================================================================================


class ClipWorker(threading.Thread):
    def __init__(self, stream: Stream, scheduler: ClipScheduler, state: State, stop: threading.Event,
                 max_clips: int | None, review: bool = False, cfg: JobConfig | None = None,
                 review_dir: Path | None = None):
        super().__init__(name="worker", daemon=True)
        self.stream, self.scheduler, self.state, self.stop_evt = stream, scheduler, state, stop
        self.max_clips, self.review = max_clips, review
        self.cfg = cfg or stream.cfg
        self.review_dir = Path(review_dir) if review_dir is not None else REVIEW_DIR
        self.done = sum(1 for c in (state.get("clips") or {}).values()
                        if c.get("status") in ("review", "rendered", "uploaded"))   # "uploaded": older states
        self.session_clips = 0
        self.busy = False
        self.prefetch: dict[int, dict] = {}      # ev.seq -> {"thread", "raw", "ok"}: the next clip downloading early

    def run(self) -> None:
        dvr_waits: dict[int, int] = {}
        while not self.stop_evt.is_set():
            try:
                ev = self.scheduler.q.get(timeout=2)
            except queue.Empty:
                continue
            self.busy = True
            try:
                if self.max_clips is not None and self.done >= self.max_clips:
                    log.info("Reached --max-clips=%d, skipping %s", self.max_clips, hms(ev.offset))
                    self.state.mark_clip(ev.offset, status="skipped")
                    self._drop_prefetch(ev.seq)
                    continue
                # live moment whose end isn't in the DVR yet -> park it, let older work run first
                _, end = ev.bounds()
                if self.stream.is_dvr() and self.stream.live_status == "is_live":
                    try:
                        edge = self.stream.head()["seconds"]
                    except Exception:
                        try:
                            self.stream.info(force=True)
                        except Exception:
                            pass
                        edge = 0
                    if self.stream.live_status == "is_live" and edge < end + LIVE_EDGE_MARGIN_SECONDS:
                        n_wait = dvr_waits.get(ev.seq, 0) + 1
                        if n_wait <= 24:
                            dvr_waits[ev.seq] = n_wait
                            self.scheduler.resubmit(ev)
                            self.stop_evt.wait(5)
                            continue
                self.process(ev)
                self.done += 1
                self.session_clips += 1
            except DuplicateClip as e:
                log.info("Skipping the moment at %s - it %s", hms(ev.offset), e)
                self.state.mark_clip(ev.offset, status="skipped", error=str(e)[:200])
            except Exception as e:
                log.exception("Clip at %s failed: %s", hms(ev.offset), e)
                hint = network_hint(self.stream.source_type, e)
                if hint:
                    log.error(hint)                  # last log line = what the Jobs page shows
                self.state.mark_clip(ev.offset, status="failed", error=(hint or str(e))[:300])
            finally:
                self.busy = False
                try:
                    self.scheduler.q.task_done()
                except ValueError:
                    pass
        self._drop_prefetch()                      # an early download nobody used

    # --- download the next clip while this one is being made (downloads are ~2/3 of the time per clip) ---
    def _start_prefetch(self) -> None:
        if not PREFETCH_NEXT or self.stop_evt.is_set() or self.stream.local_path is not None:
            return
        if self.stream.live_status == "is_live":
            return
        # a section download waits on the network most of the time, so 2 at once nearly halve the wait per clip
        if sum(p["thread"].is_alive() for p in self.prefetch.values()) >= PREFETCH_DEPTH:
            return
        with self.scheduler.q.mutex:
            waiting = sorted(self.scheduler.q.queue)
        ahead = len(self.prefetch)                 # downloads already started (running or finished, not yet used)
        nxt = next((e for e in waiting if e.seq not in self.prefetch), None)
        if nxt is None or ahead >= PREFETCH_DEPTH:
            return
        if self.max_clips is not None and self.done + 1 + ahead >= self.max_clips:
            return
        ev2, start, end, _tag, raw, _r, _f = self._prepare(nxt)
        if any(p["raw"] == raw for p in self.prefetch.values()):
            return
        slot = {"raw": raw, "ok": False, "start": start, "end": end}

        def go():
            try:
                self._download(start, end, raw)
                slot["ok"] = True
            except Exception as e:
                log.debug("Early download of %s failed (%s) - it will be downloaded when its turn comes",
                          hms(ev2.offset), e)
                safe_unlink(raw, *raw.parent.glob(raw.stem + ".*"))

        slot["thread"] = threading.Thread(target=go, name="prefetch", daemon=True)
        self.prefetch[nxt.seq] = slot
        slot["thread"].start()
        self._start_prefetch()                     # and the one after it, up to PREFETCH_DEPTH

    def _drop_prefetch(self, seq: int | None = None) -> None:
        for k in ([seq] if seq is not None else list(self.prefetch)):
            p = self.prefetch.pop(k, None)
            if p is not None:
                p["thread"].join(timeout=600)
                safe_unlink(p["raw"], *p["raw"].parent.glob(p["raw"].stem + ".*"))

    def _download(self, start: float, end: float, raw: Path) -> None:
        for attempt in range(1, 4):
            try:
                download_clip(self.stream, start, end, raw, fast_cut=(attempt >= 2))
                return
            except Exception as e:
                if attempt == 3 or self.stop_evt.is_set():
                    raise
                log.warning("Download attempt %d failed (%s) - retrying", attempt, str(e)[:150])
                safe_unlink(raw, *raw.parent.glob(raw.stem + ".*"))
                self.stream.info(force=True)
                self.stop_evt.wait(5 * attempt)

    def _prepare(self, ev: ClipEvent):
        """ev with sentence padding, its download window, file tag and paths (the same every time for one ev)."""
        if ev.source not in ("manual", "clip") and SENTENCE_PAD_PRE + SENTENCE_PAD_POST > 0:
            # a little extra footage so make_short() can start at the sentence that sets the moment up and let the
            # reaction finish (not after the live edge: that footage doesn't exist yet)
            s0, s1 = ev.bounds()
            p0 = min(SENTENCE_PAD_PRE, s0)
            p1 = 0.0 if self.stream.live_status == "is_live" else SENTENCE_PAD_POST
            try:
                dur = float(self.stream.info().get("duration") or 0)       # cached; 0 for live / unknown
            except Exception:
                dur = 0.0
            if dur > 0:
                p1 = max(0.0, min(p1, dur - s1))
            ev = dataclasses.replace(ev, start=s0 - p0, end=s1 + p1, pad=(p0, p1))
        start, end = ev.bounds()
        tag = f"{self.stream.video_id}_{int(ev.offset)}"
        if self.review and (self.review_dir / f"{tag}_short.mp4").exists():
            tag = f"{tag}_{ev.seq}"
        scope = _job_scope(self.cfg)
        raw = WORK_DIR / f"{scope}_{tag}_raw.mp4"
        render_path = WORK_DIR / f"{scope}_{tag}_short.mp4"
        final_name = f"{tag}_short.mp4"
        return ev, start, end, tag, raw, render_path, final_name

    def process(self, ev: ClipEvent) -> None:
        seq = ev.seq
        ev, start, end, tag, raw, render_path, final_name = self._prepare(ev)
        log.info("🎬 Making a %.0f s clip from %s to %s", end - start, hms(start), hms(end))
        free = disk_free_gb(WORK_DIR)
        if free < MIN_CLIP_DISK_GB:
            raise RuntimeError(f"The disk is almost full ({free:.1f} GB free) - free up some space and try again")
        self.state.mark_clip(ev.offset, status="processing")
        try:
            pre = self.prefetch.pop(seq, None)
            if pre is not None:
                pre["thread"].join()
            if (pre is not None and pre["ok"] and pre["raw"] == raw and (pre["start"], pre["end"]) == (start, end)
                    and raw.exists()):
                log.info("Downloaded %.1f MB (early, while the last clip was made)", raw.stat().st_size / 1e6)
            else:
                if pre is not None and pre["raw"] != raw:
                    safe_unlink(pre["raw"])
                self._download(start, end, raw)
                log.info("Downloaded %.1f MB", raw.stat().st_size / 1e6)
            self._start_prefetch()
            result = make_short(self.stream, self.state, raw, ev, render_path, cfg=self.cfg)
            body = result["body"]

            if self.review:
                self.review_dir.mkdir(parents=True, exist_ok=True)
                final = self.review_dir / final_name
                shutil.move(str(render_path), final)
                # Save lightweight Live Edit bundle (raw clip + layout plan + transcript) for fast non-destructive edits
                edit_dir = self.review_dir / f"{final.stem}_edit"
                edit_dir.mkdir(parents=True, exist_ok=True)
                snap_s = float(result.get("snap_start") or 0.0)
                snap_d = float(result.get("snap_dur") or 0.0)
                if raw.exists():
                    raw_dst = edit_dir / "raw.mp4"
                    if snap_d > 0.5 and (snap_s > 0.03 or snap_d < max(0.0, end - start) - 0.1):
                        # Keep edit_dir/raw.mp4 aligned to the snapped 0-based clip timeline so Live Studio never drifts
                        try:
                            r_cut = subprocess.run(
                                [ffmpeg_exe(), "-hide_banner", "-v", "error", "-y",
                                 "-ss", f"{snap_s:.3f}", "-i", str(raw), "-t", f"{snap_d:.3f}",
                                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                                 "-c:a", "aac", "-b:a", "192k", str(raw_dst)],
                                capture_output=True, stdin=subprocess.DEVNULL,
                                creationflags=_NO_WINDOW, timeout=180,
                            )
                            if r_cut.returncode != 0 or not raw_dst.exists() or raw_dst.stat().st_size < 10_000:
                                shutil.move(str(raw), raw_dst)
                            else:
                                safe_unlink(raw)
                        except Exception:
                            shutil.move(str(raw), raw_dst)
                    else:
                        shutil.move(str(raw), raw_dst)
                plain_r = Path(result.get("plain_render") or "") if result.get("plain_render") else None
                if plain_r is not None and plain_r.exists():
                    # the Studio edits the clip without the teaser; the teaser is added again to each new render
                    shutil.move(str(plain_r), edit_dir / "base.mp4")
                (edit_dir / "plan.json").write_text(
                    json.dumps(result.get("plan_full") or {}, indent=1, ensure_ascii=False), encoding="utf-8")
                (edit_dir / "transcript.json").write_text(
                    json.dumps(result.get("transcript") or {}, indent=1, ensure_ascii=False), encoding="utf-8")
                edits_payload = {
                    "zooms": result.get("zooms") or [], "sfx": result.get("sfx") or [],
                    "caption_style": result.get("caption_style") or "classic",
                    "layout": result.get("layout") or "auto",
                    "hook_text": result.get("hook_text") or "",
                    "watermark_text": result.get("watermark_text") or "",
                    "split_bg_video": result.get("split_bg_video") or "",
                    "output_quality": result.get("output_quality") or "1080p60",
                }
                if result.get("cold_open") is not None:
                    edits_payload["cold_open"] = result["cold_open"]
                    if result.get("cold_open_win"):
                        edits_payload["cold_open_win"] = result["cold_open_win"]
                (edit_dir / "edits.json").write_text(
                    json.dumps(edits_payload, indent=2, ensure_ascii=False), encoding="utf-8")
                eff_start = round(start + snap_s, 2) if snap_d > 0.5 else start
                eff_end = round(eff_start + snap_d, 2) if snap_d > 0.5 else end
                info = self.stream.info()
                now_ts = time.time()
                ret_h = int(self.cfg.retention_hours or 0)
                exp_ts = round(now_ts + ret_h * 3600.0, 1) if ret_h > 0 else 0
                meta_path = final.with_suffix(".json")
                tmp_meta = meta_path.with_suffix(".json.tmp")
                tmp_meta.write_text(json.dumps({
                    "body": body, "video_id": self.stream.video_id, "offset": ev.offset,
                    "source_type": self.stream.source_type, "source_url": self.stream.url,
                    "start": eff_start, "end": eff_end, "source": ev.source, "kind": ev.kind, "score": ev.score,
                    "features": ev.features, "title_options": result.get("title_options") or [],
                    "label": result.get("label") or "", "about": result.get("about"),
                    "layout": result["layout"], "language": result["language"],
                    "caption_style": result.get("caption_style"), "watermark": result.get("watermark"),
                    "effects_mode": result.get("effects_mode"),
                    "split_bg_video": result.get("split_bg_video") or "",
                    "output_quality": result.get("output_quality") or "1080p60",
                    "sfx_names": result.get("sfx_names") or [],
                    "zoom_count": result.get("zoom_count") or 0, "has_edit_bundle": True,
                    "caption_coverage": result.get("caption_coverage"), "budget_hit": result.get("budget_hit"),
                    "stream_title": info.get("title"), "channel": info.get("channel"),
                    "created": now_ts, "expires_at": exp_ts, "retention_hours": ret_h,
                    "status": "waiting",
                }, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp_meta, meta_path)
                self.state.mark_clip(ev.offset, status="review", file=str(final))
                log.info("✅ Ready for review: %s", final.name)
                return

            safe_unlink(raw)

            RENDERED_DIR.mkdir(parents=True, exist_ok=True)
            final = RENDERED_DIR / render_path.name
            shutil.move(str(render_path), final)
            final.with_suffix(".json").write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
            self.state.mark_clip(ev.offset, status="rendered", file=str(final))
            log.info("✅ Rendered: %s", final)
        finally:
            safe_unlink(raw, render_path, raw.with_suffix(".v.mp4"), raw.with_suffix(".a.m4a"))


# =====================================================================================
# Orchestration
# =====================================================================================


def run(video: str, catchup: bool, max_clips: int | None, review: bool = False,
        cfg: JobConfig | None = None, clip_start: float | None = None, clip_end: float | None = None) -> None:
    src = resolve_source(video)
    video_id = src["video_id"]
    cfg = cfg or JobConfig.from_globals()
    u_paths = paths.local_paths().ensure_dirs()
    log.debug("Using ffmpeg: %s", ffmpeg_exe())
    if src["source_type"] == "youtube" and not shutil.which("deno"):
        log.warning("Deno not found on PATH - yt-dlp may miss YouTube formats (winget install DenoLand.Deno)")
    for d in (WORK_DIR, AUDIO_CACHE_DIR, u_paths.state_dir, u_paths.review_dir):
        d.mkdir(parents=True, exist_ok=True)
    cleanup_stale_work()

    state = State(video_id, state_dir=u_paths.state_dir)
    stream = Stream(video_id, url=src.get("url") or None, local_path=src.get("local_path"),
                    source_type=src["source_type"], cfg=cfg)
    stop = threading.Event()
    manual_clip = clip_start is not None
    status = stream.live_status
    s_info = stream.info()
    log.info("Source [%s]: %s | %s | status=%s", src["source_type"], stream.title, s_info.get("channel"), status)
    if status == "is_upcoming" and not manual_clip:
        log.info("Stream hasn't started yet; waiting...")
        while not stop.is_set():
            try:
                cur_st = stream.info(force=True).get("live_status")
            except Exception:
                cur_st = "is_upcoming"
            if cur_st != "is_upcoming":
                break
            stop.wait(60)
        status = stream.live_status
        s_info = stream.info()

    if status == "is_live" and src["source_type"] in VOD_ONLY_SOURCES:
        log.error("%s lives can't be clipped yet. Paste the link of a finished video instead.",
                  SOURCE_NAMES[src["source_type"]])
        if cfg.job_id:
            try:
                import db
                db.update_job_status(cfg.job_id, "failed")
            except Exception:
                pass
        return

    # Twitch/Kick live: clipped from a local recording. One link = one channel, so a new broadcast starts a fresh
    # clip list (the previous broadcast's is kept under "previous_clips"), and moments queued by an earlier run
    # can't be resumed because that recording is gone.
    record_live = (not manual_clip and src["source_type"] in ("twitch", "kick")
                   and status == "is_live")
    if record_live:
        bid = str(s_info.get("id") or "live")
        if state.get("broadcast_id") != bid:
            if state.get("clips"):
                state.set("previous_clips", state.get("clips"))
            state.set("clips", {})
            state.set("broadcast_id", bid)
        else:
            for off_s, c in (state.get("clips") or {}).items():
                if c.get("status") in ("queued", "processing"):
                    state.mark_clip(float(off_s), status="failed", error="recording restarted")
    scheduler = ClipScheduler(state, cooldown_seconds=cfg.cooldown_seconds)
    if not manual_clip and src["source_type"] != "local":
        try:
            scheduler.taste = _taste_mod().for_channel(u_paths.state_dir, s_info.get("channel"))
            if scheduler.taste:
                log.info("Learned from your %d kept/deleted clips (%d of this streamer): %s",
                         scheduler.taste.choices, scheduler.taste.channel_choices, scheduler.taste.describe())
        except Exception as e:
            log.debug("taste unavailable: %s", e)

    if not manual_clip and not record_live:
        # requeue anything that was queued/processing when the bot last stopped
        for off_s, info in state.get("clips", {}).items():
            if info.get("status") in ("queued", "processing"):
                scheduler.q.put(ClipEvent(offset=float(off_s), seq=next(scheduler.counter),
                                          start=float(info.get("start", -1)), end=float(info.get("end", -1)),
                                          source=info.get("source", "resume"), score=float(info.get("score") or 0),
                                          kind=info.get("kind", "")))

    worker = ClipWorker(stream, scheduler, state, stop, max_clips, review, cfg=cfg, review_dir=u_paths.review_dir)
    worker.start()

    threads: list[threading.Thread] = []
    if manual_clip:
        t0 = max(0.0, float(clip_start))
        dur_src = float(stream.info().get("duration") or 0.0)
        t1 = float(clip_end) if clip_end is not None else (t0 + 30.0)
        if dur_src > 0:
            t1 = min(t1, dur_src)
        if t1 - t0 < 2.0:
            t1 = t0 + 15.0
            if dur_src > 0:
                t1 = min(t1, dur_src)
        if t1 - t0 > 180.0:
            t1 = t0 + 180.0
        mid = round(0.5 * (t0 + t1), 2)
        log.info("✂️ Manual clip mode: %s -> %s (%.0fs)", hms(t0), hms(t1), t1 - t0)
        scheduler.q.put(ClipEvent(offset=mid, seq=next(scheduler.counter), start=round(t0, 2), end=round(t1, 2),
                                  source="manual", score=10.0, kind="manual"))
    elif record_live:
        import hype

        rec = LiveRecorder(stream, stop)
        stream.recorder = rec
        log.info("Live on %s for %s already - clipping from now on", src["source_type"].title(),
                 hms(time.time() - rec.broadcast_start))
        lh = hype.LiveHype(max_per_hour=cfg.max_clips_per_hour, min_gap=cfg.cooldown_seconds,
                           clip_len=(cfg.clip_min_seconds, cfg.clip_max_seconds), min_score=cfg.hype_min_score,
                           near_margin=LIVE_NEAR_MARGIN if LIVE_LOOK else 0.0)
        threads += [rec, LiveRecordingAudio(rec, scheduler, lh, stop)]
        if LIVE_LOOK:
            scheduler.look = LiveLook(stream, scheduler, lh, stop)
            threads.append(scheduler.look)
    elif status == "is_live" and src["source_type"] == "youtube" and stream.is_dvr():
        import hype

        head = stream.head()["seconds"]
        log.info("Live for %s already", hms(head))
        catchup_until = max(0.0, head - 600)
        use_catchup = catchup and cfg.audio_catchup_enabled and catchup_until >= 120 and not state.get("catchup_done")
        lh = hype.LiveHype(max_per_hour=cfg.max_clips_per_hour, min_gap=cfg.cooldown_seconds,
                           clip_len=(cfg.clip_min_seconds, cfg.clip_max_seconds), min_score=cfg.hype_min_score,
                           decide_from=catchup_until if use_catchup else None,
                           near_margin=LIVE_NEAR_MARGIN if LIVE_LOOK else 0.0)
        threads += [LiveAudio(stream, scheduler, lh, stop, head), LiveChat(stream, lh, stop)]
        if LIVE_LOOK:
            scheduler.look = LiveLook(stream, scheduler, lh, stop)
            threads.append(scheduler.look)
        if catchup and cfg.audio_catchup_enabled:
            threads.append(DvrCatchUp(stream, scheduler, state, stop, until=catchup_until, cfg=cfg))
        else:
            log.info("Catch-up disabled - only moments from about now on will be clipped")
    else:
        threads.append(VodAnalyzer(stream, scheduler, state, stop, max_clips=max_clips, cfg=cfg))
    live_mode = not manual_clip and any(isinstance(t, (LiveRecordingAudio, LiveAudio)) for t in threads)
    if scheduler.look is not None:
        scheduler.look.feeders = [t for t in threads if isinstance(t, (LiveRecordingAudio, LiveAudio))]
    if live_mode:
        edge_fn = (lambda: stream.recorder.edge) if stream.recorder is not None else (lambda: stream.head()["seconds"])
        first_fn = (lambda: stream.recorder.first) if stream.recorder is not None else None
        threads.append(ClipNowWatcher(stream, scheduler, state, stop, edge_fn, first_fn))
    state.set("live_mode", live_mode)              # the app shows "Clip 30s / 60s" buttons while this is true
    for t in threads:
        t.start()

    last_head = time.time()
    final_status = "finished"
    try:
        while not stop.is_set():
            try:
                time.sleep(5)
                if status == "is_live" and src["source_type"] == "youtube" and time.time() - last_head > 60:
                    last_head = time.time()
                    try:
                        stream.head()
                    except Exception:
                        pass
                # LiveChat only matters while LiveAudio runs
                producers = [t for t in threads if not isinstance(t, (LiveChat, ClipNowWatcher))]
                producers_done = all(getattr(t, "finished", False) or not t.is_alive() for t in producers)
                if max_clips is not None and worker.done >= max_clips and not worker.busy:
                    producers_done = True          # --max-clips reached: no need to keep following a live stream
                    with scheduler.q.mutex:
                        dropped = len(scheduler.q.queue)
                        scheduler.q.queue.clear()
                        scheduler.q.unfinished_tasks = max(0, scheduler.q.unfinished_tasks - dropped)
                        scheduler.q.all_tasks_done.notify_all()
                if not worker.is_alive():
                    log.error("Clip worker exited unexpectedly")
                    break
                if producers_done and scheduler.q.unfinished_tasks == 0:
                    log.info("🏁 Done. Every hype moment has been processed.")
                    break
            except KeyboardInterrupt:
                final_status = "stopped"
                raise
            except Exception as e:
                log.exception("Supervisor error: %s (continuing)", e)
                time.sleep(10)
    except KeyboardInterrupt:
        final_status = "stopped"
        log.info("Stopping... (state saved; rerun the same command to resume)")
    finally:
        stop.set()
        try:
            state.set("live_mode", False)
        except Exception:
            pass
        worker.join(timeout=30)
        if stream.recorder is not None:            # live recording pieces aren't needed once the job ends
            stream.recorder.join(timeout=20)
            shutil.rmtree(stream.recorder.dir, ignore_errors=True)
        # Immediately remove temporary uploaded source recordings once clipping completes (prevents disk leaks)
        if src.get("local_path"):
            try:
                lp = Path(src["local_path"]).resolve()
                up_roots = [u_paths.uploads_dir.resolve(), (WORK_DIR / "uploads").resolve()]
                if lp.exists() and any(r in lp.parents for r in up_roots):
                    safe_unlink(lp)
                    log.debug("Cleaned up uploaded source file: %s", lp.name)
            except OSError:
                pass
        if cfg.job_id:
            try:
                import db
                db.update_job_status(cfg.job_id, final_status)
            except Exception:
                pass


def main() -> None:
    global HYPE_MIN_SCORE, MAX_CLIPS_PER_HOUR
    p = argparse.ArgumentParser(description="Flickcut clipper: vertical clips with subtitles from a video link or file")
    p.add_argument("video", nargs="?", help="Twitch/Kick/TikTok/X link or local video path")
    p.add_argument("--no-upload", action="store_true", help=argparse.SUPPRESS)   # old flag: nothing uploads any more
    p.add_argument("--review", action="store_true", help="send finished clips to the app's approval screen")
    p.add_argument("--no-catchup", action="store_true", help="live streams: skip the earlier part of the stream")
    p.add_argument("--min-score", type=float, help=f"hype score needed (default {HYPE_MIN_SCORE}; lower = more)")
    p.add_argument("--per-hour", type=float, help=f"max clips per hour of stream (default {MAX_CLIPS_PER_HOUR})")
    p.add_argument("--max-clips", type=int, help="stop after N clips")
    p.add_argument("--config-json", help="optional path to a per-job JobConfig JSON file")
    p.add_argument("--user-id", default="local", help="user account ID for credit tracking")
    p.add_argument("--job-id", default="", help="job ID for database / credit tracking")
    p.add_argument("--clip-start", help="manual single-clip start timestamp (e.g. 1:23:10 or 90)")
    p.add_argument("--clip-end", help="manual single-clip end timestamp (e.g. 1:23:45 or 125)")
    a = p.parse_args()

    HYPE_MIN_SCORE = a.min_score if a.min_score is not None else HYPE_MIN_SCORE
    MAX_CLIPS_PER_HOUR = a.per_hour or MAX_CLIPS_PER_HOUR

    setup_logging()
    os.environ.setdefault("FLICKCUT_PERF_MODE", loadctl.normalize_mode(PERFORMANCE_MODE))  # app sets it per job
    low = loadctl.lower_current_process()
    log.info("Performance: %s (%s priority, %d heavy step(s) at once, %d thread(s) each)", loadctl.perf_mode(),
             "low" if low else "normal", loadctl.heavy_slots(), loadctl.thread_budget())
    loadctl.limit_library_threads()
    if not a.video:
        p.error("video id/URL or local file required")
    cfg = JobConfig.from_file(a.config_json) if a.config_json else JobConfig.from_globals(
        user_id=a.user_id, job_id=a.job_id)
    if a.config_json:
        ov = {}
        if a.min_score is not None:
            ov["hype_min_score"] = a.min_score
        if a.per_hour:
            ov["max_clips_per_hour"] = a.per_hour
        if a.job_id and not cfg.job_id:
            ov["job_id"] = a.job_id
        if a.user_id and cfg.user_id == "local":
            ov["user_id"] = a.user_id
        if ov:
            cfg = dataclasses.replace(cfg, **ov)
    c_start = parse_timestamp(a.clip_start) if a.clip_start else None
    c_end = parse_timestamp(a.clip_end) if a.clip_end else None
    run(a.video, catchup=not a.no_catchup, max_clips=a.max_clips,
        review=a.review, cfg=cfg, clip_start=c_start, clip_end=c_end)


if __name__ == "__main__":
    main()
