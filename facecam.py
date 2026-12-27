"""
facecam.py - find the streamer's camera and decide the Reels layout mode.

    analyze_layout(video_path, *, samples=16, debug_dir=None, prior=None) -> LayoutPlan

    For clips of ONE stream, pass prior=<plan of the previous clip>: the mode then follows the stream majority
    (one odd clip cannot flip it) and the best cam box found so far is reused, so all Shorts of a stream look alike.
    plan.debug["cam_intervals"] = [[start, end], ...] seconds in which the streamer's face/cam is visible.

Modes (see layout_types.LayoutPlan):
    split     a webcam overlay sits on top of the stream content -> `cam` = the whole overlay rectangle
    fullcam   the camera / VTuber avatar IS the stream -> `track` = smoothed face centre over time
    gameplay  no usable streamer face

How it works (all CPU, free models, ~5-8 s for a 60 s 1080p clip):
 1. Decode ~2 frames/s at 640x360 with one ffmpeg pipe (seek-sampling for long inputs).
 2. Faces: OpenCV YuNet (human, also catches most 3D VTuber models) on every frame and nagadomi's
    lbpcascade_animeface (anime / 2D VTuber) on a subset. Detections are clustered by position+size;
    the streamer is a cluster that is present in a large part of the clip, has a confident detector score,
    and is "alive" (pixels inside the face box change over time - posters / photos on the wall do not).
    GTA characters / thumbnails / chat emotes move around or appear briefly and never form such a cluster.
 3. Cam rectangle: per-pixel temporal statistics (temporal std, temporal median colour, per-frame edge
    persistence) give a boundary-evidence map. Candidate sides around the face are combined into rectangles
    and scored by how much of each side's full length carries evidence (frame edges count as free sides).
    When the streamer is on screen for only part of the clip (scene switch), these maps are recomputed from
    just the frames in which the face is present.
    A side that is only an edge inside the camera picture (room corner; same noise on both sides) is pushed out to
    the real border when the content beyond it is static (web page / menu) or behaves very differently (gameplay).
    A big face in a big rectangle with fewer than 3 clear borders is a full-frame camera, not an overlay.
    Cut-out / borderless cams that do not produce a clean rectangle get a head-and-shoulders box around
    the face, snapped to the nearest frame edges.
 4. Decide: validated rectangle -> split; big face not hugging a corner -> fullcam; corner face -> split with
    a face-anchored box; otherwise gameplay.
 5. Fullcam: per-frame face track (nearest-neighbour association, outlier rejection, hold-last-position for
    missing frames, median + Gaussian smoothing, dead-zone so a still streamer gives a still crop).
 6. content_focus_x: activity-weighted centre of the area not covered by the cam (split) or of the action
    (gameplay), blended with the geometric centre.

CLI:  python facecam.py <video> [--debug DIR] [--samples N]
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

try:  # OpenCV is required for face detection; without it we degrade to "gameplay".
    import cv2  # type: ignore
except Exception:  # pragma: no cover - reported in the plan's debug dict
    cv2 = None

from layout_types import Box, LayoutPlan

log = logging.getLogger("facecam")

import paths  # noqa: E402

ROOT = paths.DATA_DIR
MODELS_DIR = paths.MODELS_DIR

# name -> (file name, download URLs (first that works wins), minimum plausible size in bytes)
_MODEL_SPECS = {
    "yunet": (
        "face_detection_yunet_2023mar.onnx",
        [
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
            "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
        ],
        100_000,
    ),
    "anime": (
        "lbpcascade_animeface.xml",
        ["https://raw.githubusercontent.com/nagadomi/lbpcascade_animeface/master/lbpcascade_animeface.xml"],
        100_000,
    ),
    # FER+ facial expression model (ONNX model zoo, MIT): 64x64 grey face -> 8 emotion scores
    "ferplus": (
        "emotion-ferplus-8.onnx",
        [
            "https://github.com/onnx/models/raw/main/validated/vision/body_analysis/emotion_ferplus/model/emotion-ferplus-8.onnx",
            "https://media.githubusercontent.com/media/onnx/models/main/validated/vision/body_analysis/emotion_ferplus/model/emotion-ferplus-8.onnx",
        ],
        30_000_000,
    ),
    # on-screen text (screentext.py): PP-OCRv3 text detector + CRNN English recognizer (OpenCV Zoo, Apache-2.0)
    "textdet": (
        "text_detection_en_ppocrv3_2023may.onnx",
        [
            "https://github.com/opencv/opencv_zoo/raw/main/models/text_detection_ppocr/text_detection_en_ppocrv3_2023may.onnx",
            "https://huggingface.co/opencv/text_detection_ppocr/resolve/main/text_detection_en_ppocrv3_2023may.onnx",
        ],
        2_000_000,
    ),
    "textrec": (
        "text_recognition_CRNN_EN_2021sep.onnx",
        [
            "https://github.com/opencv/opencv_zoo/raw/main/models/text_recognition_crnn/text_recognition_CRNN_EN_2021sep.onnx",
            "https://huggingface.co/opencv/text_recognition_crnn/resolve/main/text_recognition_CRNN_EN_2021sep.onnx",
        ],
        30_000_000,
    ),
}
_model_lock = threading.RLock()

# Analysis resolution: the short side of the decoded frames.
ANALYSIS_SHORT = 360


# ----------------------------------------------------------------------------------------------------------
# tools / models
# ----------------------------------------------------------------------------------------------------------

def _ffmpeg_exe() -> str:
    return paths.find_tool("ffmpeg", required=True)


def _ffprobe_exe() -> str | None:
    return paths.find_tool("ffprobe")


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flashes on Windows (tray app)


def _run(cmd: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)


def ensure_models(names=("yunet", "anime")) -> dict[str, Path | None]:
    """Make sure the face models exist in models/ (download on first use). Returns name -> path (None = unavailable)."""
    out: dict[str, Path | None] = {}
    with _model_lock:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        for name in names:
            fname, urls, min_size = _MODEL_SPECS[name]
            dst = MODELS_DIR / fname
            if dst.exists() and dst.stat().st_size >= min_size:
                out[name] = dst
                continue
            err = None
            for url in urls:
                fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=str(MODELS_DIR))
                os.close(fd)
                tmp = Path(tmp_name)
                try:
                    log.info("downloading %s from %s", fname, url)
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Flickcut facecam)"})
                    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                        shutil.copyfileobj(r, f)
                    if tmp.stat().st_size < min_size:
                        raise RuntimeError(f"download too small ({tmp.stat().st_size} bytes)")
                    os.replace(tmp, dst)
                    err = None
                    break
                except Exception as e:  # try next mirror
                    err = e
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
            if err is not None or not dst.exists():
                log.error("could not download face model %s (%s). Are you offline? Put the file in %s manually.",
                          fname, err, MODELS_DIR)
                out[name] = None
            else:
                out[name] = dst
    return out


# ----------------------------------------------------------------------------------------------------------
# probing / decoding
# ----------------------------------------------------------------------------------------------------------

def _probe(path: Path) -> tuple[int, int, float]:
    """(width, height, duration) as the decoder will output them (rotation applied)."""
    W = H = 0
    dur = 0.0
    rot = 0
    fp = _ffprobe_exe()
    if fp:
        p = _run([fp, "-v", "error", "-select_streams", "v:0", "-show_entries",
                  "stream=width,height,duration,nb_frames,r_frame_rate:stream_tags=rotate:stream_side_data=rotation"
                  ":format=duration", "-of", "json", str(path)], timeout=60)
        try:
            info = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
            st = (info.get("streams") or [{}])[0]
            W, H = int(st.get("width") or 0), int(st.get("height") or 0)
            for v in ((info.get("format") or {}).get("duration"), st.get("duration")):
                try:
                    if v not in (None, "N/A") and float(v) > 0:
                        dur = float(v)
                        break
                except ValueError:
                    pass
            r = (st.get("tags") or {}).get("rotate")
            for sd in st.get("side_data_list") or []:
                if "rotation" in sd:
                    r = sd["rotation"]
            rot = int(float(r)) if r not in (None, "") else 0
        except Exception:
            pass
    if not W or not H:
        # fall back to parsing `ffmpeg -i`
        p = _run([_ffmpeg_exe(), "-hide_banner", "-i", str(path)], timeout=60)
        txt = p.stderr.decode("utf-8", "replace")
        import re
        m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", txt)
        if m:
            W, H = int(m.group(1)), int(m.group(2))
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt)
        if m:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        m = re.search(r"rotate\s*:\s*(-?\d+)", txt) or re.search(r"rotation of (-?[\d.]+)", txt)
        if m:
            rot = int(float(m.group(1)))
    if not W or not H:
        raise RuntimeError(f"cannot read video stream of {path}")
    if abs(rot) % 180 == 90:
        W, H = H, W
    return W, H, dur


def _analysis_size(W: int, H: int) -> tuple[int, int]:
    s = min(1.0, ANALYSIS_SHORT / min(W, H))
    aw = max(2, int(round(W * s / 2)) * 2)
    ah = max(2, int(round(H * s / 2)) * 2)
    return aw, ah


def _decode_frames(path: Path, W: int, H: int, duration: float, n_target: int):
    """Returns (frames uint8 [n, ah, aw, 3] BGR, times float [n], method)."""
    aw, ah = _analysis_size(W, H)
    fsz = aw * ah * 3
    ff = _ffmpeg_exe()
    scale = f"scale={aw}:{ah}:flags=area"
    if duration <= 0 or duration <= 150:
        # one sequential pass: cheap for clips (decode ~25x realtime on a desktop CPU)
        fps = n_target / duration if duration > 0 else 2.0
        cmd = [ff, "-v", "error", "-nostdin", "-skip_loop_filter", "all", "-i", str(path), "-map", "0:v:0",
               "-vf", f"fps={fps:.6f},{scale}", "-frames:v", str(int(n_target * 1.2) + 2),
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        p = _run(cmd, timeout=max(120.0, duration * 4))
        n = len(p.stdout) // fsz
        if n >= 2:
            frames = np.frombuffer(p.stdout, np.uint8, count=n * fsz).reshape(n, ah, aw, 3)
            times = (np.arange(n) + 0.5) / fps if duration > 0 else np.arange(n) / fps
            if duration > 0:
                times = np.minimum(times, duration)
            return frames, times.astype(np.float64), "sequential"
        log.warning("sequential decode gave %d frames (%s); trying seek sampling", n,
                    p.stderr.decode("utf-8", "replace")[-300:])
        if duration <= 0:
            duration = 60.0
    # seek sampling (long inputs, or sequential pass failed)
    times = np.linspace(0.02 * duration, 0.98 * duration, n_target)

    def grab(t):
        cmd = [ff, "-v", "error", "-nostdin", "-skip_loop_filter", "all", "-ss", f"{t:.3f}", "-i", str(path),
               "-map", "0:v:0", "-frames:v", "1", "-vf", scale, "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        try:
            p = _run(cmd, timeout=60)
            if len(p.stdout) >= fsz:
                return np.frombuffer(p.stdout, np.uint8, count=fsz).reshape(ah, aw, 3)
        except Exception:
            pass
        return None

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as ex:
        got = list(ex.map(grab, times))
    keep = [i for i, f in enumerate(got) if f is not None]
    if not keep:
        raise RuntimeError(f"could not decode any frame of {path}")
    return np.stack([got[i] for i in keep]), times[keep], "seek"


# ----------------------------------------------------------------------------------------------------------
# face detection + clustering
# ----------------------------------------------------------------------------------------------------------

def _enhance_low_light(frames: np.ndarray) -> np.ndarray:
    """Fast LAB CLAHE luminance boost for dark/RGB/backlit gaming rooms where standard face detection misses."""
    clahe = cv2.createCLAHE(clipLimit=2.6, tileGridSize=(6, 6))
    out = np.empty_like(frames)
    for i in range(len(frames)):
        lab = cv2.cvtColor(frames[i], cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        l_eq = clahe.apply(l_ch)
        out[i] = cv2.cvtColor(cv2.merge((l_eq, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
    return out


_DETECTOR_TLS = threading.local()


def _get_yunet(model_path: Path, aw: int, ah: int, score_thresh: float):
    cache: dict = getattr(_DETECTOR_TLS, "yunet", None) or {}
    _DETECTOR_TLS.yunet = cache
    key = str(model_path)
    det = cache.get(key)
    if det is None:
        det = cv2.FaceDetectorYN.create(key, "", (aw, ah), score_thresh, 0.3, 50)
        cache[key] = det
    else:
        det.setInputSize((aw, ah))
        det.setScoreThreshold(score_thresh)
    return det


def _get_anime_cascade(model_path: Path):
    cache: dict = getattr(_DETECTOR_TLS, "anime", None) or {}
    _DETECTOR_TLS.anime = cache
    key = str(model_path)
    casc = cache.get(key)
    if casc is None:
        casc = cv2.CascadeClassifier(key)
        cache[key] = casc
    return casc


def _detect_human_yunet(frames: np.ndarray, model_path: Path, score_thresh: float = 0.6) -> list:
    n, ah, aw, _ = frames.shape
    det = _get_yunet(model_path, aw, ah, score_thresh)
    human = []
    for i in range(n):
        _, faces = det.detect(frames[i])
        if faces is None:
            continue
        for d in faces:
            x, y, w, h = (float(v) for v in d[:4])
            if w < 8 or h < 8:
                continue
            human.append((i, x, y, w, h, float(d[14])))
    return human


def _detect_faces(frames: np.ndarray, models: dict, gray: np.ndarray):
    """Returns dict kind -> structured arrays of detections, plus the list of frame indices the anime detector ran on."""
    n, ah, aw, _ = frames.shape
    human = _detect_human_yunet(frames, models["yunet"], 0.6) if models.get("yunet") is not None else []
    anime = []
    anime_frames: list[int] = []
    if models.get("anime") is not None and hasattr(cv2, "CascadeClassifier"):    # gone in OpenCV 5
        casc = _get_anime_cascade(models["anime"])
        if not casc.empty():
            step = max(1, int(math.ceil(n / 24)))
            anime_frames = list(range(step // 2, n, step))
            anime = _run_anime(casc, gray, anime_frames)
    return {"human": human, "anime": anime}, anime_frames


def _run_anime(casc, gray: np.ndarray, idxs) -> list:
    out = []
    ah = gray.shape[1]
    ms = max(20, int(0.05 * ah))
    for i in idxs:
        g = cv2.equalizeHist(gray[i])
        try:
            rects, _, weights = casc.detectMultiScale3(g, scaleFactor=1.1, minNeighbors=4, minSize=(ms, ms),
                                                       outputRejectLevels=True)
        except Exception:
            continue
        for k, r in enumerate(rects):
            wgt = float(weights[k]) if len(weights) > k else 1.0
            if wgt < 0.5:
                continue
            x, y, w, h = (float(v) for v in r)
            # map cascade weight (~0.5..5) to a 0..1 "score"
            out.append((int(i), x, y, w, h, float(min(1.0, 0.45 + 0.12 * wgt))))
    return out


def _cluster(dets: list, n_frames_ref: int, kind: str) -> list[dict]:
    """Greedy mode-seeking clustering of detections by centre distance + size. Returns clusters sorted by support."""
    if not dets:
        return []
    # keep at most 12 detections per frame (the most confident) to bound the cost
    by_f: dict[int, list] = {}
    for d in dets:
        by_f.setdefault(d[0], []).append(d)
    dets = [d for v in by_f.values() for d in sorted(v, key=lambda d: -d[5])[:12]]
    A = np.array(dets, dtype=np.float64)
    fi = A[:, 0].astype(int)
    cx = A[:, 1] + A[:, 3] / 2
    cy = A[:, 2] + A[:, 4] / 2
    w = A[:, 3]
    alive = np.ones(len(A), bool)
    frames_u = np.unique(fi)
    onehot = (fi[None, :] == frames_u[:, None]).astype(np.float32)  # [F, N]
    dist = np.hypot(cx[:, None] - cx[None, :], cy[:, None] - cy[None, :])
    ratio = w[:, None] / w[None, :]
    near = (dist < 0.8 * w[:, None]) & (ratio > 0.6) & (ratio < 1 / 0.6)
    clusters = []
    while alive.any():
        nb = near & alive[None, :] & alive[:, None]
        sup = ((nb.astype(np.float32) @ onehot.T) > 0).sum(1)  # distinct frames per seed
        sup[~alive] = -1
        seed = int(np.argmax(sup))
        members = np.nonzero(nb[seed])[0]
        if len(members) == 0:
            members = np.array([seed])
        alive[members] = False
        m = A[members]
        box = np.median(m[:, 1:5], axis=0)
        frames_set = sorted(set(int(v) for v in m[:, 0]))
        clusters.append({
            "kind": kind,
            "dets": m,                       # rows: frame, x, y, w, h, score
            "frames": frames_set,
            "support": len(frames_set) / max(1, n_frames_ref),
            "box": box,                      # median x, y, w, h (analysis px)
            "score": float(np.mean(m[:, 5])),
            "pos_std": float(np.hypot(np.std(m[:, 1] + m[:, 3] / 2), np.std(m[:, 2] + m[:, 4] / 2)) / max(1.0, box[2])),
        })
    clusters.sort(key=lambda c: -c["support"])
    return clusters


def _liveness(gray: np.ndarray, c: dict) -> float:
    """Mean temporal std of the pixels inside the median face box over the frames where it was seen.
    Real faces talk/blink/move (>~5); posters, photos, stickers are static (~1-2)."""
    x, y, w, h = c["box"]
    ah, aw = gray.shape[1:]
    x0, y0 = int(max(0, x)), int(max(0, y))
    x1, y1 = int(min(aw, x + w)), int(min(ah, y + h))
    fr = c["frames"]
    if len(fr) < 3 or x1 - x0 < 3 or y1 - y0 < 3:
        return 0.0
    if len(fr) > 40:
        fr = [fr[int(i)] for i in np.linspace(0, len(fr) - 1, 40)]
    crop = gray[fr, y0:y1, x0:x1].astype(np.float32)
    return float(crop.std(0).mean())


def _anime_texture(frames: np.ndarray, c: dict) -> float:
    """Fraction of perfectly smooth pixels inside the inner face (cel-shaded / rendered avatars ~0.3,
    camera faces < 0.06 even after YouTube compression)."""
    vals = []
    rows = c["dets"]
    if len(rows) > 15:
        rows = rows[np.linspace(0, len(rows) - 1, 15).astype(int)]
    ah, aw = frames.shape[1:3]
    for r in rows:
        i, x, y, w, h = int(r[0]), r[1], r[2], r[3], r[4]
        x0, y0 = int(max(0, x + w / 6)), int(max(0, y + h / 5))
        x1, y1 = int(min(aw, x + w - w / 6)), int(min(ah, y + h - h / 8))
        if x1 - x0 < 6 or y1 - y0 < 6:
            continue
        g = cv2.cvtColor(frames[i, y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
        # normalise the scale: a camera face that was upscaled (vertical re-uploads, 720p streams, big faces)
        # is smooth at its native size too; at ~40 px wide only cel-shading stays perfectly flat
        if g.shape[1] > 40:
            g = cv2.resize(g, (40, max(6, int(round(g.shape[0] * 40 / g.shape[1])))), interpolation=cv2.INTER_AREA)
        g = g.astype(np.float32)
        mu = cv2.blur(g, (3, 3))
        mu2 = cv2.blur(g * g, (3, 3))
        ls = np.sqrt(np.maximum(mu2 - mu * mu, 0))
        vals.append(float((ls < 1.0).mean()))
    return float(np.median(vals)) if vals else 0.0


def _box_iou(a, b) -> float:
    ax0, ay0, aw_, ah_ = a
    bx0, by0, bw_, bh_ = b
    ix = max(0.0, min(ax0 + aw_, bx0 + bw_) - max(ax0, bx0))
    iy = max(0.0, min(ay0 + ah_, by0 + bh_) - max(ay0, by0))
    inter = ix * iy
    return inter / max(1e-6, aw_ * ah_ + bw_ * bh_ - inter)


def _pick_subject(clusters_h, clusters_a, gray, frames):
    """Choose the streamer's face cluster. Returns (subject or None, list of candidate summaries)."""
    cands = []
    for c in clusters_h[:12] + clusters_a[:8]:
        if c["support"] < 0.12:
            continue
        c["live"] = _liveness(gray, c)
        size_rel = c["box"][3] / gray.shape[1]
        if c["kind"] == "human":
            ok = c["support"] >= 0.3 and c["score"] >= 0.68 and c["live"] >= 3.0 and size_rel >= 0.035
        else:
            ok = c["support"] >= 0.4 and c["live"] >= 3.0 and size_rel >= 0.06
        # quality: presence x confidence x (mild) size preference x liveness
        q = c["support"] * c["score"] * min(1.0, 0.6 + 4 * size_rel) * min(1.0, c["live"] / 8.0)
        c["q"] = q
        c["ok"] = ok
        cands.append(c)
    valid = [c for c in cands if c["ok"]]
    if not valid:
        return None, cands
    best = max(valid, key=lambda c: c["q"])
    # the other detector covering the same face (YuNet box is tighter -> better geometry / smoother track)
    other = [c for c in cands if c is not best and c["kind"] != best["kind"] and c["support"] >= 0.3
             and _box_iou(c["box"], best["box"]) > 0.15]
    best["twin"] = max(other, key=lambda c: c["support"]) if other else None
    return best, cands


