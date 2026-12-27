"""
captions.py - accurate, consistent, viral-style burned-in captions for the Reels pipeline.

Public API (see CONTRACTS.md):

    profile = make_profile(title=None, first_clip_media=None, *, language=None, model=None) -> CaptionProfile
        Decide ONCE per stream: language, script, Chinese conversion, model, initial prompt.  Store
        profile.to_dict() with the stream and pass the SAME profile to every transcribe() of that stream,
        so every Short of a stream gets the same language/script/model/look.

    transcribe(media, *, language=None, model=None, initial_prompt=None, script_hint=None,
               profile=None, start=0.0, duration=None) -> Transcript
        `media` = video/audio path.  start/duration (seconds) let you transcribe a window of a long file;
        word times are always relative to `start` (= the clip start).

    detect_language(media, *, start=0.0, duration=None, model="small") -> str   (ISO code, e.g. "zh", "en")
    detect_language_probs(...) -> dict[str, float]

    build_ass(transcript, out_path, geometry, *, style=None) -> Path
        Writes the .ass for the 1080x1920 canvas: one bundled font (Noto Sans CJK TC Black, Latin + Traditional
        Chinese), white text, thick black outline, soft shadow, current word highlighted yellow, small pop-in,
        centred at (540, geometry.caption_y), one line, width-checked against the real font metrics.

    make_chunks(transcript, *, style=None, max_w=None) -> list[Chunk]   (the on-screen phrases; reusable)
    ensure_font() -> Path      (downloads the bundled font into fonts/ if missing)
    CAPTION_FONT_NAME          (family name to use in ASS / for render.py's fontsdir staging)

Environment notes: CPU-only faster-whisper (int8), audio decoded by ffmpeg to a float32 numpy array
(faster-whisper's own PyAV decoding is broken in this venv).  Models are cached in models/whisper.
"""

from __future__ import annotations

import glob
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import numpy as np

from layout_types import (CANVAS_H, CANVAS_W, SAFE_BOTTOM, SAFE_LEFT, SAFE_RIGHT, SAFE_TOP, Geometry,
                          Transcript, Word)

log = logging.getLogger("flickcut.captions")

import paths  # noqa: E402

ROOT = paths.DATA_DIR
MODELS_DIR = paths.MODELS_DIR / "whisper"
FONTS_DIR = paths.FONTS_DIR

SR = 16000
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# ---- bundled font ------------------------------------------------------------------------------------------
CAPTION_FONT_FILE = "NotoSansCJKtc-Black.otf"
CAPTION_FONT_NAME = "Noto Sans CJK TC Black"
CAPTION_FONT_URLS = (
    "https://github.com/notofonts/noto-cjk/raw/main/Sans/OTF/TraditionalChinese/NotoSansCJKtc-Black.otf",
    "https://raw.githubusercontent.com/notofonts/noto-cjk/main/Sans/OTF/TraditionalChinese/NotoSansCJKtc-Black.otf",
)

# ---- model defaults (measured, see tests/test_captions.py and the builder report) --------------------------
# large-v3-turbo (int8, CPU) for everything: clearly more accurate than small on the Mandarin clips
# (coherent sentences, correct 歹徒/拖車) and on fast/noisy English & Dutch gaming speech, and only ~1.5-2.5x
# slower than small (its decoder has 4 layers).  small stays as automatic fallback if turbo can't be loaded.
DEFAULT_MODEL_BY_LANG: dict[str, str] = {}
DEFAULT_MODEL = "large-v3-turbo"
DETECT_MODEL = "small"

CJK_LANGS = {"zh", "yue", "ja", "ko"}
# Languages whose script Noto Sans CJK does not cover (it has Latin, Greek, Cyrillic, CJK, kana, hangul).
FONT_UNSUPPORTED_LANGS = {"hi", "ur", "ar", "fa", "ps", "sd", "he", "yi", "th", "lo", "km", "my", "bn", "as",
                          "pa", "gu", "ta", "te", "kn", "ml", "si", "ne", "mr", "sa", "bo", "am", "ka", "hy"}

# Optional prompts (NOT used by default): measured on Mandarin gameplay clips, the Traditional-Chinese prompt made
# large-v3-turbo emit one 33-s segment without punctuation and slightly worse words; OpenCC s2twp already
# guarantees Traditional (Taiwan) output, so profiles leave initial_prompt=None.  Pass one explicitly if wanted.
ZH_TW_PROMPT = "以下是台灣直播主的繁體中文逐字稿，有標點符號。"
ZH_CN_PROMPT = "以下是普通话直播的简体中文逐字稿，有标点符号。"

# =============================================================================================================
# small utilities
# =============================================================================================================

def _find_ffmpeg() -> str:
    exe = paths.find_tool("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg not found - install it (winget install Gyan.FFmpeg) and restart.")
    return exe


def load_audio(media: str | Path, start: float = 0.0, duration: float | None = None, *, clean: bool = False) -> np.ndarray:
    """Decode `media` to 16 kHz mono float32 in [-1, 1] with ffmpeg.
    clean=True removes sub-75Hz game rumble and gently evens out whispered vs shouted speech for better ASR."""
    def _decode(use_clean: bool):
        cmd = [_find_ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error"]
        if start and start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", str(media)]
        if duration is not None and duration > 0:
            cmd += ["-t", f"{duration:.3f}"]
        if use_clean:
            cmd += ["-af", "highpass=f=75,dynaudnorm=f=150:g=11:m=6"]
        cmd += ["-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-acodec", "pcm_s16le", "-"]
        return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL,
                              creationflags=_NO_WINDOW, timeout=120)

    p = _decode(clean)
    if (p.returncode != 0 or not p.stdout) and clean:
        p = _decode(False)
    if p.returncode != 0 and not p.stdout:
        raise RuntimeError(f"ffmpeg could not decode audio from {media}: {p.stderr.decode('utf-8', 'replace')[-400:]}")
    raw_pcm = p.stdout[:len(p.stdout) & ~1]
    a = np.frombuffer(raw_pcm, dtype=np.int16).astype(np.float32) / 32768.0
    return a


def _han_count(s: str) -> int:
    return sum(1 for ch in s if "一" <= ch <= "鿿" or "㐀" <= ch <= "䶿")


def _is_cjk_char(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF
            or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FA1F or 0x31F0 <= o <= 0x31FF)


def _is_punct(ch: str) -> bool:
    if ch in "'’-%#&@":       # keep apostrophes / hyphens inside Latin words, and symbols that carry meaning
        return False
    cat = unicodedata.category(ch)
    return cat.startswith("P") or ch in "～~…·•｜|"


# =============================================================================================================
# Chinese conversion (OpenCC)
# =============================================================================================================

_OPENCC: dict[str, object] = {}
_OPENCC_LOCK = threading.Lock()


def _opencc(cfg: str):
    with _OPENCC_LOCK:
        if cfg not in _OPENCC:
            conv = None
            try:
                import opencc  # pip "OpenCC" or "opencc-python-reimplemented" - same API
                try:
                    conv = opencc.OpenCC(cfg)
                except Exception:
                    conv = opencc.OpenCC(cfg + ".json")
            except Exception as e:
                log.warning("OpenCC '%s' unavailable (%s) - Chinese text will not be converted", cfg, e)
            _OPENCC[cfg] = conv
        return _OPENCC[cfg]


def convert_zh(text: str, cfg: str | None) -> str:
    if not cfg or not text:
        return text
    c = _opencc(cfg)
    if c is None:
        return text
    try:
        out = c.convert(text)
    except Exception:
        return text
    if cfg.startswith("s2tw") or cfg == "t2tw":
        # OpenCC's Taiwan standard writes the formal 臺 (臺灣, 一臺車); Taiwanese streamers/viewers write 台.
        out = out.replace("臺", "台")
    return out


# =============================================================================================================
# stream-level caption profile
# =============================================================================================================

@dataclass
class CaptionProfile:
    """Everything that must stay identical for every clip of one stream. Decide once, store, reuse.

    `confident=False` means the language is still provisional (e.g. the first clip had no clear speech):
    transcribe() then refines it from each clip's speech (accumulating evidence, updating the profile object -
    or dict - you passed IN PLACE) until it is sure, and from then on it never changes.  Store
    profile.to_dict() again after each transcribe() (it is also in transcript.debug['profile']).
    """
    language: str = "en"               # ISO code passed to Whisper
    script: str = "latin"              # "latin" | "cjk"  -> chunking rules
    convert: str | None = None         # OpenCC config applied to the text ("s2twp" for Taiwan, "t2s", None)
    variant: str = ""                  # "zh-TW" / "zh-CN" / "" (informational)
    model: str = DEFAULT_MODEL
    initial_prompt: str | None = None
    uppercase: bool = True             # Latin letters upper-cased (also inside Chinese captions)
    style: dict = field(default_factory=dict)   # overrides for CaptionStyle (font size, colours...) - fixed per stream
    decided_by: str = ""               # human-readable reason (debug)
    confident: bool = True             # False -> language still provisional, refined by later clips
    evidence: dict = field(default_factory=dict)   # accumulated {lang: prob * speech_seconds}
    evidence_s: float = 0.0            # seconds of speech behind `evidence`
    hint_lang: str | None = None       # language suggested by the stream title / channel keywords
    hint_prior: float = 0.0            # how much the hint adds to the audio probability
    hint_strong: bool = False          # Han/kana/hangul title: low-confidence audio can never override it
    hint_variant: str | None = None    # 'tw' / 'cn' from the title's characters

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "CaptionProfile":
        d = dict(d or {})
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


def _title_variant(title: str) -> str | None:
    """'tw' if the title is written in Traditional Chinese, 'cn' if Simplified, None if undecidable."""
    if not title or _han_count(title) < 2:
        return None
    to_s = convert_zh(title, "t2s")
    to_t = convert_zh(title, "s2t")
    trad_signals = sum(1 for a, b in zip(title, to_s) if a != b)     # chars that change when simplified
    simp_signals = sum(1 for a, b in zip(title, to_t) if a != b)     # chars that change when traditionalised
    if trad_signals > simp_signals:
        return "tw"
    if simp_signals > trad_signals:
        return "cn"
    return None


def _title_language(title: str) -> str | None:
    if not title:
        return None
    if re.search(r"[぀-ヿ]", title):
        return "ja"
    if re.search(r"[가-힯]", title):
        return "ko"
    if _han_count(title) >= 2:
        return "zh"
    if re.search(r"[ІЇЄҐіїєґ]", title):
        return "uk"
    if len(re.findall(r"[А-Яа-яЁё]", title)) >= 4:
        return "ru"
    if len(re.findall(r"[Α-Ωα-ω]", title)) >= 4:
        return "el"
    return None


TITLE_SCRIPT_PRIOR = 0.35
# Domain keywords -> language prior.
# Only a prior: clearly English/Dutch speech still wins, but silence / noise / one "Mmm." cannot lock English.
KEYWORD_PRIORS: list[tuple[str, str, float]] = [
    (r"台灣|臺灣|台湾|繁中|中文|台服", "zh", 0.30),
    (r"[ğĞşŞıİ]|türkçe|canlı\s+yayın|\byayın\b", "tr", 0.28),
]


def _title_hint(title: str) -> tuple[str | None, float, bool]:
    """(language, prior, strong) suggested by a stream title."""
    lang = _title_language(title or "")
    if lang:
        return lang, TITLE_SCRIPT_PRIOR, True
    for pat, kl, pr in KEYWORD_PRIORS:
        if title and re.search(pat, title, re.I):
            return kl, pr, False
    return None, 0.0, False


# Short punctuated prompts keep large-v3-turbo in its "cased + punctuated" mode for non-CJK languages.  Measured on
# cam_nopixel: without it turbo fell into lowercase run-on mode and skipped ~17 s of dialogue (words then shown
# 7-11 s early); with it every line was transcribed, punctuated and correctly timed.  Not used for Chinese
# (measured worse there, see ZH_TW_PROMPT).  Echoes of the prompt are rejected by the segment filter.
LATIN_PROMPTS = {
    "en": "Okay, so... what are we doing? Yeah, I'm here.",
    "nl": "Oké, dus... wat gaan we doen? Ja, ik ben er.",
    "de": "Okay, also... was machen wir? Ja, ich bin da.",
    "fr": "Bon, alors... qu'est-ce qu'on fait ? Oui, je suis là.",
    "es": "Vale, entonces... ¿qué hacemos? Sí, estoy aquí.",
    "pt": "Ok, então... o que vamos fazer? Sim, estou aqui.",
    "tr": "Tamam, peki... ne yapıyoruz şimdi? Evet, buradayım.",
    "it": "Ok, allora... cosa facciamo? Sì, sono qui.",
    "pl": "Dobra, więc... co robimy? Tak, jestem tutaj.",
    "id": "Oke, jadi... kita ngapain nih? Iya, aku di sini.",
    "vi": "Được rồi, vậy... chúng ta làm gì đây? Ừ, tôi ở đây.",
    "ru": "Ладно, итак... что мы делаем? Да, я здесь.",
    "uk": "Гаразд, отже... що ми робимо? Так, я тут.",
    "sv": "Okej, så... vad gör vi? Ja, jag är här.",
    "tl": "Sige, so... anong gagawin natin? Oo, nandito ako.",
    "ro": "Bine, deci... ce facem? Da, sunt aici.",
}


def profile_for_language(language: str, *, variant: str | None = None, model: str | None = None,
                         reason: str = "") -> CaptionProfile:
    lang = (language or "en").lower().split("-")[0]
    if lang == "yue":
        lang = "zh"                   # Cantonese detections on Taiwanese streams are almost always Mandarin
    script = "cjk" if lang in CJK_LANGS else "latin"
    prof = CaptionProfile(language=lang, script=script, model=model or DEFAULT_MODEL_BY_LANG.get(lang, DEFAULT_MODEL),
                          decided_by=reason, initial_prompt=LATIN_PROMPTS.get(lang))
    if lang == "zh":
        if variant == "cn":
            prof.convert, prof.variant, prof.initial_prompt = "t2s", "zh-CN", None
        else:                          # the target audience is Taiwanese -> Traditional (Taiwan) by default
            prof.convert, prof.variant, prof.initial_prompt = "s2twp", "zh-TW", None
    return prof


CONFIDENT_PROB = 0.6        # audio probability needed to lock a language ...
CONFIDENT_SPEECH_S = 6.0    # ... with at least this much VAD speech behind it
LOCK_AFTER_S = 90.0         # after this much accumulated speech the decision is locked whatever the probabilities


def _decide(evidence: dict, evidence_s: float, hint_lang: str | None, hint_prior: float,
            hint_strong: bool) -> tuple[str, bool, str]:
    """(language, confident, reason) from accumulated audio evidence + the title hint."""
    if evidence_s <= 0 or not evidence:
        if hint_lang:
            return hint_lang, False, f"title hint {hint_lang} (no speech heard yet)"
        return "en", False, "default en (no speech heard yet)"
    raw = {k: v / evidence_s for k, v in evidence.items()}
    raw["zh"] = raw.get("zh", 0.0) + raw.pop("yue", 0.0)
    scores = dict(raw)
    if hint_lang:
        scores[hint_lang] = scores.get(hint_lang, 0.0) + hint_prior
    best = max(scores, key=scores.get)
    note = ""
    if hint_strong and hint_lang and best != hint_lang and raw.get(best, 0.0) < 0.75:
        note = f" (audio {best} {raw.get(best, 0):.2f} too weak against the {hint_lang} title)"
        best = hint_lang
    top_raw = max(raw.values())
    if best in FONT_UNSUPPORTED_LANGS:
        # e.g. Hinglish detected as "hi" -> Devanagari captions the bundled font can't draw (and most
        # viewers of such streams read romanised text). Use the best language we CAN render if plausible.
        alt = max((k for k in scores if k not in FONT_UNSUPPORTED_LANGS), key=scores.get, default=None)
        if alt is not None and scores[alt] >= 0.08:
            note += f" ({best} not renderable with the caption font -> {alt})"
            best = alt
    confident = ((evidence_s >= CONFIDENT_SPEECH_S and top_raw >= CONFIDENT_PROB)
                 or (best == hint_lang and evidence_s >= 3.0 and raw.get(best, 0.0) >= 0.3)
                 or evidence_s >= LOCK_AFTER_S)
    top = [(k, round(v, 3)) for k, v in sorted(raw.items(), key=lambda kv: -kv[1])[:3]]
    reason = (f"audio {top} over {evidence_s:.0f}s speech + title {hint_lang or '-'} -> {best}{note}"
              f"{'' if confident else ' [provisional]'}")
    return best, confident, reason


