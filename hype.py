"""
hype.py - decides WHICH moments of a stream become Shorts.

Offline (finished stream / VOD):
    find_moments(duration=..., chat=msgs, audio="vod.m4a", heatmap=info["heatmap"]) -> [Moment, ...]
Live:
    lh = LiveHype();  lh.feed_audio(t0, samples);  lh.feed_chat(msg);  lh.poll(now) -> new [Moment, ...]
Features:
    audio_features(samples, sr) -> {name: per-second float32 array}

How a moment is scored (identical code for offline and live, see _score_block):
  * AUDIO (primary - the target streams have almost no chat). Per second:
      - YAMNet audio-event probabilities (free AudioSet model, ONNX, CPU): laughter, screaming/shouting/yelling,
        gasp/groan, gunshots, explosions/bangs, crashes/skids. The model input is boosted per 10 s block, so a
        quiet mic gives the same probabilities as a loud one.
      - game sounds (gun/explosion/crash) count fully only if the streamer reacts within -2..+8 s (vocal event or
        talking louder than usual); GTA RP is full of gunfire that is not hype by itself.
      - loudness of the loudest 100 ms vs how loud the streamer normally TALKS (trailing 10-min median over
        speech seconds; a typical talking level until that is known) and spectral flux (onsets) - small weights,
        mostly while the streamer's voice is present.
      - music (BRB/intro screens) damps the score unless the streamer talks over it.
    -> smoothed over 10 s and expressed as a robust z-score against the stream's trailing 10-minute baseline of
       ACTIVE seconds (speech or events - not hiss, not BGM), so a quiet VTuber and a screaming streamer are both
       judged against themselves and a silent "starting soon" screen doesn't make the first words look like hype.
       Windows with little speech are damped (a Short needs the streamer's voice). The silence cutoff is
       relative to the streamer's talking level (quiet mics keep their audio).
  * CHAT (booster): unique chatters per 10 s (one spammer counts once, >= 2 chatters needed), unique chatters
    using laugh/hype tokens in many languages (LUL KEKW LMAO 😂 💀 W 哈哈 笑死 草 www 666 'clip' ...), super chats;
    "muted / lag / ads" complaints count negatively. Each term is a Poisson-style z vs the trailing 10-min chat
    baseline and is shifted back in time: chat reacts 5-20 s after the action.
  * HEATMAP (finished VODs with YouTube "most replayed" data): strong prior that picks the region; audio
    then picks the exact second.
Selection: quality first - moments under MIN_SCORE (4.0) are not used to fill the max_per_hour budget.
Clip boundaries: peak = loudest/most eventful second near the best window; start = a 300 ms speech pause
10-25 s before the peak; end = a pause shortly after the excitement decayed back towards the baseline; length
kept inside clip_len.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

try:
    from layout_types import Moment
except ImportError:  # pragma: no cover - allow running from another cwd
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from layout_types import Moment

log = logging.getLogger("hype")

SR = 16000
import paths  # noqa: E402

BASE_DIR = paths.DATA_DIR
MODELS_DIR = paths.MODELS_DIR

# ==============================================================================================
# Tunables (seconds unless noted)
# ==============================================================================================
BLOCK_S = 10            # audio is analysed in 10 s blocks aligned to stream time (same in offline + live)
BASE_WIN = 600          # trailing baseline window ("the stream's normal") - 10 min
BASE_STEP = 10          # baseline recomputed every 10 s
BASE_WARM = 60          # first minute of a stream: baseline = the first 60 s
SILENT_DB = -60.0       # default silence cutoff (rms dB) - the real cutoff is RELATIVE to the stream's talking level:
SILENT_REL = 35.0       #   valid second = rms > (trailing speech loudness - 35 dB), clamped to [SILENT_ABS, SILENT_DB]
SILENT_ABS = -85.0      #   so a quiet VTuber / low mic (-20 dB) keeps its audio, digital silence is still ignored
MODEL_SKIP_DB = -80.0   # 10 s blocks quieter than this everywhere skip the event model (digital silence / muted)
EVENT_PASSES = 4        # the event model runs this many times per block, 0.12 s apart (steadier probabilities)
EVENT_CTX = 1           # s of audio on each side of a block the event model also hears (edges)
YAM_TARGET_DB, YAM_MAX_GAIN_DB = -22.0, 26.0   # event-model input is levelled to a normal streaming level (quiet mics ->
YAM_MAX_CUT_DB = 14.0                          #   same probs; loud mics are turned down the same way, up to 14 dB)
LEVEL_BLOCKS = 6        # the level used for that comes from the last 6 blocks (~1 min), not one block: a shifted start
                        # or a quieter recording then gets the same gain, so the same moments are found
WARM_ACTIVE = 30        # audio z is ramped in until the trailing window holds 30 s of "active" audio (speech/events)
SPEECH_PRIOR_DB = -28.0  # typical talking loudness (2nd-loudest 100 ms, dBFS) used until the stream's own is known
REACT_WIN = (-2, 8)     # a gun/explosion/crash only counts fully if the streamer reacts within [-2, +8] s
SMOOTH_PRE, SMOOTH_POST = 4, 5      # audio intensity window = [t-4, t+5] (10 s)
CHAT_WIN = 10           # chat counted over the last 10 s
CHAT_LAG = (5, 20)      # chat window ending 5..20 s after the action (= reaction 3-15 s after)
CHAT_LAG_PEAK = 10      # most likely: the 10 s chat window peaks ~10 s after the action
W_CHAT = 0.35           # chat booster weight (z units): paired with audio+chat synergy bonus below
W_SYN = 0.15            # multimodal synergy bonus when BOTH audio and chat spike together
CHAT_W = {"users": 0.1, "hype": 1.0, "clip": 1.0, "neg": 0.8, "money": 0.5}
CHAT_SAT = 8.0          # chat raw score saturates softly towards this value
AUDIENCE_SKIP = (3, 2)  # "most replayed": ignore this many buckets at the start / end of the video
AUDIENCE_MIN_HEIGHT = 0.15  # a hill must rise this far (0..1) above the video's typical level to count
AUDIENCE_MARGIN = 8     # seconds around a hill searched for the exact moment
W_HEAT = 4.0            # heatmap prior weight (z units) when YouTube "most replayed" data exists
MIN_SCORE = 3.2         # offline: moments below this are dropped (but see MIN_KEEP). Balanced for both calm and
                        # high-energy streams (~4-6 strong moments/hour).
MIN_KEEP = 2            # offline: always return at least this many (best effort) ...
MIN_KEEP_FLOOR = 1.5    # ... but never a moment scoring below this (nothing happening -> nothing returned)
LIVE_MIN_SCORE = 3.2    # live: a peak must reach this score to be clipped ...
LIVE_ESCALATE = 0.2     # ... plus 0.2 for every moment already emitted in the trailing hour (keeps budget without starving)
LIVE_DECIDE_LAG = 40    # live: a peak is final once 40 s more audio exist (chat reaction + clip end) and it is the
                        # highest score within +-min_gap (so a stronger peak shortly after wins, like offline)
PRE_ROLL = (10, 25, 15)  # start between 10 and 25 s before the peak, prefer 15
PRE_ROLL_SHORT = (8, 18, 12)  # short clips (<= SHORT_MAX s): start a little before the peak so the setup is in
SHORT_MAX = 45.0       # clips up to this long get the short cut (swipe round 2, 2026-12-04: was 35, pre-roll 4-12)
END_DECAY = 0.35       # a moment is over when its excitement fell to this share of its height above baseline
MIN_POST = 6           # s after the peak before a clip may end (18 when the speech comes after the peak)
MIN_POST_SHORT = 16    # the same for short clips: let the reaction play out (swipe round 2: was 6)
# Offline order of picks ("rank blend", benchmark round 4): the score, 10 s loudness and chat are each turned into their
# rank inside the stream and averaged, plus viewers' timestamped comments. Ranks don't blow up the way z-scores do, so
# the same stream decoded slightly differently gives the same picks. The score still decides HOW MANY moments a stream
# deserves (MIN_SCORE), the blend decides which ones. On since benchmark/PROTOCOL.md round 4 passed (2026-12-02).
RANK_BLEND = os.environ.get("FLICKCUT_RANK_BLEND", "1").strip() == "1"
BLEND_SOFT_COUNT = os.environ.get("FLICKCUT_BLEND_SOFT", "1") == "1"
BLEND_SNAP = int(os.environ.get("FLICKCUT_BLEND_SNAP_S", "5"))   # s around a blend pick searched for its strongest second
BLEND_STRONG = float(os.environ.get("FLICKCUT_BLEND_STRONG", "12"))   # 'strong' moments are picked before the blend
FACE_W = 1.0                     # facial reaction re-ranking: factor 1 + FACE_W * (face - FACE_NEUTRAL)
FACE_NEUTRAL = 0.3               # reaction strength of an average moment (no change in order)
OCR_W = 0.5                      # on-screen event words (screentext.py)
MOTION_W = 0.6                   # picture-change re-ranking (noisier than faces: smaller weight)
MOTION_NEUTRAL = 0.35
TASTE_POOL = 2.0                 # learned taste re-orders a pool this many times the clip budget
# Shouting re-ranks the picks (same count, from the same pool). Swipe rounds 1+2 (166 blind votes): the share of
# shouting in a clip, compared with the rest of its stream, was the one signal that told liked clips from boring
# ones in both rounds (top fifth of the stream: 88% liked; below the stream's middle: 38%). Factor 0.5 + share.
SHOUT_W = float(os.environ.get("FLICKCUT_SHOUT_W", "1.0"))
SHOUT_WIN = 30                   # s: a moment's shouting is its loudest second in this window around the peak
# live has no pool to re-rank: a quiet moment's score is damped before the bar, x min(1, 0.5 + shouting share).
# Only damping (try 2): boosting loud ones too let more moments over the bar and lost on the swipe2 streams.
SHOUT_W_LIVE = float(os.environ.get("FLICKCUT_SHOUT_W_LIVE", "1.0"))
BLEND_STRONG_SHARE = float(os.environ.get("FLICKCUT_BLEND_STRONG_SHARE", "0.25"))  # ... only while that rare
BLEND_GATE_WIN = 10       # a blend pick must not be dull: score >= MIN_KEEP_FLOOR somewhere within +-10 s
CHAT_MIN_MSGS = 50         # chat joins the blend only with at least this many messages
COM_PRE, COM_POST = 5, 25  # a comment naming 12:34 supports 12:29 .. 12:59 (people name the start of what they liked)
COM_W, COM_REPLY_W = 0.5, 0.5
COM_SUPPORT = 3.0          # comment support at which a moment counts as good even if it was quiet

# audio composite weights (event probabilities are 0..1; loud/flux z are clipped to 0..6)
W_VOCAL, W_ACTION, W_GASP, W_LOUD, W_FLUX, W_MUSIC = 1.0, 0.8, 0.3, 0.06, 0.04, 0.7
LOUD_MAD_FLOOR = 3.0      # dB: loudness z never divides by less than this
AUDIO_FLOOR = 0.03      # minimum spread of the smoothed audio intensity (avoids z blow-ups in silence)

# ==============================================================================================
# Audio-event model: Google YAMNet (AudioSet, 521 classes, Apache-2.0), ONNX export with the
# log-mel frontend baked in (input = raw 16 kHz waveform). ~16 MB, ~7 s per hour of audio on CPU.
# ==============================================================================================
YAMNET_FILE = MODELS_DIR / "yamnet" / "yamnet.onnx"
YAMNET_REPO = "audiomagic/yamnet-onnx"
YAMNET_REV = "f25b741c2f0bdc6d7e6db24b5fddda23347dbafd"
YAMNET_URL = f"https://huggingface.co/{YAMNET_REPO}/resolve/{YAMNET_REV}/yamnet.onnx"
YAMNET_SHA256 = "d3835ffbbd4a1bb3e777f0ca217b5007907f5171dd5d17c4236b95b2af8f908e"

# AudioSet / YAMNet class indices grouped into the events we care about.
EVENT_GROUPS: dict[str, tuple[int, ...]] = {
    "laugh": (13, 14, 15, 16, 17, 18),          # Laughter, Baby laughter, Giggle, Snicker, Belly laugh, Chuckle
    "scream": (11, 6, 7, 8, 9, 10),             # Screaming, Shout, Bellow, Whoop, Yell, Children shouting
    "cheer": (61, 62, 64, 58),                  # Cheering, Applause, Crowd, Clapping
    "gasp": (39, 33, 22),                       # Gasp, Groan, Wail/moan
    "gun": (421, 422, 423, 424, 425),           # Gunshot, Machine gun, Fusillade, Artillery, Cap gun
    "boom": (420, 428, 430, 460),               # Explosion, Burst/pop, Boom, Bang
    "crash": (463, 437, 306, 307),              # Smash/crash, Shatter, Skidding, Tire squeal
    "siren": (390, 316, 317, 318, 319),         # Siren, Emergency vehicle, Police/Ambulance/Fire siren
    "music": (132,),                            # Music (parent class)
    "speech": (0,),
    "silence": (494,),
}
EVENT_KEYS = tuple(EVENT_GROUPS)
DSP_KEYS = ("rms_db", "loud_db", "min_db", "quiet_pos", "flux", "voice_db", "high_db", "centroid", "gap_db", "gap_pos")
FEATURE_VERSION = 5     # bump when features change (test caches check it)
FEAT_KEYS = DSP_KEYS + EVENT_KEYS
_COL = {k: i for i, k in enumerate(FEAT_KEYS)}

_yamnet_lock = threading.Lock()
_yamnet_session = None
_yamnet_failed_at = 0.0          # when loading last failed (retried after 10 min, e.g. back online)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _download_yamnet() -> None:
    """Fetch the pinned YAMNet ONNX file. huggingface_hub first (its transfer path works on networks
    where plain HTTPS to the resolve URL gets reset), plain urllib as a fallback. Checksum verified."""
    dest = YAMNET_FILE
    dest.parent.mkdir(parents=True, exist_ok=True)
    tag = f"{os.getpid()}_{threading.get_ident()}"
    tmp = dest.with_name(f"{dest.name}.{tag}.part")
    hf_dir = dest.parent / f"_hf_{tag}"
    errors = []
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)
        try:
            from huggingface_hub import hf_hub_download

            got = Path(hf_hub_download(YAMNET_REPO, "yamnet.onnx", revision=YAMNET_REV,
                                       local_dir=str(hf_dir)))
            shutil.copyfile(got, tmp)
            shutil.rmtree(hf_dir, ignore_errors=True)
        except Exception as e:
            shutil.rmtree(hf_dir, ignore_errors=True)
            errors.append(f"hf_hub: {type(e).__name__}: {e}")
            try:
                req = urllib.request.Request(YAMNET_URL, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
                    shutil.copyfileobj(r, fh, 1 << 20)
            except Exception as e2:
                errors.append(f"urllib: {type(e2).__name__}: {e2}")
                continue
        if _sha256(tmp) == YAMNET_SHA256:
            try:
                os.replace(tmp, dest)
            except PermissionError:
                if dest.exists() and _sha256(dest) == YAMNET_SHA256:
                    tmp.unlink(missing_ok=True)
                    return
                raise
            return
        errors.append("checksum mismatch")
        tmp.unlink(missing_ok=True)
    raise RuntimeError("could not download the YAMNet model (" + " | ".join(errors[-2:]) + ")")


def get_event_model():
    """Lazy-load YAMNet (downloads ~16 MB to models/yamnet/ on first use). None if unavailable."""
    global _yamnet_session, _yamnet_failed_at
    if _yamnet_session is not None or time.time() - _yamnet_failed_at < 600:
        return _yamnet_session
    with _yamnet_lock:
        if _yamnet_session is not None or time.time() - _yamnet_failed_at < 600:
            return _yamnet_session
        try:
            import onnxruntime as ort

            if not YAMNET_FILE.exists():
                log.info("Downloading the YAMNet audio-event model (16 MB, one time)...")
                _download_yamnet()
            so = ort.SessionOptions()
            so.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 4) // 2))
            so.log_severity_level = 3
            try:
                _yamnet_session = ort.InferenceSession(str(YAMNET_FILE), so, providers=["CPUExecutionProvider"])
            except Exception:
                if _sha256(YAMNET_FILE) == YAMNET_SHA256:
                    raise
                log.warning("YAMNet model file is damaged - downloading it again")
                YAMNET_FILE.unlink(missing_ok=True)
                _download_yamnet()
                _yamnet_session = ort.InferenceSession(str(YAMNET_FILE), so, providers=["CPUExecutionProvider"])
        except Exception as e:  # offline, onnxruntime missing, corrupt file ...
            _yamnet_failed_at = time.time()
            log.warning("Audio-event model unavailable (%s: %s) - using loudness/onset features only",
                        type(e).__name__, e)
    return _yamnet_session


# ==============================================================================================
# Audio features
# ==============================================================================================
_N_FFT, _HOP = 512, 256
_WIN = np.hanning(_N_FFT).astype(np.float32)
_FREQS = np.fft.rfftfreq(_N_FFT, 1 / SR)
_B_FLUX = (_FREQS >= 100) & (_FREQS <= 6000)
_B_VOICE = (_FREQS >= 300) & (_FREQS <= 3400)
_B_HIGH = (_FREQS >= 2000) & (_FREQS <= 6000)
_B_CENT = (_FREQS >= 100) & (_FREQS <= 8000)


def _to_db(p):
    return (10.0 * np.log10(np.maximum(p, 1e-10))).astype(np.float32)


def _block_gain(x: np.ndarray) -> float:
    """Linear boost that brings the loud parts (90th pct of 100 ms energies) of a block to a normal streaming
    level (boost only, at most YAM_MAX_GAIN_DB). Used for the level-sensitive features (event model, flux)."""
    m = (len(x) // 1600) * 1600
    if m == 0:
        return 1.0
    e = _to_db(np.mean(x[:m].reshape(-1, 1600) ** 2, axis=1))
    g_db = float(np.clip(YAM_TARGET_DB - np.percentile(e, 90), 0.0, YAM_MAX_GAIN_DB))
    return 10 ** (g_db / 20) if g_db > 0.5 else 1.0


def _block_level_db(x: np.ndarray) -> float | None:
    """Loudness of the loud parts of a block (90th percentile of 100 ms energies, dBFS); None for (near) silence."""
    m = (len(x) // 1600) * 1600
    if m == 0:
        return None
    lvl = float(np.percentile(_to_db(np.mean(x[:m].reshape(-1, 1600) ** 2, axis=1)), 90))
    return lvl if lvl > -70.0 else None


def _dsp_features(x: np.ndarray, gain: float = 1.0) -> dict[str, np.ndarray]:
    """x: float32 mono 16 kHz, whole seconds. Per-second arrays. `gain` only scales the onset (flux) input."""
    n = len(x) // SR
    x = x[: n * SR].astype(np.float32, copy=False)
    out: dict[str, np.ndarray] = {}
    p100 = np.mean(x.reshape(n * 10, SR // 10) ** 2, axis=1).reshape(n, 10)   # 100 ms energy frames
    e100 = _to_db(p100)
    out["rms_db"] = _to_db(p100.mean(axis=1))
    out["loud_db"] = np.sort(e100, axis=1)[:, -2]                               # 2nd-loudest 100 ms
    out["min_db"] = e100.min(axis=1)                                            # quietest 100 ms (pauses)
    out["quiet_pos"] = (e100.argmin(axis=1).astype(np.float32) + 0.5) / 10      # where in the second
    # quietest 300 ms stretch (a real pause between words, not one quiet frame inside a word)
    g3 = np.maximum(np.maximum(e100[:, :-2], e100[:, 1:-1]), e100[:, 2:])        # (n, 8) max over 3 frames
    out["gap_db"] = g3.min(axis=1)
    out["gap_pos"] = (g3.argmin(axis=1).astype(np.float32) + 1.5) / 10            # centre of that 300 ms
    half = np.zeros(_N_FFT // 2, np.float32)
    xp = np.concatenate([half, x, half])
    nf = (n * SR) // _HOP
    frames = np.lib.stride_tricks.sliding_window_view(xp, _N_FFT)[::_HOP][:nf]
    mag = np.abs(np.fft.rfft(frames * _WIN, axis=1)).astype(np.float32)
    pw = mag ** 2
    sec = (np.arange(nf) * _HOP) // SR
    cnt = np.maximum(np.bincount(sec, minlength=n), 1).astype(np.float32)

    def per_sec(v):
        return (np.bincount(sec, weights=v, minlength=n) / cnt).astype(np.float32)

    lm = np.log1p(1000.0 * gain * mag[:, _B_FLUX])
    fl = np.zeros(nf, np.float32)
    fl[1:] = np.maximum(lm[1:] - lm[:-1], 0).mean(axis=1)
    out["flux"] = per_sec(fl)
    out["voice_db"] = _to_db(per_sec(pw[:, _B_VOICE].sum(axis=1)))
    out["high_db"] = _to_db(per_sec(pw[:, _B_HIGH].sum(axis=1)))
    pc = pw[:, _B_CENT]
    out["centroid"] = per_sec(((pc * _FREQS[_B_CENT]).sum(axis=1) / np.maximum(pc.sum(axis=1), 1e-10)).astype(np.float32))
    return out


def _event_features(x: np.ndarray, sess, gain: float = 1.0, pre=None, post=None) -> dict[str, np.ndarray]:
    """Per-second event probabilities for the whole seconds of x. pre / post: the audio just before / after x (up to
    EVENT_CTX s), so a laugh that crosses a block edge is heard whole, wherever the blocks happen to start."""
    n = len(x) // SR
    c = EVENT_CTX * SR
    pre = np.zeros(0, np.float32) if pre is None or c <= 0 else np.asarray(pre, np.float32)[max(0, len(pre) - c):]
    post = np.zeros(0, np.float32) if post is None or c <= 0 else np.asarray(post, np.float32)[:c]
    xe = np.concatenate([pre, x[: n * SR].astype(np.float32), post])
    o = len(pre)                                         # sample index of the block start in xe
    # YAMNet's probabilities drop for quiet input (speech p 0.62 -> 0.45 at -20 dB): the block is boosted so its
    # loud parts sit near a normal streaming level -> a quiet mic gives the same probabilities as a loud one
    if gain != 1.0:
        xe = np.clip(xe * gain, -1.0, 1.0)
    # YAMNet: 0.96 s frames every 0.48 s. A frame counts for every second it covers by >= 1/3 s (not only the second
    # its centre falls in). Its probabilities swing with where the frames happen to fall (the same laugh: 0.02 or 0.48
    # 0.1 s apart), so the model runs EVENT_PASSES times, each pass's frames 0.48 / EVENT_PASSES s later, and a
    # second gets the mean of the passes: on average the same values as one pass, but a recording that starts a
    # moment later (joined late, other download) gives nearly the same features.
    hop = int(round(0.48 * SR))
    acc = {k: np.zeros(n, np.float32) for k in EVENT_GROUPS}
    cnt = np.zeros(n, np.float32)
    for p in range(EVENT_PASSES):
        st = (o + int(round(hop * p / EVENT_PASSES))) % hop     # first frame start in xe, on this pass's grid
        if len(xe) - st < SR:
            continue
        scores = sess.run(["output_0"], {"waveform": xe[st:]})[0]
        a0 = (st - o) / SR + np.arange(len(scores)) * 0.48    # frame starts in block seconds (may be < 0 or > n)
        secs, frames = [], []
        for off in (0, 1):
            k = np.floor(a0).astype(int) + off
            ov = np.minimum(a0 + 0.96, k + 1) - np.maximum(a0, k)
            keep = (ov >= 0.33) & (k >= 0) & (k < n)
            secs.append(k[keep])
            frames.append(np.nonzero(keep)[0])
        sec, fr = np.concatenate(secs), np.concatenate(frames)
        hit = np.zeros(n, bool)
        hit[sec] = True
        cnt += hit
        for k, idx in EVENT_GROUPS.items():
            v = scores[:, list(idx)].max(axis=1)
            a = np.zeros(n, np.float32)
            np.maximum.at(a, sec, v[fr])
            acc[k] += a
    return {k: (v / np.maximum(cnt, 1.0)).astype(np.float32) for k, v in acc.items()}


def _block_features(x: np.ndarray, sess, gain: float | None = None, pre=None, post=None) -> np.ndarray:
    """(n_seconds, len(FEAT_KEYS)) matrix; event columns are NaN when no model session is given.
    gain: level correction for the model / onset input (None = from this block alone).
    pre / post: neighbouring audio for the event model (see _event_features)."""
    n = len(x) // SR
    m = np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
    if n == 0:
        return m
    if gain is None:
        gain = _block_gain(x[: n * SR])
    for k, v in _dsp_features(x, gain).items():
        m[:, _COL[k]] = v
    if sess is not None and not (np.maximum(m[:, _COL["loud_db"]], m[:, _COL["rms_db"]]) > MODEL_SKIP_DB).any():
        m[:, [_COL[k] for k in EVENT_KEYS]] = 0.0        # silent block: skip the model
        m[:, _COL["silence"]] = 1.0
    elif sess is not None:
        try:
            for k, v in _event_features(x, sess, gain, pre, post).items():
                m[:, _COL[k]] = v
        except Exception as e:  # never let the model kill the pipeline
            log.warning("Audio-event model failed on a block (%s) - DSP features only", e)
    return m


class _FeatureStream:
    """Turns audio chunks of any size into per-second feature rows.

    Audio is analysed in BLOCK_S-second blocks aligned to absolute stream time, so the offline path
    (60 s file chunks) and the live path (a few seconds per feed) produce identical features.
    Handles gaps (missing seconds are simply absent) and overlaps (re-sent audio is dropped)."""

    def __init__(self, events: bool = True, block_s: int = BLOCK_S):
        self.events, self.block_s = events, block_s
        self._sess = None
        self._sess_resolved = False   # model availability is decided once per stream -> consistent features
        self.buf = np.zeros(0, np.float32)
        self.pos: int | None = None          # absolute sample index of buf[0] (multiple of SR)
        self._levels: collections.deque = collections.deque(maxlen=LEVEL_BLOCKS)   # recent block loudness (dB)
        self._prev = np.zeros(0, np.float32)  # the end of the previous block (event-model context, see EVENT_CTX)

    def feed(self, t0: float, samples) -> list[tuple[int, np.ndarray]]:
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        s = int(round(float(t0) * SR))
        out: list[tuple[int, np.ndarray]] = []
        if self.pos is not None:
            end = self.pos + len(self.buf)
            if s < end:                                  # overlap -> drop what we already have
                x = x[end - s:]
                s = end
            elif s > end:
                if s - end <= SR // 4:                   # tiny jitter -> zero-fill
                    x = np.concatenate([np.zeros(s - end, np.float32), x])
                    s = end
                else:                                    # real gap -> flush and restart alignment
                    out += self._process(final=True)
                    self.pos = None
                    self._prev = np.zeros(0, np.float32)
        if self.pos is None:
            skip = (-s) % SR                             # start on a whole second
            x, s = x[skip:], s + skip
            self.pos, self.buf = s, np.zeros(0, np.float32)
        if len(x):
            self.buf = np.concatenate([self.buf, x])
        out += self._process(final=False)
        return out

    def flush(self) -> list[tuple[int, np.ndarray]]:
        out = self._process(final=True)
        if self.pos is not None:
            self.pos += len(self.buf)
            self.pos += (-self.pos) % SR
            self.buf = np.zeros(0, np.float32)
        self._prev = np.zeros(0, np.float32)
        return out

    def _process(self, final: bool) -> list[tuple[int, np.ndarray]]:
        out = []
        while self.pos is not None:
            sec0 = self.pos // SR
            avail = len(self.buf) // SR
            to_boundary = self.block_s - (sec0 % self.block_s)
            # the event model also hears EVENT_CTX s after the block: wait for it (live: ~1 s later), so offline and
            # live blocks see the same audio
            ahead = EVENT_CTX * SR if self.events else 0
            if avail >= to_boundary and (final or len(self.buf) >= to_boundary * SR + ahead):
                n = to_boundary
            elif final and avail > 0:
                n = avail
            else:
                break
            if not self._sess_resolved:
                self._sess = get_event_model() if self.events else None
                self._sess_resolved = True
            blk = self.buf[: n * SR]
            lvl = _block_level_db(blk)
            if lvl is not None:
                self._levels.append(lvl)
            gain = 1.0
            if self._levels:
                g_db = float(np.clip(YAM_TARGET_DB - float(np.median(self._levels)), -YAM_MAX_CUT_DB, YAM_MAX_GAIN_DB))
                gain = 10 ** (g_db / 20) if abs(g_db) > 0.5 else 1.0
            post = self.buf[n * SR: n * SR + ahead]
            out.append((sec0, _block_features(blk, self._sess, gain, self._prev, post)))
            self._prev = np.concatenate([self._prev, blk])[-max(EVENT_CTX * SR, 1):]
            self.buf = self.buf[n * SR:]
            self.pos += n * SR
        return out


def audio_features(samples, sr: int = SR, *, events: bool = True) -> dict[str, np.ndarray]:
    """Per-second feature arrays for a mono waveform (any sample rate; 16 kHz preferred).

    Returns {name: float32 array of length floor(seconds)} for DSP_KEYS (rms_db, loud_db, min_db, quiet_pos,
    flux, voice_db, high_db, centroid, gap_db, gap_pos = quietest 300 ms and its centre) and EVENT_KEYS (YAMNet probabilities 0..1, max per second: laugh,
    scream, cheer, gasp, gun, boom, crash, siren, music, speech, silence; NaN when the model is unavailable).
    The dict can be passed straight to find_moments(audio=...)."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size and np.abs(x).max() > 2.0:          # int16-scaled input
        x = x / 32768.0
    if sr != SR:
        n_out = int(len(x) * SR / sr)
        x = np.interp(np.arange(n_out) * (sr / SR), np.arange(len(x)), x).astype(np.float32)
    fs = _FeatureStream(events)
    blocks = fs.feed(0.0, x) + fs.flush()
    return _blocks_to_dict(blocks, len(x) // SR)


def _blocks_to_dict(blocks, n: int | None = None) -> dict[str, np.ndarray]:
    if n is None:
        n = max((s + len(m) for s, m in blocks), default=0)
    mat = np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
    for s, m in blocks:
        e = min(n, s + len(m))
        if e > s:
            mat[s:e] = m[: e - s]
    return {k: mat[:, i].copy() for k, i in _COL.items()}


def ffmpeg_exe() -> str:
    return paths.find_tool("ffmpeg", required=True)


def iter_audio_file(path, chunk_s: int = 60, start: float = 0.0, duration: float | None = None):
    """Decode any audio/video file to 16 kHz mono float32, yielding (t0, samples) chunks (bounded memory).
    Raises FileNotFoundError for a missing file and RuntimeError (with ffmpeg's message) when nothing decodes."""
    if not re.match(r"^[a-z][a-z0-9+.-]+://", str(path), re.I) and not Path(path).exists():
        raise FileNotFoundError(f"audio file not found: {path}")
    cmd = [ffmpeg_exe(), "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    import tempfile

    t0 = float(start)
    need = chunk_s * SR * 2
    got = 0
    finished = False
    msg = ""
    with tempfile.TemporaryFile() as err:              # a file, not a pipe: a chatty ffmpeg can't block us
        # no console window: in the installed app this step used to pop up an empty terminal window
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL,
                             creationflags=0x08000000 if os.name == "nt" else 0)
        try:
            while True:
                buf = p.stdout.read(need)
                if not buf:
                    break
                buf = buf[: len(buf) // 2 * 2]
                x = np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
                got += len(x)
                yield t0, x
                t0 += len(x) / SR
            finished = True
        finally:
            p.stdout.close()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
            try:
                err.seek(0)
                msg = err.read()[-600:].decode("utf-8", "replace").strip()
            except Exception:
                pass
    if finished and p.returncode not in (0, None):
        if got == 0:
            raise RuntimeError(f"ffmpeg could not decode any audio from {path}: {msg or 'exit code %s' % p.returncode}")
        log.warning("ffmpeg stopped early on %s after %.0f s of audio: %s", path, got / SR, msg)
    elif finished and got == 0:
        raise RuntimeError(f"no audio track found in {path}" + (f": {msg}" if msg else ""))


def file_features(path, *, events: bool = True, progress=None) -> dict[str, np.ndarray]:
    """audio_features() for a whole audio/video file, decoded with ffmpeg in chunks (bounded memory)."""
    fs = _FeatureStream(events)
    blocks = []
    for t0, x in iter_audio_file(path):
        blocks += fs.feed(t0, x)
        if progress:
            progress(t0 + len(x) / SR)
    blocks += fs.flush()
    return _blocks_to_dict(blocks)


def fetch_audio(url_or_id: str, dest_dir, extra_opts: dict | None = None, *, cache_key: str | None = None) -> Path:
    """Download the full low-bitrate audio track of a finished stream/VOD (~22 MB per hour) with yt-dlp.
    Accepts a YouTube video ID/URL or any yt-dlp VOD URL (Twitch, Kick, etc.). Cached: re-uses an existing file."""
    import hashlib
    import urllib.parse
    import yt_dlp

    raw = url_or_id.strip()
    yt_host = (urllib.parse.urlparse(raw).hostname or "").lower() if "://" in raw else ""
    is_yt_url = yt_host in ("youtube.com", "youtu.be") or yt_host.endswith((".youtube.com", ".youtu.be"))
    m = re.search(r"(?:[?&]v=|youtu\.be/|/(?:live|shorts)/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", raw) if is_yt_url else None
    if m:
        vid = m.group(1)
        dl_url = f"https://www.youtube.com/watch?v={vid}"
        key = cache_key or vid
    elif re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        dl_url = f"https://www.youtube.com/watch?v={raw}"
        key = cache_key or raw
    else:
        dl_url = raw
        key = cache_key or ("url_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:11])
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    have = [p for p in dest.glob(f"{key}.audio.*") if not p.name.endswith((".part", ".ytdl"))]
    if have:
        return have[0]
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "format": "139/249/worstaudio/ba/worst",
            "outtmpl": str(dest / f"{key}.audio.%(ext)s"), "concurrent_fragment_downloads": 4,
            "retries": 5, "fragment_retries": 10, **(extra_opts or {})}
    with yt_dlp.YoutubeDL(opts) as y:
        y.download([dl_url])
    have = [p for p in dest.glob(f"{key}.audio.*") if not p.name.endswith((".part", ".ytdl"))]
    if not have:
        raise RuntimeError(f"audio download for {key} produced no file")
    return have[0]


# ==============================================================================================
# Chat
# ==============================================================================================
_LAUGH_RE = re.compile(
    r"(?i)(\bl+o+l+\b|\blmf?a+o+\b|\brofl\b|\blulw?\b|\bkekw?\b|\bomegalul\b|\bicant\b|\bha(?:ha)+h?\b|\bah(?:ah)+\b"
    r"|\bje(?:je)+\b|\bja(?:ja)+\b|\bxd+\b|\bdead\b|\bhaha|😂|🤣|💀|☠|😭|😹|face_with_tears_of_joy|rolling_on_the_floor"
    r"|:skull:|loudly_crying|哈哈|呵呵|笑死|笑爛|笑烂|好笑|草|\bw{3,}\b|ｗｗ|233+|xdd|ㅋㅋ|kkkk)")
_HYPE_RE = re.compile(
    r"(?i)(^\s*w+\s*$|^\s*w\b|\bw chat\b|\bdubs?\b|\bpog|\bomg\b|\bwtf\b|\bwow\b|\bholy\b|\binsane\b|\bcrazy\b"
    r"|\bclip|\blets+ ?go+\b|\bgoat\b|\bno way\b|\bain'?t no way\b|\bno shot\b|\bcooked\b|\bcinema\b|\bpeak\b"
    r"|\bayo+\b|\bpause\b|\brizz\b|\baura\b|🔥|😱|😮|🤯|😳|\b666+\b|\bsheesh|\byo{3,}|!{3,}|\?{3,}|\bnah+\b|\bbruh+\b|\bhuge\b|\bgg\b"
    r"|太強|太强|卧槽|臥槽|我操|天啊|好猛|太猛|傻眼|好扯|太扯|超扯|靠北|靠杯|太神|神操作|好帥|好帅|精彩"
    # single characters that are also everyday words (靠邊停 "pull over", 強制 "force", 神經 "nerve", 干 "do"...)
    # count only when repeated (靠靠靠, 哇哇) or when they are the whole message (幹!, 猛, 剪)
    r"|(?:牛|哇|靠|幹|猛|神|讚|赞|強|强|帥|帅){2,}|^\s*(?:牛|哇|靠|幹|猛|神|讚|赞|強|强|帥|帅|剪)\s*[!！?？~～。.]*\s*$)")
_CLIP_RE = re.compile(r"(?i)(\bclip|\bclipped\b|剪|精華|精华|名場面|名场面)")
_NEG_RE = re.compile(
    r"(?i)(\bmuted?\b|\bmic (?:is )?(?:off|muted|dead|broken)|\bno mic\b|\baudio (?:is )?(?:off|gone|broken|out)"
    r"|\bno audio\b|\blag+(?:ing|y)?\b|\bads\b|\bad break\b|\bfrozen\b|\bbuffering\b|\bbrb\b|can'?t hear"
    r"|no sound|sound (?:is )?(?:off|gone|broken)|沒聲音|没声音|聽不到|听不到|卡了|卡卡|延遲|延迟|靜音|静音|廣告|广告)")

_MONEY_TYPES = {"superchat", "supersticker", "sponsor", "newsponsor", "membership", "giftmembership",
                "membershipgift", "donation", "cheer", "bits"}


def classify_chat(text: str) -> tuple[bool, bool, bool]:
    """(laugh_or_hype, clip_request, complaint) for one chat message."""
    t = text or ""
    return (bool(_LAUGH_RE.search(t) or _HYPE_RE.search(t)), bool(_CLIP_RE.search(t)), bool(_NEG_RE.search(t)))


def _parse_t(v) -> float | None:
    """Stream seconds from a number or an 'h:mm:ss' / 'm:ss' string (pytchat elapsedTime)."""
    if v is None:
        return None
    if isinstance(v, str) and ":" in v:
        try:
            sign = -1 if v.strip().startswith("-") else 1
            total = 0.0
            for part in v.strip().lstrip("-").split(":"):
                total = total * 60 + float(part)
            return sign * total
        except ValueError:
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class _ChatStore:
    """Per-second chat buckets: unique authors, unique laugh/hype authors, clip requests, complaints, money."""

    def __init__(self):
        self.sec: dict[int, list] = {}

    def add(self, msg: dict) -> None:
        t = _parse_t(msg.get("t", msg.get("time", msg.get("offset"))))
        if t is None:
            return
        if not math.isfinite(t) or t < 0:
            return
        text = str(msg.get("text") or msg.get("message") or "")
        # unknown author: one coarse "anonymous" id per 2 s, so one spammer can't look like a crowd
        author = (msg.get("author") or msg.get("name") or msg.get("author_id") or msg.get("channel_id")
                  or f"anon:{int(t) // 2}")
        b = self.sec.get(int(t))
        if b is None:
            b = self.sec[int(t)] = [set(), set(), set(), set(), 0.0]
        b[0].add(author)
        hype, clip, neg = classify_chat(text)
        if hype:
            b[1].add(author)
        if clip:
            b[2].add(author)
        if neg:
            b[3].add(author)
        mtype = str(msg.get("type") or "").lower()
        try:
            amount = float(msg.get("amount") or 0.0)
        except (TypeError, ValueError):
            amount = 0.0
        if not math.isfinite(amount) or amount < 0:
            amount = 0.0
        if mtype in _MONEY_TYPES or amount > 0:
            b[4] += max(amount, 1.0)
            b[1].add(author)

    def prune(self, before: int) -> None:
        for k in [k for k in self.sec if k < before]:
            del self.sec[k]

    def __len__(self):
        return len(self.sec)

    def window_arrays(self, t0: int, n: int, w: int = CHAT_WIN) -> dict[str, np.ndarray]:
        """Counts over the trailing w seconds (t-w, t] for every second t in [t0, t0+n)."""
        out = {k: np.zeros(n, np.float32) for k in ("users", "hype", "clip", "neg", "money")}
        if not self.sec:
            return out
        counters = [collections.Counter() for _ in range(4)]
        money = collections.deque()
        msum = 0.0
        for t in range(t0 - w, t0 + n):
            b = self.sec.get(t)
            if b is not None:
                for c, s in zip(counters, b[:4]):
                    c.update(s)
                if b[4]:
                    money.append((t, b[4]))
                    msum += b[4]
            old = self.sec.get(t - w) if t >= t0 else None     # only remove buckets we added
            if old is not None:
                for c, s in zip(counters, old[:4]):
                    c.subtract(s)
                    for a in s:
                        if c[a] <= 0:
                            del c[a]
            while money and money[0][0] <= t - w:
                msum -= money.popleft()[1]
            i = t - t0
            if i >= 0:
                out["users"][i] = len(counters[0])
                out["hype"][i] = len(counters[1])
                out["clip"][i] = len(counters[2])
                out["neg"][i] = len(counters[3])
                out["money"][i] = msum
        return out


def load_chat(path) -> list[dict]:
    """Read a chat replay .jsonl (one message per line: t, author, text, type, amount, ...)."""
    msgs = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    msgs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return msgs


# ==============================================================================================
# Scoring (shared by offline and live)
# ==============================================================================================
def _baseline(x: np.ndarray, t0: int, s0: int, valid=None, default=(0.0, 0.0)):
    """Robust trailing baseline (median, MAD*1.4826) of x over the previous BASE_WIN seconds, recomputed
    every BASE_STEP s at absolute anchors (so a live block and the full offline array agree).
    x[i] belongs to absolute second t0+i; s0 = first second of the stream."""
    n = len(x)
    ok = np.isfinite(x) if valid is None else (valid & np.isfinite(x))
    med = np.empty(n, np.float32)
    mad = np.empty(n, np.float32)
    first = (t0 // BASE_STEP) * BASE_STEP
    for a in range(first, t0 + n, BASE_STEP):
        lo, hi = max(s0, a - BASE_WIN), a
        if hi - lo < BASE_WARM:
            hi = s0 + BASE_WARM
        i0, i1 = max(0, lo - t0), max(0, min(n, hi - t0))
        seg = x[i0:i1][ok[i0:i1]] if i1 > i0 else x[:0]
        if len(seg) >= 20:
            m = float(np.median(seg))
            d = float(np.median(np.abs(seg - m))) * 1.4826
        else:
            m, d = default
        j0, j1 = max(0, a - t0), min(n, a + BASE_STEP - t0)
        med[j0:j1] = m
        mad[j0:j1] = d
    return med, mad


def _dilate(mask: np.ndarray, r: int) -> np.ndarray:
    """out[i] = any(mask[i-r : i+r+1]) - safe for arrays shorter than the window."""
    c = np.concatenate([[0], np.cumsum(mask.astype(np.int64))])
    n = len(mask)
    i = np.arange(n)
    return (c[np.minimum(n, i + r + 1)] - c[np.maximum(0, i - r)]) > 0


def _win_max(x: np.ndarray, a: int, b: int) -> np.ndarray:
    """out[i] = max(x[i+a : i+b+1]) (window clipped at the array ends)."""
    n = len(x)
    out = np.full(n, -np.inf, np.float32)
    for dd in range(a, b + 1):
        lo, hi = max(0, -dd), min(n, n - dd)
        if hi > lo:
            np.maximum(out[lo:hi], x[lo + dd:hi + dd], out=out[lo:hi])
    return np.where(np.isfinite(out), out, 0.0).astype(np.float32)


def _win_mean(x: np.ndarray, a: int, b: int) -> np.ndarray:
    """out[i] = mean(x[i+a : i+b+1]) over the part of the window inside the array."""
    n = len(x)
    c = np.concatenate([[0.0], np.cumsum(x, dtype=np.float64)])
    i = np.arange(n)
    lo, hi = np.clip(i + a, 0, n), np.clip(i + b + 1, 0, n)
    return np.where(hi > lo, (c[hi] - c[lo]) / np.maximum(hi - lo, 1), 0.0).astype(np.float32)


def _trailing_count(mask: np.ndarray, t0: int, s0: int) -> np.ndarray:
    """Number of True seconds in the trailing BASE_WIN window, at the same BASE_STEP anchors as _baseline()."""
    n = len(mask)
    c = np.concatenate([[0], np.cumsum(mask.astype(np.int64))])
    out = np.zeros(n, np.float32)
    first = (t0 // BASE_STEP) * BASE_STEP
    for a in range(first, t0 + n, BASE_STEP):
        i0, i1 = max(0, max(s0, a - BASE_WIN) - t0), max(0, min(n, a - t0))
        j0, j1 = max(0, a - t0), min(n, a + BASE_STEP - t0)
        out[j0:j1] = c[i1] - c[i0] if i1 > i0 else 0
    return out


def _fwd_max(x: np.ndarray, a: int, b: int, centre: float, slope: float) -> np.ndarray:
    """out[i] = max over d in [a, b] of x[i+d] - slope*|d - centre|  (or -inf past the end).
    The small penalty puts the action ~centre seconds before the chat peak instead of at the window edge."""
    n = len(x)
    pad = np.concatenate([x, np.full(b + 1, -np.inf, np.float32)])
    out = np.full(n, -np.inf, np.float32)
    for d in range(a, b + 1):
        np.maximum(out, pad[d:d + n] - slope * abs(d - centre), out=out)
    return out


def _score_block(t0: int, s0: int, F: np.ndarray, chat: dict | None, heat: np.ndarray | None,
                 use_audio: bool = True, use_chat: bool = True) -> dict[str, np.ndarray]:
    """Per-second scores for absolute seconds [t0, t0+n).

    F: (n, len(FEAT_KEYS)) features (NaN rows = no audio). chat: window_arrays() output or None.
    heat: per-second heatmap value 0..1 or None. Score at t uses audio up to t+5 s and chat up to t+20 s."""
    n = len(F)
    if n <= 0:
        z = np.zeros(0, np.float32)
        return {
            "valid": np.zeros(0, bool), "raw": z, "s10": z, "s10_base": z,
            "z_audio": z, "loud_z": z, "flux_z": z, "vocal": z, "action": z,
            "react": z, "warm": z, "speech": z, "chat": z, "heat": z, "score": z,
        }
    col = lambda k: F[:, _COL[k]]                       # noqa: E731
    ev = lambda k: np.nan_to_num(col(k), nan=0.0)       # noqa: E731
    rms, loud, flux = col("rms_db"), col("loud_db"), col("flux")
    has_audio = np.isfinite(rms)
    pre = has_audio & (rms > SILENT_ABS)
    has_events = bool(np.isfinite(col("laugh")).any())
    spc = ev("speech")

    # ---------------- audio ----------------
    # 1) "how loud does this streamer normally TALK": trailing median of the loudness of speech seconds. Long
    #    quiet stretches (BGM only, AFK, silent driving) then don't make ordinary talking look like shouting,
    #    and the silence cutoff follows the streamer's own level (a quiet VTuber mic is not "silence").
    nan2 = (np.nan, np.nan)
    if has_events:
        ms, ds = _baseline(loud, t0, s0, pre & (spc >= 0.5), default=nan2)
    else:
        ms = ds = np.full(n, np.nan, np.float32)
    mg, _ = _baseline(loud, t0, s0, pre, default=nan2)
    ref = np.where(np.isfinite(ms), ms, mg)
    thr = np.where(np.isfinite(ref), np.clip(ref - SILENT_REL, SILENT_ABS, SILENT_DB), SILENT_DB)
    valid = pre & (rms > thr)
    res: dict[str, np.ndarray] = {"valid": valid}
    m, d = _baseline(loud, t0, s0, valid, default=(-30.0, 6.0))
    ok = np.isfinite(ms)
    if has_events:
        # too little speech in the last 10 min (stream start, after a silent/hiss "starting soon" screen): we don't
        # know how loud this streamer talks yet -> judge against a typical talking level, never against hiss/BGM
        m, d = np.where(ok, np.maximum(ms, m), np.maximum(m, SPEECH_PRIOR_DB)), np.where(ok, ds, 6.0)
    else:
        m, d = np.where(ok, np.maximum(ms, m), m), np.where(ok, ds, d)
    lz = np.where(valid, np.clip((loud - m) / np.maximum(d, LOUD_MAD_FLOOR), 0, 6), 0).astype(np.float32)
    voc = np.maximum(ev("laugh"), ev("scream"))
    gasp = ev("gasp")
    act = np.maximum(np.maximum(ev("gun"), ev("boom")), ev("crash"))
    # "active" seconds define the stream's normal: someone talks or something happens (not hiss, not BGM)
    active = (valid & ((spc >= 0.3) | (voc >= 0.1) | (act >= 0.2) | (ev("cheer") >= 0.2))) if has_events else valid
    m, d = _baseline(flux, t0, s0, valid, default=(0.3, 0.03))
    if has_events:
        ma, da = _baseline(flux, t0, s0, active, default=nan2)
        oka = np.isfinite(ma)
        m, d = np.where(oka, ma, m), np.where(oka, da, d)
    fz = np.where(valid, np.clip((flux - m) / np.maximum(d, 0.01), 0, 6), 0).astype(np.float32)
    if has_events:
        # 2) game sounds (gunfire, explosions, crashes) are constant in GTA RP and not hype by themselves: they
        #    count fully only when the streamer reacts (scream/laugh/gasp, or talks louder than usual) within
        #    -2..+8 s. Without a reaction their own loudness is discounted too.
        vocal_loud = np.where((spc >= 0.4) & (act < 0.3), np.clip(lz / 3.0, 0, 1), 0.0)
        audible = valid & (loud > np.where(np.isfinite(ref), ref - 12.0, -60.0))   # not a whisper of noise
        vocal_ev = np.where(audible, np.maximum(np.clip(voc / 0.3, 0, 1), np.clip(gasp / 0.4, 0, 1)), 0.0)
        react_sec = np.maximum(vocal_ev, vocal_loud)
        react = _win_max(react_sec.astype(np.float32), REACT_WIN[0], REACT_WIN[1])
        gate = 0.2 + 0.8 * react
        nonvocal = act * (1.0 - gate)
        # 3) music (BRB/intro screens) damps the score - but not while the streamer talks over it (car radio,
        #    background music under the voice): speech within +-3 s cancels the damping
        mus = W_MUSIC * ev("music") * (1.0 - _win_max(spc, -3, 3))
        # loudness/onsets mostly matter while the streamer's voice is there (game noise alone is not hype)
        voice = 0.3 + 0.7 * _win_max(spc, -1, 1)
        voc_burst = _win_max(np.where(audible, voc, 0.0).astype(np.float32), -1, 1)
        ev_gate = 0.7 + 0.3 * np.clip(
            _win_max(np.maximum(vocal_ev, act * gate).astype(np.float32), -SMOOTH_PRE, SMOOTH_POST), 0.0, 1.0
        )
        raw = (W_VOCAL * (voc + 0.25 * voc_burst) + W_GASP * gasp + W_ACTION * act * gate
               + (W_LOUD * lz + W_FLUX * fz) * (1.0 - nonvocal) * voice * ev_gate) * (1.0 - mus)
    else:                                               # no model: loudness + onsets only
        raw = 2.5 * W_LOUD * lz + 2.5 * W_FLUX * fz
        react = np.zeros(n, np.float32)
    raw = np.where(valid, raw, 0.0).astype(np.float32)
    k = SMOOTH_PRE + SMOOTH_POST + 1
    s10 = (np.convolve(raw, np.ones(k, np.float32), mode="full")[SMOOTH_POST: SMOOTH_POST + n] / k).astype(np.float32)
    m, d = _baseline(s10, t0, s0, active, default=(0.0, 0.0))
    za = np.clip((s10 - m) / np.maximum(d, AUDIO_FLOOR), -3, 20).astype(np.float32)
    if has_events:
        # Multi-scale 4 s burst: explosive 2-3 s laughs/screams shouldn't be diluted away by 10 s smoothing
        s4 = (np.convolve(raw, np.ones(4, np.float32), mode="full")[2: 2 + n] / 4.0).astype(np.float32)
        m4, d4 = _baseline(s4, t0, s0, active, default=(0.0, 0.0))
        za4 = np.clip((s4 - m4) / np.maximum(d4, AUDIO_FLOOR * 1.4), -3, 20).astype(np.float32)
        za = np.maximum(za, 0.85 * za4)
        # Absolute vocal excitement floor: unmistakable audible laugh/scream/cheer (or a big shock gasp >= 0.70)
        # is still hype even if the streamer was already energetic in the previous 10 minutes.
        voc_abs = np.where(audible, np.maximum(voc, 0.9 * ev("cheer")), 0.0).astype(np.float32)
        voc_3s = _win_mean(voc_abs, -1, 1)
        big_gasp = np.where(audible & (gasp >= 0.70) & (spc >= 0.4), 0.36 * gasp, 0.0).astype(np.float32)
        voc_peak = np.maximum(voc_3s, big_gasp)
        abs_floor = np.where(voc_peak >= 0.25, 3.0 + 6.0 * (voc_peak - 0.25), 0.0).astype(np.float32)
        za = np.maximum(za, abs_floor)
        # Smooth, non-saturating stream-relative laugh boost for calm IRL / Just Chatting streams where laughing
        # while talking keeps YAMNet laugh prob low (~0.04-0.12). Smooth tanh prevents tiny chuckles from tying
        # with or outranking genuinely explosive reactions.
        laugh_arr = np.where(audible & (spc >= 0.3), ev("laugh"), 0.0).astype(np.float32)
        laugh_5s = _win_mean(laugh_arr, -2, 2)
        ml, dl = _baseline(laugh_5s, t0, s0, active, default=(0.0, 0.015))
        zl = np.where(laugh_5s >= 0.04, 3.6 * np.tanh(((laugh_5s - ml) / np.maximum(dl, 0.025)) / 4.5), 0.0).astype(np.float32)
        za = np.maximum(za, zl)
    # 4) warm-up: until the trailing window holds WARM_ACTIVE s of active audio the baseline is not trustworthy
    #    (stream start, after a silent "starting soon" screen) -> ramp the audio z in
    conf = np.clip(_trailing_count(active, t0, s0) / float(WARM_ACTIVE), 0.0, 1.0).astype(np.float32)
    za = za * conf
    if has_events:
        # 5) a Short needs the streamer's voice: windows with little speech (gunfire/music/driving only) are damped
        sp_frac = _win_mean((spc >= 0.5).astype(np.float32), -15, 15)
        za = np.where(za > 0, za * np.clip(0.5 + sp_frac / 0.3 * 0.5, 0.5, 1.0), za)
    za[~has_audio] = 0.0
    res.update(raw=raw, s10=s10, s10_base=m, z_audio=za, loud_z=lz, flux_z=fz, vocal=voc, action=act, react=react,
               warm=conf, speech=spc)

    # ---------------- chat ----------------
    ca = np.zeros(n, np.float32)
    if chat is not None and float(chat["users"].sum()) > 0:
        zs = {}
        for key in ("users", "hype", "clip", "neg"):
            x = chat[key]
            m, _ = _baseline(x, t0, s0, None, default=(0.0, 0.0))
            zs[key] = (x - m) / np.sqrt(m + 1.0)
        cw = CHAT_W
        craw = (cw["users"] * zs["users"] + cw["hype"] * zs["hype"] + cw["clip"] * np.minimum(chat["clip"], 3)
                - cw["neg"] * np.maximum(zs["neg"], 0) + cw["money"] * np.log1p(chat["money"]))
        # soft saturation (no hard clip -> no ties between big spikes), floor at -2
        craw = np.maximum(CHAT_SAT * np.tanh(craw / CHAT_SAT), -2).astype(np.float32)
        # a single chatter (or a spammer) is not a crowd reaction: positive chat needs >= 2 distinct chatters
        craw = np.where(chat["users"] >= 2, craw, np.minimum(craw, 0.0)).astype(np.float32)
        ca = _fwd_max(craw, CHAT_LAG[0], CHAT_LAG[1], CHAT_LAG_PEAK, 0.05)
        ca[~np.isfinite(ca)] = 0.0
        # Ramp chat z in over the first 5 minutes of a stream so opening greeting floods ("hi / hello") don't
        # rank as top hype moments before the chat baseline settles (only when audio is also present).
        if has_audio.any():
            chat_warm = np.clip((t0 + np.arange(n, dtype=np.float32)) / 300.0, 0.25, 1.0)
            ca = np.where(ca > 0, ca * chat_warm, ca).astype(np.float32)
        res["chat_raw"] = craw
    res["chat"] = ca

    # ---------------- heatmap ----------------
    hz = np.zeros(n, np.float32)
    if heat is not None and np.isfinite(heat).any():
        h = np.nan_to_num(heat, nan=float(np.nanmedian(heat)))
        med, top = float(np.median(h)), float(h.max())
        hz = ((h - med) / max(top - med, 1e-6)).astype(np.float32)
    res["heat"] = hz

    score = np.zeros(n, np.float32)
    if use_audio:
        score += za
    if use_chat:
        # chat is a booster where audio exists + multimodal synergy when BOTH audio and chat spike together;
        # where there is no audio within +-60 s (chat-only / stalled audio), chat leads on its own.
        near = _dilate(has_audio, 60)
        both = near & use_audio
        syn = np.where(both, W_SYN * np.minimum(np.maximum(za - 1.5, 0.0), np.maximum(ca - 1.5, 0.0)), 0.0).astype(np.float32)
        score += np.where(both, W_CHAT, 1.0).astype(np.float32) * ca + syn
    score += W_HEAT * hz
    res["score"] = score
    return res


def _heat_per_second(heatmap, n: int) -> np.ndarray | None:
    if not heatmap:
        return None
    h = np.full(n, np.nan, np.float32)
    try:
        for b in heatmap:
            a, e = int(max(0, float(b["start_time"]))), int(math.ceil(float(b["end_time"])))
            h[a:min(n, e + 1)] = float(b["value"])
    except (KeyError, TypeError, ValueError):
        return None
    return h if np.isfinite(h).any() else None


# ==============================================================================================
# Moment shaping (peak + clip boundaries)
# ==============================================================================================
def _make_moment(i: int, R: dict, F: np.ndarray, t0: int, n_total: int, duration: float,
                 clip_len: tuple[float, float]) -> Moment:
    """i = block index of the selected second. Returns a Moment in absolute stream seconds."""
    n = len(F)
    if n <= 0:
        return Moment(peak=0.0, start=0.0, end=0.0, score=0.0, reasons={})
    raw, s10, score = R["raw"], R["s10"], R["score"]
    lo_len, hi_len = float(clip_len[0]), float(clip_len[1])

    # peak = the most intense second around the best 10 s window (audio), else the window itself
    a, b = max(0, i - SMOOTH_PRE - 1), min(n, i + SMOOTH_POST + 1)
    seg = raw[a:b] + 0.02 * R["loud_z"][a:b]
    p = a + int(np.argmax(seg)) if seg.size and float(seg.max()) > 0.05 else i
    peak = t0 + p + 0.5

    # pause finder: quietest 300 ms of each second (a gap between words); older feature dicts without it
    # fall back to the quietest 100 ms
    gap, gpos = F[:, _COL["gap_db"]], F[:, _COL["gap_pos"]]
    use_gap = np.isfinite(gap)
    min_db = np.nan_to_num(np.where(use_gap, gap, F[:, _COL["min_db"]]), nan=0.0)
    qpos = np.nan_to_num(np.where(use_gap, gpos, F[:, _COL["quiet_pos"]]), nan=0.5)

    def quiet_cost(js, pref):
        js = np.asarray([j for j in js if 0 <= j < n], int)
        if js.size == 0:
            return None
        md = min_db[js]
        # a deep pause matters more than hitting the preferred offset exactly (4 dB deeper ~ 33 s closer);
        # seconds the event model calls speech are slightly penalised (a pause between sentences is better)
        cost = ((md - np.median(md)) / 4.0 + 0.03 * np.abs(js - pref) + 2.0 * (raw[js] > 0.3)
                + 0.3 * np.nan_to_num(R["speech"][js]))
        return int(js[int(np.argmin(cost))])

    # start: a speech pause 10-25 s before the peak (prefer 15 s); in 60s+ mode reach further back for setup
    if lo_len >= 55.0:
        pre_lo, pre_hi, pre_pref = (18.0, 36.0, 26.0)
        pre_hi = min(pre_hi, max(pre_lo, hi_len - 12.0))
    elif hi_len <= SHORT_MAX:
        pre_lo, pre_hi, pre_pref = PRE_ROLL_SHORT
    else:
        pre_lo, pre_hi, pre_pref = PRE_ROLL
        pre_hi = min(pre_hi, max(pre_lo, hi_len - 8))
    pre_lo_i, pre_hi_i, pre_pref_i = int(round(pre_lo)), int(round(pre_hi)), int(round(pre_pref))
    # If the 15 s before the peak is mostly dead silence while speech follows the peak, don't start in dead air
    sp_arr = np.nan_to_num(R["speech"]) >= 0.5
    pre_slice = sp_arr[max(0, p - 18): max(0, p - 3)]
    post_slice = sp_arr[p: min(n, p + 22)]
    post_heavy = (pre_slice.size >= 8 and float(pre_slice.mean()) < 0.20
                  and post_slice.size >= 8 and float(post_slice.mean()) >= 0.45)
    if post_heavy:
        js = quiet_cost(range(p - 9, p - 4), p - 6)
        start = t0 + (js + float(qpos[js]) if js is not None else max(0, p - 6))
    else:
        js = quiet_cost(range(p - pre_hi_i, p - pre_lo_i + 1), p - pre_pref_i)
        start = t0 + (js + float(qpos[js]) if js is not None else max(0, p - pre_pref_i))

    # end: after the excitement decayed to 35 % of its height above baseline (reaction settled), at a pause
    curve = s10
    base = float(R["s10_base"][p]) if np.isfinite(R["s10_base"][p]) else 0.0
    if not np.isfinite(F[max(0, p - 5):p + 6, _COL["rms_db"]]).any():
        # no audio here (chat-led moment): the reaction is over when the chat score has decayed
        curve, base = R["chat"], 0.0
    thr = base + END_DECAY * max(float(curve[p]) - base, 0.0)
    s10 = curve
    te = None
    base_post = MIN_POST_SHORT if (lo_len < 55.0 and hi_len <= SHORT_MAX) else MIN_POST
    min_post = max(18, base_post) if post_heavy else base_post
    max_post = max(40, int(hi_len - 10)) if lo_len >= 55.0 else (max(12, int(hi_len - 6)) if hi_len <= SHORT_MAX else 40)
    for j in range(p + min_post, min(n - 2, p + max_post)):
        if s10[j] <= thr and s10[j + 1] <= thr and s10[j + 2] <= thr:
            te = j
            break
    te = (p + (22 if post_heavy else 15)) if te is None else te
    target = te + 2
    lo_abs, hi_abs = start + lo_len, start + hi_len
    cands = [j for j in range(target - 2, target + 5) if lo_abs <= t0 + j + 1 and t0 + j <= hi_abs]
    je = quiet_cost(cands, target)
    end = t0 + (je + float(qpos[je]) if je is not None else target)
    end = max(end, peak + 5.0)
    if end - start < lo_len:
        if lo_len >= 55.0:
            j_lo = max(p + 5, int(np.ceil(start + lo_len - t0)))
            j_hi = min(n - 1, int(start + hi_len - t0))
            je2 = quiet_cost(range(j_lo, j_hi + 1), min(j_hi, j_lo + 4))
            if je2 is not None:
                cand_end = t0 + je2 + float(qpos[je2])
                if cand_end - start >= lo_len:
                    end = cand_end
        if end - start < lo_len:
            end = start + lo_len
    if end - start > hi_len:
        end = start + hi_len
    # Hook-first leading & trailing dead-air trimmer: if the clip opens or closes with >= 3 s of dead silence
    # while active speech/events sit inside, tighten `start`/`end` so the Short hooks immediately and never trails off.
    st_i = max(0, int(start - t0))
    act_m = (np.nan_to_num(R["speech"]) >= 0.45) | (raw >= 0.18)
    if np.isfinite(F[st_i:min(n, p), _COL["speech"]]).any() and (end - start) > max(10.0, lo_len):
        lead_end = min(n, st_i + 4)
        if lead_end - st_i >= 3 and not act_m[st_i:lead_end].any():
            max_trim_i = min(p - 6, int(end - lo_len - t0))
            if max_trim_i > st_i + 2:
                hits = np.flatnonzero(act_m[st_i + 2:max_trim_i + 1])
                if hits.size > 0:
                    first_act = st_i + 2 + int(hits[0])
                    start = max(start, t0 + max(0.0, first_act - 0.6))
    en_i = min(n, int(end - t0))
    min_en_i = max(p + 5, int(start + lo_len - t0))
    if en_i - min_en_i >= 3 and np.isfinite(F[min_en_i:en_i, _COL["speech"]]).any():
        if not act_m[max(min_en_i, en_i - 3):en_i].any():
            active_tail = np.flatnonzero(act_m[p:en_i])
            if active_tail.size > 0:
                last_act = p + int(active_tail[-1]) + 1
                end = min(end, max(start + lo_len, peak + 5.0, t0 + last_act + 0.8))
    # keep inside the stream
    dur = float(duration)
    if end > dur:
        shift = end - dur
        end, start = dur, max(0.0, start - shift)
    start = max(0.0, start)
    if end - start < min(lo_len, dur):
        end = min(dur, start + lo_len)

    reasons = {
        "audio_z": round(float(R["z_audio"][i]), 2),
        "chat_z": round(float(R["chat"][i]), 2),
        "laugh": round(float(np.nan_to_num(F[a:b, _COL["laugh"]]).max(initial=0)), 3),
        "scream": round(float(np.nan_to_num(F[a:b, _COL["scream"]]).max(initial=0)), 3),
        "action": round(float(R["action"][a:b].max(initial=0)), 3),
        "loud_z": round(float(R["loud_z"][a:b].max(initial=0)), 2),
    }
    if float(R["heat"].max(initial=0)) != 0.0:
        reasons["heat"] = round(float(R["heat"][i]), 2)
    parts = {"laugh": reasons["laugh"], "scream": reasons["scream"], "action": reasons["action"] * W_ACTION}
    kind = max(parts, key=parts.get)
    if parts[kind] < 0.15:
        kind = "loud" if reasons["loud_z"] >= 2 else "chat" if reasons["chat_z"] > 1 else "audio"
    reasons["kind"] = kind
    sc = float(score[i])
    reasons["confidence"] = round(float(np.clip((sc - 2.0) / 5.0, 0.0, 1.0)), 2)   # 0..1 for a UI (score 4 -> 0.4)
    reasons["quality"] = "strong" if sc >= 6 else "good" if sc >= MIN_SCORE else "weak"
    reasons["speech"] = round(float(np.mean(R["speech"][a:b] >= 0.5)) if R["speech"][a:b].size else 0.0, 2)
    reasons["source"] = "+".join(s for s, v in (("audio", reasons["audio_z"] > 1), ("chat", reasons["chat_z"] > 1),
                                                ("heatmap", reasons.get("heat", 0) > 0.3)) if v) or "weak"
    return Moment(peak=round(peak, 2), start=round(start, 2), end=round(end, 2), score=round(float(score[i]), 3),
                  reasons=reasons)


# ==============================================================================================
# Offline API
# ==============================================================================================
def _audio_matrix(audio, n: int, events: bool) -> np.ndarray:
    """Accepts None | path | np.ndarray (16 kHz mono) | (samples, sr) | dict from audio_features()."""
    if audio is None:
        return np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
    if isinstance(audio, dict):
        d = audio
    elif isinstance(audio, (str, Path)):
        d = file_features(audio, events=events)          # raises FileNotFoundError / RuntimeError
    elif isinstance(audio, tuple) and len(audio) == 2:
        d = audio_features(audio[0], int(audio[1]), events=events)
    else:
        d = audio_features(audio, SR, events=events)
    mat = np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
    for k, j in _COL.items():
        v = d.get(k)
        if v is not None:
            v = np.asarray(v, np.float32)[:n]
            mat[: len(v), j] = v
    return mat


def score_timeline(*, duration: float, chat=None, audio=None, heatmap=None, events: bool = True,
                   use_audio: bool = True, use_chat: bool = True) -> dict[str, np.ndarray]:
    """Per-second score arrays (for debugging / plots). Same inputs as find_moments()."""
    n = max(0, int(math.ceil(float(duration or 0))))
    F = _audio_matrix(audio, n, events)
    return _score_inputs(F, chat, heatmap, n, use_audio, use_chat)


def _score_inputs(F, chat, heatmap, n, use_audio=True, use_chat=True):
    cw = None
    if chat:
        if isinstance(chat, (str, Path)):
            chat = load_chat(chat)
        store = _ChatStore()
        for m in chat:
            store.add(m)
        if len(store):
            cw = store.window_arrays(0, n)
    R = _score_block(0, 0, F, cw, _heat_per_second(heatmap, n), use_audio=use_audio, use_chat=use_chat)
    R["_F"] = F
    return R


_TEXT_HYPE_RE = re.compile(
    r"(?:哈哈+|笑死|靠北|天啊|救命|傻眼|不要|等一下|完了|什麼|幹嘛|what the|no way|bro|lmao|oh my god|wtf|holy|clip that|[!！?？]{1,})",
    re.I,
)


def _text_excitement(text: str) -> float:
    """Cheap excitement bonus (0..2.5) from a short transcript window: laughs, exclamations, rapid dialogue."""
    if not text or not text.strip():
        return 0.0
    hits = len(_TEXT_HYPE_RE.findall(text))
    excls = text.count("!") + text.count("！") + text.count("?") + text.count("？")
    # speech density: very sparse/silent windows get 0 bonus
    n_chars = len(re.sub(r"\s+", "", text))
    if n_chars < 12:
        return 0.0
    return float(min(2.5, 0.25 * hits + 0.15 * excls + (0.3 if n_chars >= 60 else 0.0)))


_COMMENT_TS_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)(?![\d:])")


def comment_stamps(text: str, n: int) -> list[int]:
    """Times (seconds) a comment names, like "1:02:03" or "12:34", inside a video of n seconds."""
    out = []
    for h, m, s in _COMMENT_TS_RE.findall(text or ""):
        t = (int(h) if h else 0) * 3600 + int(m) * 60 + int(s)
        if 0 < t < n:
            out.append(t)
    return out


def comment_signal(comments, n: int) -> np.ndarray:
    """Per-second support from viewers' comments that name a time ("12:34 lmao"). Each comment adds 1 + log(1 + likes),
    split over the times it names, from 5 s before to 25 s after each time. Replies count half.
    comments: [{"text", "likes", "parent"}] (yt-dlp's info["comments"] fields work too: like_count)."""
    x = np.zeros(max(0, n), np.float32)
    for c in comments or []:
        ts = comment_stamps(c.get("text"), n)
        if not ts:
            continue
        likes = c.get("likes", c.get("like_count")) or 0
        w = (1.0 + math.log1p(max(0, likes))) / len(ts) * (COM_REPLY_W if (c.get("parent") or "root") != "root" else 1.0)
        for t in ts:
            x[max(0, t - COM_PRE):min(n, t + COM_POST)] += w
    return x


def clip_signal(clips, n: int) -> np.ndarray:
    """Per-second support from viewer-made clips (Twitch): each clip adds 1 + log(1 + views) over the seconds it
    covers. A clip is a viewer saying "this bit" with their own hands, so it counts like a timestamped comment.
    clips: [{"offset": s from VOD start, "duration": s, "views": n}]."""
    x = np.zeros(max(0, n), np.float32)
    for c in clips or []:
        try:
            a, d = float(c["offset"]), float(c.get("duration") or 30.0)
        except (KeyError, TypeError, ValueError):
            continue
        lo, hi = max(0, int(a)), min(n, int(math.ceil(a + max(1.0, min(d, 90.0)))))
        if hi > lo:
            x[lo:hi] += 1.0 + math.log1p(max(0, int(c.get("views") or 0)))
    return x


def _rank01(x) -> np.ndarray:
    """Rank of every value inside the array, 0..1; equal values (long silent stretches) share one rank."""
    x = np.asarray(x, np.float64)
    if x.size == 0:
        return x
    x = np.nan_to_num(x, nan=np.nanmin(x) if np.isfinite(x).any() else 0.0)
    _, inv, counts = np.unique(x, return_inverse=True, return_counts=True)
    start = np.concatenate([[0], np.cumsum(counts)[:-1]])
    mid = (start + (counts - 1) / 2.0) / max(1, x.size - 1)    # mean position of each group of equal values
    return mid[inv]


def _blend_order(R, F, chat, n: int, comments=None, clips=None) -> tuple[np.ndarray, np.ndarray | None]:
    """The rank blend (see RANK_BLEND) and the viewer support per second - timestamped comments plus viewer-made
    clips (None without either)."""
    parts = [_rank01((R["score"] - W_HEAT * R["heat"])[:n])]
    loud = np.nan_to_num(F[:, _COL["loud_db"]].astype(np.float64), nan=-100.0)
    parts.append(_rank01(np.convolve(loud, np.ones(10) / 10, mode="same")))
    if chat and len(chat) >= CHAT_MIN_MSGS:
        parts.append(_rank01(_score_inputs(np.full_like(F, np.nan), chat, None, n)["score"][:n]))
    order = np.mean(parts, axis=0)
    support = None
    cs = comment_signal(comments, n) if comments else np.zeros(n, np.float32)
    if clips:
        cs = cs + clip_signal(clips, n)
    if cs.any():
        order = order + COM_W * _rank01(cs)
        support = cs
    return order, support


def find_moments(*, duration: float, chat=None, audio=None, heatmap=None, max_per_hour: float = 6,
                 min_gap: float = 90, clip_len: tuple[float, float] = (20, 60), min_score: float | None = None,
                 limit: int | None = None, events: bool = True, use_audio: bool = True,
                 use_chat: bool = True, transcribe_fn=None, comments=None, clips=None, taste=None,
                 verify=None) -> list[Moment]:
    """Pick the best moments of a finished stream. Returns Moments sorted by time.

    duration  : stream length in seconds.
    chat      : list of chat dicts {t, author, text, type, amount} or a .jsonl path (None = no chat).
    audio     : path to an audio/video file, a 16 kHz mono float32 array, (samples, sr), or the dict
                returned by audio_features()/file_features() (None = no audio). A missing/undecodable file
                raises FileNotFoundError/RuntimeError - unless chat or a heatmap is given, then it is logged as an
                error and the moments come from those alone.
    heatmap   : yt-dlp info["heatmap"] list [{start_time, end_time, value}] (None = not available).
    max_per_hour / min_gap : budget = round(max_per_hour * hours) moments, at most max_per_hour in any
                3600 s window, peaks at least min_gap seconds apart. The budget is a CAP: weak moments (score <
                min_score) are not used to fill it, so a calm stream gives fewer clips.
    clip_len  : (min, max) clip length in seconds.
    min_score : drop weaker moments (default MIN_SCORE = 3.2); the best MIN_KEEP (2) are kept anyway as long as
                they score >= MIN_KEEP_FLOOR. Moment.reasons["quality"] says "strong"/"good"/"weak" (weak = kept
                only by MIN_KEEP), reasons["confidence"] is 0..1.
    limit     : optional hard cap on the number of moments (best first).
    use_audio / use_chat : for experiments (audio-only / chat-only variants).
    transcribe_fn : optional callable (start_s, end_s) -> str for 2nd-stage transcript re-ranking (ASR-agnostic).
    comments  : viewers' comments [{text, likes, parent}] - ones naming a time ("12:34 lmao") point at moments
                (used with RANK_BLEND).
    clips     : viewer-made clips of a Twitch VOD [{offset, duration, views}] - like comments, they point at moments
                (used with RANK_BLEND).
    taste     : optional callable reasons -> factor (taste.Taste.factor): what this user keeps. The same number of
                moments is picked, but from a wider pool, re-ordered by it (moments viewers proved stay in).
    verify    : optional callable(list[Moment]) that looks closer at that wider pool and sets m.reasons["face"]
                (0..1, how hard the streamer's face reacts - bot.py checks a few seconds of video per candidate).
                Re-orders the same way as taste: a big reaction moves a moment up, a blank face moves it down.
    """
    n = int(math.ceil(float(duration or 0)))
    if n <= 0 and isinstance(audio, dict) and audio.get("rms_db") is not None:
        n = len(audio["rms_db"])                       # duration unknown -> length of the audio features
        duration = n
    if n <= 0:
        return []
    try:
        F = _audio_matrix(audio, n, events)
    except (OSError, RuntimeError) as e:
        if not (chat or heatmap):
            raise                                       # audio was the only input: tell the caller clearly
        log.error("Audio unusable (%s) - picking moments from chat/heatmap only", e)
        F = _audio_matrix(None, n, events)
    if limit is not None and int(limit) <= 0:
        return []
    R = _score_inputs(F, chat, heatmap, n, use_audio, use_chat)
    ms_thr = MIN_SCORE if min_score is None else min_score
    if transcribe_fn is not None:
        budget = max(1, int(round(max_per_hour * float(duration) / 3600.0)))
        if limit is not None:
            budget = min(budget, int(limit))
        cands = _select(R, F, n, float(duration), max_per_hour * 2.5, min_gap, clip_len,
                        max(MIN_KEEP_FLOOR, ms_thr - 0.8), limit=min(24, int(math.ceil(budget * 2.5))),
                        heatmap=heatmap)
        for m in cands:
            try:
                txt = transcribe_fn(m.start, m.end) or ""
                bonus = _text_excitement(txt)
                if bonus > 0:
                    m.score = round(m.score + bonus, 3)
                    m.reasons["text_bonus"] = round(bonus, 2)
            except Exception:
                pass
        cands.sort(key=lambda m: -m.score)
        kept: list[Moment] = []
        chosen_peaks: list[int] = []
        for m in cands:
            if len(kept) >= budget:
                break
            if m.score >= ms_thr and _max_in_hour(chosen_peaks, int(m.peak)) < max_per_hour:
                kept.append(m)
                chosen_peaks.append(int(m.peak))
        if not kept and cands:
            kept = [m for m in cands if m.score >= MIN_KEEP_FLOOR][:min(MIN_KEEP, budget)]
        for rank, m in enumerate(kept, 1):
            m.reasons["rank"] = rank
        return sorted(kept, key=lambda m: m.peak)
    order = support = None
    if RANK_BLEND:
        order, support = _blend_order(R, F, chat if use_chat else None, n, comments, clips)
    picks = _select(R, F, n, float(duration), max_per_hour, min_gap, clip_len, ms_thr, limit, heatmap=heatmap,
                    order=order, support=support)
    shout = _shout_share(F, n) if SHOUT_W > 0 else None
    if (taste is None and verify is None and shout is None) or not picks:
        return picks
    pool = _select(R, F, n, float(duration), max_per_hour * TASTE_POOL, min_gap, clip_len, ms_thr,
                   None if limit is None else int(math.ceil(int(limit) * TASTE_POOL)), heatmap=heatmap,
                   order=order, support=support)
    if verify is not None:
        try:
            verify(sorted(pool, key=lambda m: m.reasons.get("rank", 1e9)))
        except Exception as e:
            log.warning("closer look at the candidates failed: %s", e)

    if shout is not None:
        for m in {id(m): m for m in pool + picks}.values():
            m.reasons["shout"] = shout(m.peak)

    def factor(r):
        f = float(taste(r)) if taste is not None else 1.0
        if "shout" in r:
            f *= (0.5 + float(r["shout"])) ** SHOUT_W
        if "face" in r:
            f *= 1.0 + FACE_W * (float(r["face"]) - FACE_NEUTRAL)
        if "motion" in r:
            f *= 1.0 + MOTION_W * (float(r["motion"]) - MOTION_NEUTRAL)
        if r.get("ocr"):
            f *= 1.0 + OCR_W * float(r["ocr"])     # a VICTORY / ELIMINATED / alert on screen only ever helps
        return max(0.4, f)

    return _taste_rerank(picks, pool, factor, min_gap, max_per_hour)


def _shout_share(F: np.ndarray, n: int):
    """t -> share (0..1) of the stream's SHOUT_WIN-s windows that hold less shouting than the one around t.
    None when the audio-event model gave nothing (then shouting can't re-rank)."""
    if n < 4 * SHOUT_WIN or not np.isfinite(F[:, _COL["scream"]]).any():
        return None
    sc = np.nan_to_num(F[:, _COL["scream"]].astype(np.float32))
    h = SHOUT_WIN // 2
    base = np.sort(np.array([sc[a:a + SHOUT_WIN].max() for a in range(0, n - SHOUT_WIN + 1, 5)], np.float32))

    def share(t: float) -> float:
        a = max(0, int(t) - h)
        v = float(sc[a:a + SHOUT_WIN].max(initial=0.0))
        return round(float(np.searchsorted(base, v, side="left")) / len(base), 3)
    return share


def _taste_rerank(picks: list[Moment], pool: list[Moment], taste, min_gap, max_per_hour) -> list[Moment]:
    """Same count as `picks`, chosen from `pool` by (position in the pool's ranking) x (user's taste factor).
    Moments that viewers proved (most-replayed hills, timestamped comments, viewer clips) always stay."""
    want = len(picks)
    proven = [m for m in picks if "audience_peak" in m.reasons or "viewers" in m.reasons]
    seen = {round(m.peak) for m in proven}
    cands = [m for m in pool + picks if round(m.peak) not in seen and not seen.add(round(m.peak))]
    total = max(1, len(cands))
    by_rank = sorted(cands, key=lambda m: m.reasons.get("rank", total))
    scored = []
    for pos, m in enumerate(by_rank):
        try:
            f = float(taste(m.reasons))
        except Exception:
            f = 1.0
        m.reasons["taste"] = round(f, 2)
        scored.append(((1.0 - pos / total) * f, m))
    chosen = list(proven)
    peaks = [int(m.peak) for m in chosen]
    for _, m in sorted(scored, key=lambda x: -x[0]):
        if len(chosen) >= want:
            break
        p = int(m.peak)
        if any(abs(p - c) < min_gap for c in peaks) or _max_in_hour(peaks, p) >= max_per_hour:
            continue
        chosen.append(m)
        peaks.append(p)
    for rank, m in enumerate(chosen, 1):
        m.reasons["rank"] = rank
    return sorted(chosen, key=lambda m: m.peak)


def _max_in_hour(chosen: list[int], c: int) -> int:
    """Largest number of already chosen picks inside any 3600 s window [a, a+3600) that also contains c."""
    near = sorted(x for x in chosen if abs(x - c) < 3600)
    best = 0
    for a in [x for x in near if x <= c] + [c]:          # windows starting at a pick (or at c) that contain c
        if a > c or c - a >= 3600:
            continue
        best = max(best, sum(1 for x in near if a <= x < a + 3600))
    return best


def audience_peaks(heatmap, n: int) -> list[tuple[int, int, float]]:
    """The hills of YouTube's "most replayed" graph, biggest first, as (start_s, end_s, height 0..1 above the typical
    level). The very start and end are skipped: viewers pile up there whatever the content is."""
    try:
        h = sorted(heatmap or [], key=lambda b: float(b["start_time"]))
        if len(h) < 20:
            return []
        h = h[AUDIENCE_SKIP[0]:-AUDIENCE_SKIP[1]]
        v = np.array([float(b["value"]) for b in h], float)
        a = [int(float(b["start_time"])) for b in h]
        e = [int(math.ceil(float(b["end_time"]))) for b in h]
    except (KeyError, TypeError, ValueError):
        return []
    med, top = float(np.median(v)), float(v.max())
    if top - med < 1e-6:
        return []
    # one giant spike must not make every other hill look tiny
    scale = max(float(np.percentile(v, 95)) - med, 0.25 * (top - med))
    out = []
    for i in range(len(v)):
        if v[i] < v[max(0, i - 1):i + 2].max() or (i and v[i] == v[i - 1]):     # a plateau counts once
            continue
        rel = min(1.0, (float(v[i]) - med) / scale)
        if rel >= AUDIENCE_MIN_HEIGHT and a[i] < n:
            out.append((float(v[i]), a[i], min(n, e[i]), round(rel, 3)))
    return [x[1:] for x in sorted(out, key=lambda x: -x[0])]


def _select(R, F, n, duration, max_per_hour, min_gap, clip_len, min_score, limit, heatmap=None, order=None,
            support=None):
    """order: optional per-second ranking (RANK_BLEND) used instead of the score to decide which good moments come
    first; support: optional per-second comment support (a moment with enough of it is good even if quiet)."""
    score = R["score"].copy()
    has_any = bool(R["valid"].any() or (R["chat"] != 0).any() or (R["heat"] != 0).any())
    if not has_any:
        return []
    budget = max(1, int(round(max_per_hour * duration / 3600.0)))
    if limit is not None:
        if int(limit) <= 0:
            return []
        budget = min(budget, int(limit))
    chosen: list[int] = []
    audience: dict[int, float] = {}
    # 1) what viewers actually rewatched comes first; sound and chat only pick the exact second inside each hill
    signal = np.nan_to_num(score - W_HEAT * R["heat"] if order is None else order, nan=-1e9)
    for lo, hi, rel in audience_peaks(heatmap, n):
        if len(chosen) >= budget:
            break
        lo, hi = max(0, lo - AUDIENCE_MARGIN), min(n, hi + AUDIENCE_MARGIN)
        free = [j for j in range(lo, hi) if all(abs(j - c) >= min_gap for c in chosen)]
        if not free:
            continue
        i = max(free, key=lambda j: float(signal[j]))
        if _max_in_hour(chosen, i) >= max_per_hour:
            continue
        chosen.append(i)
        audience[i] = rel
    # 2) the rest of the budget goes to the strongest sound / chat moments
    if order is None:
        for i in np.argsort(-score, kind="stable"):
            i = int(i)
            if len(chosen) >= budget:
                break
            if score[i] < min_score and (len(chosen) >= min(MIN_KEEP, budget) or score[i] < MIN_KEEP_FLOOR):
                break
            if any(abs(i - c) < min_gap for c in chosen):
                continue
            if _max_in_hour(chosen, i) >= max_per_hour:
                continue
            chosen.append(i)
    else:
        _blend_pick(score, order, support, chosen, budget, n, min_gap, max_per_hour, min_score)
    comment_pick = {i: float(support[i]) for i in chosen if support is not None and support[i] >= COM_SUPPORT}
    moments = [_make_moment(i, R, F, 0, n, duration, clip_len) for i in chosen]
    for i, m in zip(chosen, moments):
        if i in audience:                       # an audience peak is a good moment even if it was quiet
            m.score = round(max(m.score, MIN_SCORE + 3.0 * audience[i]), 3)
            m.reasons["audience_peak"] = audience[i]
            m.reasons["source"] = "audience" + ("" if m.reasons["source"] in ("weak", "heatmap") else "+" + m.reasons["source"])
            if m.reasons.get("quality") == "weak":
                m.reasons["quality"] = "good"
        if i in comment_pick and i not in audience:  # many viewers named or clipped this moment
            m.score = round(max(m.score, MIN_SCORE + min(3.0, comment_pick[i] / COM_SUPPORT)), 3)
            m.reasons["viewers"] = round(comment_pick[i], 1)
            m.reasons["source"] = "viewers" + ("" if m.reasons["source"] == "weak" else "+" + m.reasons["source"])
            if m.reasons.get("quality") == "weak":
                m.reasons["quality"] = "good"
    for rank, m in enumerate(moments, 1):
        m.reasons["rank"] = rank
    return sorted(moments, key=lambda m: m.peak)


def _greedy(score, chosen: list[int], budget: int, min_gap, max_per_hour, ok) -> list[int]:
    """Highest-first picks (at least min_gap apart, at most max_per_hour in any hour) among seconds where ok is True."""
    out = list(chosen)
    for i in np.argsort(-np.nan_to_num(score, nan=-1e9), kind="stable"):
        if len(out) >= budget:
            break
        i = int(i)
        if not ok[i]:
            continue
        if any(abs(i - c) < min_gap for c in out) or _max_in_hour(out, i) >= max_per_hour:
            continue
        out.append(i)
    return out[len(chosen):]


def _blend_pick(score, order, support, chosen: list[int], budget: int, n: int, min_gap, max_per_hour, min_score) -> None:
    """Adds picks to `chosen`. HOW MANY comes from the score: as many as the score path finds good enough (score >=
    min_score; at least MIN_KEEP >= MIN_KEEP_FLOOR when none is), plus moments that comments point at which the score
    missed. WHICH ones comes from the blend order, among seconds that aren't dull (score >= MIN_KEEP_FLOOR within
    +-BLEND_GATE_WIN s) or that comments support. A count is far steadier than a yes/no per moment."""
    sc = np.nan_to_num(score, nan=0.0).astype(np.float32)
    by_support = support >= COM_SUPPORT if support is not None else np.zeros(n, bool)
    if BLEND_SOFT_COUNT:
        # moments near the bar count partly (score min-1 -> 0, min -> 0.5, min+1 -> 1): a moment drifting across
        # the bar changes the count by a fraction, not by one whole clip
        cand = _greedy(sc, chosen, budget, min_gap, max_per_hour, sc >= min_score - 1.0)
        k = int(round(sum(float(np.clip((sc[c] - min_score + 1.0) / 2.0, 0.0, 1.0)) for c in cand)))
        old = cand[:k]
    else:
        old = _greedy(sc, chosen, budget, min_gap, max_per_hour, sc >= min_score)
    if len(chosen) + len(old) < min(MIN_KEEP, budget):
        old += _greedy(sc, chosen + old, min(MIN_KEEP, budget), min_gap, max_per_hour, sc >= MIN_KEEP_FLOOR)
    extra = 0
    if by_support.any():
        sup = np.where(by_support, support, 0.0)
        for c in _greedy(sup, chosen, budget, min_gap, max_per_hour, by_support):
            if all(abs(c - o) >= min_gap for o in old):
                extra += 1
    want = min(budget, len(chosen) + len(old) + extra)
    # in a quiet stream, its few unmistakable moments (score >= BLEND_STRONG) always make it: ranks would treat a lone
    # 12-point laugh like any loud second. In a busy stream with many of them the blend chooses (keeping them all cost
    # ~0.03 Audience Percentile: loud is not what viewers rewatch)
    strong = _greedy(sc, chosen, want, min_gap, max_per_hour, sc >= BLEND_STRONG)
    if len(strong) <= max(1, int(BLEND_STRONG_SHARE * (want - len(chosen)))):
        chosen += strong
    near = _win_max(sc, -BLEND_GATE_WIN, BLEND_GATE_WIN)
    # a caller that lowers min_score below the floor ("any moment will do") lowers the dull-gate with it, as the score path
    picks = _greedy(order, chosen, want, min_gap, max_per_hour, (near >= min(MIN_KEEP_FLOOR, min_score)) | by_support)
    for i in picks:
        # the clip is built around the strongest second close to the blend's pick (the blend is smoothed loudness and
        # ranks, so it may sit a few seconds next to the actual laugh)
        lo, hi = max(0, i - BLEND_SNAP), min(n, i + BLEND_SNAP + 1)
        j = i if by_support[i] else lo + int(np.argmax(sc[lo:hi]))
        for cand in ((j, i) if j != i else (i,)):
            if all(abs(cand - c) >= min_gap for c in chosen) and _max_in_hour(chosen, cand) < max_per_hour:
                chosen.append(cand)
                break


# ==============================================================================================
# Live API
# ==============================================================================================
class LiveHype:
    """Incremental hype detector for a stream that is still live (bounded memory).

        lh = LiveHype()
        lh.feed_audio(t0, samples)   # 16 kHz mono float32, t0 = stream seconds of samples[0]; any chunk size
        lh.feed_chat(msg)            # {t (stream seconds), author, text, type, amount}
        for m in lh.poll(now):       # call every few seconds; now = current stream second (live edge)
            ...                      # each Moment is returned exactly once, ~min_gap + 15-30 s after its peak

    Uses exactly the same features and per-second score as find_moments() (trailing 10-min baselines);
    only the selection differs (no global ranking is possible live):
      * a peak must be the highest score within +-min_gap (so a stronger peak 46 s later wins, as offline) -
        hence the latency of about min_gap + LIVE_DECIDE_LAG/2 seconds;
      * it must reach min_score + LIVE_ESCALATE x (moments already emitted in the trailing hour), so the hourly
        budget is kept for strong moments instead of going to the first weak ones;
      * at most max_per_hour in any trailing hour, peaks >= min_gap apart."""

    def __init__(self, *, max_per_hour: float = 6, min_gap: float = 90, clip_len: tuple[float, float] = (20, 60),
                 min_score: float = LIVE_MIN_SCORE, events: bool = True, history_s: int = 2100,
                 decide_from: float | None = None, near_margin: float = 0.0):
        self.max_per_hour, self.min_gap, self.clip_len = max_per_hour, float(min_gap), clip_len
        self.min_score = float(min_score)
        self.history_s = max(int(history_s), 3 * BASE_WIN + 300)   # baselines cascade 3 deep (level->loudness->s10)
        self._fs = _FeatureStream(events)
        self._feat: dict[int, np.ndarray] = {}
        self._chat = _ChatStore()
        self._s0: int | None = None          # first second of the stream we have data for
        self._audio_end: int | None = None   # audio features exist for seconds < _audio_end
        self._decided: int | None = int(math.ceil(decide_from)) if decide_from is not None else None
        self._emitted: collections.deque[float] = collections.deque()
        self._lock = threading.Lock()
        self.last_scores: dict | None = None  # debug: last scored block
        self.near_margin = float(near_margin)  # > 0: also collect near-miss candidates (take_near)
        self._near: list[Moment] = []

    # ---- input ----
    def feed_chat(self, msg: dict) -> None:
        with self._lock:
            self._chat.add(msg)
            if self._s0 is None and self._chat.sec:
                self._s0 = min(self._chat.sec)

    def feed_audio(self, t0: float, samples) -> None:
        blocks = self._fs.feed(t0, samples)        # heavy work outside the lock is fine (single feeder)
        with self._lock:
            for sec0, rows in blocks:
                for j in range(len(rows)):
                    self._feat[sec0 + j] = rows[j]
                end = sec0 + len(rows)
                self._audio_end = end if self._audio_end is None else max(self._audio_end, end)
                if self._s0 is None or sec0 < self._s0:
                    self._s0 = sec0 if self._s0 is None else min(self._s0, sec0)

    # ---- output ----
    def poll(self, now: float) -> list[Moment]:
        with self._lock:
            if self._s0 is None:
                return []
            now_i = int(now)
            ready = self._audio_end if self._audio_end is not None else now_i
            if ready < now_i - 180:          # audio feed stalled for 3 min: keep deciding (chat-led, no audio)
                ready = now_i - 180
            # a second is decided once the audio for the local-max lookahead (min_gap) + clip end exists and the
            # chat reaction window of that lookahead (+20 s) has been delivered
            look = int(math.ceil(self.min_gap))
            horizon = min(ready - max(LIVE_DECIDE_LAG, look + 10), now_i - look - CHAT_LAG[1] - 3)
            if ready < self._s0 + BASE_WARM:
                return []
            if self._decided is None:
                self._decided = self._s0
            if horizon < self._decided + BASE_STEP:        # re-score at most every 10 s of stream (~0.4 s CPU)
                return []
            t0 = max(self._s0, self._decided - self.history_s)
            n = ready - t0
            F = np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
            for t in range(t0, ready):
                r = self._feat.get(t)
                if r is not None:
                    F[t - t0] = r
            cw = self._chat.window_arrays(t0, n) if len(self._chat) else None
            R = _score_block(t0, self._s0, F, cw, None)
            self.last_scores = {"t0": t0, **{k: R[k] for k in ("score", "z_audio", "chat")}}
            out = self._decide(R, F, t0, n, ready, horizon, look)
            self._decided = horizon
            # bounded memory: keep what the next baseline + boundary search can need
            keep_from = self._decided - self.history_s - 60
            for k in [k for k in self._feat if k < keep_from]:
                del self._feat[k]
            self._chat.prune(keep_from)
            return out

    def _decide(self, R, F, t0: int, n: int, ready: int, horizon: int, look: int) -> list[Moment]:
        """Moments among seconds [_decided, horizon). Peaks that only just miss (within near_margin of the bar, or
        held back by the hourly escalation) go to self._near - a closer look (face / picture) may still take them."""
        score = R["score"]
        if SHOUT_W_LIVE > 0:
            # live has no pool to re-rank: shouting (vs the last half hour) scales the score before the bar instead
            share = _shout_share(F, n)
            if share is not None:
                score = score * np.array([min(1.0, 0.5 + share(j)) ** SHOUT_W_LIVE if score[j] > 0 else 1.0
                                          for j in range(n)], np.float32)
        out = []
        for t in range(self._decided, horizon):
            i = t - t0
            s = float(score[i])
            if s < self.min_score - self.near_margin:
                continue
            while self._emitted and t - self._emitted[0] >= 3600:
                self._emitted.popleft()
            lo, hi = max(0, i - look), min(n, i + look + 1)
            if int(np.argmax(score[lo:hi])) + lo != i:
                continue                         # not the highest within +-min_gap (ties: first wins)
            if self._emitted and t - self._emitted[-1] < self.min_gap:
                continue
            if len(self._emitted) >= self.max_per_hour:
                continue
            if s < self.min_score + LIVE_ESCALATE * len(self._emitted):
                if self.near_margin > 0:         # hourly budget / just under the bar: a candidate, not a moment
                    m = _make_moment(i, R, F, t0, n, float(ready), self.clip_len)
                    m.reasons["near_miss"] = round(self.min_score + LIVE_ESCALATE * len(self._emitted) - s, 2)
                    self._near.append(m)
                continue
            m = _make_moment(i, R, F, t0, n, float(ready), self.clip_len)
            self._emitted.append(float(t))
            out.append(m)
        return out

    def take_near(self) -> list[Moment]:
        """Near-miss candidates found since the last call (each returned once)."""
        with self._lock:
            out, self._near = self._near, []
            return out

    def accept(self, t: float) -> bool:
        """A near-miss was taken after all: count it against the hourly budget. False if the budget is full now."""
        with self._lock:
            while self._emitted and t - self._emitted[0] >= 3600:
                self._emitted.popleft()
            if len(self._emitted) >= self.max_per_hour or any(abs(t - e) < self.min_gap for e in self._emitted):
                return False
            self._emitted.append(float(t))
            self._emitted = collections.deque(sorted(self._emitted))
            return True

    def flush(self) -> list[Moment]:
        """Flush trailing buffered audio and decide remaining moments up to the true audio end."""
        blocks = self._fs.flush()
        with self._lock:
            for sec0, rows in blocks:
                for j in range(len(rows)):
                    self._feat[sec0 + j] = rows[j]
                end = sec0 + len(rows)
                self._audio_end = end if self._audio_end is None else max(self._audio_end, end)
                if self._s0 is None or sec0 < self._s0:
                    self._s0 = sec0 if self._s0 is None else min(self._s0, sec0)
            if self._s0 is None or self._audio_end is None:
                return []
            ready = int(self._audio_end)
            if ready < self._s0 + BASE_WARM:
                return []
            if self._decided is None:
                self._decided = self._s0
            horizon = ready
            if horizon <= self._decided:
                return []
            look = int(math.ceil(self.min_gap))
            t0 = max(self._s0, self._decided - self.history_s)
            n = ready - t0
            if n <= 0:
                return []
            F = np.full((n, len(FEAT_KEYS)), np.nan, np.float32)
            for t in range(t0, ready):
                r = self._feat.get(t)
                if r is not None:
                    F[t - t0] = r
            cw = self._chat.window_arrays(t0, n) if len(self._chat) else None
            R = _score_block(t0, self._s0, F, cw, None)
            self.last_scores = {"t0": t0, **{k: R[k] for k in ("score", "z_audio", "chat")}}
            out = self._decide(R, F, t0, n, ready, horizon, look)
            self._decided = horizon
            return out

    def stats(self) -> dict:
        with self._lock:
            return {"feature_seconds": len(self._feat), "chat_seconds": len(self._chat),
                    "decided_to": self._decided, "audio_end": self._audio_end, "emitted_last_hour": len(self._emitted)}