def _geometry_cluster(subject: dict) -> dict:
    """Cluster whose boxes describe the face geometry: the YuNet one when both detectors see the face."""
    tw = subject.get("twin")
    if subject["kind"] == "anime" and tw is not None and tw["kind"] == "human" and tw["support"] >= 0.5:
        return tw
    return subject


# ----------------------------------------------------------------------------------------------------------
# temporal statistics + cam rectangle search
# ----------------------------------------------------------------------------------------------------------

def _strip_means(A: np.ndarray, k: int, axis: int):
    """For every boundary position p (0..L) along `axis`, mean of A over the k cells before and after p.
    Returns (before, after) with shape of A but length L+1 along axis (edges use what exists)."""
    if axis == 0:
        b, a = _strip_means(np.swapaxes(A, 0, 1), k, 1)
        return np.swapaxes(b, 0, 1), np.swapaxes(a, 0, 1)
    L = A.shape[1]
    cs = np.concatenate([np.zeros((A.shape[0], 1) + A.shape[2:], np.float64), np.cumsum(A, axis=1, dtype=np.float64)], axis=1)
    p = np.arange(L + 1)
    lo = np.clip(p - k, 0, L)
    hi = np.clip(p + k, 0, L)
    nb = np.maximum(p - lo, 1)
    na = np.maximum(hi - p, 1)
    shp = (1, L + 1) + (1,) * (A.ndim - 2)
    before = (cs[:, p] - cs[:, lo]) / nb.reshape(shp)
    after = (cs[:, hi] - cs[:, p]) / na.reshape(shp)
    return before, after


def _temporal_maps(frames: np.ndarray, gray: np.ndarray) -> dict:
    n, ah, aw = gray.shape
    idx = np.arange(n) if n <= 60 else np.linspace(0, n - 1, 60).astype(int)
    G = np.stack([cv2.GaussianBlur(gray[i], (3, 3), 0) for i in idx]).astype(np.float32)
    S = G.std(0)                                   # temporal std (activity incl. camera noise / person motion)
    act = np.abs(np.diff(G, axis=0)).mean(0) if len(G) > 1 else np.zeros_like(S)
    tau = 12.0
    Pv = np.zeros((ah, aw + 1), np.float32)        # boundary x between column x-1 and x
    Ph = np.zeros((ah + 1, aw), np.float32)
    Pv[:, 1:aw] = (np.abs(G[:, :, 1:] - G[:, :, :-1]) > tau).mean(0)
    Ph[1:ah, :] = (np.abs(G[:, 1:, :] - G[:, :-1, :]) > tau).mean(0)
    midx = idx if len(idx) <= 15 else idx[np.linspace(0, len(idx) - 1, 15).astype(int)]
    M = np.median(frames[midx], axis=0).astype(np.float32)
    k = 3
    Mb, Ma = _strip_means(M, k, 1)
    dMv = np.abs(Mb - Ma).mean(-1)
    Mb, Ma = _strip_means(M, k, 0)
    dMh = np.abs(Mb - Ma).mean(-1)
    Sb, Sa = _strip_means(S, k, 1)
    relSv = np.abs(Sb - Sa) / (np.maximum(Sb, Sa) + 3.0)
    Sb, Sa = _strip_means(S, k, 0)
    relSh = np.abs(Sb - Sa) / (np.maximum(Sb, Sa) + 3.0)
    Sb, Sa = _strip_means(S, 12, 1)
    bSv = np.abs(np.log((Sb + 2.0) / (Sa + 2.0)))
    Sb, Sa = _strip_means(S, 12, 0)
    bSh = np.abs(np.log((Sb + 2.0) / (Sa + 2.0)))
    Ev = ((Pv >= 0.5) & (dMv >= 10)) | (relSv >= 0.4)
    Eh = ((Ph >= 0.5) & (dMh >= 10)) | (relSh >= 0.4)
    Ev[:, 0] = Ev[:, aw] = False
    Eh[0, :] = Eh[ah, :] = False
    # +-1 px tolerance perpendicular to the line
    Ev2 = Ev.copy()
    Ev2[:, 1:] |= Ev[:, :-1]
    Ev2[:, :-1] |= Ev[:, 1:]
    Eh2 = Eh.copy()
    Eh2[1:] |= Eh[:-1]
    Eh2[:-1] |= Eh[1:]
    # cumulative sums along the line direction for O(1) segment evidence
    CEv = np.concatenate([np.zeros((1, aw + 1)), np.cumsum(Ev2, axis=0)], axis=0)       # (ah+1, aw+1)
    CEh = np.concatenate([np.zeros((ah + 1, 1)), np.cumsum(Eh2, axis=1)], axis=1)       # (ah+1, aw+1)
    CBv = np.concatenate([np.zeros((1, aw + 1)), np.cumsum(np.minimum(bSv, 2.0), axis=0)], axis=0)
    CBh = np.concatenate([np.zeros((ah + 1, 1)), np.cumsum(np.minimum(bSh, 2.0), axis=1)], axis=1)
    return {"S": S, "act": act, "M": M, "Ev": Ev2, "Eh": Eh2, "CEv": CEv, "CEh": CEh, "CBv": CBv, "CBh": CBh,
            "aw": aw, "ah": ah}


def _seg_v(C, x, y0, y1):
    y0, y1 = int(y0), int(y1)
    return float((C[y1, x] - C[y0, x]) / max(1, y1 - y0))


def _seg_h(C, y, x0, x1):
    x0, x1 = int(x0), int(x1)
    return float((C[y, x1] - C[y, x0]) / max(1, x1 - x0))


def _peaks(profile: np.ndarray, positions: np.ndarray, k: int = 6, min_val: float = 0.3) -> list[int]:
    """Local maxima (+-2) of a side-evidence profile, best first."""
    out = []
    if len(profile) == 0:
        return out
    order = np.argsort(-profile, kind="stable")
    taken = np.zeros(len(profile), bool)
    for i in order:
        if profile[i] < min_val or len(out) >= k:
            break
        if taken[max(0, i - 2): i + 3].any():
            continue
        taken[i] = True
        out.append(int(positions[i]))
    return out