def _apply_decision(prof: CaptionProfile, lang: str, confident: bool, reason: str) -> None:
    if lang != prof.language or not prof.script:
        base = profile_for_language(lang, variant=prof.hint_variant, model=prof.model)
        prof.language, prof.script, prof.convert = base.language, base.script, base.convert
        prof.variant, prof.initial_prompt = base.variant, base.initial_prompt
    prof.confident, prof.decided_by = confident, reason


def make_profile(title: str | None = None, first_clip_media: str | Path | None = None, *,
                 language: str | None = None, model: str | None = None, start: float = 0.0,
                 duration: float | None = 90.0) -> CaptionProfile:
    """Decide the caption profile of a stream (title + audio of its first clip), then reuse it for every clip.

    Priority: explicit `language` (e.g. a per-channel setting) > audio of the first clip combined with the
    title's script / keywords > title only > English.  If the first clip has too little speech or the audio is
    ambiguous, the profile is returned with confident=False and transcribe() keeps refining it on the next
    clips (no wrong language gets locked by a silent stream start).  Never raises for a bad media file.
    """
    title = title or ""
    variant = _title_variant(title)
    if language:
        p = profile_for_language(language, variant=variant, model=model, reason="explicit language")
        p.hint_variant = variant
        return p
    h_lang, h_prior, h_strong = _title_hint(title)
    prof = profile_for_language(h_lang or "en", variant=variant, model=model)
    prof.hint_lang, prof.hint_prior, prof.hint_strong, prof.hint_variant = h_lang, h_prior, h_strong, variant
    prof.confident = False
    if first_clip_media:
        try:
            refine_profile(prof, first_clip_media, start=start, duration=duration, force=True)
            return prof
        except Exception as e:
            log.warning("language detection failed (%s) - using the title", e)
    _apply_decision(prof, *_decide({}, 0.0, h_lang, h_prior, h_strong))
    return prof


def refine_profile(profile: CaptionProfile, media: str | Path | np.ndarray | None = None, *, start: float = 0.0,
                   duration: float | None = 90.0, regions: list[tuple[float, float]] | None = None,
                   force: bool = False) -> CaptionProfile:
    """Add one clip's speech to a provisional profile's language evidence and re-decide (in place).

    No-op for a confident (locked) profile unless force=True.  Clips without speech add nothing.
    """
    if profile.confident and not force:
        return profile
    if media is None:
        return profile
    info = detect_language_info(media, start=start, duration=duration, regions=regions)
    if info["probs"]:
        sp = float(info["speech_s"])
        ev = dict(profile.evidence or {})
        for k, v in info["probs"].items():
            ev[k] = ev.get(k, 0.0) + v * sp
        profile.evidence = {k: round(v, 4) for k, v in sorted(ev.items(), key=lambda kv: -kv[1])[:12]}
        profile.evidence_s = round(float(profile.evidence_s or 0.0) + sp, 2)
    _apply_decision(profile, *_decide(profile.evidence, profile.evidence_s, profile.hint_lang,
                                      profile.hint_prior, profile.hint_strong))
    log.info("caption profile: %s", profile.decided_by)
    return profile


# =============================================================================================================
# Whisper model management
# =============================================================================================================

_MODELS: dict[tuple[str, str, str], object] = {}
_MODEL_LOCK = threading.RLock()
_MODEL_ALIASES = {"turbo": "large-v3-turbo"}
_DEVICE_CACHE: tuple[str, str] | None = None
_CUDA_RUNTIME_ERROR_RE = re.compile(
    r"cublas|cudnn|cudart|cuda|out of memory|cannot be loaded|is not found|device-side assert", re.I
)


_GPU_LIBS_ADDED = False


def _use_downloaded_gpu_libs() -> None:
    """NVIDIA libraries fetched by Settings -> Faster subtitles (gpu.py): put them on the library search path.
    Only once they passed gpu.check() (or while that check itself runs)."""
    global _GPU_LIBS_ADDED
    with _MODEL_LOCK:
        if _GPU_LIBS_ADDED:
            return
        try:
            import gpu

            lib = gpu.LIB_DIR if os.environ.get("FLICKCUT_GPU_TRY") == "1" else gpu.lib_dir_if_ready()
            if lib is None or not lib.is_dir():
                return
            if sys.platform == "win32":
                os.add_dll_directory(str(lib))
                os.environ["PATH"] = str(lib) + os.pathsep + os.environ.get("PATH", "")   # CTranslate2 uses LoadLibrary
            else:
                import ctypes
                # dlopen() only reads LD_LIBRARY_PATH at start-up: preload by full path so later loads by name succeed
                for pat in ("libcublasLt.so*", "libcublas.so*", "libcudnn*.so*"):
                    for f in sorted(lib.glob(pat)):
                        try:
                            ctypes.CDLL(str(f), mode=ctypes.RTLD_GLOBAL)
                        except OSError:
                            pass
            _GPU_LIBS_ADDED = True
        except Exception as e:
            log.debug("downloaded GPU libraries not used: %s", e)


def _cuda_runtime_ready() -> bool:
    """Verify CUDA inference shared libraries (cuBLAS 12) can actually load before picking CUDA.

    ctranslate2.get_cuda_device_count() only checks the NVIDIA driver, NOT whether cublas64_12.dll /
    libcublas.so.12 is present. Without this check, WhisperModel(..., device='cuda') succeeds on init
    and then crashes on every transcribe()/detect_language() call.
    """
    import ctypes
    _use_downloaded_gpu_libs()
    if sys.platform == "win32":
        # Check pip-installed nvidia-cublas-cu12 / nvidia-cudnn-cu12 DLL folders if present in venv
        for pkg in ("nvidia.cublas", "nvidia.cudnn"):
            try:
                mod = __import__(pkg, fromlist=["__path__"])
                for p in getattr(mod, "__path__", []):
                    bdir = Path(p) / "bin"
                    if bdir.is_dir():
                        os.add_dll_directory(str(bdir))
            except Exception:
                pass
        for dll in ("cublas64_12.dll", "cublasLt64_12.dll"):
            try:
                h = ctypes.WinDLL(dll)
            except OSError:
                log.info("CUDA Whisper disabled (%s not available) - using CPU int8", dll)
                return False
            try:        # only a probe: give the ~800 MB back (Whisper loads it again when it really runs)
                ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(h._handle))
            except Exception:
                pass
        return True
    for lib in ("libcublas.so.12", "libcublasLt.so.12"):
        try:
            ctypes.CDLL(lib)
        except OSError:
            log.info("CUDA Whisper disabled (%s not available) - using CPU int8", lib)
            return False
    return True


def _is_cuda_runtime_error(exc: BaseException) -> bool:
    return bool(_CUDA_RUNTIME_ERROR_RE.search(str(exc)))


def _fallback_device_to_cpu(reason: str = "") -> None:
    """Switch Whisper permanently to CPU int8 for this process and evict broken CUDA model instances."""
    global _DEVICE_CACHE
    with _MODEL_LOCK:
        _DEVICE_CACHE = ("cpu", "int8")
        for k in [k for k in _MODELS if k[1] == "cuda"]:
            _MODELS.pop(k, None)
    if reason:
        log.warning("Whisper CUDA runtime failed (%s) - switching to CPU int8 automatically", reason)


def detect_whisper_device() -> tuple[str, str]:
    """Auto-detect CUDA GPU (`cuda`, `float16`) via ctranslate2 with verified runtime libraries, else (`cpu`, `int8`)."""
    global _DEVICE_CACHE
    with _MODEL_LOCK:
        if _DEVICE_CACHE is not None:
            return _DEVICE_CACHE
        forced = os.environ.get("FLICKCUT_WHISPER_DEVICE", "").strip().lower()
        if forced == "cpu":
            _DEVICE_CACHE = ("cpu", "int8")
            return _DEVICE_CACHE
        try:
            import ctranslate2  # type: ignore
            if int(ctranslate2.get_cuda_device_count()) > 0 and _cuda_runtime_ready():
                types = set(ctranslate2.get_supported_compute_types("cuda"))
                ct = "float16" if "float16" in types else ("int8_float16" if "int8_float16" in types else "int8")
                _DEVICE_CACHE = ("cuda", ct)
                return _DEVICE_CACHE
        except Exception:
            pass
        _DEVICE_CACHE = ("cpu", "int8")
        return _DEVICE_CACHE


def get_model(name: str = DEFAULT_MODEL, *, force_cpu: bool = False):
    """Load (and download on first use into models/whisper) a faster-whisper model (CUDA float16 or CPU int8). Cached."""
    global _LAST_USED
    name = _MODEL_ALIASES.get(name, name)
    with _MODEL_LOCK:
        try:
            dev, ctype = ("cpu", "int8") if force_cpu else detect_whisper_device()
            key = (name, dev, ctype)
            if key in _MODELS:
                return _MODELS[key]
            try:
                from faster_whisper import WhisperModel
            except ImportError as e:
                raise RuntimeError("faster-whisper is not installed (pip install faster-whisper)") from e
            MODELS_DIR.mkdir(parents=True, exist_ok=True)
            try:                                    # leave CPU for the user + the other heavy slot
                import loadctl
                threads = loadctl.thread_budget()
            except Exception:
                threads = max(1, min(16, (os.cpu_count() or 4)))
            candidates = [(dev, ctype)] + ([("cpu", "int8")] if dev != "cpu" else [])
            t0 = time.time()
            m = None
            used_dc = (dev, ctype)
            err = None
            for d_try, c_try in candidates:
                if (name, d_try, c_try) in _MODELS:
                    return _MODELS[(name, d_try, c_try)]
                try:                                    # already cached -> no network needed at all
                    m = WhisperModel(name, device=d_try, compute_type=c_try, download_root=str(MODELS_DIR),
                                     cpu_threads=threads, local_files_only=True)
                    used_dc = (d_try, c_try)
                    break
                except Exception:
                    m = None
                for attempt in range(3 if m is None else 0):  # first use: download (HF sometimes drops the connection)
                    try:
                        log.info("downloading whisper model '%s' (%s/%s) into %s", name, d_try, c_try, MODELS_DIR)
                        m = WhisperModel(name, device=d_try, compute_type=c_try, download_root=str(MODELS_DIR),
                                         cpu_threads=threads)
                        used_dc = (d_try, c_try)
                        break
                    except Exception as e:
                        err = e
                        log.warning("loading whisper '%s' (%s/%s) failed (attempt %d): %s", name, d_try, c_try, attempt + 1, e)
                        time.sleep(2 + 3 * attempt)
                if m is not None:
                    break
            if m is None:
                raise RuntimeError(f"Could not load/download Whisper model '{name}' ({err}). "
                                   "Check the internet connection for the first run.")
            log.info("loaded whisper '%s' (%s/%s) in %.1fs", name, used_dc[0], used_dc[1], time.time() - t0)
            _MODELS[(name, used_dc[0], used_dc[1])] = m
            return m
        finally:
            _LAST_USED = time.monotonic()


_LAST_USED = 0.0
_IDLE_TIMER: threading.Timer | None = None


def release_models_when_idle(after_s: float = 90.0) -> None:
    """Free the Whisper models once nothing asked for one for `after_s` seconds. A VOD job makes its clips ~30-45 s
    apart, so it keeps the model for the whole batch (no 2 s reload per clip) and still holds nothing when idle."""
    global _IDLE_TIMER, _LAST_USED

    def check():
        global _IDLE_TIMER
        with _MODEL_LOCK:
            left = after_s - (time.monotonic() - _LAST_USED)
            if left > 0.5:                      # used again meanwhile: look again later
                _IDLE_TIMER = threading.Timer(left, check)
                _IDLE_TIMER.daemon = True
                _IDLE_TIMER.start()
                return
            _IDLE_TIMER = None
            n = release_models()
        if n:
            log.info("Freed the speech model after %.0f s without clips", after_s)

    with _MODEL_LOCK:
        _LAST_USED = time.monotonic()
        if _IDLE_TIMER is None or not _IDLE_TIMER.is_alive():
            _IDLE_TIMER = threading.Timer(after_s, check)
            _IDLE_TIMER.daemon = True
            _IDLE_TIMER.start()


def release_models() -> int:
    """Free every loaded Whisper model (RAM / GPU memory). Clipping workers call this after each clip's subtitles
    so idle jobs hold no model; the next clip reloads it from disk in a few seconds. Returns how many were freed."""
    import gc
    with _MODEL_LOCK:
        n = len(_MODELS)
        _MODELS.clear()
    gc.collect()
    return n


def _load_model_with_fallback(name: str, *, force_cpu: bool = False):
    """Try `name`, then smaller models, so a failed big download never kills captions."""
    chain = [name] + [m for m in ("small", "base") if m != name]
    last = None
    for n in chain:
        try:
            return n, get_model(n, force_cpu=force_cpu)
        except Exception as e:
            last = e
            log.warning("whisper model '%s' unavailable: %s", n, e)
    raise RuntimeError(f"no Whisper model could be loaded: {last}")


# =============================================================================================================
# language detection
# =============================================================================================================

def speech_regions(audio: np.ndarray, *, min_silence_ms: int = 400, pad_ms: int = 150) -> list[tuple[float, float]]:
    """Silero-VAD speech regions [(start_s, end_s)] of 16 kHz mono audio ([] if VAD is unavailable/no speech)."""
    if audio is None or len(audio) < SR // 2:
        return []
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        ts = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=min_silence_ms, speech_pad_ms=pad_ms))
    except Exception as e:
        log.warning("VAD unavailable (%s)", e)
        return []
    return [(t["start"] / SR, t["end"] / SR) for t in ts]


# Whisper's language head on (near) silence returns a fixed, meaningless distribution - top-3 en/cy/nn
# (measured: zeros -> en .33 / cy .23 / nn .21, white noise -> en .36 / nn .21 / cy .18).  Never trust it.
_NO_SPEECH_SIGNATURE = {"en", "cy", "nn"}
MIN_DETECT_SPEECH_S = 2.0