def _find_cam_rect(maps: dict, fb) -> tuple[tuple[int, int, int, int] | None, dict]:
    """Search the overlay rectangle (L, T, R, B as boundary positions in analysis px) around face box fb."""
    aw, ah = maps["aw"], maps["ah"]
    CEv, CEh, CBv, CBh = maps["CEv"], maps["CEh"], maps["CBv"], maps["CBh"]
    fx, fy, fw, fh = (float(v) for v in fb)
    fcx, fcy = fx + fw / 2, fy + fh / 2
    # core segments the true border must cover (around the face)
    r0, r1 = int(max(0, fy - 0.2 * fh)), int(min(ah, fy + 1.6 * fh))
    c0, c1 = int(max(0, fx - 0.6 * fw)), int(min(aw, fx + 1.6 * fw))
    xs_l = np.arange(max(1, int(fcx - 7 * fw)), int(max(1, fx + 0.1 * fw)) + 1)
    xs_r = np.arange(int(fx + 0.9 * fw), min(aw - 1, int(fcx + 7 * fw)) + 1)
    ys_t = np.arange(max(1, int(fcy - 5 * fh)), int(max(1, fy + 0.15 * fh)) + 1)
    ys_b = np.arange(int(fy + 1.1 * fh), min(ah - 1, int(fcy + 7 * fh)) + 1)
    xs_l = xs_l[(xs_l >= 1) & (xs_l <= aw - 1)]
    xs_r = xs_r[(xs_r >= 1) & (xs_r <= aw - 1)]
    ys_t = ys_t[(ys_t >= 1) & (ys_t <= ah - 1)]
    ys_b = ys_b[(ys_b >= 1) & (ys_b <= ah - 1)]
    prof = lambda C, xs: np.array([_seg_v(C, x, r0, r1) for x in xs])
    profh = lambda C, ys: np.array([_seg_h(C, y, c0, c1) for y in ys])
    cand_l = _peaks(prof(CEv, xs_l), xs_l, k=8) + ([0] if fx <= 3.2 * fw else [])
    cand_r = _peaks(prof(CEv, xs_r), xs_r, k=8) + ([aw] if aw - (fx + fw) <= 3.2 * fw else [])
    cand_t = _peaks(profh(CEh, ys_t), ys_t) + ([0] if fy <= 1.8 * fh else [])
    cand_b = _peaks(profh(CEh, ys_b), ys_b) + ([ah] if ah - (fy + fh) <= 2.4 * fh else [])
    best = None
    best_info: dict = {}
    for L in cand_l:
        for R in cand_r:
            w = R - L
            if not (2.6 * fw <= w <= 10 * fw) or L > fx + 0.1 * fw or R < fx + 0.9 * fw:
                continue
            for T in cand_t:
                for B in cand_b:
                    h = B - T
                    if not (1.3 * fh <= h <= 8 * fh) or not (0.6 <= w / h <= 3.2):
                        continue
                    if T > fy + 0.15 * fh or B < fy + 1.1 * fh:
                        continue
                    sc = _score_rect(maps, L, T, R, B)
                    if sc is None:
                        continue
                    score, sides = sc
                    if best is None or score > best[0]:
                        best = (score, (L, T, R, B))
                        best_info = {"score": round(float(score), 3), "rect": (L, T, R, B),
                                     "sides": {s[0]: [round(s[1], 2), round(s[2], 2)] for s in sides}}
    info = {"cand": {"L": cand_l, "R": cand_r, "T": cand_t, "B": cand_b}, "best": best_info, "strong": False}
    if best is None:
        return None, info
    score, rect = best
    evs = [v[0] for v in best_info["sides"].values()]
    edge_dist = min(rect[0] / aw, (aw - rect[2]) / aw, rect[1] / ah, (ah - rect[3]) / ah)
    min_sc = 0.62 if edge_dist <= 0.12 else 0.85
    min_ev = 0.45 if edge_dist <= 0.12 else 0.72
    info["strong"] = bool(score >= min_sc and min(evs) >= min_ev)
    info["min_side"] = round(float(min(evs)), 3)
    info["frame_sides"] = 4 - len(evs)
    # an inner edge of the streamer's room (wall corner, curtain, door frame) can beat the real overlay border when
    # the content outside the cam is static; push such a side outwards to the real border (see _expand_rect)
    exp_rect, moved = _expand_rect(maps, rect, info["cand"], fb)
    if moved:
        info["expanded"] = {"from": rect, "sides": moved}
        rect = exp_rect
        sc = _score_rect(maps, *rect)
        if sc is not None:
            info["best"] = {"score": round(float(sc[0]), 3), "rect": rect,
                            "sides": {s[0]: [round(s[1], 2), round(s[2], 2)] for s in sc[1]}}
            evs = [v[0] for v in info["best"]["sides"].values()]
            edge_dist = min(rect[0] / aw, (aw - rect[2]) / aw, rect[1] / ah, (ah - rect[3]) / ah)
            if edge_dist > 0.12:
                info["strong"] = bool(sc[0] >= 0.85 and min(evs) >= 0.72)
            info["min_side"] = round(float(min(evs)), 3)
            info["frame_sides"] = 4 - len(evs)
    ext_rect, ext = _extend_along_borders(maps, rect, fb)
    if ext:
        info["extended"] = {"from": rect, "sides": ext}
        rect = ext_rect
    return rect, info


def _score_rect(maps: dict, L: int, T: int, R: int, B: int):
    """Boundary evidence of a candidate rectangle. Returns (score, [(side, evidence, std-contrast)]) or None."""
    aw, ah = maps["aw"], maps["ah"]
    CEv, CEh, CBv, CBh = maps["CEv"], maps["CEh"], maps["CBv"], maps["CBh"]
    sides = []
    if L > 0:
        sides.append(("L", _seg_v(CEv, L, T, B), _seg_v(CBv, L, T, B)))
    if R < aw:
        sides.append(("R", _seg_v(CEv, R, T, B), _seg_v(CBv, R, T, B)))
    if T > 0:
        sides.append(("T", _seg_h(CEh, T, L, R), _seg_h(CBh, T, L, R)))
    if B < ah:
        sides.append(("B", _seg_h(CEh, B, L, R), _seg_h(CBh, B, L, R)))
    if not sides:
        return None
    ev = np.array([s[1] for s in sides])
    bs = np.array([s[2] for s in sides])
    w, h = R - L, B - T
    score = 0.5 * ev.mean() + 0.5 * ev.min() + 0.08 * min(1.0, bs.mean()) \
        + 0.04 * min(1.0, (w * h) / (0.2 * aw * ah))
    return float(score), sides


def _static_frac(S: np.ndarray, y0, y1, x0, x1) -> float | None:
    """Fraction of pixels whose temporal std is ~0 (rendered, perfectly static UI/web content). Camera pixels
    always carry sensor noise / compression flicker, so a camera region has a fraction near 0."""
    y0, y1, x0, x1 = (int(round(v)) for v in (y0, y1, x0, x1))
    y0, x0 = max(0, y0), max(0, x0)
    y1, x1 = min(S.shape[0], y1), min(S.shape[1], x1)
    if y1 - y0 < 3 or x1 - x0 < 2:
        return None
    return float((S[y0:y1, x0:x1] < 0.15).mean())


def _expand_rect(maps: dict, rect, cand: dict, fb):
    """Move a side of the found rectangle outwards to a farther border when
      - the current side is an edge INSIDE the camera picture (both sides have the same noise level: low
        temporal-std contrast), e.g. a wall corner / curtain in the streamer's room,
      - the strip between it and the farther line is camera picture (sensor noise, ~no perfectly static pixels),
      - the area beyond the farther line is static rendered content (web page, menu, overlay graphics).
    Fixes 'cam box cut at a vertical room edge' when the cam sits over static content."""
    S = maps["S"]
    aw, ah = maps["aw"], maps["ah"]
    L, T, R, B = rect
    fx, fy, fw, fh = (float(v) for v in fb)
    moved = []

    def line(side, pos):
        if side in "LR":
            return _seg_v(maps["CEv"], pos, T, B), _seg_v(maps["CBv"], pos, T, B)
        return _seg_h(maps["CEh"], pos, L, R), _seg_h(maps["CBh"], pos, L, R)

    def zfrac(side, a, b):  # static fraction of the band between positions a < b along the side's normal
        return _static_frac(S, T, B, a, b) if side in "LR" else _static_frac(S, a, b, L, R)

    for _ in range(2):
        changed = False
        for side in ("L", "R", "T", "B"):
            cur = {"L": L, "R": R, "T": T, "B": B}[side]
            lim = aw if side in "LR" else ah
            if cur <= 0 or cur >= lim:
                continue  # frame edge
            ev0, bs0 = line(side, cur)
            if bs0 >= 0.35:
                continue  # the current side already separates differently-behaving regions: a real border
            step = -1 if side in "LT" else 1
            # how far the side may move (keep the size / aspect limits of _find_cam_rect)
            if side in "LR":
                span = max(0.0, min(10 * fw, 3.2 * (B - T)) - (R - L))
            else:
                span = max(0.0, 8 * fh - (B - T))
            positions = [cur + step * k for k in range(5, int(span) + 1) if 0 < cur + step * k < lim]
            if not positions:
                continue
            prof = np.array([line(side, q) for q in positions])
            # local maxima of the line evidence, nearest to the current side first
            peaks = _peaks(prof[:, 0], np.arange(len(positions)), k=10, min_val=0.35)
            for k in sorted(peaks):
                q = positions[int(k)]
                ev, bs = prof[int(k)]
                if ev < 0.35 or bs < bs0 + 0.1:
                    continue
                a, b = sorted((q, cur))
                zs = zfrac(side, a, b)
                zi = zfrac(side, cur, cur + 8) if step < 0 else zfrac(side, cur - 8, cur)
                zo = zfrac(side, q - 10, q) if step < 0 else zfrac(side, q, q + 10)
                if None in (zs, zi, zo):
                    continue
                static_out = (ev >= 0.4 and bs >= max(0.3, bs0 + 0.2) and zs <= 0.1 and zi <= 0.1
                              and zo >= max(0.15, zs + 0.12))
                very_static_out = ev >= 0.35 and zs <= 0.12 and zi <= 0.1 and zo >= 0.4
                busy_out = ev >= 0.6 and bs >= max(0.8, bs0 + 0.5) and zs <= 0.1 and zi <= 0.1
                if static_out or very_static_out or busy_out:
                    moved.append({"side": side, "from": int(cur), "to": int(q), "ev": round(float(ev), 2),
                                  "bs": [round(float(bs0), 2), round(float(bs), 2)],
                                  "z_strip": round(zs, 2), "z_out": round(zo, 2)})
                    if side == "L":
                        L = q
                    elif side == "R":
                        R = q
                    elif side == "T":
                        T = q
                    else:
                        B = q
                    changed = True
                    break
        if not changed:
            break
    return (L, T, R, B), moved


def _extend_along_borders(maps: dict, rect, fb):
    """A cam overlay's borders are straight lines. When the top AND bottom border lines keep going past the left or
    right side (or the left and right lines past the top or bottom), that side is an edge inside the camera picture
    (a door frame, a wall corner) and the overlay goes on: move the side out to where the lines stop, or to the
    frame edge. 2026-12-05: a wide room cam at the frame's left edge was cut at a door frame and the streamer's face
    ended up at the edge of the clip."""
    aw, ah = maps["aw"], maps["ah"]
    L, T, R, B = rect
    fx, fy, fw, fh = (float(v) for v in fb)
    step = 4
    moved = []

    def keeps_going(side, a, b):
        """Do both perpendicular border lines continue over [a, b) along this side's normal?"""
        if side in "LR":
            return min(_seg_h(maps["CEh"], T, a, b), _seg_h(maps["CEh"], B, a, b)) >= 0.7
        return min(_seg_v(maps["CEv"], L, a, b), _seg_v(maps["CEv"], R, a, b)) >= 0.7

    for side in ("L", "R", "T", "B"):
        cur = {"L": L, "R": R, "T": T, "B": B}[side]
        lim = aw if side in "LR" else ah
        if cur <= 0 or cur >= lim:
            continue
        if side in "LR" and (T <= 0 or B >= ah):
            continue                      # needs both horizontal border lines
        if side in "TB" and (L <= 0 or R >= aw):
            continue
        out = -1 if side in "LT" else 1
        pos = cur
        while True:
            nxt = pos + out * step
            if not 0 <= nxt <= lim:
                nxt = 0 if out < 0 else lim
            a, b = sorted((pos, nxt))
            if b - a < 1 or not keeps_going(side, a, b):
                break
            pos = nxt
            if pos in (0, lim):
                break
        if pos == cur or abs(pos - cur) < 0.5 * (fw if side in "LR" else fh):
            continue
        if pos not in (0, lim):
            # stopped inside the frame: only if a real border line is there
            if side in "LR":
                ev = max(_seg_v(maps["CEv"], q, T, B) for q in range(max(1, pos - 2), min(aw - 1, pos + 2) + 1))
            else:
                ev = max(_seg_h(maps["CEh"], q, L, R) for q in range(max(1, pos - 2), min(ah - 1, pos + 2) + 1))
            if ev < 0.5:
                continue
        nL, nT, nR, nB = {"L": (pos, T, R, B), "R": (L, T, pos, B), "T": (L, pos, R, B), "B": (L, T, R, pos)}[side]
        w, h = nR - nL, nB - nT
        if w > 10.5 * fw or h > 8.5 * fh or not (0.6 <= w / max(1, h) <= 3.4):
            continue                      # keep the size limits of _find_cam_rect
        zs = _static_frac(maps["S"], *((T, B, *sorted((pos, cur))) if side in "LR" else (*sorted((pos, cur)), L, R)))
        if zs is None or zs > 0.1:
            continue                      # the added strip must be live camera picture, not a static web page/UI
        moved.append({"side": side, "from": int(cur), "to": int(pos)})
        L, T, R, B = nL, nT, nR, nB
    return (L, T, R, B), moved


def _face_anchored_box(fb, aw: int, ah: int) -> tuple[int, int, int, int]:
    """Head-and-shoulders box around a face (for cut-out / borderless / circular cams). Returns L, T, R, B."""
    fx, fy, fw, fh = fb
    fcx, fcy = fx + fw / 2, fy + fh / 2
    bw = min(3.6 * fw, 0.58 * aw)
    bh = min(bw / 1.48, 0.72 * ah)
    L, T = fcx - bw / 2, fcy - 0.42 * bh
    L = min(max(0.0, L), aw - bw)
    T = min(max(0.0, T), ah - bh)
    R, B = L + bw, T + bh
    # snap to frame edges that are close (cams hug edges)
    if L < 0.2 * bw:
        L = 0.0
    if aw - R < 0.2 * bw:
        R = float(aw)
    if T < 0.2 * bh:
        T = 0.0
    if ah - B < 0.25 * bh:
        B = float(ah)
    return int(round(L)), int(round(T)), int(round(R)), int(round(B))


# ----------------------------------------------------------------------------------------------------------
# fullcam track + content focus
# ----------------------------------------------------------------------------------------------------------

def _build_track(subject: dict, all_dets: list, times: np.ndarray, n: int, aw: int,
                 *, bounds: tuple[int, int, int, int] | None = None):
    """Per-frame face centre (analysis px) following the subject all the way across the frame (edge to edge).

    Supports fast cross-frame movement and brief head turns via gap-scaled re-acquisition.
    When `bounds=(L, T, R, B)` is passed (split / dualcam), only detections inside that cam box are followed
    so tracking never jumps onto another person.
    """
    fw = float(subject["box"][2])
    ref = np.array([subject["box"][0] + fw / 2, subject["box"][1] + subject["box"][3] / 2])
    by_f: dict[int, list] = {}
    for d in all_dets:
        cx, cy = d[1] + d[3] / 2, d[2] + d[4] / 2
        if bounds is not None:
            L, T, R, B = bounds
            pad_x, pad_y = 0.08 * (R - L), 0.08 * (B - T)
            if not (L - pad_x <= cx <= R + pad_x and T - pad_y <= cy <= B + pad_y):
                continue
        by_f.setdefault(int(d[0]), []).append(d)
    raw = np.full((n, 2), np.nan)
    # start from the earliest frame where the subject itself was seen (or ref)
    sub_dets = subject.get("dets")
    if sub_dets is not None and len(sub_dets):
        first_row = sub_dets[int(np.argmin(sub_dets[:, 0]))]
        pos = np.array([first_row[1] + first_row[3] / 2, first_row[2] + first_row[4] / 2])
    else:
        pos = ref.copy()
    last_seen = 0
    lo_scale = 0.38 if bounds is None else 0.45
    hi_scale = 3.20 if bounds is None else 2.35
    for i in range(n):
        cands_f = [d for d in by_f.get(i, []) if lo_scale * fw <= d[3] <= hi_scale * fw]
        gap = max(1, i - last_seen)
        # widen search radius as gap grows so fast walks across the entire frame re-acquire smoothly
        max_dist = min(0.80 * aw, (2.2 + 0.55 * min(gap, 10)) * fw)
        best = None
        for d in cands_f:
            c = np.array([d[1] + d[3] / 2, d[2] + d[4] / 2])
            dist = float(np.hypot(*(c - pos)))
            if dist <= max_dist and (best is None or dist < best[0]):
                best = (dist, c)
        # If there is only ONE clear face visible in the entire frame (fullcam solo streamer who walked to
        # the opposite edge while briefly turned away), re-acquire it cleanly
        if best is None and bounds is None and len(cands_f) == 1 and float(cands_f[0][5]) >= 0.72:
            d = cands_f[0]
            best = (0.0, np.array([d[1] + d[3] / 2, d[2] + d[4] / 2]))
        if best is not None:
            raw[i] = best[1]
            pos = 0.25 * pos + 0.75 * best[1]
            last_seen = i
    have = ~np.isnan(raw[:, 0])
    if have.sum() == 0:
        raw[:] = ref
        have[:] = True
    # single-frame spike outlier rejection (preserves genuine fast edge-to-edge walks!)
    idx = np.nonzero(have)[0]
    obs = raw[idx]
    med = np.array([np.median(obs[max(0, j - 2): j + 3], axis=0) for j in range(len(obs))])
    bad = np.hypot(*(obs - med).T) > max(1.15 * fw, 0.16 * aw)
    obs[bad] = med[bad]
    raw[idx] = obs
    # linear interpolation across short gaps (< 2.5s) and hold across longer gaps so panning never teleports
    filled = raw.copy()
    if len(idx) == 1:
        filled[:] = obs[0]
    else:
        for k in range(2):
            filled[:, k] = np.interp(np.arange(n), idx, obs[:, k])
    # responsive smoothing: median(3) then Gaussian sigma ~0.65 s (tracks fast moves cleanly without lag)
    dt = float(np.median(np.diff(times))) if n > 1 else 1.0
    medf = np.array([np.median(filled[max(0, i - 1): i + 2], axis=0) for i in range(n)])
    sigma = max(0.8, 0.65 / max(dt, 1e-3))
    rad = int(3 * sigma)
    ker = np.exp(-0.5 * (np.arange(-rad, rad + 1) / sigma) ** 2)
    pad = np.pad(medf, ((rad, rad), (0, 0)), mode="edge")
    sm = np.stack([np.convolve(pad[:, j], ker / ker.sum(), mode="valid") for j in range(2)], axis=1)
    # dead-zone: a streamer who barely moves gets a perfectly still crop
    if np.ptp(sm[:, 0]) < 0.22 * fw and np.ptp(sm[:, 1]) < 0.22 * fw:
        sm[:] = np.median(sm, axis=0)
    return sm, float(have.mean())


def _detect_dualcam(cands: list[dict], cam_maps: dict, aw: int, ah: int, n: int) -> dict | None:
    """Detect two distinct simultaneous live human cameras (Omegle / OmeTV / Discord / Zoom / 2-person podcast).

    Returns dict(c1, c2, rect1, rect2, conf, reason, co_occ) where rect1 is the top panel and rect2 is the
    bottom panel (in analysis pixels), or None if this is not a dual-camera layout.
    """
    humans = [
        c for c in cands
        if c.get("kind") == "human" and c.get("ok")
        and c["support"] >= 0.45 and c["score"] >= 0.74 and c.get("live", 0.0) >= 5.0
        and c["pos_std"] <= 0.45 and (c["box"][3] / max(1, ah)) >= 0.085
    ]
    if len(humans) < 2:
        return None
    best_pair = None
    for i in range(len(humans)):
        for j in range(i + 1, len(humans)):
            a, b = humans[i], humans[j]
            if _box_iou(a["box"], b["box"]) >= 0.05:
                continue
            fa, fb = a["box"], b["box"]
            fha_rel, fhb_rel = fa[3] / max(1, ah), fb[3] / max(1, ah)
            if max(fha_rel, fhb_rel) < 0.135:
                continue
            # Smaller faces (0.085..0.125, e.g. 2-person Discord/Zoom/Podcast boxes) require stronger co-occurrence
            if min(fha_rel, fhb_rel) < 0.125 and (a["live"] < 5.5 or b["live"] < 5.5):
                continue
            cxa, cya = fa[0] + fa[2] / 2, fa[1] + fa[3] / 2
            cxb, cyb = fb[0] + fb[2] / 2, fb[1] + fb[3] / 2
            dx, dy = abs(cxa - cxb), abs(cya - cyb)
            min_dx = max(0.28 * aw, 0.5 * (fa[2] + fb[2]) + 0.35 * min(fa[2], fb[2]))
            min_dy = max(0.28 * ah, 0.5 * (fa[3] + fb[3]) + 0.25 * min(fa[3], fb[3]))
            if dx < min_dx and dy < min_dy:
                continue
            r_h = fb[3] / max(1.0, fa[3])
            if not (0.25 <= r_h <= 4.0):
                continue
            co_occ = len(set(a["frames"]) & set(b["frames"])) / max(1, n)
            min_co = 0.60 if min(fha_rel, fhb_rel) < 0.125 else 0.55
            if co_occ < min_co:
                continue
            score = co_occ * (a.get("q", 0.5) + b.get("q", 0.5))
            if best_pair is None or score > best_pair[0]:
                best_pair = (score, co_occ, a, b)
    if best_pair is None:
        return None
    _, co_occ, a, b = best_pair

    def _pt_in(rect, cx, cy):
        return rect is not None and rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]

    def _clean_rect(c_me, c_other):
        f_me, f_ot = c_me["box"], c_other["box"]
        ox, oy = f_ot[0] + f_ot[2] / 2, f_ot[1] + f_ot[3] / 2
        r, ri = _find_cam_rect(cam_maps, f_me)
        if r is not None and not _pt_in(r, ox, oy):
            rw, rh = r[2] - r[0], r[3] - r[1]
            # Ignore tiny floating mid-frame boxes that don't touch near any edge (game UI/characters)
            edge_dist = min(r[0] / aw, (aw - r[2]) / aw, r[1] / ah, (ah - r[3]) / ah)
            if (edge_dist <= 0.15 and (ri.get("strong") or ri.get("best", {}).get("score", 0) >= 0.52)
                    and rw >= 1.5 * f_me[2] and rh >= 1.4 * f_me[3]):
                return r, True
        return None, False

    ra, sa = _clean_rect(a, b)
    rb, sb = _clean_rect(b, a)
    fa, fb = a["box"], b["box"]
    cxa, cya = fa[0] + fa[2] / 2, fa[1] + fa[3] / 2
    cxb, cyb = fb[0] + fb[2] / 2, fb[1] + fb[3] / 2
    dx, dy = abs(cxa - cxb), abs(cya - cyb)

    # Order deterministically: vertical stack -> top first; side-by-side -> left first
    stacked = dy > dx * 1.15
    if not (sa and sb):
        # Without two validated cam boxes, require faces in genuinely opposite halves
        if stacked:
            if not (min(cya, cyb) < 0.48 * ah and max(cya, cyb) > 0.52 * ah):
                return None
        else:
            if not (min(cxa, cxb) < 0.46 * aw and max(cxa, cxb) > 0.54 * aw):
                return None
    if stacked:
        if cya > cyb:
            a, b, ra, rb, sa, sb, fa, fb = b, a, rb, ra, sb, sa, fb, fa
            cxa, cya, cxb, cyb = cxb, cyb, cxa, cya
        mid_y = int(round((cya + cyb) / 2))
        # Classic Omegle often stacks both cams on the left half with text chat on the right
        both_left = max(cxa, cxb) < 0.52 * aw
        both_right = min(cxa, cxb) > 0.48 * aw
        if ra is None:
            r_x1 = min(aw, int(round(max(cxa + 2.6 * fa[2], cxb + 2.6 * fb[2], 0.52 * aw)))) if both_left else aw
            r_x0 = max(0, int(round(min(cxa - 2.6 * fa[2], cxb - 2.6 * fb[2], 0.48 * aw)))) if both_right else 0
            ra = (r_x0, 0, r_x1, mid_y)
        if rb is None:
            r_x1 = min(aw, int(round(max(cxa + 2.6 * fa[2], cxb + 2.6 * fb[2], 0.52 * aw)))) if both_left else aw
            r_x0 = max(0, int(round(min(cxa - 2.6 * fa[2], cxb - 2.6 * fb[2], 0.48 * aw)))) if both_right else 0
            rb = (r_x0, mid_y, r_x1, ah)
    else:
        if cxa > cxb:
            a, b, ra, rb, sa, sb, fa, fb = b, a, rb, ra, sb, sa, fb, fa
            cxa, cya, cxb, cyb = cxb, cyb, cxa, cya
        # If one cam is a tight corner PiP overlay and the other fills the screen, split cleanly around the border
        mid_x = int(round((cxa + cxb) / 2))
        if ra is not None and rb is None:
            # Left is a tight box -> right gets the rest of the frame to its right (if face sits there)
            rb = (min(mid_x, ra[2]), 0, aw, ah) if cxb >= ra[2] else (mid_x, 0, aw, ah)
        elif rb is not None and ra is None:
            ra = (0, 0, max(mid_x, rb[0]), ah) if cxa <= rb[0] else (0, 0, mid_x, ah)
        else:
            if ra is None:
                ra = (0, 0, mid_x, ah)
            if rb is None:
                rb = (mid_x, 0, aw, ah)

    # Guard against tiny/invalid partitions
    for r in (ra, rb):
        if r[2] - r[0] < 32 or r[3] - r[1] < 32:
            return None
    conf = round(min(0.95, 0.55 + 0.40 * min(1.0, co_occ / 0.65) * min(1.0, (a["support"] + b["support"]) / 1.4)), 3)
    layout_tag = "stacked dual-camera (Omegle-style)" if stacked else "side-by-side dual-camera"
    return {"c1": a, "c2": b, "rect1": ra, "rect2": rb, "conf": conf,
            "co_occ": round(co_occ, 2), "reason": f"two simultaneous live faces -> {layout_tag}"}