def detect_language_info(media: str | Path | np.ndarray, *, start: float = 0.0, duration: float | None = 90.0,
                         model: str = DETECT_MODEL, regions: list[tuple[float, float]] | None = None) -> dict:
    """{'probs': {lang: p}, 'speech_s': seconds of VAD speech used}.  probs == {} when there is too little speech.

    Only the VAD speech is used (silence/music gaps removed), split into up to three 30-s pieces whose
    probabilities are averaged weighted by their speech length (faster-whisper's own multi-segment option
    returns only the last piece's distribution).
    """
    audio = media if isinstance(media, np.ndarray) else load_audio(media, start, duration)
    if regions is None:
        regions = speech_regions(audio)
    pieces = [audio[int(s * SR):int(e * SR)] for s, e in regions]
    speech = np.concatenate(pieces) if pieces else np.zeros(0, np.float32)
    speech_s = len(speech) / SR
    if speech_s < MIN_DETECT_SPEECH_S:
        return {"probs": {}, "speech_s": round(speech_s, 2)}
    _, m = _load_model_with_fallback(model)
    win = 30 * SR
    acc: dict[str, float] = {}
    wsum = 0.0
    for k in range(0, min(len(speech), 3 * win), win):
        piece = speech[k:k + win]
        if len(piece) < MIN_DETECT_SPEECH_S * SR and wsum > 0:
            break
        try:
            try:
                _, _, all_probs = m.detect_language(audio=piece)
            except TypeError:                                   # very old faster-whisper: features only
                _, _, all_probs = m.detect_language(m.feature_extractor(piece))
        except Exception as e:
            if detect_whisper_device()[0] != "cpu" and _is_cuda_runtime_error(e):
                _fallback_device_to_cpu(str(e))
                _, m = _load_model_with_fallback(model, force_cpu=True)
                try:
                    _, _, all_probs = m.detect_language(audio=piece)
                except TypeError:
                    _, _, all_probs = m.detect_language(m.feature_extractor(piece))
            else:
                raise
        top3 = {kk for kk, _ in sorted(all_probs, key=lambda kv: -kv[1])[:3]}
        if top3 == _NO_SPEECH_SIGNATURE:
            continue
        wt = len(piece) / SR
        for kk, v in all_probs:
            acc[kk] = acc.get(kk, 0.0) + wt * float(v)
        wsum += wt
    if wsum <= 0:
        return {"probs": {}, "speech_s": round(speech_s, 2)}
    probs = {k: v / wsum for k, v in sorted(acc.items(), key=lambda kv: -kv[1])[:10]}
    return {"probs": probs, "speech_s": round(min(speech_s, wsum), 2)}


def detect_language_probs(media: str | Path | np.ndarray, *, start: float = 0.0, duration: float | None = 90.0,
                          model: str = DETECT_MODEL) -> dict[str, float]:
    """Language probabilities of the speech in the media ({} if there is not enough speech to tell)."""
    return detect_language_info(media, start=start, duration=duration, model=model)["probs"]


def detect_language(media: str | Path, *, start: float = 0.0, duration: float | None = 90.0,
                    model: str = DETECT_MODEL) -> str:
    """Most likely ISO language code of the speech in `media` ("en" if nothing could be detected)."""
    probs = detect_language_probs(media, start=start, duration=duration, model=model)
    if not probs:
        return "en"
    best = max(probs, key=probs.get)
    return "zh" if best == "yue" else best


# =============================================================================================================
# hallucination filtering
# =============================================================================================================

# Known Whisper junk (subtitle credits / outro phrases learnt from YouTube subtitles), many languages.
_JUNK_PATTERNS = [
    r"thank(s| you) (so much )?for watching", r"thanks for watching", r"please subscribe", r"like and subscribe",
    r"don'?t forget to (like|subscribe)", r"subtitles? (by|made by|created by)", r"amara\.org",
    r"transcri(bed|ption) by", r"captions? by", r"www\.[a-z0-9-]+\.(com|org|net)", r"see you (in the )?next (video|time)",
    r"字幕\s*(by|由|製作|提供|志願者|志愿者)", r"字幕by", r"索兰娅", r"索蘭婭", r"請?不吝點贊", r"请不吝点赞", r"明鏡與點點",
    r"明镜与点点", r"點點欄目", r"点点栏目", r"訂閱.{0,6}轉發", r"订阅.{0,6}转发", r"打賞支持", r"打赏支持",
    r"感謝(您的)?(收看|觀看)", r"感谢(您的)?(收看|观看)", r"謝謝(大家)?(收看|觀看)", r"谢谢(大家)?(收看|观看)",
    r"歡迎訂閱", r"欢迎订阅", r"記得訂閱", r"记得订阅", r"中文字幕", r"優優獨播劇場", r"优优独播剧场", r"YoYo Television",
    r"李宗盛", r"本字幕", r"字幕組", r"字幕组", r"ご視聴ありがとうございました", r"チャンネル登録",
    r"시청해\s*주셔서\s*감사합니다", r"구독과 좋아요",
    r"untertitel (im auftrag|von|der)", r"ondertiteling", r"ondertiteld door", r"bedankt voor het kijken",
    r"sous-titr(es|age)", r"merci d'avoir regardé", r"subtítulos (realizados )?por", r"gracias por ver",
    r"продолжение следует", r"субтитры", r"редактор субтитров", r"спасибо за просмотр", r"подписывайтесь на канал",
    r"izlediğiniz için teşekkür", r"abone olmayı unutmayın", r"beğenmeyi unutmayın", r"altyazı",
    r"grazie per la visione", r"iscriviti al canale", r"dziękuję za obejrzenie", r"subskrybuj",
    r"terima kasih sudah menonton", r"jangan lupa subscribe",
]
_JUNK_RE = re.compile("|".join(_JUNK_PATTERNS), re.IGNORECASE)

# Short outputs that are real speech sometimes but usually hallucinated in silence / music.
_WEAK_PHRASES = {
    "you", "thank you", "thanks", "thank you very much", "bye", "bye bye", "okay", "oh", "um", "uh", "hmm", "so",
    "謝謝", "谢谢", "謝謝大家", "谢谢大家", "嗯", "好", "啊", "哦", "喔", "おやすみなさい", "ありがとうございました",
    "dank je wel", "bedankt", "merci", "gracias", "danke",
}


def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[\W_]+", " ", s).strip()


def _similar(a: str, b: str) -> float:
    import difflib
    a, b = _norm_text(a).replace(" ", ""), _norm_text(b).replace(" ", "")
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _segment_reject_reason(seg, prompt: str | None, script: str = "latin") -> str | None:
    text = (seg.text or "").strip()
    if not text:
        return "empty"
    if _JUNK_RE.search(text) or _JUNK_RE.search(convert_zh(text, "t2s")):
        return "junk phrase"
    nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
    alp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
    cr = float(getattr(seg, "compression_ratio", 1.0) or 1.0)
    if nsp > 0.6 and alp < -0.8:
        return f"no speech (nsp={nsp:.2f}, lp={alp:.2f})"
    if alp < -1.25:
        return f"low confidence (lp={alp:.2f})"
    if cr > 3.2:                                          # true loops; mild repetition is de-duplicated later
        return f"repetitive (cr={cr:.2f})"
    if _norm_text(text) in _WEAK_PHRASES and (nsp > 0.25 or alp < -0.7):
        return f"weak filler (nsp={nsp:.2f}, lp={alp:.2f})"
    if prompt:
        nt, npr = _norm_text(text), _norm_text(prompt)
        if _similar(text, prompt) > 0.6 or (len(nt) >= 6 and nt in npr):
            return "prompt echo"
    words = list(getattr(seg, "words", None) or [])
    if words:
        probs = [float(w.probability) for w in words]
        if len(probs) >= 3 and float(np.mean(probs)) < 0.15:
            return f"low word probability ({np.mean(probs):.2f})"
        dur = max(1e-3, float(seg.end) - float(seg.start))
        # impossibly fast speech = hallucinated burst (CJK: characters/s, others: words/s)
        if script == "cjk":
            n_units = sum(_han_count(w.word) or 1 for w in words)
            limit = 15.0
        else:
            n_units = len(words)
            limit = 7.5
        # a confident segment (good logprob, no-speech ~0, sure words) is real speech whose timestamps Whisper
        # compressed (measured on streamerfour: 'How are we ever going to get out of here?' lp -0.21, nsp 0.0) - keep it
        sure = alp > -0.5 and nsp < 0.3 and float(np.mean(probs)) > 0.7
        if n_units >= 5 and n_units / dur > limit and not sure:
            return f"too fast ({n_units / dur:.1f} units/s)"
    return None


def _dedupe_repeats(words: list[Word], max_rep: int = 5, max_n: int = 6) -> list[Word]:
    """Cut runaway n-gram loops ('我們我們我們我們我們', 'go go go go go go go') to at most max_rep repeats."""
    out: list[Word] = []
    for w in words:
        out.append(w)
        key = lambda x: _norm_text(x.text)
        for n in range(1, max_n + 1):
            if len(out) < n * (max_rep + 1):
                continue
            tail = [key(x) for x in out[-n * (max_rep + 1):]]
            gram = tail[-n:]
            if all(tail[i * n:(i + 1) * n] == gram for i in range(max_rep + 1)) and any(gram):
                del out[-n:]
                break
    return out


# =============================================================================================================
# transcription
# =============================================================================================================

_ASS_TAG_RE = re.compile(r"\\[a-zA-Z]+\d*")
_BRACKETS = {"[": "]", "(": ")", "（": "）", "【": "】", "♪": "♪", "♫": "♫"}


def _annotation_mask(s: str) -> list[bool]:
    """True for characters of bracketed sound annotations: [Music], (laughs), （音樂）, 【笑】, ♪ ... ♪.
    An opening bracket without a matching close is just dropped itself (never the rest of the segment)."""
    mask = [False] * len(s)
    i = 0
    while i < len(s):
        ch = s[i]
        if ch in _BRACKETS:
            j = s.find(_BRACKETS[ch], i + 1)
            if j > i:
                for k in range(i, j + 1):
                    mask[k] = True
                i = j + 1
                continue
            mask[i] = True
        elif ch in "]）)】♪♫🎵🎶":
            mask[i] = True
        i += 1
    return mask


def _clean_segment_tokens(texts: list[str]) -> list[str]:
    """Remove ASS override tokens (\\N, \\b1 ... as whole tokens) and bracketed annotations from word texts."""
    texts = [_ASS_TAG_RE.sub("", t) for t in texts]
    joined = "".join(texts)
    mask = _annotation_mask(joined)
    if not any(mask):
        return texts
    out, i = [], 0
    for t in texts:
        out.append("".join(ch for k, ch in enumerate(t) if not mask[i + k]))
        i += len(t)
    return out


def _words_from_segment(seg, conv: str | None) -> list[Word]:
    raw = [w for w in (getattr(seg, "words", None) or []) if (w.word or "").strip()]
    if not raw:
        return []
    cleaned = _clean_segment_tokens([w.word for w in raw])
    keep = [k for k, t in enumerate(cleaned) if t.strip()]
    raw = [raw[k] for k in keep]
    if not raw:
        return []
    texts = [cleaned[k] for k in keep]
    if conv:
        # convert the whole segment at once (phrase-level conversions like 视频->影片 need context),
        # then map back to the tokens character by character when the length is preserved.
        joined = "".join(texts)
        conv_joined = convert_zh(joined, conv)
        if len(conv_joined) == len(joined):
            out, i = [], 0
            for t in texts:
                out.append(conv_joined[i:i + len(t)])
                i += len(t)
            texts = out
        else:
            texts = [convert_zh(t, conv) for t in texts]
    words = []
    for w, t in zip(raw, texts):
        t = t.replace("�", "")            # half a multi-byte character at a truncated window end
        if not t.strip():
            continue
        words.append(Word(start=float(w.start), end=float(w.end), text=t, prob=float(w.probability)))
    # zero-length words at the segment edges (e.g. the first character of a clip, start=end=0.0) have no usable
    # timing and are often a different character on every run: glue confident ones to their neighbour, drop the rest
    if len(words) >= 2 and words[0].end - words[0].start < 0.02:
        w0 = words.pop(0)
        if w0.prob >= 0.3:
            w1 = words[0]
            words[0] = Word(w1.start, w1.end, w0.text + w1.text, min(w0.prob, w1.prob))
    if len(words) >= 2 and words[-1].end - words[-1].start < 0.02 and words[-1].start - words[-2].end < 0.05:
        wl = words.pop()
        if wl.prob >= 0.3:
            wp = words[-1]
            words[-1] = Word(wp.start, wp.end, wp.text + wl.text, min(wp.prob, wl.prob))
    return words


def _fix_word_times(words: list[Word], script: str, clip_len: float | None) -> list[Word]:
    out: list[Word] = []
    prev_end = 0.0
    for w in words:
        s, e = max(0.0, w.start), max(0.0, w.end)
        if clip_len:
            s, e = min(s, clip_len), min(e, clip_len)
        if e < s:
            s, e = e, s
        n = max(1, len(re.sub(r"\s+", "", w.text)))
        cap = (0.55 * n + 0.25) if script == "cjk" else (0.12 * n + 0.6)
        cap = min(cap, 2.0)
        if e - s > cap:                     # Whisper stretches words over preceding silence: trust the end
            s = e - cap
        s = max(s, prev_end)                # monotonic, no overlaps
        if e < s + 0.04:
            e = s + 0.04
        out.append(Word(s, e, w.text, w.prob))
        prev_end = e
    return out


# Livestream vocabulary boosted via Whisper `hotwords` (never in initial_prompt, so it cannot trigger prompt echoes)
STREAM_HOTWORDS_EN = (
    "chat W L W's L's dub dubs bro bruh clip clip that pog poggers cap no cap fr ong rizz cooked "
    "clutch ace one tap no scope GG GGs ez diff NPC IRL VOD subs gifted prime raid donos "
    "twitch youtube kick tiktok shorts reels omegle ometv discord mods ban stream sub dono emote hype subathon "
    "FiveM GTA Valorant CS2 Apex Warzone Fortnite League Minecraft Roblox"
)

_CHAT_MISHEARDS = {"shot", "shed", "chad", "sat", "chart", "check", "shat"}
_SHOT_OBJECT_NEXT = {
    "him", "her", "me", "us", "them", "it", "at", "a", "my", "his", "the",
    "down", "up", "out", "gun", "through", "over", "back", "in", "on", "to",
}
_GREET_CHAT_PREV = {"yo", "hey", "ay", "ayo", "ayoo", "listen", "wait", "nah", "bro", "bruh", "thanks", "bye", "goodbye"}
_CHAT_FOLLOW_PHRASES = {("is", "this"), ("am", "i"), ("are", "we"), ("do", "we"), ("look", "at"), ("spam", "w"), ("spam", "l")}
_W_OR_L = {"w", "w's", "ws", "l", "l's", "ls", "dub", "dubs"}
_CLIP_TRIGGERS = {"mods", "chat", "someone", "somebody", "yo", "bro", "bruh", "please", "pls"}
_NOCAP_PREV = {"bro", "bruh", "nah", "yo", "fr", "real", "lowkey", "honestly", "actually", "deadass", "literally"}


def _word_core(text: str) -> tuple[str, str, str]:
    """Split word token into (leading_space_and_punct, core_lower, trailing_punct)."""
    m = re.match(r"^(\s*[^\w']*)([\w']+)([^\w']*)$", text or "")
    if not m:
        return "", (text or "").strip().lower(), ""
    return m.group(1), m.group(2).lower(), m.group(3)


# Hate slurs are never shown or put in a title as-is (platforms strike/ban channels for them). Spoken audio is left
# alone; the on-screen word keeps its first and last letter ("n***a") so the line still reads naturally.
_SLUR_RE = re.compile(
    r"(?i)\b(?:n[i1!]gg(?:a|ah|uh|er|ur|az|ers?|as|ahs|uhs)?s?|f[a@]gg?(?:ot|it|y)?s?|ret[a@]rd(?:s|ed)?|k[iy]kes?|"
    r"sp[i1]cs?|ch[i1]nks?|tr[a@]nn(?:y|ies)|wetbacks?|g[o0]{2}ks?|beaners?)\b")