def _content_focus(maps: dict, cam_rect, aw: int) -> tuple[float, dict]:
    """x (analysis px) the content crop should centre on."""
    act = maps["act"].astype(np.float64)
    ah = act.shape[0]
    mask = np.ones_like(act)
    if cam_rect is not None:
        L, T, R, B = cam_rect
        mask[max(0, T - 2): B + 2, max(0, L - 2): R + 2] = 0
    # ignore near-static pixels (HUD, UI chrome) and cap spikes
    a = np.clip(act - 1.0, 0, 30) * mask
    col = a.sum(0)
    geo_col = mask.sum(0)
    xs = np.arange(aw) + 0.5
    geo = float((xs * geo_col).sum() / max(1e-6, geo_col.sum()))
    info = {"geo_x": round(geo, 1)}
    if col.sum() > 0.02 * ah * aw:
        actx = float((xs * col).sum() / col.sum())
        info["act_x"] = round(actx, 1)
        fx = 0.5 * geo + 0.5 * actx
    else:
        fx = geo
    return fx, info


def _jsonable(o):
    """Convert numpy scalars / arrays / tuples in the debug dict to plain JSON types."""
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return _jsonable(o.tolist())
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    return o


def _intervals(present: np.ndarray, times: np.ndarray, duration: float) -> list[list[float]]:
    """[[start, end], ...] (seconds in the clip) where the streamer's face/cam is on screen."""
    out = []
    n = len(present)
    if n == 0:
        return out
    t = np.asarray(times, float)
    half = float(np.median(np.diff(t))) / 2 if n > 1 else 0.5
    i = 0
    while i < n:
        if not present[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and present[j + 1]:
            j += 1
        a = max(0.0, float(t[i]) - half)
        b = float(t[j]) + half
        if duration > 0:
            b = min(float(duration), b)
        out.append([round(a, 2), round(b, 2)])
        i = j + 1
    return out


# ----------------------------------------------------------------------------------------------------------
# stream-level consistency
# ----------------------------------------------------------------------------------------------------------

_VOTE_DECAY = 0.85     # older clips count a little less, so a stream that really changes its layout can follow
_SWITCH_MARGIN = 0.5   # hysteresis: about two consistent clips are needed to switch the stream's mode


def _contains(box, pt, pad=0.0) -> bool:
    x, y, w, h = box
    return x - pad * w <= pt[0] <= x + w + pad * w and y - pad * h <= pt[1] <= y + h + pad * h


def _prior_state(prior, W: int, H: int) -> dict | None:
    """Stream state carried by an earlier plan (or rebuilt from its fields for plans without one)."""
    if prior is None:
        return None
    dbg = getattr(prior, "debug", None) or {}
    st = dbg.get("stream") if isinstance(dbg, dict) else None
    if isinstance(st, dict) and list(st.get("src") or []) == [W, H] and (st.get("face") or st.get("votes")):
        return st
    if getattr(prior, "src_w", None) != W or getattr(prior, "src_h", None) != H:
        return None
    if prior.mode == "gameplay":
        return {"src": [W, H], "votes": {"gameplay": float(prior.confidence or 0.7)}, "mode": "gameplay",
                "face": None, "face_kind": "none", "cam": None, "cam_quality": 0.0, "clips": 1}
    if prior.mode not in ("split", "fullcam") or prior.face is None:
        return None
    f = prior.face
    return {"src": [W, H], "votes": {prior.mode: float(prior.confidence)}, "mode": prior.mode,
            "face": [f.x, f.y, f.w, f.h], "face_kind": prior.face_kind,
            "cam": [prior.cam.x, prior.cam.y, prior.cam.w, prior.cam.h] if prior.cam else None,
            "cam_quality": float(dbg.get("cam_quality", 0.3)) if prior.cam else 0.0, "clips": 1}


def _stream_update(prior, W, H, mode, conf, cam_src, cam_quality, face_src, face_kind) -> dict:
    """Combine this clip's result with the stream state of `prior`. Returns the new state; state["final"] is set
    when the clip should be rendered differently from its own analysis (mode and/or cam box)."""
    ps = _prior_state(prior, W, H)
    if mode == "gameplay" or face_src is None:
        # no usable face in this clip (cam hidden, scene without cam): keep the stream memory for later clips
        if ps is not None:
            keep = {k: v for k, v in ps.items() if k not in ("final", "reset")}
            votes = {k: float(v) * _VOTE_DECAY for k, v in (ps.get("votes") or {}).items()}
            votes["gameplay"] = round(votes.get("gameplay", 0.0) + float(conf or 0.5) * 0.4, 3)
            keep["votes"] = {k: round(v, 3) for k, v in votes.items()}
            keep["clips"] = int(ps.get("clips", 1)) + 1
            keep["note"] = "clip without usable face - stream state carried over"
            return keep
        return {"src": [W, H], "votes": {"gameplay": round(float(conf or 0.7), 3)}, "mode": "gameplay",
                "face": None, "cam": None, "cam_quality": 0.0, "clips": 1}
    fresh = {"src": [W, H], "votes": {mode: round(float(conf), 3)}, "mode": mode,
             "face": [round(float(v), 1) for v in face_src], "face_kind": face_kind,
             "cam": [int(v) for v in cam_src] if cam_src else None,
             "cam_quality": round(float(cam_quality), 3) if cam_src else 0.0, "clips": 1}
    if ps is None:
        return fresh
    if not ps.get("face"):
        # Earlier clips were gameplay-only: a weak borderless fallback face should not flip a gameplay stream to split
        g_vote = float((ps.get("votes") or {}).get("gameplay", 0.0))
        if mode == "split" and float(cam_quality) <= 0.25 and g_vote >= float(conf):
            keep = {k: v for k, v in ps.items() if k not in ("final", "reset")}
            keep["clips"] = int(ps.get("clips", 1)) + 1
            keep["final"] = {"mode": "gameplay", "cam": None, "conf": round(min(0.9, g_vote), 3),
                             "why": "gameplay stream - ignored weak borderless face"}
            return keep
        return fresh
    pf = [float(v) for v in ps["face"]]
    pc = (pf[0] + pf[2] / 2, pf[1] + pf[3] / 2)
    cc = (face_src[0] + face_src[2] / 2, face_src[1] + face_src[3] / 2)
    ratio = face_src[2] / max(1.0, pf[2])
    both_fullcam = (ps.get("mode") == "fullcam" and mode == "fullcam")
    if not both_fullcam and (math.hypot(pc[0] - cc[0], pc[1] - cc[1]) > 1.0 * max(pf[2], face_src[2])
                             or not (0.6 <= ratio <= 1 / 0.6)):
        fresh["reset"] = "face moved - new layout"
        return fresh
    votes = {k: float(v) * _VOTE_DECAY for k, v in (ps.get("votes") or {}).items()}
    cons = ps.get("mode") if ps.get("mode") in ("split", "fullcam") else mode
    prev_cam = [int(v) for v in ps["cam"]] if ps.get("cam") else None
    sticky_split = (cons == "split" and prev_cam is not None and _contains(prev_cam, cc, 0.02)
                    and float(ps.get("cam_quality", 0.0)) >= 0.6)
    margin = 1.0 if sticky_split else _SWITCH_MARGIN
    # When a clip disagrees with a validated split box, damp its opposing vote so one odd clip can't flip the stream
    add_w = 0.55 * float(conf) if (sticky_split and mode != "split") else float(conf)
    votes[mode] = votes.get(mode, 0.0) + add_w
    if mode != cons and votes[mode] > votes.get(cons, 0.0) + margin:
        cons = mode
    # best cam rectangle seen so far in this stream that contains this clip's face (the prior's box wins ties)
    cams = []
    if prev_cam and _contains(prev_cam, cc, 0.02):
        cams.append((float(ps.get("cam_quality", 0.0)), 1, prev_cam))
    if cam_src:
        cams.append((float(cam_quality) - 0.02, 0, [int(v) for v in cam_src]))
    best = max(cams, key=lambda c: (c[0], c[1])) if cams else None
    best_cam = best[2] if best else None
    best_q = (best[0] + (0.02 if best[1] == 0 else 0.0)) if best else 0.0
    st = {"src": [W, H], "votes": {k: round(v, 3) for k, v in votes.items()}, "mode": cons,
          "face": [round(0.7 * a + 0.3 * float(b), 1) for a, b in zip(pf, face_src)],
          "face_kind": ps.get("face_kind", face_kind),
          "cam": best_cam if best_cam else prev_cam,
          "cam_quality": round(best_q, 3) if best_cam else float(ps.get("cam_quality", 0.0)),
          "clips": int(ps.get("clips", 1)) + 1}
    total = sum(votes.values()) or 1.0
    share = votes.get(cons, 0.0) / total
    if cons == "split":
        if best_cam is None:
            st["mode"] = mode  # stream says split but no known box contains this face: trust the clip
            return st
        if mode != "split" or best_cam != [int(v) for v in (cam_src or [])]:
            st["final"] = {"mode": "split", "cam": best_cam, "conf": round(max(0.5, 0.95 * share), 3),
                           "why": "stream mode is split" if mode != "split" else "best cam box of this stream"}
    elif cons == "fullcam" and mode != "fullcam":
        st["final"] = {"mode": "fullcam", "cam": None, "conf": round(max(0.5, 0.95 * share), 3),
                       "why": "stream mode is fullcam"}
    return st


# ----------------------------------------------------------------------------------------------------------
# main entry
# ----------------------------------------------------------------------------------------------------------

def analyze_layout(video_path, *, samples: int = 16, debug_dir=None, prior: LayoutPlan | None = None) -> LayoutPlan:
    """Decide the Reels layout for a clip. See module docstring. Never raises for analysis problems
    (falls back to "gameplay"); raises RuntimeError only when the video itself cannot be read.

    prior: optional plan returned for an EARLIER clip of the SAME stream. When given, the layout is kept consistent
    across the stream: if the streamer's face is in the same place, the stream-level majority mode (with
    hysteresis, so one odd clip cannot flip it) and the best cam rectangle seen so far are reused. Pass the plan of
    the previous clip each time (the stream state is carried in plan.debug["stream"]); pass None for a new stream.
    """
    t_start = time.time()
    path = Path(video_path)
    W, H, duration = _probe(path)
    dbg: dict = {"src": str(path), "duration": round(duration, 2)}
    plan = LayoutPlan(mode="gameplay", src_w=W, src_h=H, content_focus_x=W / 2, confidence=0.0, face_kind="none",
                      debug=dbg)
    if cv2 is None:
        dbg["error"] = "opencv (cv2) is not installed - pip install opencv-python-headless; using gameplay layout"
        log.error(dbg["error"])
        return plan
    models = ensure_models()
    dbg["models"] = {k: (str(v) if v else None) for k, v in models.items()}
    if models.get("yunet") is None and models.get("anime") is None:
        dbg["error"] = "face models unavailable (offline?) - using gameplay layout"
        return plan

    # ---- frames
    # ~1.5 analysed frames per second of clip (90 for a 60 s clip); `samples` is the minimum
    n_target = int(max(samples, min(90, round(1.5 * duration)) if duration > 0 else 90))
    t0 = time.time()
    frames, times, how = _decode_frames(path, W, H, duration, n_target)
    n, ah, aw, _ = frames.shape
    sx, sy = W / aw, H / ah
    dbg.update({"frames": n, "analysis_size": [aw, ah], "decode": how, "t_decode": round(time.time() - t0, 2)})
    gray = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames])

    # ---- faces
    t0 = time.time()
    dets, anime_frames = _detect_faces(frames, models, gray)
    cl_h = _cluster(dets["human"], n, "human")
    cl_a = _cluster(dets["anime"], max(1, len(anime_frames)), "anime")
    subject, cands = _pick_subject(cl_h, cl_a, gray, frames)
    # Low-light / dark RGB gaming room recovery: only runs when standard detection finds no valid subject
    # and the frame actually contains a dark face-sized region (orig_luma < 90 is required below).
    if subject is None and models.get("yunet") is not None:
        mean_gray = gray.mean(axis=0).astype(np.float32)
        min_patch_luma = float(cv2.boxFilter(mean_gray, cv2.CV_32F, (8, 12), normalize=True,
                                             borderType=cv2.BORDER_REPLICATE).min())
        ll_frames: np.ndarray | None = None
        ll_human: list = []
        if min_patch_luma < 92.0:
            if n > 10:
                # Valid subjects require support >= 0.30; 8 evenly spaced frames (spacing 1/7 = 0.143)
                # hit every >=30% contiguous segment at least twice. Skip full pass when probe finds 0 faces.
                p_idx = np.unique(np.linspace(0, n - 1, 8).round().astype(int))
                p_enh = _enhance_low_light(frames[p_idx])
                p_dets = _detect_human_yunet(p_enh, models["yunet"], 0.50)
                if p_dets:
                    p_set = set(int(k) for k in p_idx)
                    rem_idx = np.array([k for k in range(n) if k not in p_set], dtype=int)
                    ll_frames = np.empty_like(frames)
                    ll_frames[p_idx] = p_enh
                    if len(rem_idx):
                        ll_frames[rem_idx] = _enhance_low_light(frames[rem_idx])
                        r_dets = _detect_human_yunet(ll_frames[rem_idx], models["yunet"], 0.50)
                    else:
                        r_dets = []
                    ll_human = [(int(p_idx[fi]), x, y, w, h, sc) for fi, x, y, w, h, sc in p_dets]
                    ll_human.extend((int(rem_idx[fi]), x, y, w, h, sc) for fi, x, y, w, h, sc in r_dets)
                    ll_human.sort(key=lambda d: d[0])
            else:
                ll_frames = _enhance_low_light(frames)
                ll_human = _detect_human_yunet(ll_frames, models["yunet"], 0.50)
        if ll_human and ll_frames is not None:
            ll_gray = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in ll_frames])
            ll_cl_h = _cluster(ll_human, n, "human")
            ll_sub, ll_cands = _pick_subject(ll_cl_h, cl_a, ll_gray, ll_frames)
            if ll_sub is not None and ll_sub["kind"] == "human":
                # Guard against CLAHE amplifying H.264 noise on a frozen static photo:
                # require the original face ROI to actually be dark AND show real (non-frozen) motion.
                fx, fy, fw, fh = [int(round(v)) for v in ll_sub["box"]]
                x0, y0 = max(0, fx), max(0, fy)
                x1, y1 = min(aw, fx + max(1, fw)), min(ah, fy + max(1, fh))
                roi = gray[:, y0:y1, x0:x1]
                orig_luma = float(roi.mean()) if roi.size else 255.0
                orig_live = (
                    float(np.median(np.abs(np.diff(roi.astype(np.float32), axis=0)).mean(axis=(1, 2))))
                    if (roi.size and len(roi) > 1) else 0.0
                )
                if orig_luma < 90.0 and orig_live >= 0.8:
                    dets["human"] = ll_human
                    cl_h = ll_cl_h
                    subject, cands = ll_sub, ll_cands
                    dbg["low_light_recovery"] = True
                    dbg["low_light_orig_luma"] = round(orig_luma, 1)
                    dbg["low_light_orig_live"] = round(orig_live, 2)
    dbg["t_faces"] = round(time.time() - t0, 2)
    dbg["clusters"] = [
        {"kind": c["kind"], "support": round(c["support"], 2), "score": round(c["score"], 2),
         "live": round(c.get("live", 0), 1), "pos_std": round(c["pos_std"], 2), "ok": c.get("ok"),
         "box_src": [int(c["box"][0] * sx), int(c["box"][1] * sy), int(c["box"][2] * sx), int(c["box"][3] * sy)]}
        for c in sorted(cands, key=lambda c: -c.get("q", 0))[:6]]

    # ---- temporal maps (also needed for gameplay focus)
    t0 = time.time()
    maps = _temporal_maps(frames, gray)
    dbg["t_maps"] = round(time.time() - t0, 2)

    mode = "gameplay"
    cam_rect = None
    cam2_rect = None
    subject2 = None
    track = None
    face_kind = "none"
    conf = 0.0
    cam_quality = 0.0
    face_src = None
    reason = "no consistent live face"

    # Moving solo streamer recovery: if a single large live human face walked continuously across the frame
    # (so spatial clustering split them across disjoint frames), recover them as one moving fullcam subject.
    if subject is None and dets["human"]:
        big_h = [d for d in dets["human"] if d[4] / max(1, ah) >= 0.14 and d[5] >= 0.72]
        by_f_h: dict[int, list] = {}
        for d in big_h:
            by_f_h.setdefault(int(d[0]), []).append(d)
        solo_rows = [max(v, key=lambda r: r[5]) for v in by_f_h.values() if len(v) == 1]
        if len(solo_rows) / max(1, n) >= 0.45:
            arr = np.array(solo_rows, dtype=np.float64)
            mv_cand = {
                "kind": "human", "dets": arr, "frames": sorted(int(r[0]) for r in solo_rows),
                "support": len(solo_rows) / max(1, n), "box": np.median(arr[:, 1:5], axis=0),
                "score": float(np.mean(arr[:, 5])), "pos_std": 0.0, "moving_fullcam": True,
            }
            if _liveness(gray, mv_cand) >= 4.0:
                subject = mv_cand

    dual = _detect_dualcam(cands, maps, aw, ah, n)
    if dual is not None:
        mode = "dualcam"
        subject = dual["c1"]
        subject2 = dual["c2"]
        cam_rect = dual["rect1"]
        cam2_rect = dual["rect2"]
        conf = dual["conf"]
        face_kind = "human"
        cam_quality = 0.85
        reason = dual["reason"]
        fb = subject["box"]
        face_src = (float(fb[0]) * sx, float(fb[1]) * sy, float(fb[2]) * sx, float(fb[3]) * sy)
        dbg["dualcam"] = {"co_occ": dual["co_occ"], "rect1": list(cam_rect), "rect2": list(cam2_rect)}
    elif subject is not None:
        # Reaction-stream protection: if the top candidate is a huge center face (e.g., a talking-head video
        # being reacted to), check whether another stable corner candidate has a validated overlay cam border.
        if not subject.get("moving_fullcam"):
            s_fb = _geometry_cluster(subject)["box"]
            s_cx = (s_fb[0] + s_fb[2] / 2) / max(1, aw)
            if 0.28 <= s_cx <= 0.72 and (s_fb[3] / max(1, ah)) >= 0.16:
                for alt in cands:
                    if alt is subject or not alt.get("ok") or alt["support"] < 0.55 or alt["pos_std"] > 0.35:
                        continue
                    afb = _geometry_cluster(alt)["box"]
                    acx = (afb[0] + afb[2] / 2) / max(1, aw)
                    if not (acx < 0.32 or acx > 0.68):
                        continue
                    ar, ari = _find_cam_rect(maps, afb)
                    if ar is not None and ari.get("strong"):
                        arw, arh = ar[2] - ar[0], ar[3] - ar[1]
                        if (arw * arh) / float(aw * ah) <= 0.28:
                            subject = alt
                            dbg["reaction_corner_preferred"] = True
                            break
        geo = _geometry_cluster(subject)
        fb = geo["box"]
        fx, fy, fw, fh = (float(v) for v in fb)
        fh_rel = fh / ah
        d_l, d_r = fx / fw, (aw - fx - fw) / fw
        d_t, d_b = fy / fh, (ah - fy - fh) / fh
        corner = min(d_l, d_r) < 1.3 and min(d_t, d_b) < 1.3
        near_edge = min(d_l, d_r, d_t, d_b) < 1.5
        stable = geo["pos_std"] <= 0.45
        sup = max(subject["support"], geo["support"])
        anchored = _face_anchored_box(fb, aw, ah)
        # Scene switches inside a clip (cam only shown part of the time, "BRB" screens, ...): the border statistics
        # must come from the frames in which the streamer is actually on screen, otherwise the other scene smears
        # the overlay borders away. Frames within +-2 samples of a detection count as present (face turned away).
        seen = np.zeros(n, bool)
        for c in (subject, geo, subject.get("twin")):
            if c is not None:
                seen[np.asarray(c["frames"], int)] = True
        present = np.convolve(seen.astype(np.float32), np.ones(min(5, n), np.float32), mode="same") > 0
        cam_maps = maps
        dbg["cam_presence"] = round(float(present.mean()), 2)
        dbg["cam_intervals"] = _intervals(present, times, duration)
        if present.mean() < 0.85 and present.sum() >= 8:
            # frames with an actual detection when there are enough: the +-2 margin around a scene cut would
            # otherwise mix frames of the other scene into the temporal statistics
            sel = np.nonzero(seen if seen.sum() >= 8 else present)[0]
            cam_maps = _temporal_maps(frames[sel], gray[sel])
            dbg["cam_maps_frames"] = int(len(sel))
        # how busy is the picture away from the streamer? (gameplay ~10-40, a static room/VTuber backdrop ~1)
        L, T, R, B = anchored
        cxa, cya, wa, ha = (L + R) / 2, (T + B) / 2, (R - L) * 1.25, (B - T) * 1.25
        outside = np.ones((ah, aw), bool)
        outside[int(max(0, cya - ha / 2)):int(cya + ha / 2), int(max(0, cxa - wa / 2)):int(cxa + wa / 2)] = False
        bg_act = float(np.median(cam_maps["act"][outside])) if outside.any() else 0.0
        rect, rinfo = _find_cam_rect(cam_maps, fb)
        dbg["rect_search"] = rinfo
        dbg["face_geom"] = {"fh_rel": round(fh_rel, 3), "d_l": round(d_l, 2), "d_r": round(d_r, 2),
                            "d_t": round(d_t, 2), "d_b": round(d_b, 2), "corner": corner, "stable": stable,
                            "bg_act": round(bg_act, 2), "geometry_from": geo["kind"]}
        big_rect = False
        partial = False
        if rect is not None:
            L, T, R, B = rect
            rw, rh = R - L, B - T
            area_rel = rw * rh / float(aw * ah)
            big_rect = area_rel > 0.45 or (rw > 0.7 * aw and rh > 0.7 * ah)
            n_frame = rinfo.get("frame_sides", 0)
            real_sides = list(rinfo["best"].get("sides", {}).values())
            # A big face inside a big "rectangle" is usually a full-frame camera whose room edges (wall corner,
            # shelf, chair, curtain) look like a border. Real overlay cams are small (0.05-0.15 of the frame) or,
            # when big, have at least 3 clearly visible borders.
            if not big_rect and fh_rel >= 0.15 and area_rel > 0.25:
                if len(real_sides) < 3 or min(s[0] for s in real_sides) < 0.7:
                    big_rect = True
                    dbg["face_geom"]["big_face_big_rect"] = True
            # weaker rectangle (cut-out cams: only part of each border is visible) - accept when it hugs a corner
            # and agrees with the head-and-shoulders framing; needs >= 2 real borders (one line alone is often the
            # silhouette of the person / avatar) and must not be a big face in front of a static backdrop
            hugs_corner = (L == 0 or R == aw) and (T == 0 or B == ah)
            partial = (not rinfo["strong"] and rinfo["best"]["score"] >= 0.45 and rinfo.get("min_side", 0) >= 0.35
                       and n_frame >= 2 and hugs_corner and _box_iou((L, T, rw, rh),
                       (anchored[0], anchored[1], anchored[2] - anchored[0], anchored[3] - anchored[1])) >= 0.3
                       and sum(1 for s in real_sides if s[0] >= 0.4) >= 2
                       and not (bg_act < 1.5 and fh_rel >= 0.18))
        dbg["face_geom"]["partial_rect"] = partial
        usable_face = sup >= 0.35 and geo["pos_std"] <= 0.6
        # No clean border: is it still an overlay (cut-out cam, VTuber avatar over gameplay)?  Requires a face of
        # webcam size (in-game GTA faces are small) that stays put for most of the clip.
        fcx_rel = (fx + fw / 2) / aw
        side = fcx_rel < 0.35 or fcx_rel > 0.65
        touches_edge = (anchored[0] <= 0 or anchored[2] >= aw or anchored[1] <= 0 or anchored[3] >= ah)
        fallback = None
        if sup >= 0.5 and fh_rel >= 0.05 and not subject.get("moving_fullcam"):
            if corner and stable:
                fallback = "stable face in a frame corner (cut-out / borderless cam)"
            elif (side and touches_edge and (min(d_l, d_r) < 2.2 or d_b < 1.6)
                  and geo["pos_std"] <= 0.5 and bg_act >= 6.0):
                fallback = "stable face at the side over busy gameplay (cut-out cam / VTuber avatar)"
            elif (side and (min(d_l, d_r) < 2.6 or min(d_t, d_b) < 2.0)
                  and sup >= 0.55 and geo["score"] >= 0.72 and geo.get("live", subject.get("live", 0.0)) >= 4.5
                  and geo["pos_std"] <= 0.35 and 0.045 <= fh_rel <= 0.18
                  and (bg_act >= 3.0 or (fcx_rel < 0.30 or fcx_rel > 0.70))):
                fallback = "stable side/inset cut-out or circular cam"
            elif near_edge and touches_edge and stable and fh_rel < 0.10 and sup >= 0.6:
                fallback = "stable face near a frame edge, no clean border"
        fullcam_x_ok = (0.15 <= fcx_rel <= 0.85) if (bg_act < 6.0 or subject.get("moving_fullcam")) else (0.25 <= fcx_rel <= 0.75)
        if subject.get("moving_fullcam"):
            mode = "fullcam"
            conf = 0.65 + 0.25 * min(1.0, sup)
            reason = "moving full-frame face tracked across the scene"
        elif rect is not None and not big_rect and usable_face and rinfo["strong"]:
            mode, cam_rect = "split", rect
            conf = 0.55 + 0.45 * min(1.0, rinfo["best"]["score"]) * min(1.0, sup / 0.8)
            reason = "face inside a validated overlay rectangle"
            cam_quality = rinfo["best"]["score"]
        elif rect is not None and not big_rect and usable_face and partial and stable and sup >= 0.5:
            mode, cam_rect = "split", rect
            conf = 0.5 + 0.3 * min(1.0, sup)
            reason = "partially visible overlay rectangle in a corner (cut-out cam)"
            cam_quality = 0.5 * rinfo["best"]["score"]
        elif fallback:
            mode, cam_rect = "split", anchored
            conf = 0.35 + 0.3 * min(1.0, sup)
            reason = fallback + " -> head-and-shoulders box"
            cam_quality = 0.2
        elif not corner and fullcam_x_ok and fh_rel >= 0.15 and sup >= 0.4:
            mode = "fullcam"
            conf = 0.5 + 0.4 * min(1.0, sup) * min(1.0, fh_rel / 0.15)
            reason = "large face, no overlay rectangle" + (" (rectangle covers most of the frame)" if big_rect else "")
        else:
            reason = "face found but not usable as cam (small / mid-frame / unstable, no overlay border)"
            conf = 0.0
        if mode != "gameplay":
            tex = _anime_texture(frames, geo)
            dbg["anime_texture"] = round(tex, 3)
            if subject["kind"] == "anime" or tex >= 0.15:
                face_kind = "anime"
            else:
                face_kind = "human"
        if mode == "split":
            # a cam that is on screen for only part of the clip is a less certain split
            conf *= min(1.0, float(present.mean()) / 0.8)
        face_src = (fx * sx, fy * sy, fw * sx, fh * sy)
    dbg["reason"] = reason
    dbg["cam_quality"] = round(float(cam_quality), 3)

    # ---- portrait source (phone video, TikTok live, a clip that is already vertical): never cut it in two. In a
    # narrow frame a big face sits close to every edge, so it looks like a corner cam; and a split found inside a
    # vertical video is usually its own split. A big face -> the whole Short follows it; otherwise show the frame
    # (render shows a 9:16 source full-bleed and a 4:5 / 3:4 one whole).
    portrait = W < H
    portrait_face = (subject is not None and float(_geometry_cluster(subject)["box"][3]) / max(1, ah) >= 0.15)

    def _portrait_mode(m: str) -> str:
        return ("fullcam" if portrait_face else "gameplay") if portrait and m in ("split", "dualcam", "camb") else m

    if _portrait_mode(mode) != mode:
        dbg["portrait"] = {"clip_mode": mode, "clip_reason": reason}
        mode = _portrait_mode(mode)
        cam_rect = cam2_rect = None
        subject2 = None
        cam_quality = 0.0
        if mode == "gameplay":
            face_kind = "none"
        reason = f"portrait source, not split ({'following the face' if mode == 'fullcam' else 'whole frame'})"
        dbg["reason"] = reason
        dbg["cam_quality"] = 0.0

    # ---- stream-level consistency (optional prior plan of an earlier clip of the same stream)
    cam_src = None
    cam2_src = None
    if mode in ("split", "dualcam") and cam_rect is not None:
        L, T, R, B = cam_rect
        x0, y0 = int(round(L * sx)), int(round(T * sy))
        x1 = W if R >= aw else int(round(R * sx))
        y1 = H if B >= ah else int(round(B * sy))
        cam_src = (x0, y0, x1 - x0, y1 - y0)
    if mode == "dualcam" and cam2_rect is not None:
        L2, T2, R2, B2 = cam2_rect
        x0, y0 = int(round(L2 * sx)), int(round(T2 * sy))
        x1 = W if R2 >= aw else int(round(R2 * sx))
        y1 = H if B2 >= ah else int(round(B2 * sy))
        cam2_src = (x0, y0, x1 - x0, y1 - y0)
    if mode != "dualcam":
        try:
            st = _stream_update(prior, W, H, mode, conf, cam_src, cam_quality, face_src, face_kind)
        except Exception as e:  # never let a malformed prior break the analysis
            log.warning("ignoring prior plan: %s", e)
            st = {"error": str(e)}
        final = st.pop("final", None)
        dbg["stream"] = st
        if final:
            dbg["stream_override"] = {"clip_mode": mode, "clip_cam": list(cam_src) if cam_src else None,
                                      "clip_conf": round(conf, 3), "clip_reason": reason, "why": final["why"]}
            if final["mode"] != mode:
                conf = final["conf"]
            mode = final["mode"]
            reason = f"stream consistency ({final['why']}); this clip alone gave {dbg['stream_override']['clip_mode']}"
            dbg["reason"] = reason
            if mode == "split":
                cam_src = tuple(int(v) for v in final["cam"])
                cx0, cy0, cw0, ch0 = cam_src
                cam_rect = (int(round(cx0 / sx)), int(round(cy0 / sy)), int(round((cx0 + cw0) / sx)),
                            int(round((cy0 + ch0) / sy)))
            else:
                cam_rect, cam_src = None, None
            if _portrait_mode(mode) != mode:      # an older plan of this stream must not split a portrait clip either
                mode = _portrait_mode(mode)
                cam_rect, cam_src = None, None
                dbg["reason"] = reason = f"portrait source, not split; {reason}"

    # ---- outputs in source pixels
    focus_x, finfo = _content_focus(maps, cam_rect if mode == "split" else None, aw)
    dbg["focus"] = finfo
    if mode == "gameplay":
        focus_x = float(np.clip(0.5 * focus_x + 0.5 * aw / 2, 0.3 * aw, 0.7 * aw))
        best_sup = max([c["support"] for c in cands if c.get("ok")] or [0.0])
        conf = round(0.9 * (1.0 - min(1.0, best_sup)), 3) if subject is None else 0.5
    plan.mode = mode
    plan.confidence = float(round(min(1.0, max(0.0, conf)), 3))
    plan.face_kind = face_kind
    plan.content_focus_x = float(round(focus_x * sx, 1))
    if subject is not None and mode != "gameplay":
        fx, fy, fw, fh = _geometry_cluster(subject)["box"]
        plan.face = Box(int(round(fx * sx)), int(round(fy * sy)), int(round(fw * sx)), int(round(fh * sy))).clamp(W, H)
    if mode in ("split", "dualcam") and cam_src is not None:
        plan.cam = Box(*(int(v) for v in cam_src)).clamp(W, H)
    if mode == "dualcam" and cam2_src is not None and subject2 is not None:
        plan.cam2 = Box(*(int(v) for v in cam2_src)).clamp(W, H)
        fx2, fy2, fw2, fh2 = subject2["box"]
        plan.face2 = Box(int(round(fx2 * sx)), int(round(fy2 * sy)), int(round(fw2 * sx)), int(round(fh2 * sy))).clamp(W, H)
        sm1, cov1 = _build_track(subject, dets["human"], times, n, aw, bounds=cam_rect)
        sm2, cov2 = _build_track(subject2, dets["human"], times, n, aw, bounds=cam2_rect)
        plan.track = [(float(round(times[i], 3)), float(round(sm1[i, 0] * sx, 1)), float(round(sm1[i, 1] * sy, 1)))
                      for i in range(n)]
        plan.track2 = [(float(round(times[i], 3)), float(round(sm2[i, 0] * sx, 1)), float(round(sm2[i, 1] * sy, 1)))
                       for i in range(n)]
        dbg["track_coverage"] = round(cov1, 2)
        dbg["track2_coverage"] = round(cov2, 2)
    elif mode == "split" and subject is not None and cam_rect is not None:
        geo = _geometry_cluster(subject)
        alld = dets["human"] if geo["kind"] == "human" else dets["anime"]
        if alld:
            sm, cov = _build_track(geo, alld, times, n, aw, bounds=cam_rect)
            plan.track = [(float(round(times[i], 3)), float(round(sm[i, 0] * sx, 1)), float(round(sm[i, 1] * sy, 1)))
                          for i in range(n)]
            dbg["track_coverage"] = round(cov, 2)
    elif mode == "fullcam":
        geo = _geometry_cluster(subject)
        if geo["kind"] == "human":
            alld = dets["human"]
        else:
            # the anime cascade only ran on a subset: run it on every frame for a dense track
            if hasattr(cv2, "CascadeClassifier"):
                casc = cv2.CascadeClassifier(str(models["anime"]))
                alld = _run_anime(casc, gray, range(n))
            else:
                alld = dets["anime"]
        sm, cov = _build_track(geo, alld, times, n, aw)
        track = [(float(round(times[i], 3)), float(round(sm[i, 0] * sx, 1)), float(round(sm[i, 1] * sy, 1)))
                 for i in range(n)]
        plan.track = track
        plan.content_focus_x = float(round(float(np.median(sm[:, 0])) * sx, 1))
        dbg["track_coverage"] = round(cov, 2)
    dbg["t_total"] = round(time.time() - t_start, 2)
    plan.debug = _jsonable(dbg)

    if debug_dir:
        try:
            _write_debug(Path(debug_dir), path.stem, frames, times, plan, dets, subject, maps, cam_rect, sx, sy)
        except Exception as e:  # debug output must never break the pipeline
            log.warning("debug image failed: %s", e)
            plan.debug["debug_error"] = str(e)
    return plan


# ----------------------------------------------------------------------------------------------------------
# debug output
# ----------------------------------------------------------------------------------------------------------

def _write_debug(out: Path, stem: str, frames, times, plan: LayoutPlan, dets, subject, maps, cam_rect, sx, sy):
    out.mkdir(parents=True, exist_ok=True)
    n, ah, aw, _ = frames.shape
    S = 2  # draw at 2x analysis size
    mid = n // 2
    img = cv2.resize(frames[mid], (aw * S, ah * S), interpolation=cv2.INTER_LINEAR)
    med = cv2.resize(maps["M"].astype(np.uint8), (aw * S, ah * S), interpolation=cv2.INTER_LINEAR)
    for canvas in (img, med):
        for d in dets["human"]:
            x, y, w, h = (int(v * S) for v in d[1:5])
            cv2.rectangle(canvas, (x, y), (x + w, y + h), (90, 90, 90), 1)
        for d in dets["anime"]:
            x, y, w, h = (int(v * S) for v in d[1:5])
            cv2.rectangle(canvas, (x, y), (x + w, y + h), (150, 60, 150), 1)
        if subject is not None:
            x, y, w, h = (int(v * S) for v in _geometry_cluster(subject)["box"])
            cv2.rectangle(canvas, (x, y), (x + w, y + h), (0, 255, 255), 2)
        if cam_rect is not None:
            L, T, R, B = cam_rect
            cv2.rectangle(canvas, (L * S, T * S), (R * S - 1, B * S - 1), (0, 255, 0), 3)
        if plan.content_focus_x is not None:
            x = int(plan.content_focus_x / sx * S)
            cv2.line(canvas, (x, 0), (x, ah * S), (255, 255, 0), 2)
        if plan.track:
            pts = np.array([(int(cx / sx * S), int(cy / sy * S)) for _, cx, cy in plan.track], np.int32)
            cv2.polylines(canvas, [pts], False, (255, 0, 255), 2)
            # the 9:16 crop window at the middle frame
            cw = ah * S * 9 / 16
            cx = pts[mid][0]
            x0 = int(min(max(0, cx - cw / 2), aw * S - cw))
            cv2.rectangle(canvas, (x0, 0), (int(x0 + cw), ah * S - 1), (255, 0, 255), 2)
    txt = f"{stem}: {plan.mode}  conf={plan.confidence:.2f}  kind={plan.face_kind}"
    if plan.cam:
        txt += f"  cam={plan.cam.x},{plan.cam.y},{plan.cam.w}x{plan.cam.h}"
    for canvas in (img, med):
        cv2.putText(canvas, txt, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(canvas, txt, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(img, f"frame t={times[mid]:.1f}s (grey=human dets, purple=anime dets, yellow=subject, green=cam, "
                     f"cyan=content focus)", (10, ah * S - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1,
                cv2.LINE_AA)
    cv2.putText(med, "temporal median", (10, ah * S - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    # evidence map
    ev = np.zeros((ah, aw, 3), np.uint8)
    ev[:, :, 2] = (maps["Ev"][:, :aw] * 255).astype(np.uint8)
    ev[:, :, 1] = (maps["Eh"][:ah, :] * 255).astype(np.uint8)
    ev[:, :, 0] = np.clip(maps["S"] * 4, 0, 255).astype(np.uint8) // 2
    ev = cv2.resize(ev, (aw * S, ah * S), interpolation=cv2.INTER_NEAREST)
    if cam_rect is not None:
        L, T, R, B = cam_rect
        cv2.rectangle(ev, (L * S, T * S), (R * S - 1, B * S - 1), (255, 255, 255), 2)
    cv2.putText(ev, "boundary evidence (red=vertical, green=horizontal, blue=temporal std)", (10, ah * S - 12),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    # Reels mock-ups (1080x1920 canvas, CONTRACTS geometry) for three frames of the clip
    prev = np.zeros_like(img)
    ph = ah * S
    pw = int(round(ph * 9 / 16))
    xo = 0
    for fi in (n // 6, n // 2, (5 * n) // 6):
        if xo + pw > prev.shape[1]:
            break
        prev[:, xo:xo + pw] = _reels_mock(frames[fi], plan, sx, sy, ph, float(times[fi]))
        xo += pw + 8
    cv2.putText(prev, "Reels mock-ups (approx. geometry)", (10, ph - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                (255, 255, 255), 1, cv2.LINE_AA)
    grid = np.vstack([np.hstack([img, med]), np.hstack([ev, prev])])
    cv2.imwrite(str(out / f"{stem}.jpg"), grid, [cv2.IMWRITE_JPEG_QUALITY, 85])
    with open(out / f"{stem}.json", "w", encoding="utf-8") as f:
        json.dump(_plan_dict(plan), f, indent=1, default=str)


def _cover_crop(img: np.ndarray, x0: float, y0: float, x1: float, y1: float, out_w: int, out_h: int,
                focus=None) -> np.ndarray:
    """Crop the region (analysis px) to the out aspect ('cover', centred on focus) and resize."""
    rw, rh = max(1.0, x1 - x0), max(1.0, y1 - y0)
    ar = out_w / out_h
    if rw / rh > ar:  # too wide -> trim width
        nw = rh * ar
        cx = focus[0] if focus is not None else (x0 + x1) / 2
        nx0 = min(max(x0, cx - nw / 2), x1 - nw)
        x0, x1 = nx0, nx0 + nw
    else:
        nh = rw / ar
        cy = focus[1] if focus is not None else (y0 + y1) / 2
        ny0 = min(max(y0, cy - nh / 2), y1 - nh)
        y0, y1 = ny0, ny0 + nh
    c = img[int(max(0, y0)):int(max(y0 + 1, y1)), int(max(0, x0)):int(max(x0 + 1, x1))]
    if c.size == 0:
        return np.zeros((out_h, out_w, 3), np.uint8)
    return cv2.resize(c, (out_w, out_h), interpolation=cv2.INTER_LINEAR)


def _reels_mock(frame: np.ndarray, plan: LayoutPlan, sx: float, sy: float, ph: int, t: float) -> np.ndarray:
    """Rough 9:16 preview of the planned layout for one analysis frame (debug only)."""
    ah, aw = frame.shape[:2]
    k = ph / 1920.0
    pw = int(round(1080 * k))
    out = np.zeros((ph, pw, 3), np.uint8)
    fx = (plan.content_focus_x or plan.src_w / 2) / sx
    if plan.mode == "split" and plan.cam is not None:
        c = plan.cam
        cam_h = int(min(760, max(548, 1080 * c.h / max(1, c.w))))
        ch = int(round(cam_h * k))
        face = None
        if plan.face is not None:
            face = (plan.face.cx / sx, (plan.face.y + 0.6 * plan.face.h) / sy)
        out[:ch] = _cover_crop(frame, c.x / sx, c.y / sy, (c.x + c.w) / sx, (c.y + c.h) / sy, pw, ch, face)
        cw = ah * pw / (ph - ch)  # content crop width (analysis px) at full source height
        x0 = min(max(0.0, fx - cw / 2), aw - cw)
        out[ch:] = _cover_crop(frame, x0, 0, x0 + cw, ah, pw, ph - ch)
        cap_y = ch
    elif plan.mode == "fullcam" and plan.track:
        tr = min(plan.track, key=lambda p: abs(p[0] - t))
        cw = ah * 9 / 16
        x0 = min(max(0.0, tr[1] / sx - cw / 2), aw - cw)
        out[:] = _cover_crop(frame, x0, 0, x0 + cw, ah, pw, ph)
        cap_y = int(1340 * k)
    else:
        bg = _cover_crop(frame, 0, 0, aw, ah, pw, ph)
        out[:] = (cv2.GaussianBlur(bg, (0, 0), 6) * 0.45).astype(np.uint8)
        cw = ah * 4 / 3
        x0 = min(max(0.0, fx - cw / 2), aw - cw)
        y0, y1 = int(520 * k), int(1330 * k)
        out[y0:y1] = _cover_crop(frame, x0, 0, x0 + cw, ah, pw, y1 - y0)
        cv2.rectangle(out, (int(80 * k), int(270 * k)), (int(1000 * k), int(390 * k)), (255, 255, 255), -1)
        cap_y = int(1450 * k)
    # caption placeholder + Shorts UI safe zone
    cv2.rectangle(out, (int(140 * k), cap_y - int(45 * k)), (int(940 * k), cap_y + int(45 * k)), (0, 230, 255), 2)
    cv2.rectangle(out, (int(60 * k), int(220 * k)), (int(960 * k), int(1540 * k)), (80, 80, 80), 1)
    return out


def _plan_dict(plan: LayoutPlan) -> dict:
    d = {"mode": plan.mode, "src": [plan.src_w, plan.src_h], "confidence": plan.confidence,
         "face_kind": plan.face_kind, "content_focus_x": plan.content_focus_x,
         "cam": plan.cam.__dict__ if plan.cam else None, "face": plan.face.__dict__ if plan.face else None,
         "track_len": len(plan.track) if plan.track else 0,
         "track_head": plan.track[:3] if plan.track else None, "debug": plan.debug}
    return d


if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Find the streamer cam / layout mode of a clip")
    ap.add_argument("video")
    ap.add_argument("--debug", default=None, help="directory for debug images")
    ap.add_argument("--samples", type=int, default=16)
    a = ap.parse_args()
    p = analyze_layout(a.video, samples=a.samples, debug_dir=a.debug)
    print(json.dumps(_plan_dict(p), indent=1, default=str))


# ----------------------------------------------------------------------------------------------------------
# facial reactions (moment finding): how strongly the streamer's face reacts in a short piece of video
# ----------------------------------------------------------------------------------------------------------

FER_LABELS = ("neutral", "happiness", "surprise", "sadness", "anger", "disgust", "fear", "contempt")
_REACT_W = {"happiness": 1.0, "surprise": 1.0, "fear": 0.9, "anger": 0.8, "disgust": 0.5, "sadness": 0.3,
            "contempt": 0.2, "neutral": 0.0}
_fer_sess = None


def _fer_session():
    global _fer_sess
    if _fer_sess is not None:
        return _fer_sess
    with _model_lock:
        if _fer_sess is None:
            path = ensure_models(("ferplus",)).get("ferplus")
            if path is None:
                return None
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            _fer_sess = ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])
        return _fer_sess


def reaction_score(video_path, *, fps: float = 3.0, max_seconds: float = 20.0) -> dict | None:
    """How much the main face in a short video reacts. None = no usable face (gameplay-only, too small, no model).

    Decodes ~3 frames/s, takes the biggest face per frame (YuNet), reads its expression (FER+) and returns
    {"react": 0..1 (peak expression strength above the face's own resting level), "peak_t": s, "emotion": label,
     "face_frac": share of frames with a face}. A face that stays neutral, or keeps one expression the whole
    time, scores low; a face that suddenly laughs or looks shocked scores high."""
    if cv2 is None:
        return None
    path = Path(video_path)
    try:
        yunet = ensure_models(("yunet",)).get("yunet")
        sess = _fer_session() if yunet is not None else None
        if sess is None:
            return None
        W, H, dur = _probe(path)
        dur = min(dur or max_seconds, max_seconds)
        s = min(1.0, 720 / min(W, H))                 # faces in a corner facecam need the resolution
        aw, ah = max(2, int(W * s) // 2 * 2), max(2, int(H * s) // 2 * 2)
        fsz = aw * ah * 3
        p = _run([_ffmpeg_exe(), "-v", "error", "-nostdin", "-i", str(path), "-t", f"{dur:.2f}", "-map", "0:v:0",
                  "-vf", f"fps={fps},scale={aw}:{ah}:flags=area", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                 timeout=120)
        n = len(p.stdout) // fsz
        if n < 4:
            return None
        frames = np.frombuffer(p.stdout, np.uint8, count=n * fsz).reshape(n, ah, aw, 3)
        det = cv2.FaceDetectorYN.create(str(yunet), "", (aw, ah), 0.6, 0.3, 20)
        crops, idx = [], []
        for i in range(n):
            _, faces = det.detect(frames[i])
            if faces is None or len(faces) == 0:
                continue
            x, y, w, h = max((tuple(float(v) for v in f[:4]) for f in faces), key=lambda b: b[2] * b[3])
            if w < 24 or h < 24:
                continue
            cx, cy, side = x + w / 2, y + h / 2, 1.15 * max(w, h)
            x0, y0 = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
            x1, y1 = int(min(aw, cx + side / 2)), int(min(ah, cy + side / 2))
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            g = cv2.cvtColor(frames[i, y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
            crops.append(cv2.resize(g, (64, 64), interpolation=cv2.INTER_AREA).astype(np.float32))
            idx.append(i)
        face_frac = len(idx) / n
        if len(idx) < 3 or face_frac < 0.35:
            return None
        inp = np.stack(crops)[:, None, :, :]
        name = sess.get_inputs()[0].name
        logits = np.concatenate([sess.run(None, {name: inp[k:k + 1]})[0] for k in range(len(inp))], axis=0)
        logits = logits.reshape(len(inp), -1)[:, :len(FER_LABELS)]
        e = np.exp(logits - logits.max(axis=1, keepdims=True))
        prob = e / e.sum(axis=1, keepdims=True)
        w = np.array([_REACT_W[k] for k in FER_LABELS], np.float32)
        strength = prob @ w                               # 0 neutral .. 1 full laugh/shock, per face frame
        # single frames flicker (a talking mouth reads as a smile): use ~1.3 s averages, and how much of the time
        # the face shows a strong expression, against the face's own resting level
        win = min(4, len(strength))
        sm = np.convolve(strength, np.ones(win) / win, mode="same")
        rest = float(np.percentile(strength, 20))
        k = int(np.argmax(sm))
        share = float(np.mean(strength > 0.6))
        react = float(np.clip(0.55 * (sm[k] - rest) + 0.45 * share, 0.0, 1.0))
        emo = FER_LABELS[int(np.argmax(prob[k] * (w > 0)))]
        return {"react": round(react, 3), "peak_t": round(idx[k] / fps, 2), "emotion": emo,
                "face_frac": round(face_frac, 2)}
    except Exception as e:
        log.debug("reaction_score failed on %s: %s", path, e)
        return None



def face_path(video_path, *, fps: float = 6.0, max_seconds: float = 180.0) -> list[list[float]]:
    """Where the main face is in a finished (vertical) video, for Studio stickers / texts that follow the face.

    Returns [[t, x, y, size], ...] with x, y = face centre and size = face height, all as 0..1 of the frame,
    ~6 points per second, smoothed. Frames without the face are filled from their neighbours (gaps up to 1.5 s);
    an empty list = no usable face (gameplay only, no model)."""
    if cv2 is None:
        return []
    path = Path(video_path)
    try:
        yunet = ensure_models(("yunet",)).get("yunet")
        if yunet is None:
            return []
        W, H, dur = _probe(path)
        dur = min(dur or max_seconds, max_seconds)
        s = min(1.0, 640 / max(W, H))
        aw, ah = max(2, int(W * s) // 2 * 2), max(2, int(H * s) // 2 * 2)
        fsz = aw * ah * 3
        p = _run([_ffmpeg_exe(), "-v", "error", "-nostdin", "-i", str(path), "-t", f"{dur:.2f}", "-map", "0:v:0",
                  "-vf", f"fps={fps},scale={aw}:{ah}:flags=area", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                 timeout=240)
        n = len(p.stdout) // fsz
        if n < 3:
            return []
        frames = np.frombuffer(p.stdout, np.uint8, count=n * fsz).reshape(n, ah, aw, 3)
        det = cv2.FaceDetectorYN.create(str(yunet), "", (aw, ah), 0.6, 0.3, 20)
        raw: list[tuple[float, float, float] | None] = []
        prev = None
        for i in range(n):
            _, faces = det.detect(frames[i])
            box = None
            if faces is not None and len(faces):
                cand = [tuple(float(v) for v in f[:4]) for f in faces]
                cand = [b for b in cand if b[2] >= 14 and b[3] >= 14]
                if cand:
                    if prev is not None:      # keep the same face: the one nearest the last one, unless much smaller
                        big = max(b[2] * b[3] for b in cand)
                        cand = [b for b in cand if b[2] * b[3] >= 0.35 * big] or cand
                        box = min(cand, key=lambda b: (b[0] + b[2] / 2 - prev[0]) ** 2 + (b[1] + b[3] / 2 - prev[1]) ** 2)
                    else:
                        box = max(cand, key=lambda b: b[2] * b[3])
            if box is None:
                raw.append(None)
                continue
            cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
            prev = (cx, cy)
            raw.append((cx / aw, cy / ah, box[3] / ah))
        have = [i for i, r in enumerate(raw) if r is not None]
        if len(have) < max(3, 0.25 * n):
            return []
        arr = np.full((n, 3), np.nan, dtype=float)
        for i in have:
            arr[i] = raw[i]
        idx = np.arange(n)
        max_gap = int(1.5 * fps)
        for c in range(3):
            col = arr[:, c]
            ok = ~np.isnan(col)
            col[~ok] = np.interp(idx[~ok], idx[ok], col[ok])
        # drop long gaps (the face left the picture): those stretches keep the last known place
        last = -10 ** 9
        valid = np.zeros(n, dtype=bool)
        for i in range(n):
            if raw[i] is not None:
                if 0 < i - last <= max_gap + 1:
                    valid[last:i + 1] = True
                valid[i] = True
                last = i
        k = 3                                  # light smoothing (~0.5 s) so stickers glide instead of jitter
        ker = np.ones(k) / k
        sm = np.stack([np.convolve(np.pad(arr[:, c], (k // 2, k // 2), mode="edge"), ker, mode="valid")
                       for c in range(3)], axis=1)
        return [[round(i / fps, 3), round(float(sm[i, 0]), 4), round(float(sm[i, 1]), 4), round(float(sm[i, 2]), 4)]
                for i in range(n) if valid[i]]
    except Exception as e:
        log.debug("face_path failed on %s: %s", path, e)
        return []


def motion_score(video_path, *, fps: float = 6.0, max_seconds: float = 20.0) -> dict | None:
    """How much the picture suddenly changes in a short video (explosions, flashes, fast turns, scene cuts).

    Returns {"motion": 0..1, "peak_t": s, "cuts": n} or None if the video can't be read. Measured against the
    clip's own calm level, so a busy game that is always moving does not score high by itself - a burst does."""
    path = Path(video_path)
    try:
        W, H, dur = _probe(path)
        dur = min(dur or max_seconds, max_seconds)
        s = 256 / max(W, H)
        aw, ah = max(2, int(W * s) // 2 * 2), max(2, int(H * s) // 2 * 2)
        fsz = aw * ah
        p = _run([_ffmpeg_exe(), "-v", "error", "-nostdin", "-i", str(path), "-t", f"{dur:.2f}", "-map", "0:v:0",
                  "-vf", f"fps={fps},scale={aw}:{ah}:flags=area", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                 timeout=120)
        n = len(p.stdout) // fsz
        if n < 6:
            return None
        g = np.frombuffer(p.stdout, np.uint8, count=n * fsz).reshape(n, ah, aw).astype(np.float32) / 255.0
        diff = np.abs(np.diff(g, axis=0)).mean(axis=(1, 2))          # how much of the picture changed, per step
        bright = g.mean(axis=(1, 2))
        win = min(3, len(diff))
        sm = np.convolve(diff, np.ones(win) / win, mode="same")
        calm = float(np.median(diff)) + 0.01
        k = int(np.argmax(sm))
        burst = float(sm[k]) / calm                                   # x times the clip's usual change
        flash = float(np.max(np.abs(np.diff(bright)))) if len(bright) > 1 else 0.0
        cuts = int(np.sum(diff > max(0.18, 4 * calm)))
        motion = (0.55 * float(np.tanh((burst - 1.0) / 3.0)) + 0.25 * min(1.0, flash / 0.12)
                  + 0.20 * min(1.0, cuts / 3.0))
        return {"motion": round(float(np.clip(motion, 0.0, 1.0)), 3), "peak_t": round((k + 1) / fps, 2),
                "cuts": cuts}
    except Exception as e:
        log.debug("motion_score failed on %s: %s", path, e)
        return None