def _mask(m: re.Match) -> str:
    s = m.group(0)
    return s[0] + "*" * (len(s) - 2) + s[-1] if len(s) > 2 else s[0] + "*"


def mask_slurs(text: str) -> str:
    return _SLUR_RE.sub(_mask, text or "")


def has_slur(text: str) -> bool:
    return bool(_SLUR_RE.search(text or "")) or bool(re.search(r"\b\w\*{2,}\w\b", text or ""))


def censor_words(words: list[Word]) -> list[Word]:
    return [Word(w.start, w.end, mask_slurs(w.text), w.prob) if _SLUR_RE.search(w.text or "") else w for w in words]


def _replace_word_text(w: Word, new_core: str) -> Word:
    pre, _, post = _word_core(w.text)
    return Word(w.start, w.end, f"{pre}{new_core}{post}", w.prob)


def fix_stream_phrases(words: list[Word], language: str = "en", *, context: str = "") -> list[Word]:
    """Fix high-confidence livestream ASR confusions (e.g. 'w in the shot' -> 'W in the chat') while preserving
    exact per-word timestamps and avoiding false positives in gameplay/FPS dialogue."""
    if not words or not str(language or "").lower().startswith("en"):
        return words
    out = list(words)
    cores = [_word_core(w.text)[1] for w in out]
    ctx_low = (context or "").lower()
    omegle_ctx = any(k in ctx_low for k in ("omegle", "ometv", "ome tv", "monkey", "stranger"))

    # Pass 1: Collapse "double u / double you" before "in [the] chat/shot" into "W",
    # "five m" -> "FiveM", "one v one..five" -> "1v1..1v5", and "g g" -> "GG"
    _NUM_MAP = {"one": "1", "1": "1", "two": "2", "2": "2", "three": "3", "3": "3", "four": "4", "4": "4", "five": "5", "5": "5"}
    i = 0
    while i < len(out) - 1:
        if i + 2 < len(out) and cores[i] == "double" and cores[i + 1] in ("u", "you") and cores[i + 2] == "in":
            pre = _word_core(out[i].text)[0]
            post = _word_core(out[i + 1].text)[2]
            merged = Word(out[i].start, out[i + 1].end, f"{pre}W{post}", min(out[i].prob, out[i + 1].prob))
            out[i:i + 2] = [merged]
            cores[i:i + 2] = ["w"]
            continue
        if cores[i] in ("five", "5") and cores[i + 1] in ("m", "em"):
            pre = _word_core(out[i].text)[0]
            post = _word_core(out[i + 1].text)[2]
            merged = Word(out[i].start, out[i + 1].end, f"{pre}FiveM{post}", min(out[i].prob, out[i + 1].prob))
            out[i:i + 2] = [merged]
            cores[i:i + 2] = ["fivem"]
            continue
        if (i + 2 < len(out) and cores[i] in ("one", "1") and cores[i + 1] in ("v", "vs", "versus")
                and cores[i + 2] in _NUM_MAP):
            pre = _word_core(out[i].text)[0]
            post = _word_core(out[i + 2].text)[2]
            tok = f"1v{_NUM_MAP[cores[i + 2]]}"
            merged = Word(out[i].start, out[i + 2].end, f"{pre}{tok}{post}",
                          min(out[i].prob, out[i + 1].prob, out[i + 2].prob))
            out[i:i + 3] = [merged]
            cores[i:i + 3] = [tok]
            continue
        if cores[i] == "g" and cores[i + 1] in ("g", "gs", "g's") and (out[i + 1].start - out[i].end) <= 0.35:
            pre = _word_core(out[i].text)[0]
            post = _word_core(out[i + 1].text)[2]
            tok = "GG" if cores[i + 1] == "g" else "GGs"
            merged = Word(out[i].start, out[i + 1].end, f"{pre}{tok}{post}", min(out[i].prob, out[i + 1].prob))
            out[i:i + 2] = [merged]
            cores[i:i + 2] = [tok.lower()]
            continue
        i += 1

    n = len(out)
    for i in range(n):
        c = cores[i]
        nxt = cores[i + 1] if i + 1 < n else ""
        nxt2 = cores[i + 2] if i + 2 < n else ""
        prv = cores[i - 1] if i > 0 else ""
        prv2 = cores[i - 2] if i > 1 else ""

        # 1. "w/l in [the] shot/shed/chad/..." -> "chat"
        if c in _CHAT_MISHEARDS:
            if (prv == "the" and prv2 == "in" and i >= 3 and cores[i - 3] in _W_OR_L):
                out[i] = _replace_word_text(out[i], "chat")
                cores[i] = "chat"
                continue
            if (prv == "in" and prv2 in _W_OR_L):
                out[i] = _replace_word_text(out[i], "chat")
                cores[i] = "chat"
                continue
            # "put/spam/drop/type [a/some] w's in the shot" (window up to 5 words back)
            if prv == "the" and prv2 == "in":
                win = set(cores[max(0, i - 6):i - 2])
                if win & _W_OR_L or (win & {"spam", "type", "drop"}):
                    out[i] = _replace_word_text(out[i], "chat")
                    cores[i] = "chat"
                    continue
            # 2. Direct stream-chat address ("yo shot", "what's up shot", "shot is this real")
            if nxt not in _SHOT_OBJECT_NEXT:
                if (c in ("shot", "chad", "shed") and (nxt, nxt2) in _CHAT_FOLLOW_PHRASES):
                    out[i] = _replace_word_text(out[i], "chat")
                    cores[i] = "chat"
                    continue
                if c in ("shot", "chad") and (
                    (prv == "up" and prv2 in ("what's", "whats", "what"))
                    or (prv in _GREET_CHAT_PREV and (nxt == "" or nxt in ("look", "clip", "spam", "are", "am", "is", "do", "we", "i", "did", "what")))
                ):
                    out[i] = _replace_word_text(out[i], "chat")
                    cores[i] = "chat"
                    continue

        # 3. "mods / chat / someone click that" -> "clip that"
        if c == "click" and nxt in ("that", "it", "this") and (prv in _CLIP_TRIGGERS or prv2 in _CLIP_TRIGGERS):
            out[i] = _replace_word_text(out[i], "clip")
            cores[i] = "clip"
            continue

        # 4. "bro no cop / no cab" -> "no cap"
        if c in ("cop", "cab") and prv == "no" and (prv2 in _NOCAP_PREV or nxt in ("", "bro", "bruh", "fr")):
            out[i] = _replace_word_text(out[i], "cap")
            cores[i] = "cap"
            continue

        # 5. "omega" -> "Omegle" when in Omegle stream context
        if c == "omega" and (omegle_ctx or prv == "on"):
            if omegle_ctx:
                out[i] = _replace_word_text(out[i], "Omegle")
                cores[i] = "omegle"
                continue
    return out


def parse_word_fixes(text: str | None) -> list[tuple[str, str]]:
    """Remembered subtitle corrections: "wrong => right" separated by new lines or semicolons."""
    out: dict[str, tuple[str, str]] = {}
    for part in re.split(r"[;\n]+", str(text or "")):
        if "=>" not in part:
            continue
        wrong, right = (x.strip() for x in part.split("=>", 1))
        key = _fix_key(wrong)
        if key and right:
            out[key] = (wrong, right)
    return list(out.values())[:200]


def _fix_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").casefold())


def apply_word_fixes(words: list[Word], fixes) -> list[Word]:
    """Apply remembered corrections to whole words only ("art" never changes "party"). A wrong phrase may span several
    recognised words ("val rant" -> "Valorant"); timing and the punctuation around it are kept."""
    if isinstance(fixes, str):
        fixes = parse_word_fixes(fixes)
    table = {_fix_key(a): b for a, b in (fixes or []) if _fix_key(a) and b}
    if not table or not words:
        return list(words or [])
    out: list[Word] = []
    i, n = 0, len(words)
    while i < n:
        joined, hit = "", None
        for j in range(i, min(n, i + 8)):
            joined += _fix_key(words[j].text)
            if joined in table:
                hit = (j, table[joined])
        if hit is None:
            out.append(words[i])
            i += 1
            continue
        j, right = hit
        first, last = words[i], words[j]
        head = re.match(r"^[\W_]*", first.text.strip()).group(0)
        tail = re.search(r"[\W_]*$", last.text.strip()).group(0)
        parts = right.split() or [right]
        span = max(0.001 * len(parts), last.end - first.start)
        step = span / len(parts)
        for k, part in enumerate(parts):
            text = (head if k == 0 else "") + part + (tail if k == len(parts) - 1 else "")
            ws = first.start + k * step
            we = max(ws + 0.001, last.end if k == len(parts) - 1 else first.start + (k + 1) * step)
            out.append(Word(start=round(ws, 3), end=round(we, 3), text=text, prob=1.0))
        i = j + 1
    return out


def _asr_kwargs(language: str, prompt: str | None, beam_size: int, hotwords: str | None = None) -> dict:
    kw = dict(language=language, task="transcribe", beam_size=beam_size, word_timestamps=True,
              vad_filter=True, vad_parameters=dict(min_silence_duration_ms=500, speech_pad_ms=250),
              condition_on_previous_text=False, initial_prompt=prompt or None,
              no_speech_threshold=0.6, log_prob_threshold=-1.0, compression_ratio_threshold=2.8,
              # repetition_penalty + max_new_tokens + few fallback temperatures stop the "呃呃呃呃..." /
              # "沒煞車沒煞車..." loops that otherwise cost minutes per clip on fast police-radio speech.
              temperature=(0.0, 0.3, 0.6), repetition_penalty=1.1, max_new_tokens=200)
    if hotwords:
        kw["hotwords"] = hotwords
    return kw


BURST_GRACE_S = 1.0         # segments of an already-decoded 30-s window arrive back to back (ms apart)
FINISH_PROGRESS = 0.5       # past the deadline, a pass that has done this fraction of the speech may finish ...
EXTEND_FACTOR = 2.5         # ... as long as it stays within EXTEND_FACTOR x the original budget


def _speech_progress(regions, t: float, total: float) -> float:
    if not regions:
        return min(1.0, t / total) if total > 0 else 1.0
    tot = sum(e - s for s, e in regions)
    return min(1.0, _speech_in(regions, 0.0, t) / tot) if tot > 0 else 1.0


_ASR_LOCKS_GUARD = threading.Lock()
_ASR_MODEL_LOCKS: dict[int, threading.Lock] = {}
_ASR_ACTIVE_THREADS: dict[int, threading.Thread] = {}


def _cleanup_asr_state(key: int) -> None:
    with _ASR_LOCKS_GUARD:
        _ASR_MODEL_LOCKS.pop(key, None)
        _ASR_ACTIVE_THREADS.pop(key, None)


def _asr_model_state(m) -> tuple[threading.Lock, int]:
    import weakref
    key = id(m)
    with _ASR_LOCKS_GUARD:
        lock = _ASR_MODEL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ASR_MODEL_LOCKS[key] = lock
            try:
                weakref.finalize(m, _cleanup_asr_state, key)
            except TypeError:
                pass
        return lock, key


def _is_asr_busy(m) -> bool:
    with _ASR_LOCKS_GUARD:
        th = _ASR_ACTIVE_THREADS.get(id(m))
        return th is not None and th.is_alive()


def _run_asr(m, audio: np.ndarray, kwargs: dict, deadline: float, *, regions=None,
             hard_deadline: float | None = None, stats: dict | None = None) -> tuple[list, object, float | None]:
    """Run faster-whisper with a wall-clock budget.  Returns (segments, info, hit_at).

    faster-whisper decodes 30-s windows and then yields all of a window's segments at once, so the budget is
    checked between segments in a consumer while a worker thread decodes:
      * segments that are already decoded are always kept (QA: a busy CPU hit the old deadline right after the
        FIRST segment of a single-window clip and threw the other 24 s of finished captions away);
      * past `deadline` a pass that has captioned >= FINISH_PROGRESS of the speech (or whose measured speed says
        it will finish soon) is extended, up to `hard_deadline` (default deadline + 1.5 x budget);
      * otherwise it stops: hit_at = end of the last kept segment (0.0 if none).
    Exceptions of the decoder (e.g. 'mkl_malloc: failed to allocate memory') are re-raised in the caller.
    """
    import queue
    kwargs = dict(kwargs)
    t0 = time.time()
    clip_len = len(audio) / SR
    if hard_deadline is None:
        hard_deadline = deadline + 1.5 * max(1.0, deadline - t0)
    q: queue.Queue = queue.Queue()
    stop = threading.Event()
    mlock, mkey = _asr_model_state(m)

    def worker():
        try:
            # Serialize .transcribe() per WhisperModel instance so a timed-out daemon never races the next call.
            with mlock:
                if stop.is_set():
                    q.put(("done", None))
                    return
                kw = dict(kwargs)
                try:
                    # NOTE: hallucination_silence_threshold is deliberately NOT used: measured 62-78 s instead of 18 s
                    # on cam_gta_en (it re-decodes windows); VAD + our own segment filters do that job.
                    seg_iter, info = m.transcribe(audio, **kw)
                except TypeError:                          # older faster-whisper without these options
                    for k in ("repetition_penalty", "max_new_tokens", "hotwords"):
                        kw.pop(k, None)
                    seg_iter, info = m.transcribe(audio, **kw)
                q.put(("info", info))
                for seg in seg_iter:
                    q.put(("seg", seg))
                    if stop.is_set():
                        break
                q.put(("done", None))
        except BaseException as e:                     # noqa: BLE001 - handed to the caller
            q.put(("error", e))

    th = threading.Thread(target=worker, name="captions-asr", daemon=True)
    with _ASR_LOCKS_GUARD:
        _ASR_ACTIVE_THREADS[mkey] = th
    th.start()
    segments, info, hit = [], None, None
    extended = False
    t_last_item = t0
    try:
        while True:
            now = time.time()
            timeout = (deadline - now) if now < deadline else BURST_GRACE_S
            try:
                kind, val = q.get(timeout=max(0.05, min(timeout, max(0.05, hard_deadline - now))))
            except queue.Empty:
                now = time.time()
                if now < deadline:
                    continue
                last = float(segments[-1].end) if segments else 0.0
                p = _speech_progress(regions, last, clip_len)
                el = now - t0
                est_left = el * (1.0 - p) / max(p, 0.03)
                if now < hard_deadline:
                    if p >= FINISH_PROGRESS or now + est_left <= hard_deadline:
                        # most of the audio is done (or the measured speed says it ends soon): let it finish
                        deadline = min(hard_deadline, now + max(15.0, 1.5 * est_left + 5.0))
                        extended = True
                        continue
                    if t_last_item < deadline:
                        # the window being decoded started before the deadline: it cannot be cancelled (the CPU is
                        # spent anyway), so wait for its segments instead of discarding them
                        extended = True
                        continue
                hit = last
                stop.set()
                break
            t_last_item = time.time()
            if kind == "info":
                info = val
            elif kind == "seg":
                segments.append(val)
            elif kind == "done":
                break
            else:
                stop.set()
                raise val
    finally:
        th.join(timeout=0.2)
        if not th.is_alive():
            with _ASR_LOCKS_GUARD:
                if _ASR_ACTIVE_THREADS.get(mkey) is th:
                    _ASR_ACTIVE_THREADS.pop(mkey, None)
    if stats is not None:
        stats.update(asr_wall=round(time.time() - t0, 2), extended=extended,
                     progress=round(_speech_progress(regions, float(segments[-1].end) if segments else 0.0,
                                                     clip_len), 3) if hit is not None else 1.0)
    return segments, info, hit


@dataclass
class _Seg:
    start: float
    end: float
    text: str
    words: list


def _filter_segments(segments, prompt: str | None, script: str, conv: str | None, offset: float = 0.0
                     ) -> tuple[list[_Seg], list]:
    kept: list[_Seg] = []
    rejected = []
    prev_text = None
    rep = 0
    for seg in segments:
        why = _segment_reject_reason(seg, prompt, script)
        txt = (seg.text or "").strip()
        if why is None:
            if prev_text is not None and _norm_text(txt) == _norm_text(prev_text):
                rep += 1
                if rep >= 2:
                    why = "repeated segment"
            else:
                rep = 0
            prev_text = txt
        if why:
            rejected.append((round(float(seg.start) + offset, 2), round(float(seg.end) + offset, 2), txt[:120], why))
            continue
        txt = txt.replace("�", "")
        ws = _words_from_segment(seg, conv)
        for w in ws:
            w.start += offset
            w.end += offset
        if ws:
            kept.append(_Seg(float(seg.start) + offset, float(seg.end) + offset,
                             convert_zh(txt, conv) if conv else txt, ws))
    return kept, rejected


def _units_count(words: list[Word], script: str) -> int:
    if script == "cjk":
        return sum(max(1, _han_count(w.text)) for w in words)
    return len(words)


def _uncovered(regions: list[tuple[float, float]], words: list[Word], pad: float = 1.0,
               merge_gap: float = 0.6) -> list[tuple[float, float]]:
    """Parts of the VAD speech regions that no word (± pad) covers."""
    cov = sorted((w.start - pad, w.end + pad) for w in words)
    out = []
    for s, e in regions:
        cur = s
        for a, b in cov:
            if b <= cur or a >= e:
                continue
            if a > cur:
                out.append((cur, a))
            cur = max(cur, b)
            if cur >= e:
                break
        if cur < e:
            out.append((cur, e))
    merged: list[list[float]] = []
    for s, e in out:
        if merged and s - merged[-1][1] <= merge_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def _speech_in(regions, a: float, b: float) -> float:
    return sum(max(0.0, min(e, b) - max(s, a)) for s, e in regions)


@contextmanager
def _transcribe_file_lock(lock_path: Path, timeout: float = 240.0):
    """OS-managed cross-process lock (never unlinked; OS releases it automatically on process exit/crash)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    locked = False
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                time.sleep(0.1)
        yield locked
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            fh.close()
        except OSError:
            pass


def transcribe(media: str | Path, *, language: str | None = None, model: str | None = None,
               initial_prompt: str | None = None, script_hint: str | None = None,
               profile: CaptionProfile | dict | None = None, start: float = 0.0,
               duration: float | None = None, beam_size: int = 5,
               time_budget_s: float | None = None, fill_gaps: bool = True,
               hotwords: str | None = None, context_title: str = "") -> Transcript:
    """Transcribe one clip.  Pass the stream's `profile` (from make_profile) for consistency.

    Without a profile the language is detected from this clip (not recommended for multi-clip streams).
    A provisional profile (confident=False) is refined in place from this clip's speech.
    Never raises because of bad audio: returns an empty Transcript instead (and logs why).
    Word texts are display-ready (converted to Traditional Chinese for zh-TW streams), times relative to `start`.

    Safety nets (fill_gaps=True): VAD speech that got no caption (Whisper sometimes ends a 30-s window early and
    stretches the next words over the gap) is re-transcribed region by region; a clip whose speech is almost
    entirely uncaptioned because it is in another language than the profile is re-run in the detected language.
    """
    t_all = time.time()
    in_dict = profile if isinstance(profile, dict) else None
    if in_dict is not None:
        profile = CaptionProfile.from_dict(in_dict)
    try:
        audio = load_audio(media, start, duration, clean=True)
    except Exception as e:
        log.error("could not decode audio of %s: %s", media, e)
        prof = profile or profile_for_language(language or ("zh" if script_hint == "cjk" else "en"))
        return Transcript(language=prof.language, words=[], script=script_hint or prof.script,
                          debug={"media": str(media), "error": str(e), "profile": prof.to_dict()})
    clip_len = len(audio) / SR
    dbg: dict = {"media": str(media), "start": start, "clip_len": round(clip_len, 2)}
    has_audio = clip_len >= 0.3 and float(np.abs(audio).max(initial=0.0)) >= 1e-4
    regions = speech_regions(audio) if has_audio else []
    dbg["speech_s"] = round(sum(e - s for s, e in regions), 2)

    stream_prof = profile                    # the caller's stream profile object (updated in place when it learns)
    if profile is None:
        lang = language
        if not lang:
            lang = "zh" if script_hint == "cjk" else "en"
            if has_audio and script_hint != "cjk":
                try:
                    with _transcribe_file_lock(MODELS_DIR / ".transcribe.lock"):
                        probs = detect_language_info(audio, regions=regions)["probs"]
                    if probs:
                        lang = max(probs, key=probs.get)
                except Exception as e:
                    log.warning("language detection failed: %s", e)
        profile = profile_for_language(lang, model=model, reason="per-clip")
    else:
        if not profile.confident and not language and has_audio:
            try:
                with _transcribe_file_lock(MODELS_DIR / ".transcribe.lock"):
                    refine_profile(profile, audio, regions=regions)
            except Exception as e:
                log.warning("profile refinement failed: %s", e)
            if in_dict is not None:                         # caller passed a dict: update it in place too
                in_dict.clear()
                in_dict.update(profile.to_dict())
        if language or model:
            d = profile.to_dict()
            if language and language != profile.language:
                base = profile_for_language(language, variant=profile.hint_variant, model=profile.model)
                d.update(language=base.language, script=base.script, convert=base.convert, variant=base.variant,
                         initial_prompt=base.initial_prompt)
            if model:
                d["model"] = model
            profile = CaptionProfile.from_dict(d)
    script = script_hint or profile.script
    prompt = initial_prompt if initial_prompt is not None else profile.initial_prompt
    dbg["profile"] = profile.to_dict()

    if not has_audio:
        dbg["note"] = "no audio"
        return Transcript(language=profile.language, words=[], script=script, debug=dbg)

    lock_cm = _transcribe_file_lock(MODELS_DIR / ".transcribe.lock")
    lock_cm.__enter__()

    def _effective_hotwords(lang: str) -> str | None:
        parts = []
        if str(lang or "").lower().startswith("en"):
            parts.append(STREAM_HOTWORDS_EN)
        if hotwords and hotwords.strip():
            parts.append(re.sub(r"[,;\n]+", " ", hotwords).strip())
        # Also boost distinctive words from the stream title (e.g. "Omegle", "Valorant", streamer handles)
        if context_title:
            title_words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9']{2,20}", context_title)
                           if w.lower() not in {"the", "and", "for", "with", "this", "that", "live", "stream", "vod", "part"}]
            if title_words:
                parts.append(" ".join(dict.fromkeys(title_words[:12])))
        joined = " ".join(p for p in parts if p).strip()
        return joined[:400] or None

    try:
        try:
            used_model, m = _load_model_with_fallback(profile.model)
        except Exception as e:
            log.error("no whisper model: %s", e)
            dbg["error"] = str(e)
            return Transcript(language=profile.language, words=[], script=script, debug=dbg)
        dbg["model"] = used_model
        t0 = time.time()
        budget = time_budget_s if time_budget_s is not None else max(180.0, 4.0 * clip_len)
        deadline = t0 + budget
        hw = _effective_hotwords(profile.language)
        try:
            segments, info, hit = _run_asr(m, audio, _asr_kwargs(profile.language, prompt, beam_size, hw), deadline)
        except Exception as e:
            if detect_whisper_device()[0] != "cpu" and _is_cuda_runtime_error(e):
                _fallback_device_to_cpu(str(e))
                try:
                    used_model, m = _load_model_with_fallback(profile.model, force_cpu=True)
                    dbg["model"] = used_model
                    deadline = time.time() + budget
                    segments, info, hit = _run_asr(m, audio, _asr_kwargs(profile.language, prompt, beam_size, hw), deadline)
                except Exception as e_cpu:
                    e = e_cpu
                else:
                    e = None
            if e is not None:
                if used_model != DETECT_MODEL:
                    log.warning("transcription on %s failed (%s) - falling back to %s", used_model, e, DETECT_MODEL)
                    try:
                        used_model, m = _load_model_with_fallback(DETECT_MODEL)
                        dbg["model"] = used_model
                        deadline = time.time() + max(90.0, 2.5 * clip_len)
                        segments, info, hit = _run_asr(
                            m, audio, _asr_kwargs(profile.language, prompt, min(beam_size, 2), hw), deadline
                        )
                    except Exception as e2:
                        log.error("transcription failed: %s", e2)
                        dbg["error"] = str(e2)
                        return Transcript(language=profile.language, words=[], script=script, debug=dbg)
                else:
                    log.error("transcription failed: %s", e)
                    dbg["error"] = str(e)
                    return Transcript(language=profile.language, words=[], script=script, debug=dbg)
        if hit is not None:
            log.warning("transcription time budget (%.0fs) exceeded at %.1fs of %.1fs - keeping what we have",
                        budget, hit, clip_len)
            dbg["budget_hit"] = round(hit, 1)
        dbg["asr_s"] = round(time.time() - t0, 2)
        conv = profile.convert
        segs, rejected = _filter_segments(segments, prompt, script, conv)
        out_lang = profile.language

        # Loud-game / screaming / whispered speech rescue: if audio has real energy (> -42 dBFS)
        # yet the strict VAD pass returned < 3 words, retry once with sensitive VAD (still strictly filtered).
        n_words_init = sum(len(s.words) for s in segs)
        rms_db = 20.0 * math.log10(max(1e-7, float(np.sqrt(np.mean(audio * audio)))))
        if n_words_init < 3 and clip_len >= 2.0 and rms_db > -42.0 and hit is None and time.time() < deadline - 10:
            try:
                kw_sens = _asr_kwargs(out_lang, prompt, min(beam_size, 3), hw)
                if not regions and clip_len <= 25.0:
                    kw_sens["vad_filter"] = False
                    kw_sens.pop("vad_parameters", None)
                else:
                    kw_sens["vad_parameters"] = dict(threshold=0.30, min_silence_duration_ms=300, speech_pad_ms=300)
                sens_segs, _, _ = _run_asr(m, audio, kw_sens, min(deadline, time.time() + max(30.0, 2.0 * clip_len)))
                sens_kept, sens_rej = _filter_segments(sens_segs, prompt, script, conv)
                if sum(len(s.words) for s in sens_kept) > n_words_init:
                    segs, rejected = sens_kept, sens_rej
                    dbg["vad_rescue"] = True
            except Exception as e:
                log.warning("sensitive VAD rescue failed: %s", e)

        # If time budget was hit early on a larger model, finish the uncaptioned tail with the fast 'small' model
        if hit is not None and hit < clip_len - 1.5 and used_model != DETECT_MODEL:
            try:
                _, m_fast = _load_model_with_fallback(DETECT_MODEL)
                tail = audio[int(hit * SR):]
                if len(tail) >= SR and m_fast is not m and not _is_asr_busy(m_fast):
                    t_segs, _, _ = _run_asr(
                        m_fast, tail, _asr_kwargs(out_lang, prompt, 2, _effective_hotwords(out_lang)),
                        time.time() + max(60.0, 2.0 * (clip_len - hit))
                    )
                    tail_kept, tail_rej = _filter_segments(t_segs, prompt, script, conv, offset=hit)
                    segs.extend(tail_kept)
                    rejected.extend(tail_rej)
                    dbg["tail_filled_with"] = DETECT_MODEL
            except Exception as e:
                log.warning("tail fallback failed: %s", e)

        speech_s = dbg["speech_s"]
        if fill_gaps and regions and speech_s >= 5.0 and hit is None:
            # --- safety net 1: almost nothing captioned although there is plenty of speech -> wrong language?
            words0 = [w for s in segs for w in s.words]
            frac = max(0.0, 1.0 - sum(e - s for s, e in _uncovered(regions, words0)) / speech_s)
            # (decoding with fallback temperatures is not deterministic: a wrong-language pass may "translate" part
            #  of the speech, so coverage can be 0.03 on one run and 0.31 on the next -> check up to 0.5 coverage,
            #  demanding a clearer detection the more was already captioned)
            if frac < 0.5 and time.time() < deadline - 10:
                try:
                    info2 = detect_language_info(audio, regions=regions)
                    probs = info2["probs"]
                    best = max(probs, key=probs.get) if probs else None
                    if best == "yue":
                        best = "zh"
                    best_p = (probs.get(best, 0.0) + (probs.get("yue", 0.0) if best == "zh" else 0.0)) if best else 0.0
                    if (best and best != profile.language and best not in FONT_UNSUPPORTED_LANGS
                            and best_p >= (0.6 if frac < 0.25 else 0.85)):
                        alt = profile_for_language(best, variant=profile.hint_variant, model=profile.model)
                        alt_script = script_hint or alt.script
                        seg2, _, hit2 = _run_asr(m, audio, _asr_kwargs(alt.language, alt.initial_prompt, beam_size),
                                                 deadline)
                        k2, rej2 = _filter_segments(seg2, alt.initial_prompt, alt_script, alt.convert)
                        n_new = sum(len(s.words) for s in k2)
                        if n_new > 2 * len(words0) + 2:
                            log.warning("captions: clip speech is %s (p=%.2f), not the stream's %s - captioned as %s",
                                        best, best_p, profile.language, best)
                            dbg["language_override"] = {"from": profile.language, "to": best,
                                                        "p": round(best_p, 3), "coverage_before": round(frac, 2)}
                            segs, rejected, script, prompt = k2, rej2, alt_script, alt.initial_prompt
                            out_lang, conv = best, alt.convert
                            # self-healing: a stream profile locked on the wrong language (e.g. by an ambiguous
                            # first clip) learns from this clip, so later clips don't all need the double pass
                            if (stream_prof is not None and not language
                                    and stream_prof.decided_by != "explicit language"):
                                sp = float(info2["speech_s"])
                                ev = dict(stream_prof.evidence or {})
                                for k, v in probs.items():
                                    ev[k] = ev.get(k, 0.0) + v * sp
                                stream_prof.evidence = {k: round(v, 4) for k, v in
                                                        sorted(ev.items(), key=lambda kv: -kv[1])[:12]}
                                stream_prof.evidence_s = round(float(stream_prof.evidence_s or 0.0) + sp, 2)
                                _apply_decision(stream_prof, *_decide(stream_prof.evidence, stream_prof.evidence_s,
                                                                      stream_prof.hint_lang, stream_prof.hint_prior,
                                                                      stream_prof.hint_strong))
                                log.warning("caption profile re-decided: %s", stream_prof.decided_by)
                                if in_dict is not None:
                                    in_dict.clear()
                                    in_dict.update(stream_prof.to_dict())
                except Exception as e:
                    log.warning("language safety net failed: %s", e)

            # --- safety net 2: re-transcribe uncaptioned speech and stretched (implausibly sparse) segments
            try:
                segs, gap_dbg = _fill_gaps(m, audio, regions, segs, script, out_lang, prompt, conv,
                                           beam_size, deadline, clip_len, hotwords=_effective_hotwords(out_lang))
                if gap_dbg:
                    dbg["gaps"] = gap_dbg
            except Exception as e:
                log.warning("gap filling failed: %s", e)

        words = sorted((w for s in segs for w in s.words), key=lambda w: w.start)
        words = [w for w in words if not (w.prob < 0.02 and len(w.text.strip()) <= 2)]
        words = _dedupe_repeats(words)
        phrase_ctx = f"{context_title} {hotwords or ''}".strip()
        words = fix_stream_phrases(words, out_lang, context=phrase_ctx)
        words = _fix_word_times(words, script, clip_len)
        if speech_s >= 5.0:
            unc = sum(e - s for s, e in _uncovered(regions, words))
            cov = round(max(0.0, 1.0 - unc / speech_s), 3)
            if cov < 0.7 and used_model != DETECT_MODEL:
                try:
                    log.warning("captions: low coverage (%.0f%%) on %s - retrying with %s", 100 * cov, used_model, DETECT_MODEL)
                    _, m_fb = _load_model_with_fallback(DETECT_MODEL)
                    fb_segs, _, _ = _run_asr(m_fb, audio, _asr_kwargs(out_lang, prompt, 2, _effective_hotwords(out_lang)),
                                             time.time() + max(90.0, 2.5 * clip_len))
                    fb_kept, fb_rej = _filter_segments(fb_segs, prompt, script, conv)
                    fb_words = sorted((w for s in fb_kept for w in s.words), key=lambda w: w.start)
                    fb_words = [w for w in fb_words if not (w.prob < 0.02 and len(w.text.strip()) <= 2)]
                    fb_words = _dedupe_repeats(fb_words)
                    fb_words = fix_stream_phrases(fb_words, out_lang, context=phrase_ctx)
                    fb_words = _fix_word_times(fb_words, script, clip_len)
                    fb_cov = round(max(0.0, 1.0 - sum(e - s for s, e in _uncovered(regions, fb_words)) / speech_s), 3)
                    if fb_cov > cov + 0.05:
                        segs, rejected, words, cov = fb_kept, fb_rej, fb_words, fb_cov
                        used_model = DETECT_MODEL
                        dbg["fallback_retry"] = DETECT_MODEL
                except Exception as e:
                    log.warning("captions fallback retry failed: %s", e)
            dbg["coverage"] = cov
            if dbg["coverage"] < 0.5:
                log.warning("captions: only %.0f%% of the %.0fs of detected speech got captions (%s)",
                            100 * dbg["coverage"], speech_s, media)
    finally:
        lock_cm.__exit__(None, None, None)
    dbg["model_used"] = used_model
    kept_texts = [s.text for s in sorted(segs, key=lambda s: s.start)]
    dbg.update(rejected=rejected, text=" ".join(kept_texts) if script == "latin" else "".join(kept_texts),
               total_s=round(time.time() - t_all, 2), detected=getattr(info, "language", None))
    if script == "latin":
        words = censor_words(words)
        dbg["text"] = mask_slurs(dbg["text"])
    return Transcript(language=out_lang, words=words, script=script, debug=dbg)


GAP_MIN_S = 1.5             # uncaptioned speech shorter than this is ignored (breaths, game sounds)
SPARSE_SEG_S = 6.0          # a segment at least this long ...
SPARSE_RATE = {"latin": 1.0, "cjk": 1.5}   # ... with fewer words (chars) per second than this is "stretched"


def _fill_gaps(m, audio, regions, segs: list[_Seg], script: str, lang: str, prompt: str | None,
               conv: str | None, beam_size: int, deadline: float, clip_len: float,
               *, hotwords: str | None = None) -> tuple[list[_Seg], list]:
    suspects = []
    for i, s in enumerate(segs):
        dur = s.end - s.start
        if (dur >= SPARSE_SEG_S and _units_count(s.words, script) / dur < SPARSE_RATE.get(script, 1.0)
                and _speech_in(regions, s.start, s.end) >= 0.5 * dur):
            suspects.append(i)
    good_words = [w for i, s in enumerate(segs) if i not in suspects for w in s.words]
    todo: list[tuple[float, float, int | None]] = [(segs[i].start, segs[i].end, i) for i in suspects]
    for a, b in _uncovered(regions, good_words):
        if _speech_in(regions, a, b) < GAP_MIN_S:
            continue
        if any(not (b <= s0 or a >= s1) for s0, s1, _ in todo):
            continue                                           # inside a stretched segment that is redone anyway
        todo.append((a, b, None))
    if not todo:
        return segs, []
    cap = max(20.0, 0.5 * clip_len)                            # bound the extra decoding time
    todo.sort(key=lambda t: -(t[1] - t[0]) if t[2] is None else -1e9)
    out_dbg = []
    redone_s = 0.0
    replace: dict[int, list[_Seg]] = {}
    extra: list[_Seg] = []
    for a, b, idx in todo:
        if redone_s >= cap or time.time() > deadline - 5:
            break
        s0, s1 = max(0.0, a - 0.25), min(clip_len, b + 0.25)
        piece = audio[int(s0 * SR):int(s1 * SR)]
        if len(piece) < SR:
            continue
        r_lang, r_prompt, r_conv = lang, prompt, conv
        if idx is None and s1 - s0 >= 3.0:
            # mixed-language streams: an English stretch inside a Chinese stream gets captioned in English
            # (only Latin inside CJK captions - never CJK characters inside Latin-rule captions)
            try:
                info = detect_language_info(piece, regions=[(0.0, (s1 - s0))])
                pr = info["probs"]
                best = max(pr, key=pr.get) if pr else None
                if (best and best != lang and best not in CJK_LANGS and best not in FONT_UNSUPPORTED_LANGS
                        and pr[best] >= 0.7 and (script == "cjk" or pr[best] >= 0.85)):
                    r_lang, r_prompt, r_conv = best, LATIN_PROMPTS.get(best), None
            except Exception:
                pass
        segs2, _, _ = _run_asr(m, piece, _asr_kwargs(r_lang, r_prompt, beam_size,
                                                     hotwords if r_lang == lang else (STREAM_HOTWORDS_EN if r_lang == "en" else None)),
                               deadline)
        new, _ = _filter_segments(segs2, r_prompt, script, r_conv, offset=s0)
        # keep only words inside the redone window (no duplicates with the neighbours)
        for s in new:
            s.words = [w for w in s.words if a - 0.3 <= (w.start + w.end) / 2 <= b + 0.3]
        new = [s for s in new if s.words]
        n_new = sum(len(s.words) for s in new)
        redone_s += s1 - s0
        if idx is not None:
            n_old = len(segs[idx].words)
            if n_new >= max(1, int(0.5 * n_old)):
                replace[idx] = new
            out_dbg.append((round(a, 2), round(b, 2), r_lang, "stretched", n_old, n_new, idx in replace))
        else:
            extra.extend(new)
            out_dbg.append((round(a, 2), round(b, 2), r_lang, "gap", 0, n_new, bool(new)))
    if not replace and not extra:
        return segs, out_dbg
    result: list[_Seg] = []
    for i, s in enumerate(segs):
        result.extend(replace.get(i, [s]))
    result.extend(extra)
    result.sort(key=lambda s: s.start)
    return result, out_dbg


# =============================================================================================================
# styling + chunking
# =============================================================================================================

@dataclass
class CaptionStyle:
    font_name: str = CAPTION_FONT_NAME
    font_file: str = CAPTION_FONT_FILE
    font_size: int = 100               # EM size in canvas px (the ASS Fontsize is scaled up, see _ass_fontsize)
    primary: str = "FFFFFF"            # RGB hex
    highlight: str = "FFE81F"          # current word (yellow)
    outline_color: str = "000000"
    shadow_color: str = "000000"
    shadow_alpha: int = 0x60           # 0 = opaque, 255 = invisible
    outline: float = 8.0
    shadow: float = 3.0
    pop: bool = True
    # chunking
    latin_max_words: int = 3
    latin_max_chars: int = 16
    cjk_max_chars: int = 8
    pause_break_cjk: float = 0.35
    pause_break_latin: float = 0.45
    max_chunk_s: float = 3.0
    min_chunk_s: float = 0.35
    hold_s: float = 0.6                # a chunk stays up to this long after its last word if nothing follows
    lead_s: float = 0.05               # show text this much before the word is spoken (feels in sync)
    max_start_delay: float = 0.1       # a chunk may start at most this late (min-duration never cascades)
    min_squeeze: int = 75              # \fscx floor; wider single words are split into pieces instead
    uppercase: bool = True
    # long silences / stretched words (QA: '[17.1] Is [23.2] dat?' kept 'IS' up ~6 s)
    max_gap_s: float = 1.2             # a gap longer than this always ends the chunk (between words) ...
    cjk_word_gap_max: float = 2.0      # ... but a CJK word / repeat unit ('難|怪', '我|屁') is only cut above this
    max_word_s: float = 2.0            # one word is never shown for longer than this (stretched timing: trust end)
    max_display_s: float = 4.0         # hard cap of one chunk's on-screen time
    orphan_merge_gap: float = 1.0      # a lone CJK character joins its neighbour phrase across a pause < this
    # Studio caption upgrades (2026-12-05): how many words at a time, and the key word of each line emphasised
    layout: str = "short"              # "word" = 1 word, "short" = 2-3 words (default), "line" = a full line
    keywords: bool = False             # the important word of each line: highlight colour + a bigger pop
    keyword_scale: int = 118           # % size of an emphasised word

    @classmethod
    def from_any(cls, style) -> "CaptionStyle":
        if isinstance(style, CaptionStyle):
            return replace(style)
        if isinstance(style, str):
            style = style_preset(style)
        st = cls()
        raw = dict(style or {})
        preset_name = raw.pop("preset", None)
        merged = {**style_preset(preset_name), **raw} if preset_name else raw
        for k, v in merged.items():
            if hasattr(st, k):
                setattr(st, k, v)
        return st


STYLE_PRESETS: dict[str, dict] = {
    "classic": {
        "label": "Classic Bold (Yellow)",
    },
    "viral_pop": {
        "label": "Viral Pop (Neon Green)",
        "highlight": "39FF14",
        "font_size": 106,
        "outline": 9.0,
        "shadow": 4.0,
        "pop": True,
    },
    "bold_fire": {
        "label": "Bold Fire (Orange)",
        "highlight": "FF9500",
        "font_size": 104,
        "outline": 9.0,
        "shadow": 4.0,
        "pop": True,
    },
    "clean_minimal": {
        "label": "Clean Minimal (Sky Blue)",
        "highlight": "38BDF8",
        "font_size": 88,
        "outline": 6.0,
        "shadow": 2.0,
        "pop": False,
        "uppercase": False,
    },
}


CAPTION_LAYOUTS = ("word", "short", "line")


def _apply_layout(st: CaptionStyle) -> CaptionStyle:
    """Words at a time: 'word' shows one word (each pops in), 'line' a full line, 'short' keeps the 2-3 words."""
    lay = str(st.layout or "short").lower()
    if lay == "word":                  # one big word at a time
        st.latin_max_words, st.latin_max_chars, st.cjk_max_chars = 1, 14, 4
        st.max_chunk_s, st.hold_s = min(st.max_chunk_s, 1.6), min(st.hold_s, 0.35)
        st.font_size = int(round(st.font_size * 1.12))
    elif lay == "line":                # a whole line in a smaller font
        st.latin_max_words, st.latin_max_chars, st.cjk_max_chars = 7, 30, 13
        st.max_chunk_s, st.max_display_s = max(st.max_chunk_s, 4.5), max(st.max_display_s, 5.0)
        st.font_size = int(round(st.font_size * 0.74))
    st.layout = "applied"              # never scaled twice (build_ass applies it, then make_chunks copies the style)
    return st


# Key words: the word of a line that carries it ("INSANE", "100", "CLUTCH"), never a small word ("THE", "AND").
# The Studio's emoji-on-key-words uses the same rules (static/index.html keywordIndex).
_STOPWORDS = set("""
a an the and or but so if then than that this these those to of in on at by for from with without into onto up down
out over under again is am are was were be been being do does did have has had will would can could should shall may
might must i me my mine you your yours he him his she her hers it its we us our they them their what which who whom
whose when where why how all any both each few more most other some such no nor not only own same too very just
also as about like yeah yes ok okay oh uh um hm gonna wanna gotta im i'm you're it's that's dont don't can't cant
ben sen o biz siz onlar bu şu bir ve ile de da mi mı mu mü ne için ama gibi çok daha en hem ya şey var yok
el la los las un una y que en por con para es lo le se su al del
der die das und oder ein eine ist ich du er sie wir ihr nicht mit zu den dem
les une et ou des du est je tu il elle nous vous pas qui
os as um uma e do da em com não
""".split())
_HYPE_WORDS = set("""
insane crazy wild way wow omg bro clutch win won winner dead died kill killed headshot ace gg ez lets let's
goal huge massive never always best worst impossible unbelievable perfect love hate scary help run stop wait
boom fire money free first last everyone nobody literally seriously real broken
inanılmaz harika delilik efsane kazandık öldüm koş dur bekle imkansız
""".split())


def keyword_index(texts: list[str], language: str = "") -> int:
    """Index of the one emphasised word in a caption line, or -1."""
    lang = (language or "").lower().split("-")[0]
    if lang in ("zh", "yue", "ja", "ko"):
        return -1
    best, best_s = -1, 0.0
    for i, raw in enumerate(texts):
        core = re.sub(r"[^\w'’]+", "", str(raw or "")).lower()
        if not core or core in _STOPWORDS:
            continue
        sc = min(len(core), 9) * 0.6
        if any(ch.isdigit() for ch in core):
            sc += 4.0
        if core in _HYPE_WORDS:
            sc += 3.5
        if len(core) <= 2:
            sc -= 2.0
        if sc > best_s:
            best, best_s = i, sc
    return best if best_s >= 3.0 else -1


def style_preset(name: str | None) -> dict:
    """Return CaptionStyle override dict for a named preset (unknown/empty -> classic defaults)."""
    d = dict(STYLE_PRESETS.get((name or "classic").strip().lower(), {}))
    d.pop("label", None)
    return d


@dataclass
class Chunk:
    start: float                       # display start
    end: float                         # display end
    words: list[Word]                  # display units (text already cased/cleaned); times = speech times
    text: str                          # full display text
    script: str = "latin"


_FONT_CACHE: dict = {}
_FONT_LOCK = threading.Lock()


def ensure_font(style: CaptionStyle | None = None) -> Path:
    """Return the bundled caption font, downloading it into fonts/ on first use."""
    st = style or CaptionStyle()
    p = FONTS_DIR / st.font_file
    if p.exists() and p.stat().st_size > 100_000:
        return p
    if st.font_file != CAPTION_FONT_FILE:
        raise FileNotFoundError(f"caption font {p} is missing")
    with _FONT_LOCK:
        if p.exists() and p.stat().st_size > 100_000:
            return p
        FONTS_DIR.mkdir(parents=True, exist_ok=True)
        last = None
        for url in CAPTION_FONT_URLS:
            fd, tmp_name = tempfile.mkstemp(prefix=".font.", suffix=".part", dir=str(FONTS_DIR))
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                log.info("downloading caption font %s", url)
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f)
                if tmp.stat().st_size < 1_000_000:
                    raise IOError("download too small")
                try:
                    os.replace(tmp, p)
                except PermissionError:
                    if p.exists() and p.stat().st_size > 100_000:
                        tmp.unlink(missing_ok=True)
                        return p
                    raise
                return p
            except Exception as e:
                last = e
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        raise RuntimeError(f"Caption font missing and could not be downloaded ({last}). "
                           f"Put {CAPTION_FONT_FILE} (Noto Sans CJK TC Black, free OFL font) into {FONTS_DIR}.")


_RATIO_CACHE: dict = {}


_EXTENDED_FONT_LANGS = {
    "tr", "az", "pl", "uk", "be", "bg", "sr", "mk", "kk", "ro", "cs", "sk", "hu", "hr", "sl", "lt", "lv", "et",
}
_EXTENDED_FONT_CACHE: tuple[str, Path] | None = None
_BUNDLED_CMAP: set[int] | None = None


def _bundled_font_cmap() -> set[int]:
    """Code points covered by the bundled NotoSansCJKtc-Black.otf (cached)."""
    global _BUNDLED_CMAP
    if _BUNDLED_CMAP is not None:
        return _BUNDLED_CMAP
    try:
        import render as _ren
        faces = _ren._sfnt_faces(ensure_font())
        if faces and faces[0].get("cmap"):
            _BUNDLED_CMAP = set(faces[0]["cmap"])
            return _BUNDLED_CMAP
    except Exception:
        pass
    _BUNDLED_CMAP = set()
    return _BUNDLED_CMAP


def _find_extended_font() -> tuple[str, Path] | None:
    """Find a chunky Black/Bold font covering Extended Latin (Turkish/Polish/etc.) + Cyrillic + ₺."""
    global _EXTENDED_FONT_CACHE
    if _EXTENDED_FONT_CACHE is not None:
        return _EXTENDED_FONT_CACHE
    if sys.platform == "win32":
        wf = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for fname, fam in (("seguibl.ttf", "Segoe UI Black"), ("ariblk.ttf", "Arial Black"), ("segoeuib.ttf", "Segoe UI")):
            p = wf / fname
            if p.exists():
                _EXTENDED_FONT_CACHE = (fam, p)
                return _EXTENDED_FONT_CACHE
    else:
        for d in (
            Path("/usr/share/fonts/truetype/noto"),
            Path("/usr/share/fonts/truetype/dejavu"),
            Path("/usr/share/fonts/truetype/liberation"),
        ):
            for fname, fam in (
                ("NotoSans-Black.ttf", "Noto Sans Black"),
                ("NotoSans-Bold.ttf", "Noto Sans"),
                ("DejaVuSans-Bold.ttf", "DejaVu Sans"),
                ("LiberationSans-Bold.ttf", "Liberation Sans"),
            ):
                p = d / fname
                if p.exists():
                    _EXTENDED_FONT_CACHE = (fam, p)
                    return _EXTENDED_FONT_CACHE
    return None


def _needs_extended_font(transcript: Transcript) -> bool:
    lang = (transcript.language or "").lower().split("-")[0]
    if lang in CJK_LANGS:
        return False
    if lang in _EXTENDED_FONT_LANGS:
        return True
    cm = _bundled_font_cmap()
    if not cm:
        return False
    for w in transcript.words:
        for ch in w.text:
            o = ord(ch)
            if o > 127 and not ch.isspace() and o not in cm and not _is_punct(ch):
                return True
    return False


def _font_path_for_style(style: CaptionStyle) -> Path:
    p = Path(style.font_file)
    if p.is_absolute() and p.exists():
        return p
    return ensure_font(style)


def _line_ratio(style: CaptionStyle) -> float:
    """libass scales Fontsize to the font's line height (ascender+descender), not to the em: for Noto Sans CJK
    that is 1.448 em, so 'Fontsize 100' renders glyphs ~31% smaller than PIL at size 100.  Returns height/em."""
    if style.font_file in _RATIO_CACHE:
        return _RATIO_CACHE[style.font_file]
    r = 1.448
    try:
        from PIL import ImageFont
        f = ImageFont.truetype(str(_font_path_for_style(style)), 1000)
        asc, desc = f.getmetrics()
        if 800 <= asc + desc <= 2500:
            r = (asc + desc) / 1000.0
    except Exception:
        pass
    _RATIO_CACHE[style.font_file] = r
    return r


def _ass_fontsize(style: CaptionStyle) -> int:
    """ASS Fontsize that makes the rendered em equal style.font_size canvas px (matches the PIL measurer)."""
    return int(round(style.font_size * _line_ratio(style)))


def _measurer(style: CaptionStyle):
    """Returns width(text)->px for the caption font at style.font_size (PIL/FreeType), or an estimate."""
    key = (style.font_file, style.font_size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    fn = None
    try:
        from PIL import ImageFont
        path = _font_path_for_style(style)
        font = ImageFont.truetype(str(path), style.font_size)
        fn = lambda s: float(font.getlength(s))
    except Exception as e:
        log.warning("font metrics unavailable (%s) - estimating widths", e)

    if fn is None:
        def fn(s: str) -> float:
            w = 0.0
            for ch in s:
                if _is_cjk_char(ch) or unicodedata.east_asian_width(ch) in "WF":
                    w += 1.0
                elif ch == " ":
                    w += 0.25
                elif ch.isupper() or ch.isdigit():
                    w += 0.68
                else:
                    w += 0.56
            return w * style.font_size
    _FONT_CACHE[key] = fn
    return fn


_SENT_END = set(".?!。？！…‼⁉")


def _upper_text(text: str, language: str = "") -> str:
    """Locale-safe uppercasing (Turkish/Azerbaijani: i -> İ, ı -> I)."""
    lang = (language or "").lower().split("-")[0]
    if lang in ("tr", "az"):
        return text.replace("i", "İ").replace("ı", "I").upper()
    return text.upper()


def _clean_unit(text: str, script: str, upper: bool, language: str = "") -> tuple[str, int]:
    """Strip punctuation from a token. Returns (display_text, break_after) with break 0=none 1=comma 2=sentence."""
    t = unicodedata.normalize("NFKC", text) if script == "latin" else text
    t = _ASS_TAG_RE.sub("", t)                    # whole override tokens (\N, \b1), not just the backslash
    t = t.replace("{", "").replace("}", "").replace("\\", "")
    stripped = t.strip()
    brk = 0
    if script == "cjk":
        core = "".join(ch for ch in stripped if not _is_punct(ch))
        puncts = [ch for ch in stripped if _is_punct(ch)]
        if puncts:
            brk = 2 if any(ch in _SENT_END for ch in puncts) else 1
    else:
        trail = ""
        core = stripped
        while core and _is_punct(core[-1]):
            trail = core[-1] + trail
            core = core[:-1]
        while core and _is_punct(core[0]):
            core = core[1:]
        if trail:
            brk = 2 if any(ch in _SENT_END for ch in trail) else 1
        # '?'/'!' are NOT shown: Whisper's punctuation comes and goes between clips of one stream (cased vs
        # lowercase decoding mode), so showing it would make the same speech look different from Short to Short.
    if core.strip("-'’ ") == "":
        core = ""                                   # a lone "-" (cut-off word) is not worth showing
    if upper:
        core = _upper_text(core, language)
    return core.strip(), brk


def _split_word(w: Word, parts: list[str]) -> list[Word]:
    total = sum(len(p) for p in parts) or 1
    out, t = [], w.start
    for p in parts:
        d = (w.end - w.start) * len(p) / total
        out.append(Word(t, t + d, p, w.prob))
        t += d
    return out


def _units(transcript: Transcript, style: CaptionStyle) -> list[tuple[Word, int, bool]]:
    """Display units: (word, break_after, space_before)."""
    script = transcript.script if transcript.script in ("latin", "cjk") else "latin"
    lang = (transcript.language or "").lower().split("-")[0]
    out: list[tuple[Word, int, bool]] = []
    for w in transcript.words:
        txt, brk = _clean_unit(w.text, script, style.uppercase, lang)
        if not txt:
            # a hyphen after a CJK character is a Whisper dialogue/stutter mark ("台-", "等一下-"): drop it
            if (out and w.text.strip() in ("-", "‐", "‑") and not w.text[:1].isspace()
                    and not _is_cjk_char(out[-1][0].text[-1:] or "a")):
                ww, b, sp = out[-1]               # hyphen glued to the previous word: "U-" + "turn", "sh-"
                out[-1] = (Word(ww.start, max(ww.end, w.end), ww.text + "-", ww.prob), b, sp)
            elif out and brk:
                ww, b, sp = out[-1]
                out[-1] = (ww, max(b, brk), sp)
            continue
        if out and len(txt) >= 2 and not _is_cjk_char(txt[0]):
            # Whisper sometimes repeats the tail of a hyphenated word as its own token: "U-TURN" + "TURN"
            ptxt = out[-1][0].text
            split_dup = (len(out) >= 2 and out[-2][0].text.endswith("-") and ptxt.upper() == txt.upper())
            if split_dup or ("-" in ptxt and ptxt.rsplit("-", 1)[1].upper() == txt.upper()):
                ww, b, sp = out[-1]
                out[-1] = (Word(ww.start, max(ww.end, w.end), ww.text, ww.prob), max(b, brk), sp)
                continue
        if script == "cjk":
            prev_last = out[-1][0].text[-1:] if out else ""
            if lang == "ko":
                # Korean (Hangul) uses spaces between words — preserve Whisper's word spacing!
                sp = bool(out) and w.text[:1].isspace()
            else:
                # Chinese / Japanese: spaces only between two non-CJK runs (e.g. "PRO SERIES")
                sp = (bool(out) and w.text[:1].isspace() and not _is_cjk_char(prev_last)
                      and not _is_cjk_char(txt[0]))
            out.append((Word(w.start, w.end, txt, w.prob), brk, sp))
        else:
            raw = w.text
            glued = bool(out) and not raw[:1].isspace() and (raw.strip()[:1] in ("-", "'", "’")
                                                             or out[-1][0].text.endswith("-"))
            out.append((Word(w.start, w.end, txt, w.prob), brk, not glued))
    return out


def _join(units) -> str:
    s = ""
    for i, (w, _, sp) in enumerate(units):
        s += (" " if (sp and i > 0) else "") + w.text
    return s


def _cjk_len(text: str) -> float:
    return sum(1.0 if _is_cjk_char(ch) else 0.55 for ch in text if not ch.isspace())


_JIEBA = None


def _word_boundaries(text: str) -> set[int] | None:
    """Character offsets that are Chinese word boundaries (jieba on the Simplified form), or None."""
    global _JIEBA
    if _JIEBA is None:
        try:
            import jieba  # free, optional
            jieba.setLogLevel(logging.WARNING)
            _JIEBA = jieba
        except Exception:
            _JIEBA = False
    if not _JIEBA or not text:
        return None
    simp = convert_zh(text, "t2s")
    if len(simp) != len(text):
        simp = text
    try:
        b, pos = set(), 0
        for tok in _JIEBA.cut(simp, HMM=True):
            pos += len(tok)
            b.add(pos)
        return b
    except Exception:
        return None


def _repeat_marks(text: str, max_n: int = 4) -> tuple[set[int], set[int]]:
    """Repeated CJK phrases ('難怪難怪', '我屁我屁我屁', '等下等下等下'): (offsets INSIDE one repeat unit,
    offsets AT repeat-unit boundaries).  Greedy left to right, longest coverage first (ties: shorter unit)."""
    inside: set[int] = set()
    bounds: set[int] = set()
    i, L = 0, len(text)
    while i < L:
        best = None                                  # (coverage, -n, n, k)
        for n in range(2, max_n + 1):
            g = text[i:i + n]
            if len(g) < n or not all(_is_cjk_char(ch) for ch in g):
                continue
            if any(n % p == 0 and g == g[:p] * (n // p) for p in range(1, n)):
                continue                             # '喂喂' / '等下等下' are repeats of a shorter unit
            k = 1
            while text[i + k * n:i + (k + 1) * n] == g:
                k += 1
            if k >= 2 and (best is None or (n * k, -n) > best[:2]):
                best = (n * k, -n, n, k)
        if best is None:
            i += 1
            continue
        _, _, n, k = best
        for r in range(k):
            a = i + r * n
            bounds.add(a)
            inside.update(range(a + 1, a + n))
        bounds.add(i + n * k)
        i += n * k
    return inside, bounds


def _cjk_glue(units: list, *, use_jieba: bool = True) -> tuple[list[bool], list[bool]]:
    """For a list of CJK display units: glue[i] = cutting between unit i-1 and i would split a Chinese word or one
    unit of a repeated phrase; rep[i] = that cut is a repeat boundary ('難怪|難怪').  Index 0 is always False."""
    n = len(units)
    glue, rep = [False] * n, [False] * n
    if n < 2:
        return glue, rep
    offs, acc = [0], 0
    for u in units:
        acc += len(u[0].text)
        offs.append(acc)
    text = "".join(u[0].text for u in units)
    wb = _word_boundaries(text) if use_jieba else None
    inside, bounds = _repeat_marks(text)
    for i in range(1, n):
        o = offs[i]
        a, b = units[i - 1][0].text[-1:], units[i][0].text[:1]
        if not (_is_cjk_char(a) and _is_cjk_char(b)):
            continue
        if o in bounds:
            rep[i] = True
        elif o in inside or (wb is not None and o not in wb):
            glue[i] = True
    return glue, rep


def _split_phrase(ph: list, script: str, st: CaptionStyle, width, max_w: float,
                  glue: list[bool] | None = None, rep: list[bool] | None = None) -> list[list]:
    """Optimal split of one phrase into as few, as balanced, as natural pieces as possible (DP)."""
    n = len(ph)
    if n <= 1:
        return [ph] if ph else []
    cap = st.cjk_max_chars if script == "cjk" else st.latin_max_chars
    if script == "cjk" and (glue is None or rep is None):
        glue, rep = _cjk_glue(ph)

    def size(i, j):
        t = _join(ph[i:j])
        return (_cjk_len(t) if script == "cjk" else len(t)), t

    def feasible(i, j):
        if j - i == 1:
            return True
        sz, t = size(i, j)
        if sz > cap:
            return False
        if script != "cjk" and j - i > st.latin_max_words:
            return False
        if ph[j - 1][0].end - ph[i][0].start > st.max_chunk_s:
            return False
        return width(t) <= max_w

    def piece_cost(i, j):
        sz, _ = size(i, j)
        c = 10.0 + 4.0 * ((cap - min(sz, cap)) / cap) ** 2
        if j - i == 1 and n > 1:
            # a lone CJK character ('難' | '怪難怪...') is unreadable on its own: only when nothing else fits
            c += 12.0 if script == "cjk" and _cjk_len(ph[i][0].text) <= 1.0 else 1.0     # orphan
        dur = ph[j - 1][0].end - ph[i][0].start
        if dur < st.min_chunk_s:              # fast speech: prefer fewer, longer pieces over sub-0.35 s flashes
            c += 12.0 * (st.min_chunk_s - dur) / st.min_chunk_s
        return c

    def break_cost(i):                        # break between unit i-1 and unit i
        gap = max(0.0, ph[i][0].start - ph[i - 1][0].end)
        if script == "cjk" and glue[i]:
            return 14.0                       # would cut a Chinese word / one repeat unit in half (a pause
            #                                   between its characters is alignment noise, not a phrase break)
        c = -min(gap, 0.4) * 12.0
        if ph[i - 1][1] == 1:
            c -= 9.0                          # comma (Latin): almost always worth a break
        if script == "cjk" and rep[i]:
            c -= 5.0                          # '難怪|難怪', '等下|等下': natural place to break
        if (not ph[i][2] and not _is_cjk_char(ph[i][0].text[:1])
                and not _is_cjk_char(ph[i - 1][0].text[-1:])):
            c += 25.0                         # would cut one Latin word in two (U-|TURN, DOUBLE|-PLY)
        return c

    INF = float("inf")
    best = [INF] * (n + 1)
    prev = [0] * (n + 1)
    best[0] = 0.0
    for j in range(1, n + 1):
        for i in range(j - 1, -1, -1):
            if not feasible(i, j):
                if size(i, j)[0] > cap or (script != "cjk" and j - i > st.latin_max_words):
                    break                     # longer windows only get worse
                continue
            c = best[i] + piece_cost(i, j) + (break_cost(i) if i > 0 else 0.0)
            if c < best[j]:
                best[j], prev[j] = c, i
    out, j = [], n
    while j > 0:
        i = prev[j]
        out.append(ph[i:j])
        j = i
    return out[::-1]


def make_chunks(transcript: Transcript, *, style: CaptionStyle | dict | None = None,
                max_w: float | None = None) -> list[Chunk]:
    """Group words into on-screen phrases (one line each) with flicker-free, non-overlapping display times.

    Rules (identical for every clip): Latin max `latin_max_words` words / `latin_max_chars` chars, upper-case;
    CJK max `cjk_max_chars` characters; always break at sentence ends (and at any punctuation for CJK) and at
    pauses; pieces are balanced and avoid cutting Chinese words; every line fits `max_w` with the real font.
    """
    st = _apply_layout(CaptionStyle.from_any(style))
    script = transcript.script if transcript.script in ("latin", "cjk") else "latin"
    width = _measurer(st)
    max_w = float(max_w or 840) - 2 * st.outline
    pause = st.pause_break_cjk if script == "cjk" else st.pause_break_latin

    units = _units(transcript, st)
    exp = []
    for w, brk, sp in units:
        # stretched word timing (Whisper spreads a word over the silence before it): never keep one word on
        # screen for seconds - trust the end, like _fix_word_times (make_chunks is public: input may be raw)
        n_ch = max(1, len(re.sub(r"\s+", "", w.text)))
        wcap = (0.55 * n_ch + 0.25) if script == "cjk" else (0.12 * n_ch + 0.6)
        wcap = min(wcap, st.max_word_s)
        if w.end - w.start > wcap:
            w = Word(w.end - wcap, w.end, w.text, w.prob)
        # a token longer than a line is split with interpolated times: CJK by character count, anything by width
        # (a URL / run-together name would otherwise need an unreadable squeeze or overflow the safe zone)
        k = 1
        if script == "cjk" and len(w.text) > st.cjk_max_chars:
            k = math.ceil(len(w.text) / st.cjk_max_chars)
        tw = width(w.text)
        if len(w.text) > 1 and tw * st.min_squeeze / 100.0 > max_w * 0.97:
            k = max(k, math.ceil(tw / (max_w * 0.95)))
        k = min(k, len(w.text))
        if k > 1:
            step = math.ceil(len(w.text) / k)
            sub = _split_word(w, [w.text[i:i + step] for i in range(0, len(w.text), step)])
            for j, x in enumerate(sub):
                exp.append((x, brk if j == len(sub) - 1 else 0, sp if j == 0 else False))
        else:
            exp.append((w, brk, sp))
    units = exp

    # 1) hard phrases: sentence ends (any punctuation for CJK) and pauses.  CJK: a pause between the characters
    #    of one word / repeat unit ('難 .5s 怪', '我 1.7s 屁') does not break (up to cjk_word_gap_max)
    lang = (transcript.language or "").lower().split("-")[0]
    if script == "cjk":
        glue_all, rep_all = _cjk_glue(units, use_jieba=(lang in ("zh", "yue", "")))
    else:
        glue_all = rep_all = [False] * len(units)
    phrases: list[list] = []
    pidx: list[list[int]] = []                  # unit indices of each phrase (to slice glue_all / rep_all)
    cur: list = []
    cur_i: list[int] = []
    for k, u in enumerate(units):
        if cur:
            pw, pbrk, _ = cur[-1]
            gap = u[0].start - pw.end
            if script == "cjk" and glue_all[k]:
                gap_break = gap > max(st.cjk_word_gap_max, pause)
            else:
                gap_break = gap > min(pause, st.max_gap_s)
            if pbrk >= 2 or (script == "cjk" and pbrk >= 1) or gap_break:
                phrases.append(cur)
                pidx.append(cur_i)
                cur, cur_i = [], []
        cur.append(u)
        cur_i.append(k)
    if cur:
        phrases.append(cur)
        pidx.append(cur_i)
    # a phrase that is only a filler sound ("嗯", "UH") is noise on screen
    keep = [not (len(ph) <= 2 and all(_filler_key(u[0].text) in _FILLERS for u in ph)) for ph in phrases]
    phrases = [ph for ph, kp in zip(phrases, keep) if kp]
    pidx = [ix for ix, kp in zip(pidx, keep) if kp]
    if script == "cjk":
        phrases, pidx = _merge_cjk_orphans(phrases, pidx, st)

    # 2) optimal split of each phrase
    groups: list[list] = []
    for ph, ix in zip(phrases, pidx):
        if script == "cjk":
            g, r = [glue_all[k] for k in ix], [rep_all[k] for k in ix]
            g[0] = r[0] = False
            groups.extend(_split_phrase(ph, script, st, width, max_w, g, r))
        else:
            groups.extend(_split_phrase(ph, script, st, width, max_w))

    # 3) chunks that would be on screen too briefly (fast speech) are merged with the next one when the line
    #    still fits, instead of delaying everything after them
    cap = st.cjk_max_chars if script == "cjk" else st.latin_max_chars
    ns = lambda g: max(0.0, g[0][0].start - st.lead_s)
    i = 0
    while i < len(groups) - 1:
        g, h = groups[i], groups[i + 1]
        if ns(h) - ns(g) < 0.7 * st.min_chunk_s:
            m = g + h
            t = _join(m)
            size_ok = (_cjk_len(t) <= cap + 2) if script == "cjk" else (len(m) <= st.latin_max_words + 1)
            if (size_ok and width(t) <= max_w and m[-1][0].end - m[0][0].start <= st.max_chunk_s + 0.5):
                groups[i:i + 2] = [m]
                continue
        i += 1

    chunks: list[Chunk] = []
    for g in groups:
        ws = [u[0] for u in g]
        chunks.append(Chunk(start=ns(g), end=ws[-1].end, words=ws, text=_join(g), script=script))

    # 4) display timing: min duration, stay until the next chunk (cap hold_s), never overlap, and never start
    #    more than max_start_delay after the chunk's own first word (no cascading lag in fast speech)
    natural = [c.start for c in chunks]
    prev_end = 0.0
    for i, c in enumerate(chunks):
        c.start = max(natural[i], prev_end)
        speech_end = c.words[-1].end
        nxt = natural[i + 1] if i + 1 < len(chunks) else None
        e = speech_end + st.hold_s
        if nxt is not None:
            e = min(e, nxt)
        e = max(e, speech_end, c.start + st.min_chunk_s)
        if nxt is not None:
            e = min(e, nxt + st.max_start_delay)
        e = min(e, c.start + st.max_display_s)          # never a caption stuck on screen through a silence
        c.end = max(e, c.start + 0.1)
        prev_end = c.end
    return chunks


def _merge_cjk_orphans(phrases: list[list], pidx: list[list[int]], st: CaptionStyle
                       ) -> tuple[list[list], list[list[int]]]:
    """A phrase of ONE CJK character ('屁', '難') is joined to the nearer neighbour phrase when the pause is shorter
    than st.orphan_merge_gap and no sentence end lies between them (the DP split then keeps it with its word)."""
    k = 0
    while k < len(phrases):
        ph = phrases[k]
        if len(phrases) < 2 or _cjk_len("".join(u[0].text for u in ph)) > 1.0:
            k += 1
            continue
        inf = float("inf")
        gp = (ph[0][0].start - phrases[k - 1][-1][0].end
              if k > 0 and phrases[k - 1][-1][1] < 2 else inf)
        gn = (phrases[k + 1][0][0].start - ph[-1][0].end
              if k + 1 < len(phrases) and ph[-1][1] < 2 else inf)
        if min(gp, gn) >= st.orphan_merge_gap:
            k += 1
            continue
        if gp <= gn:
            pw, pb, ps = phrases[k - 1][-1]
            phrases[k - 1] = phrases[k - 1][:-1] + [(pw, 0, ps)] + ph       # drop the comma break between them
            pidx[k - 1] = pidx[k - 1] + pidx[k]
            del phrases[k], pidx[k]
        else:
            lw, lb, ls = ph[-1]
            phrases[k] = ph[:-1] + [(lw, 0, ls)] + phrases[k + 1]
            pidx[k] = pidx[k] + pidx[k + 1]
            del phrases[k + 1], pidx[k + 1]
            k += 1
    return phrases, pidx


_FILLERS = {"嗯", "啊", "呃", "喔", "哦", "欸", "唉", "噢", "恩", "UH", "UM", "UHM", "HM", "M", "ER", "EH", "AH"}


def _filler_key(t: str) -> str:
    """'嗯嗯' -> '嗯', 'Hmmm' -> 'HM', 'uhh' -> 'UH' (repeated characters collapsed)."""
    t = re.sub(r"\s+", "", t).upper()
    return re.sub(r"(.)\1+", r"\1", t)


# =============================================================================================================
# ASS writer
# =============================================================================================================

def _ass_color(rgb_hex: str, alpha: int = 0) -> str:
    rgb_hex = rgb_hex.lstrip("#")
    r, g, b = rgb_hex[0:2], rgb_hex[2:4], rgb_hex[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _ass_inline_color(rgb_hex: str) -> str:
    rgb_hex = rgb_hex.lstrip("#")
    return f"&H{rgb_hex[4:6]}{rgb_hex[2:4]}{rgb_hex[0:2]}&".upper()


def _cs(t: float) -> int:
    return int(round(max(0.0, t) * 100))


def _ts(cs: int) -> str:
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def caption_anchor(geometry: Geometry, style: CaptionStyle | None = None) -> tuple[int, int, int]:
    """(x, y, max_w) used for the captions on the canvas, clamped to the Shorts safe zone."""
    st = style or CaptionStyle()
    x = CANVAS_W // 2
    max_w = min(int(geometry.caption_max_w or 900), 2 * (SAFE_RIGHT - x), 2 * (x - SAFE_LEFT))
    half_h = int(_ass_fontsize(st) / 2 + st.outline + st.shadow)      # rendered line height / 2 + border
    y = int(geometry.caption_y or 1450)
    y = max(SAFE_TOP + half_h, min(SAFE_BOTTOM - half_h, y))
    return x, y, max_w


def build_ass(transcript: Transcript, out_path: str | Path, geometry: Geometry, *, style=None) -> Path:
    """Write the .ass for the 1080x1920 canvas. Returns out_path. An empty transcript gives a valid empty file.

    style=None -> the stream profile's style overrides (carried in transcript.debug["profile"]) on top of the
    CaptionStyle defaults, so every clip of a stream renders identically without the caller passing anything.
    """
    if style is None:
        prof = (transcript.debug or {}).get("profile") or {}
        style = dict(prof.get("style") or {})
        if "uppercase" in prof:
            style.setdefault("uppercase", prof["uppercase"])
    st = _apply_layout(CaptionStyle.from_any(style))
    ext_bold = 0
    if st.font_name == CAPTION_FONT_NAME and _needs_extended_font(transcript):
        ext = _find_extended_font()
        if ext is not None:
            st.font_name, ext_path = ext[0], ext[1]
            st.font_file = str(ext_path)
            if "black" not in st.font_name.lower():
                ext_bold = -1
    try:
        if not Path(st.font_file).is_absolute():
            ensure_font(st)
    except Exception as e:
        log.warning("%s", e)
    x, y, max_w = caption_anchor(geometry, st)
    chunks = make_chunks(transcript, style=st, max_w=max_w)
    width = _measurer(st)
    hi = _ass_inline_color(st.highlight)
    base = _ass_inline_color(st.primary)
    sep = "" if (transcript.script == "cjk" and (transcript.language or "").lower() != "ko") else " "

    header = (
        "[Script Info]\n"
        "; generated by Flickcut captions.py\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {CANVAS_W}\nPlayResY: {CANVAS_H}\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\nYCbCr Matrix: TV.709\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        f"Style: Caption,{st.font_name},{_ass_fontsize(st)},{_ass_color(st.primary)},{_ass_color(st.highlight)},"
        f"{_ass_color(st.outline_color)},{_ass_color(st.shadow_color, st.shadow_alpha)},{ext_bold},0,0,0,100,100,1,0,1,"
        f"{st.outline:g},{st.shadow:g},5,{SAFE_LEFT},{CANVAS_W - SAFE_RIGHT},0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for c in chunks:
        c0, c1 = _cs(c.start), _cs(c.end)
        if c1 <= c0:
            continue
        # if a single huge word is still too wide, squeeze that chunk horizontally (rare)
        w_txt = width(c.text)
        sx = 100
        if w_txt > max_w - 2 * st.outline:
            sx = max(st.min_squeeze, int(100 * (max_w - 2 * st.outline) / max(1.0, w_txt)))
        # boundaries where the highlight moves to the next word
        bounds = [c0] + [min(max(_cs(w.start - st.lead_s), c0), c1) for w in c.words[1:]] + [c1]
        for i in range(1, len(bounds)):
            bounds[i] = max(bounds[i], bounds[i - 1])
        # a highlight shorter than 0.1 s is an invisible yellow flash: hand that time to the next word
        for i in range(len(c.words) - 1):
            if 0 < bounds[i + 1] - bounds[i] < 10:
                bounds[i + 1] = bounds[i]
        # build texts with word i highlighted
        pieces = []
        spaces = []
        for j, w in enumerate(c.words):
            pieces.append(w.text)
        # reconstruct spacing from c.text so CJK/latin mixes keep their spaces
        pos = 0
        for j, p in enumerate(pieces):
            k = c.text.find(p, pos)
            spaces.append(c.text[pos:k] if k >= 0 else (sep if j else ""))
            pos = (k + len(p)) if k >= 0 else pos
        kw = keyword_index(pieces, transcript.language) if st.keywords and len(pieces) > 0 else -1
        kws = int(st.keyword_scale)
        first = True
        for i, w in enumerate(c.words):
            b0, b1 = bounds[i], bounds[i + 1]
            if b1 <= b0:
                continue
            txt = ""
            for j, p in enumerate(pieces):
                if j == kw:                      # the key word: always in the highlight colour, a little bigger
                    txt += (f"{spaces[j]}{{\\c{hi}\\fscx{int(sx * kws / 100)}\\fscy{kws}}}{p}"
                            f"{{\\c{base}\\fscx{sx}\\fscy100}}")
                elif j == i:
                    txt += f"{spaces[j]}{{\\c{hi}}}{p}{{\\c{base}}}"
                else:
                    txt += f"{spaces[j]}{p}"
            tags = f"\\an5\\pos({x},{y})"
            if sx != 100:
                tags += f"\\fscx{sx}"
            if first and st.pop:
                fx = sx
                tags += (f"\\fscx{int(fx * .82)}\\fscy82\\t(0,70,\\fscx{int(fx * 1.06)}\\fscy106)"
                         f"\\t(70,130,\\fscx{fx}\\fscy100)")
            first = False
            lines.append(f"Dialogue: 0,{_ts(b0)},{_ts(b1)},Caption,,0,0,0,,{{{tags}}}{txt}")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(header + "\n".join(lines) + ("\n" if lines else ""), encoding="utf-8-sig")
    return out_path


def chunks_to_text(chunks: list[Chunk]) -> str:
    return "\n".join(f"{c.start:6.2f}-{c.end:6.2f}  {c.text}" for c in chunks)


__all__ = ["CaptionProfile", "CaptionStyle", "STYLE_PRESETS", "style_preset", "STREAM_HOTWORDS_EN", "CAPTION_LAYOUTS",
           "keyword_index",
           "fix_stream_phrases", "Chunk", "make_profile", "profile_for_language", "transcribe",
           "detect_language", "detect_language_probs", "build_ass", "make_chunks", "ensure_font", "load_audio",
           "caption_anchor", "convert_zh", "CAPTION_FONT_NAME", "CAPTION_FONT_FILE", "chunks_to_text"]
