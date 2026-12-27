"""
Live Edit Studio API Blueprint (`/api/review/<name>/*`) and Studio helpers/sanitizers.

Extracted from app.py so Studio routes stay modular while preserving shared state
(`BASE_GEN`, `BASE_BUSY`), test monkeypatching hooks (`captions.*`, `render.*`,
`app.*`), and host helper delegation (`read_json`, `write_json`, `current_paths`,
`current_user_id`, etc.).
"""

from __future__ import annotations

import dataclasses
import importlib
import io
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from flask import Blueprint, abort, jsonify, request, send_file

import bot
import captions
import render
import sfx
import translate

studio_bp = Blueprint("studio", __name__)

_HOST_APP = None


def bind_app(app_module) -> None:
    """Bind the host `app` module (including when app.py runs as `__main__`)."""
    global _HOST_APP
    _HOST_APP = app_module


def _app():
    if _HOST_APP is not None:
        return _HOST_APP
    mod = sys.modules.get("app")
    if mod is not None:
        return mod
    return importlib.import_module("app")


BASE_GEN: dict[tuple[str, str], int] = {}
BASE_BUSY: dict[tuple[str, str], threading.Event] = {}    # base.mp4 being made again after a save (set = done)
BASE_WAIT_S = 90.0                                          # the Studio's preview waits this long for it at most

_SMART_TITLE_LOCK = threading.Lock()

_CAPTION_SIZES = {"compact": 84, "normal": 100, "big": 116}
_TEXT_STYLES = {"impact", "yellow", "banner", "pill"}
_TEXT_POSITIONS = {"top", "center", "bottom"}
_CAPTION_POS = {"higher": -190, "normal": 0, "lower": 190}
MAX_SPEEDS = 8


def _num(v, lo: float, hi: float, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if f != f else max(lo, min(hi, f))


def _studio_title_options(m: dict) -> list[str]:
    """Saved title choices of a clip, filled up to 3 with viewer-style ones (older clips have none saved)."""
    cur = str(m.get("body", {}).get("snippet", {}).get("title", "")).replace(bot.TITLE_SUFFIX, "").strip()
    saved = [str(t) for t in (m.get("title_options") or []) if str(t).strip()]
    lang = str(m.get("language") or "en")
    if len(saved) >= 3 or lang.startswith(("zh", "yue")):
        opts = saved or ([cur] if cur else [])
    else:
        name = str(m.get("channel") or "").strip()
        name = name if 0 < len(name) <= 20 and m.get("source_type") != "local" else None
        try:
            opts = bot.title_options(name, str(m.get("kind") or ""), saved[0] if saved else cur, used=set(saved))
            opts = list(dict.fromkeys(saved + opts))[:3]
        except Exception:
            opts = saved or ([cur] if cur else [])
    if cur and cur not in opts:
        opts = [cur] + opts[:2]
    return opts


def _sanitize_finish(d: dict, prev: dict) -> dict:
    """Studio finishing look: colour adjust + filter, clip volume, background music, fades (render.apply_finish)."""
    def pick(k):
        return d[k] if k in d else prev.get(k)
    a = pick("adjust") if isinstance(pick("adjust"), dict) else {}
    flt = str(a.get("filter") or "none")
    adjust = {k: round(_num(a.get(k), -1.0, 1.0, 0.0), 2) for k in ("brightness", "contrast", "saturation")}
    adjust["filter"] = flt if flt in render.COLOR_FILTERS else "none"
    mu = pick("music") if isinstance(pick("music"), dict) else None
    music = None
    if mu and str(mu.get("id") or "").strip():
        music = {"id": re.sub(r"[^a-zA-Z0-9_\-]", "", str(mu["id"]))[:60],
                 "volume": round(_num(mu.get("volume"), 0.0, 1.5, 0.35), 2),
                 "offset": round(_num(mu.get("offset"), 0.0, 3600.0, 0.0), 2),
                 "duck": bool(mu.get("duck", True))}
    ca = pick("clean_audio")
    return {"adjust": adjust, "volume": round(_num(pick("volume"), 0.0, 2.0, 1.0), 2), "music": music,
            "fade_in": round(_num(pick("fade_in"), 0.0, 3.0, 0.0), 2),
            "fade_out": round(_num(pick("fade_out"), 0.0, 3.0, 0.0), 2),
            "clean_audio": True if ca is None else bool(ca)}


def _load_plan_full(d: dict | None):
    plan = bot.plan_from_dict(d)
    if plan is None or not d:
        return plan
    if d.get("track"):
        plan.track = [(float(p[0]), float(p[1]), float(p[2])) for p in d["track"] if len(p) >= 3]
    if d.get("track2"):
        plan.track2 = [(float(p[0]), float(p[1]), float(p[2])) for p in d["track2"] if len(p) >= 3]
    return plan


def _apply_layout_override(plan, req_layout: str):
    mode = (req_layout or "auto").strip().lower()
    if mode in ("", "auto") or mode == plan.mode:
        return plan
    if mode == "gameplay":
        return dataclasses.replace(plan, mode="gameplay", cam=None, cam2=None)
    if mode == "fullcam":
        return dataclasses.replace(plan, mode="fullcam")
    if mode == "split" and plan.cam is not None:
        return dataclasses.replace(plan, mode="split")
    if mode == "camb" and plan.cam is not None:
        return dataclasses.replace(plan, mode="camb")
    if mode == "fit":
        return dataclasses.replace(plan, mode="fit")
    if mode == "fill":
        return render.full_screen_game(plan)
    if mode == "dualcam" and plan.cam is not None and plan.cam2 is not None:
        return dataclasses.replace(plan, mode="dualcam")
    return plan


def _sanitize_zooms(raw_zooms, dur: float) -> list[dict]:
    out = []
    for z in _app()._as_list(raw_zooms)[:16]:
        if not isinstance(z, dict):
            continue
        try:
            t = max(0.0, min(max(0.0, dur - 0.1), float(z.get("t", 0.0))))
            zoom = max(1.05, min(2.2, float(z.get("zoom", 1.35))))
            in_s = max(0.06, min(3.0, float(z.get("in_s", 0.18))))
            hold_s = max(0.15, min(8.0, float(z.get("hold_s", 1.2))))
            out_s = max(0.10, min(3.0, float(z.get("out_s", 0.45))))
            fx = max(0.0, min(1.0, float(z.get("fx", 0.5))))
            fy = max(0.0, min(1.0, float(z.get("fy", 0.42))))
            tgt = str(z.get("target") or "canvas").strip().lower()
            if tgt not in ("canvas", "cam", "top", "bottom", "both", "fullcam", "gameplay", "all"):
                tgt = "canvas"
            out.append({
                "t": round(t, 2), "zoom": round(zoom, 2), "in_s": round(in_s, 2),
                "hold_s": round(hold_s, 2), "out_s": round(out_s, 2),
                "fx": round(fx, 4), "fy": round(fy, 4), "target": tgt,
                "ease": z.get("ease") if z.get("ease") in ("smooth", "snap", "linear", "bounce") else "smooth",
                **({"blur": False} if z.get("blur") is False else {}),
            })
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda c: c["t"])
    return out


def _sanitize_sfx(raw_sfx, dur: float, warnings: list[str], *, custom_dir: Path | None = None) -> list[dict]:
    out = []
    for s in _app()._as_list(raw_sfx)[:16]:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or s.get("sfx_id") or s.get("name") or "").strip().lower()
        if not sid or not sfx.sfx_path(sid, custom_dir=custom_dir):
            if sid:
                warnings.append(f"Skipped unknown sound effect '{sid}'")
            continue
        try:
            t = max(0.0, min(max(0.0, dur - 0.05), float(s.get("t", 0.0))))
            gain_db = max(-24.0, min(6.0, float(s.get("gain_db", -4.0))))
            out.append({"t": round(t, 2), "id": sid, "name": sid, "gain_db": round(gain_db, 1)})
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda c: c["t"])
    return out


def _cap_layout(v) -> str:
    v = str(v or "short").strip().lower()
    return v if v in captions.CAPTION_LAYOUTS else "short"


def _face_track(edit_dir: Path, src: Path) -> list:
    """Main face of the clip's clean preview video over time ([[t, x, y, size], ...], 0..1), cached per video."""
    a = _app()
    cache = edit_dir / "face_path.json"
    try:
        st = src.stat()
        key = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return []
    old = a.read_json(cache, {}) if cache.exists() else {}
    if old.get("key") == key and isinstance(old.get("points"), list):
        return old["points"]
    import facecam
    pts = facecam.face_path(src)
    try:
        a.write_json(cache, {"key": key, "points": pts})
    except OSError:
        pass
    return pts


def _face_at(pts: list, t: float) -> tuple[float, float] | None:
    if not pts:
        return None
    if t <= pts[0][0]:
        return pts[0][1], pts[0][2]
    for a, b in zip(pts, pts[1:]):
        if a[0] <= t <= b[0]:
            u = (t - a[0]) / max(1e-6, b[0] - a[0])
            return a[1] + (b[1] - a[1]) * u, a[2] + (b[2] - a[2]) * u
    return pts[-1][1], pts[-1][2]


def _attach_face_paths(texts: list[dict], edit_dir: Path) -> list[dict]:
    """A text / sticker with follow=True moves with the face: its x, y are where it sits at its start, and it
    keeps that distance to the face for as long as it is on screen."""
    if not any(c.get("follow") for c in texts):
        return texts
    base = edit_dir / "base.mp4"
    pts = _face_track(edit_dir, base) if base.exists() else []
    out = []
    for c in texts:
        if not c.get("follow") or not pts:
            out.append(c)
            continue
        t0, t1 = float(c["t"]), float(c["t"]) + float(c["dur"])
        f0 = _face_at(pts, t0)
        x0 = float(c.get("x", 0.5))
        y0 = float(c.get("y", (render._TEXT_POS_Y.get(c.get("pos") or "top", 320)) / 1920))
        path = []
        for q in pts:
            if t0 - 0.3 <= q[0] <= t1 + 0.3:
                path.append([q[0], round(min(1.0, max(0.0, x0 + q[1] - f0[0])), 4),
                             round(min(1.0, max(0.0, y0 + q[2] - f0[1])), 4)])
        out.append({**c, "path": path} if len(path) >= 2 else c)
    return out


def _sanitize_texts(raw_texts, dur: float) -> list[dict]:
    """Studio text overlays and stickers. A sticker is an emoji text, or {sticker: id} of the user's own image
    (resolved here to a local file; the path the client sends is never trusted)."""
    a = _app()
    out = []
    for item in a._as_list(raw_texts)[:24]:
        if not isinstance(item, dict):
            continue
        txt = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()[:80]
        sp = a.sticker_path(str(item.get("sticker") or "")) if item.get("sticker") else None
        if not txt and not sp:
            continue
        try:
            t = max(0.0, min(max(0.0, dur - 0.15), float(item.get("t", 0.0))))
            td = max(0.4, min(12.0, float(item.get("dur", 2.2))))
        except (TypeError, ValueError):
            continue
        pos = str(item.get("pos") or "top").strip().lower()
        if pos not in _TEXT_POSITIONS:
            pos = "top"
        st = str(item.get("style") or "impact").strip().lower()
        if st not in _TEXT_STYLES:
            st = "impact"
        c = {"t": round(t, 2), "dur": round(td, 2), "text": txt, "pos": pos, "style": st}
        # free placement (centre, 0..1 of the frame), size, colour and how it appears - all optional
        if item.get("x") is not None and item.get("y") is not None:
            c["x"] = round(_num(item.get("x"), 0.0, 1.0, 0.5), 4)
            c["y"] = round(_num(item.get("y"), 0.0, 1.0, 0.2), 4)
        size = round(_num(item.get("size"), 0.4, 2.6, 1.0), 2)
        if abs(size - 1.0) > 0.005:
            c["size"] = size
        col = str(item.get("color") or "").strip()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", col):
            c["color"] = col.upper()
        if item.get("anim") in ("pop", "fade", "type", "bounce", "shake", "words"):
            c["anim"] = item["anim"]
        if item.get("follow"):
            c["follow"] = True
        if item.get("auto") == "emoji":           # added by the emoji helper (so it can be taken out again)
            c["auto"] = "emoji"
        if sp:
            c["sticker"], c["image"], c["text"] = sp.stem, str(sp), ""
        out.append(c)
    out.sort(key=lambda c: c["t"])
    return out


def _shift_texts_for_trim(texts: list[dict], t0: float, t1: float) -> list[dict]:
    out = []
    span = max(0.5, t1 - t0)
    for c in texts:
        a, b = float(c["t"]), float(c["t"]) + float(c["dur"])
        na, nb = max(0.0, a - t0), min(span, b - t0)
        if nb - na < 0.2:
            continue
        nc = {**c, "t": round(na, 2), "dur": round(nb - na, 2)}
        if c.get("path"):
            nc["path"] = [[round(p[0] - t0, 3), p[1], p[2]] for p in c["path"] if na - 0.5 <= p[0] - t0 <= nb + 0.5]
        out.append(nc)
    return out


def _sanitize_speeds(raw_speeds, dur: float) -> list[dict]:
    items = []
    for s in _app()._as_list(raw_speeds)[:12]:
        if not isinstance(s, dict):
            continue
        try:
            t = max(0.0, min(max(0.0, dur - 0.25), float(s.get("t", 0.0))))
            sd = max(0.3, min(15.0, float(s.get("dur", 2.0))))
            rate = max(0.5, min(2.0, float(s.get("rate", 0.5))))
        except (TypeError, ValueError):
            continue
        if abs(rate - 1.0) < 0.04:
            continue
        items.append((t, min(dur, t + sd), round(rate, 2)))
    items.sort(key=lambda x: x[0])
    out = []
    for a, b, rate in items:
        if len(out) >= MAX_SPEEDS:
            break
        if out and a < out[-1]["t"] + out[-1]["dur"]:
            a = out[-1]["t"] + out[-1]["dur"]
        if b - a < 0.25:
            continue
        out.append({"t": round(a, 2), "dur": round(b - a, 2), "rate": rate})
    return out


def _shift_speeds_for_trim(speeds: list[dict], t0: float, t1: float) -> list[dict]:
    out = []
    span = max(0.5, t1 - t0)
    for s in speeds:
        a, b = float(s["t"]), float(s["t"]) + float(s["dur"])
        na, nb = max(0.0, a - t0), min(span, b - t0)
        if nb - na < 0.25:
            continue
        out.append({"t": round(na, 2), "dur": round(nb - na, 2), "rate": float(s["rate"])})
    return out


def _sanitize_cam_override(raw_cam) -> dict | None:
    if not isinstance(raw_cam, dict):
        return None
    try:
        x = max(0.0, min(0.92, float(raw_cam.get("x"))))
        y = max(0.0, min(0.92, float(raw_cam.get("y"))))
        w = max(0.08, min(1.0 - x, float(raw_cam.get("w"))))
        h = max(0.08, min(1.0 - y, float(raw_cam.get("h"))))
    except (TypeError, ValueError):
        return None
    return {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)}


def _apply_cam_override(plan, cam_override: dict | None, src_w: int, src_h: int):
    if not cam_override or plan is None:
        return plan
    from layout_types import Box
    sw = int(plan.src_w or src_w or 1920)
    sh = int(plan.src_h or src_h or 1080)
    bx = max(0, min(sw - 32, int(round(cam_override["x"] * sw))))
    by = max(0, min(sh - 32, int(round(cam_override["y"] * sh))))
    bw = max(32, min(sw - bx, int(round(cam_override["w"] * sw))))
    bh = max(32, min(sh - by, int(round(cam_override["h"] * sh))))
    return dataclasses.replace(
        plan, mode="split", cam=Box(bx, by, bw, bh), face=None, track=[],
        src_w=sw, src_h=sh,
    )


def _sanitize_cuts(raw, dur: float) -> list[dict]:
    return [{"t": a, "dur": round(b - a, 3)} for a, b in render.clean_cuts(_app()._as_list(raw)[:60], dur)][:40]


def _cuts_for_trim(cuts: list[dict], t0: float, t1: float) -> list[dict]:
    out = []
    for c in cuts:
        a, b = max(t0, float(c["t"])), min(t1, float(c["t"]) + float(c["dur"]))
        if b - a >= 0.1:
            out.append({"t": round(a - t0, 3), "dur": round(b - a, 3)})
    return out


def _speeds_after_cuts(speeds: list[dict], cuts: list[dict], dur: float) -> list[dict]:
    spans = render.clean_cuts(cuts, dur)
    out = []
    for s in speeds:
        a = render.time_after_cuts(float(s["t"]), spans)
        b = render.time_after_cuts(float(s["t"]) + float(s["dur"]), spans)
        if b - a >= 0.25:
            out.append({**s, "t": round(a, 2), "dur": round(b - a, 2)})
    return out


def _sanitize_game_focus(v) -> float | None:
    """Where the gameplay window sits across the original frame (0 = left edge, 1 = right edge), or None = auto."""
    try:
        return None if v is None or v == "" else round(max(0.0, min(1.0, float(v))), 4)
    except (TypeError, ValueError):
        return None


def _apply_game_focus(plan, game_focus: float | None):
    """Studio override: centre the gameplay crop at this fraction of the source width, exactly where the user put it."""
    if game_focus is None or plan is None or not plan.src_w:
        return plan
    return dataclasses.replace(plan, content_focus_x=float(game_focus) * plan.src_w,
                               debug={**(plan.debug or {}), "focus_locked": True})


def _cap_size_px(v) -> int:
    """Subtitle font size: a number from the Studio slider (px at 1080 wide), or an old Compact / Normal / Large name."""
    if isinstance(v, str) and v.strip().lower() in _CAPTION_SIZES:
        return _CAPTION_SIZES[v.strip().lower()]
    return int(round(_num(v, 60, 160, 100)))


def _cap_offset_px(v) -> int:
    """Subtitle height: px up (-) or down (+) from the layout's own spot, or an old Higher / Middle / Lower name."""
    if isinstance(v, str) and v.strip().lower() in _CAPTION_POS:
        return _CAPTION_POS[v.strip().lower()]
    return int(round(_num(v, -700, 500, 0)))


def _place_captions(geo, caption_pos):
    """Move the subtitle block up or down, but keep it inside the area the phone apps don't cover."""
    off = _cap_offset_px(caption_pos)
    if not off:
        return geo
    from layout_types import SAFE_BOTTOM, SAFE_TOP
    y = max(SAFE_TOP + 140, min(SAFE_BOTTOM - 140, int(geo.caption_y) + off))
    return dataclasses.replace(geo, caption_y=y)


def _shift_zooms_for_trim(zooms: list[dict], t0: float, t1: float) -> list[dict]:
    out = []
    span = max(0.5, t1 - t0)
    for z in zooms:
        zt = float(z["t"])
        in_s, hold_s, out_s = float(z["in_s"]), float(z["hold_s"]), float(z["out_s"])
        z_end = zt + in_s + hold_s + out_s
        if zt >= t1 - 0.05 or z_end <= t0 + 0.05:
            continue
        nt = round(max(0.0, zt - t0), 2)
        if nt >= span - 0.05:
            continue
        out.append({**z, "t": nt})
    return out


def _shift_sfx_for_trim(sfx_cues: list[dict], t0: float, t1: float) -> list[dict]:
    out = []
    for s in sfx_cues:
        st = float(s["t"])
        if t0 <= st < t1 - 0.03:
            out.append({**s, "t": round(st - t0, 2)})
    return out


@studio_bp.get("/api/review/<name>/base_video")
def api_review_base_video(name):
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        abort(404)
    base_mp4 = a.edit_dir_for(name) / "base.mp4"
    busy = BASE_BUSY.get(a._clip_key(name))
    if busy is not None:              # just saved: wait for the new preview instead of showing the old subtitles
        busy.wait(BASE_WAIT_S)
    target = base_mp4 if (base_mp4.exists() and base_mp4.stat().st_size > 1000) else mp4
    return send_file(target, mimetype="video/mp4", conditional=True)


@studio_bp.get("/api/review/<name>/scrub_audio")
def api_review_scrub_audio(name):
    """Small mono WAV of the preview (src=base) or saved (src=final) video's sound, so the Studio can play short
    bits while the playhead is dragged. Cached next to the edits; remade when the video changes."""
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        abort(404)
    edit_dir = a.edit_dir_for(name)
    src = mp4
    if request.args.get("src") != "final":
        base_mp4 = edit_dir / "base.mp4"
        busy = BASE_BUSY.get(a._clip_key(name))
        if busy is not None:
            busy.wait(BASE_WAIT_S)
        if base_mp4.exists() and base_mp4.stat().st_size > 1000:
            src = base_mp4
    try:
        st = src.stat()
    except OSError:
        abort(404)
    tag = "final" if src == mp4 else "base"
    out = edit_dir / f"scrub_{tag}_{st.st_size}_{int(st.st_mtime)}.wav"
    if not out.exists():
        edit_dir.mkdir(parents=True, exist_ok=True)
        for old in edit_dir.glob(f"scrub_{tag}_*.wav"):
            bot.safe_unlink(old)
        tmp = edit_dir / f"scrub.{uuid.uuid4().hex[:6]}.tmp.wav"
        try:
            ff = render._find_tool("ffmpeg")
            r = subprocess.run([ff, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(src), "-t", "600",
                                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(tmp)],
                               capture_output=True, creationflags=a.NO_WINDOW, timeout=60)
            if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 100:
                bot.safe_unlink(tmp)
                return jsonify(error="This video has no sound"), 404
            os.replace(tmp, out)
        except Exception as e:
            bot.safe_unlink(tmp)
            a.log.warning("Scrub audio failed for %s: %s", name, e)
            return jsonify(error="Could not read the sound"), 500
    return send_file(out, mimetype="audio/wav", conditional=True, max_age=0)


@studio_bp.get("/api/review/<name>/face_path")
def api_review_face_path(name):
    """Where the streamer's face is over the clip (for stickers and texts that follow the face)."""
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    edit_dir = a.edit_dir_for(name)
    base = edit_dir / "base.mp4"
    ck = a._clip_key(name, a.current_user_id())
    with a.lock:
        busy = BASE_BUSY.get(ck)
    if busy is not None:
        busy.wait(BASE_WAIT_S)
    src = base if base.exists() else mp4
    edit_dir.mkdir(parents=True, exist_ok=True)
    pts = _face_track(edit_dir, src)
    return jsonify(points=pts, found=bool(pts))


@studio_bp.get("/api/review/<name>/waveform")
def api_review_waveform(name):
    """Lightweight cached 120-bar audio energy waveform for the Live Edit timeline."""
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    edit_dir = a.edit_dir_for(name)
    base_mp4 = edit_dir / "base.mp4"
    raw_mp4 = edit_dir / "raw.mp4"
    src = base_mp4 if (base_mp4.exists() and base_mp4.stat().st_size > 1000) else (raw_mp4 if raw_mp4.exists() else mp4)
    try:
        st = src.stat()
        sig = f"{src.name}:{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return jsonify(bars=[0.1] * 80, duration=0.0)
    cache = edit_dir / "waveform.json"
    cached = a.read_json(cache, {})
    if cached.get("sig") == sig and isinstance(cached.get("bars"), list):
        return jsonify(bars=cached["bars"], duration=cached.get("duration", 0.0))
    try:
        import numpy as np
        ff = render._find_tool("ffmpeg")
        cmd = [ff, "-hide_banner", "-nostdin", "-v", "error", "-i", str(src),
               "-t", "120", "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
        r = subprocess.run(cmd, capture_output=True, creationflags=a.NO_WINDOW, timeout=20)
        n_bars = 120
        if r.returncode != 0 or len(r.stdout) < 400:
            bars, dur = [0.08] * n_bars, 0.0
        else:
            x = np.frombuffer(r.stdout, dtype="<i2").astype(np.float32) / 32768.0
            dur = round(len(x) / 8000.0, 2)
            chunks = np.array_split(x, n_bars)
            rms = np.array([float(np.sqrt(np.mean(c * c))) if len(c) else 0.0 for c in chunks], dtype=np.float32)
            scale = float(np.percentile(rms, 98)) if len(rms) else 1.0
            if scale < 1e-4:
                scale = max(float(rms.max()), 1e-4)
            norm = np.clip(rms / scale, 0.0, 1.0) ** 0.72
            bars = [round(max(0.05, float(v)), 3) for v in norm]
        edit_dir.mkdir(parents=True, exist_ok=True)
        a.write_json(cache, {"sig": sig, "bars": bars, "duration": dur})
        return jsonify(bars=bars, duration=dur)
    except Exception as e:
        a.log.warning("Waveform decode failed for %s: %s", name, e)
        return jsonify(bars=[0.1] * 120, duration=0.0)


@studio_bp.post("/api/review/<name>/framing")
def api_review_framing(name):
    """Preview for the Studio: which part of the original frame becomes the camera panel and the gameplay panel
    with the given layout / camera box / gameplay position (fractions of the source frame)."""
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    edit_dir = a.edit_dir_for(name)
    plan_data = a.read_json(edit_dir / "plan.json", {})
    plan_obj = _load_plan_full(plan_data) if plan_data else None
    if plan_obj is None or not plan_obj.src_w:
        return jsonify(error="This clip can't be re-framed"), 409
    d = a._json_body()
    plan2 = _apply_cam_override(plan_obj, _sanitize_cam_override(d.get("cam_override")), 0, 0)
    plan2 = _apply_layout_override(plan2, str(d.get("layout") or "auto").strip().lower())
    plan2 = _apply_game_focus(plan2, _sanitize_game_focus(d.get("game_focus_x")))
    try:
        pc = render.preview_crops(plan2, split_bg=bool(d.get("split_bg")))
    except Exception as e:
        return jsonify(error=a._safe_error("Preview failed", e)), 500
    sw, sh = float(pc["src_w"] or 1), float(pc["src_h"] or 1)

    def norm(b):
        return None if not b else {"x": round(b[0] / sw, 4), "y": round(b[1] / sh, 4),
                                    "w": round(b[2] / sw, 4), "h": round(b[3] / sh, 4)}

    mode = "fill" if (plan2.debug or {}).get("full_screen_game") and not d.get("split_bg") else pc["mode"]
    return jsonify(mode=mode, cam=norm(pc["cam"]), cam2=norm(pc["cam2"]), content=norm(pc["content"]))


@studio_bp.get("/api/review/<name>/raw_frame")
def api_review_raw_frame(name):
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        abort(404)
    edit_dir = a.edit_dir_for(name)
    raw_mp4 = edit_dir / "raw.mp4"
    if not raw_mp4.exists():
        abort(404)
    try:
        raw_t = request.args.get("t")
        want_t = None if raw_t in (None, "") else max(0.0, float(raw_t))
        if want_t is not None and not math.isfinite(want_t):
            want_t = None
    except ValueError:
        want_t = None
    try:
        try:
            pr = render.probe(raw_mp4)
            dur = float(pr.get("v_duration") or pr.get("duration") or 2.0)
        except Exception:
            dur = 2.0
        seek = max(0.0, min(dur * 0.25, max(0.0, dur - 0.3)))
        if want_t is not None:
            seek = max(0.0, min(want_t, max(0.0, dur - 0.3)))
        jpg = edit_dir / ("raw_frame.jpg" if want_t is None else f"raw_frame_{int(round(seek * 2))}.jpg")
        if not jpg.exists() or jpg.stat().st_size < 1000 or jpg.stat().st_mtime < raw_mp4.stat().st_mtime:
            tmp_jpg = edit_dir / f"raw_frame.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
            cmd = [render._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-y",
                   "-ss", f"{seek:.2f}", "-i", str(raw_mp4), "-frames:v", "1", "-q:v", "3", str(tmp_jpg)]
            r = subprocess.run(cmd, capture_output=True, creationflags=a.NO_WINDOW, timeout=15)
            if r.returncode != 0 or not tmp_jpg.exists() or tmp_jpg.stat().st_size < 500:
                bot.safe_unlink(tmp_jpg)
                abort(500)
            os.replace(tmp_jpg, jpg)
            cached = sorted(edit_dir.glob("raw_frame_*.jpg"), key=lambda p: p.stat().st_mtime)
            for old in cached[:-40]:
                bot.safe_unlink(old)
        data = jpg.read_bytes()
    except OSError:
        abort(500)
    return send_file(io.BytesIO(data), mimetype="image/jpeg")


@studio_bp.get("/api/review/<name>/poster")
def api_review_poster(name):
    a = _app()
    mp4, _ = a.clip_paths(name)
    if not mp4.exists():
        abort(404)
    edit_dir = a.edit_dir_for(name)
    jpg = edit_dir / "poster.jpg"
    try:
        edit_dir.mkdir(parents=True, exist_ok=True)
        if not jpg.exists() or jpg.stat().st_size < 500 or jpg.stat().st_mtime < mp4.stat().st_mtime:
            try:
                pr = render.probe(mp4)
                dur = float(pr.get("v_duration") or pr.get("duration") or 2.0)
            except Exception:
                dur = 2.0
            seek = max(0.0, min(dur * 0.25, max(0.0, dur - 0.3)))
            tmp_jpg = edit_dir / f"poster.{os.getpid()}.{threading.get_ident()}.tmp.jpg"
            cmd = [render._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-y",
                   "-ss", f"{seek:.2f}", "-i", str(mp4), "-frames:v", "1",
                   "-vf", "scale=240:-2", "-q:v", "4", str(tmp_jpg)]
            r = subprocess.run(cmd, capture_output=True, creationflags=a.NO_WINDOW, timeout=15)
            if r.returncode != 0 or not tmp_jpg.exists() or tmp_jpg.stat().st_size < 400:
                bot.safe_unlink(tmp_jpg)
                abort(500)
            os.replace(tmp_jpg, jpg)
        data = jpg.read_bytes()
    except OSError:
        abort(500)
    return send_file(io.BytesIO(data), mimetype="image/jpeg")


@studio_bp.post("/api/review/<name>/transcribe")
def api_review_transcribe(name):
    a = _app()
    rl = a._check_rate_limit("transcribe", 6, 60.0)
    if rl is not None:
        return rl
    mp4, meta_p = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    if not a._TRANSCRIBE_SEM.acquire(timeout=90.0):
        return jsonify(error="Server transcription queue is busy — try again in a moment"), 503
    try:
        m = a.read_json(meta_p, {})
        edit_dir = a.edit_dir_for(name)
        edit_dir.mkdir(parents=True, exist_ok=True)
        raw_mp4 = edit_dir / "raw.mp4"
        base_mp4 = edit_dir / "base.mp4"
        tr_file = edit_dir / "transcript.json"
        src = raw_mp4 if raw_mp4.exists() else (base_mp4 if base_mp4.exists() else mp4)
        cfg = bot.load_user_config(a.current_paths().config_file)
        model_name = str(cfg.get("CAPTION_MODEL") or "large-v3-turbo").strip()
        body = a._json_body()
        if "language" in body:            # the Studio's "Redo subtitles": "" = detect again, else that language
            lang_hint = re.sub(r"[^a-z-]", "", str(body.get("language") or "").lower())[:8] or None
        else:
            lang_hint = str(cfg.get("CAPTION_LANGUAGE") or m.get("language") or "").strip() or None
        fixes = captions.parse_word_fixes(cfg.get("CAPTION_FIXES"))
        vocab = ", ".join(x for x in [str(cfg.get("CUSTOM_VOCAB") or ""), *dict.fromkeys(b for _, b in fixes)] if x)
        tr = captions.transcribe(src, model=model_name, language=lang_hint, hotwords=vocab or None)
        tr.words = captions.apply_word_fixes(tr.words, fixes)
        want_en = bool(body.get("english")) if "english" in body else bool(cfg.get("CAPTIONS_ENGLISH"))
        translated = None
        if want_en and tr.words and not translate.is_english(tr.language):
            en_words = translate.to_english(tr.words, tr.language, context=str(m.get("title") or ""))
            translated = bool(en_words)
            if en_words:
                tr.words, tr.language, tr.script = en_words, "en", "latin"
        words_out = [
            {"start": round(float(w.start), 3), "end": round(float(w.end), 3),
             "text": str(w.text), "prob": round(float(getattr(w, "prob", 1.0)), 3)}
            for w in (tr.words or []) if str(w.text).strip()
        ]
        tr_data = a.read_json(tr_file, {})
        tr_data["words"] = words_out
        tr_data["language"] = tr.language or "en"
        tr_data["script"] = tr.script or "latin"
        tr_data["base_stale"] = True      # base.mp4 still shows the old words: the next save makes it again
        a.write_json(tr_file, tr_data)
        return jsonify({
            "ok": True,
            "words": words_out,
            "language": tr_data["language"],
            "script": tr_data["script"],
            **({"translated": translated} if translated is not None else {}),
        })
    except Exception as e:
        a.log.exception("On-demand transcribe failed for %s", name)
        return jsonify(error=a._safe_error("Transcription failed", e)), 500
    finally:
        a._TRANSCRIBE_SEM.release()
        a._free_whisper_later()


@studio_bp.post("/api/review/<name>/smart-titles")
def api_review_smart_titles(name):
    """Titles, hook and Ranking label written from what the clip is about (clipcopy.py: the small local model
    understands the clip, fixed patterns write the copy). Saves them on the clip and returns the Studio's options."""
    a = _app()
    rl = a._check_rate_limit("smart_titles", 20, 60.0)
    if rl is not None:
        return rl
    mp4, meta_p = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    import clipcopy
    import llm
    if not llm.available():
        return jsonify(error="The title model isn't installed on this computer"), 409
    if not _SMART_TITLE_LOCK.acquire(timeout=120.0):
        return jsonify(error="Busy writing other titles, try again in a moment"), 503
    try:
        m = a.read_json(meta_p, {})
        edit_dir = a.edit_dir_for(name)
        tr = a.read_json(edit_dir / "transcript.json", {})
        words = tr.get("words") if isinstance(tr, dict) else tr
        text = " ".join(str(w.get("text") or "").strip() for w in (words or []) if isinstance(w, dict))
        raw = edit_dir / "raw.mp4"
        frames = bot.clip_frames(raw if raw.exists() else mp4) if len(text.split()) < 4 and llm.has_vision() else None
        chn = str(m.get("channel") or "").strip()
        chn = chn if 0 < len(chn) <= 20 and m.get("source_type") != "local" else None
        cur = str(m.get("body", {}).get("snippet", {}).get("title", "")).replace(bot.TITLE_SUFFIX, "").strip()
        out = clipcopy.for_clip(text, name=chn, stream_title=str(m.get("stream_title") or ""),
                                kind=str(m.get("kind") or ""), frames=frames, used={cur} if cur else set())
        if not out:
            return jsonify(error="Couldn't tell what this clip is about"), 422
        m["title_options"] = list(dict.fromkeys(out["titles"] + [t for t in (m.get("title_options") or [])
                                                                  if t not in out["titles"]]))[:4]
        m["label"] = out["label"] or m.get("label") or ""
        m["about"] = out["about"]
        a.write_json(meta_p, m)
        return jsonify(ok=True, titles=out["titles"], hook=out["hook"], label=m["label"],
                       title_options=_studio_title_options(m))
    except Exception as e:
        a.log.exception("Smart titles failed for %s", name)
        return jsonify(error=a._safe_error("Couldn't write titles", e)), 500
    finally:
        _SMART_TITLE_LOCK.release()


@studio_bp.get("/api/review/<name>/edit")
def api_review_edit_info(name):
    a = _app()
    mp4, meta_p = a.clip_paths(name)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    m = a.read_json(meta_p, {})
    edit_dir = a.edit_dir_for(name)
    edits = a.read_json(edit_dir / "edits.json", {})
    plan_data = a.read_json(edit_dir / "plan.json", {})
    tr_data = a.read_json(edit_dir / "transcript.json", {})
    raw_mp4 = edit_dir / "raw.mp4"
    has_raw = raw_mp4.exists() and bool(plan_data)

    # Snapshot clean base video once when no effects have been baked yet so Live Preview never doubles effects
    base_mp4 = edit_dir / "base.mp4"
    if (not base_mp4.exists() and not edits.get("zooms") and not edits.get("sfx")
            and not edits.get("text_overlays") and not edits.get("speeds") and not edits.get("cuts")
            and not edits.get("hits") and not edits.get("freezes")
            and not edits.get("trim_start") and not edits.get("trim_end")
            and not edits.get("finished")):
        try:
            edit_dir.mkdir(parents=True, exist_ok=True)
            tmp_b = edit_dir / f"base.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
            shutil.copyfile(mp4, tmp_b)
            os.replace(tmp_b, base_mp4)
        except OSError:
            pass

    probe_src = base_mp4 if base_mp4.exists() else (raw_mp4 if raw_mp4.exists() else mp4)
    try:
        pr = render.probe(probe_src)
        dur = float(pr.get("v_duration") or pr.get("duration") or 0.0)
    except Exception:
        dur = 0.0
    if dur <= 0.1 and m.get("start") is not None and m.get("end") is not None:
        dur = max(1.0, float(m["end"]) - float(m["start"]))

    trim_start = max(0.0, min(max(0.0, dur - 1.0), float(edits.get("trim_start") or 0.0)))
    raw_te = edits.get("trim_end")
    trim_end = dur if (raw_te is None or float(raw_te) <= 0) else min(dur, max(trim_start + 1.0, float(raw_te)))

    peak_rel = None
    if m.get("offset") is not None and m.get("start") is not None:
        try:
            peak_rel = round(max(0.0, min(dur, float(m["offset"]) - float(m["start"]))), 2)
        except (TypeError, ValueError):
            peak_rel = None

    auto_cam_norm = None
    if has_raw and isinstance(plan_data.get("cam"), dict):
        sw = float(plan_data.get("src_w") or 0)
        sh = float(plan_data.get("src_h") or 0)
        if sw > 0 and sh > 0:
            cb = plan_data["cam"]
            auto_cam_norm = {
                "x": round(max(0.0, min(1.0, float(cb.get("x", 0)) / sw)), 4),
                "y": round(max(0.0, min(1.0, float(cb.get("y", 0)) / sh)), 4),
                "w": round(max(0.05, min(1.0, float(cb.get("w", 0)) / sw)), 4),
                "h": round(max(0.05, min(1.0, float(cb.get("h", 0)) / sh)), 4),
            }

    cam_override = _sanitize_cam_override(edits.get("cam_override"))
    avail_layouts = ["auto"]
    if has_raw:
        if plan_data.get("cam") and plan_data.get("cam2"):
            avail_layouts.append("dualcam")
        if plan_data.get("cam") or cam_override:
            avail_layouts += ["split", "camb"]
        avail_layouts += ["fullcam", "gameplay", "fill", "fit"]

    cap_y = {}
    try:
        from layout_types import SAFE_BOTTOM, SAFE_TOP, LayoutPlan
        has_bg = bool(edits.get("split_bg_video"))
        if has_raw:
            base_plan = _apply_cam_override(_load_plan_full(plan_data), cam_override, 0, 0)
            for lay in avail_layouts:
                try:
                    g = render.layout_geometry(_apply_layout_override(base_plan, lay), split_bg=has_bg)
                    cap_y[lay] = int(g.caption_y)
                except Exception:
                    pass
        else:
            g = render.layout_geometry(LayoutPlan(mode=m.get("layout") or "fullcam", src_w=1080, src_h=1920),
                                       split_bg=has_bg)
            cap_y["auto"] = int(g.caption_y)
        cap_bounds = [SAFE_TOP + 140, SAFE_BOTTOM - 140]
    except Exception:
        cap_bounds = [400, 1500]
    ver = int((m.get("edited_at") or m.get("created") or time.time()) * 1000)
    return jsonify({
        "name": name,
        "caption_y": cap_y,
        "caption_bounds": cap_bounds,
        "title": m.get("body", {}).get("snippet", {}).get("title", "") or name,
        "channel": m.get("channel") or "",
        "duration": round(dur, 2),
        "trim_start": round(trim_start, 2),
        "trim_end": round(trim_end, 2),
        "peak_rel": peak_rel,
        "hype_kind": m.get("kind") or "",
        "hype_score": m.get("score"),
        "features": m.get("features") or {},
        "title_options": _studio_title_options(m),
        "video_url": f"/api/review/{name}/video?v={ver}",
        "base_video_url": f"/api/review/{name}/base_video?v={ver}",
        "raw_frame_url": f"/api/review/{name}/raw_frame?v={ver}" if has_raw else "",
        "has_raw": has_raw,
        "has_clean_base": base_mp4.exists(),
        "layout": edits.get("layout") or m.get("layout") or "auto",
        "detected_layout": plan_data.get("mode") or m.get("layout") or "gameplay",
        "available_layouts": avail_layouts,
        "auto_cam_norm": auto_cam_norm,
        "cam_override": cam_override,
        "game_focus_x": _sanitize_game_focus(edits.get("game_focus_x")),
        "cuts": edits.get("cuts") or [],
        "caption_pos": _cap_offset_px(edits.get("caption_pos")),
        "language": tr_data.get("language") or m.get("language") or "",
        "caption_style": edits.get("caption_style") or m.get("caption_style") or "classic",
        "captions_enabled": bool(edits.get("captions_enabled", True)),
        "caption_size": _cap_size_px(edits.get("caption_size")),
        "caption_layout": _cap_layout(edits.get("caption_layout")),
        "caption_keywords": bool(edits.get("caption_keywords")),
        "edited": bool(edits),
        "hook_text": edits.get("hook_text") or "",
        "split_bg_video": edits.get("split_bg_video") if "split_bg_video" in edits else (m.get("split_bg_video") or ""),
        "output_quality": edits.get("output_quality") or m.get("output_quality") or "1080p60",
        "watermark": bool(m.get("watermark")),
        "zooms": edits.get("zooms") or [],
        "sfx": edits.get("sfx") or [],
        "text_overlays": edits.get("text_overlays") or [],
        "speeds": edits.get("speeds") or [],
        "hits": edits.get("hits") or [],
        "freezes": edits.get("freezes") or [],
        **_sanitize_finish({}, edits),
        "words": tr_data.get("words") or [],
        "script": tr_data.get("script") or "latin",
    })


@studio_bp.post("/api/review/<name>/render")
def api_review_render(name):
    a = _app()
    rl = a._check_rate_limit("render", 12, 60.0)
    if rl is not None:
        return rl
    uid = a.current_user_id()
    u_paths = a.current_paths(uid)
    mp4, meta_p = a.clip_paths(name, user_id=uid)
    a._learn(name, "edit", uid=uid)
    if not mp4.exists():
        return jsonify(error="Clip not found"), 404
    ck = a._clip_key(name, uid)
    if not a._RENDER_SEM.acquire(timeout=90.0):
        return jsonify(error="Server render queue is busy — try again in a moment"), 503
    acquired_render = False
    with a.lock:
        if ck in a.RENDERING:
            a._RENDER_SEM.release()
            return jsonify(error="This clip is already re-rendering"), 409
        a.RENDERING.add(ck)
        acquired_render = True
        BASE_GEN[ck] = BASE_GEN.get(ck, 0) + 1
        my_gen = BASE_GEN[ck]

    try:
        from layout_types import Transcript, Word

        d = a._json_body()
        m = a.read_json(meta_p, {})
        edit_dir = a.edit_dir_for(name, user_id=uid)
        edit_dir.mkdir(parents=True, exist_ok=True)
        raw_mp4 = edit_dir / "raw.mp4"
        base_mp4 = edit_dir / "base.mp4"
        plan_file = edit_dir / "plan.json"
        tr_file = edit_dir / "transcript.json"
        edits_file = edit_dir / "edits.json"
        prev_edits = a.read_json(edits_file, {})

        dur_src = raw_mp4 if raw_mp4.exists() else (base_mp4 if base_mp4.exists() else mp4)
        pr: dict = {}
        try:
            pr = render.probe(dur_src)
            dur = float(pr.get("v_duration") or pr.get("duration") or 30.0)
        except Exception:
            dur = 30.0

        # Non-destructive trim bounds (saved in full-clip coordinates; shifted only at FFmpeg render time)
        try:
            trim_start = max(0.0, min(max(0.0, dur - 1.0), float(d.get("trim_start", prev_edits.get("trim_start", 0.0)) or 0.0)))
        except (TypeError, ValueError):
            trim_start = 0.0
        raw_te = d.get("trim_end") if "trim_end" in d else prev_edits.get("trim_end")
        try:
            trim_end = dur if (raw_te is None or float(raw_te) <= 0) else min(dur, float(raw_te))
        except (TypeError, ValueError):
            trim_end = dur
        if trim_end - trim_start < 1.0:
            trim_start, trim_end = 0.0, dur
        trim_dur = max(1.0, trim_end - trim_start)
        trimmed = (trim_start > 0.03) or (trim_end < dur - 0.03)

        warnings: list[str] = []
        raw_zooms = d["zooms"] if "zooms" in d else prev_edits.get("zooms")
        zooms = _sanitize_zooms(raw_zooms, dur)
        raw_sfx = d["sfx"] if "sfx" in d else prev_edits.get("sfx")
        sfx_cues = _sanitize_sfx(raw_sfx, dur, warnings, custom_dir=u_paths.sfx_custom_dir)
        raw_texts = d.get("text_overlays") if "text_overlays" in d else prev_edits.get("text_overlays")
        text_overlays = _sanitize_texts(raw_texts, dur)
        raw_speeds = d.get("speeds") if "speeds" in d else prev_edits.get("speeds")
        speeds = _sanitize_speeds(raw_speeds, dur)
        hits = render.clean_hits(d.get("hits") if "hits" in d else prev_edits.get("hits"), dur)
        freezes = render.clean_freezes(d.get("freezes") if "freezes" in d else prev_edits.get("freezes"), dur)
        cuts = _sanitize_cuts(d["cuts"] if "cuts" in d else prev_edits.get("cuts"), dur)
        cam_override = (_sanitize_cam_override(d.get("cam_override")) if "cam_override" in d
                        else _sanitize_cam_override(prev_edits.get("cam_override")))
        game_focus = _sanitize_game_focus(d["game_focus_x"] if "game_focus_x" in d else prev_edits.get("game_focus_x"))
        caption_pos = _cap_offset_px(d["caption_pos"] if "caption_pos" in d else prev_edits.get("caption_pos"))

        r_zooms = _shift_zooms_for_trim(zooms, trim_start, trim_end) if trimmed else zooms
        r_sfx = _shift_sfx_for_trim(sfx_cues, trim_start, trim_end) if trimmed else sfx_cues
        f_texts = _attach_face_paths(text_overlays, a.edit_dir_for(name, user_id=uid))
        r_texts = _shift_texts_for_trim(f_texts, trim_start, trim_end) if trimmed else f_texts
        r_speeds = _shift_speeds_for_trim(speeds, trim_start, trim_end) if trimmed else speeds
        r_hits = ([{**h, "t": round(h["t"] - trim_start, 3)} for h in hits if trim_start <= h["t"] < trim_end - 0.05]
                  if trimmed else hits)
        r_freezes = ([{**f, "t": round(f["t"] - trim_start, 3)} for f in freezes if trim_start + 0.05 < f["t"] < trim_end - 0.05]
                     if trimmed else freezes)
        r_cuts = _cuts_for_trim(cuts, trim_start, trim_end) if trimmed else cuts

        req_style = str(d.get("caption_style") or prev_edits.get("caption_style") or m.get("caption_style") or "classic").strip().lower()
        if req_style not in captions.STYLE_PRESETS:
            req_style = "classic"

        captions_enabled = bool(d.get("captions_enabled", prev_edits.get("captions_enabled", True)))
        caption_size = _cap_size_px(d["caption_size"] if "caption_size" in d else prev_edits.get("caption_size"))
        caption_layout = _cap_layout(d["caption_layout"] if "caption_layout" in d else prev_edits.get("caption_layout"))
        caption_keywords = bool(d["caption_keywords"] if "caption_keywords" in d else prev_edits.get("caption_keywords"))

        req_layout = str(d.get("layout") or prev_edits.get("layout") or "auto").strip().lower()
        hook_text = str(d.get("hook_text") if "hook_text" in d else (prev_edits.get("hook_text") or "")).strip()[:120]
        req_bg = str(d.get("split_bg_video") if "split_bg_video" in d else (prev_edits.get("split_bg_video") or m.get("split_bg_video") or "")).strip()
        bg_path = bot.resolve_background_path(req_bg, bg_dir=u_paths.backgrounds_dir)
        out_quality = "1080p60"
        wm_text = None                     # clips from older versions' Free plan lose their watermark when saved again

        plan_data = a.read_json(plan_file, {}) if plan_file.exists() else {}
        tr_data = a.read_json(tr_file, {}) if tr_file.exists() else {}
        words_changed = False
        redone_subs = bool(tr_data.get("base_stale"))      # "Redo subtitles" since base.mp4 was made
        if isinstance(d.get("words"), list):
            clean_words = []
            for w in d["words"][:2000]:
                if not isinstance(w, dict):
                    continue
                txt = str(w.get("text") or "").strip()
                if not txt:
                    continue
                try:
                    raw_s = float(w.get("start", 0.0))
                    raw_e = float(w.get("end", raw_s + 0.25))
                    raw_p = float(w.get("prob", 1.0))
                    if not (math.isfinite(raw_s) and math.isfinite(raw_e) and math.isfinite(raw_p)):
                        continue
                    ws = max(0.0, raw_s)
                    we = max(ws + 0.04, raw_e)
                    wp = max(0.0, min(1.0, raw_p))
                except (TypeError, ValueError):
                    continue
                clean_words.append({"start": round(ws, 3), "end": round(we, 3), "text": txt, "prob": round(wp, 3)})
            if clean_words != (tr_data.get("words") or []):
                tr_data["words"] = clean_words
                words_changed = True
                a.write_json(tr_file, tr_data)

        rinfo: dict = {}
        final_layout = m.get("layout") or "gameplay"
        plan_obj = _load_plan_full(plan_data) if (raw_mp4.exists() and plan_data) else None

        if raw_mp4.exists() and plan_obj is not None:
            # Snapshot original clean base before overwriting if still missing
            if (not base_mp4.exists() and not prev_edits.get("zooms") and not prev_edits.get("sfx")
                    and not prev_edits.get("text_overlays") and not prev_edits.get("speeds") and not prev_edits.get("hits")
                    and not prev_edits.get("freezes")
                    and not prev_edits.get("cuts") and not prev_edits.get("finished")
                    and not prev_edits.get("trim_start") and not prev_edits.get("trim_end")):
                try:
                    shutil.copyfile(mp4, base_mp4)
                except OSError:
                    pass
            plan_with_cam = _apply_cam_override(plan_obj, cam_override, int(pr.get("w") or 0), int(pr.get("h") or 0))
            used_plan = _apply_game_focus(_apply_layout_override(plan_with_cam, req_layout), game_focus)
            geo = render.layout_geometry(used_plan, split_bg=(bg_path is not None))
            final_layout = geo.mode
            geo = _place_captions(geo, caption_pos)

            ass_tmp: Path | None = None
            base_ass_bytes: bytes | None = None
            try:
                prof = tr_data.get("profile") or {}
                base_st = dict(prof.get("style") or {})
                if "uppercase" in prof:
                    base_st.setdefault("uppercase", prof["uppercase"])
                ass_style = {**base_st, **captions.style_preset(req_style)} if req_style != "classic" else dict(base_st)
                ass_style["font_size"] = caption_size
                ass_style["layout"], ass_style["keywords"] = caption_layout, caption_keywords

                full_words = [Word(start=float(w["start"]), end=float(w["end"]), text=str(w["text"]),
                                   prob=float(w.get("prob", 1.0))) for w in (tr_data.get("words") or []) if w.get("text")]
                if captions_enabled and full_words:
                    if trimmed:
                        ren_words = []
                        for w in full_words:
                            if w.end <= trim_start + 0.02 or w.start >= trim_end - 0.02:
                                continue
                            ns = max(0.0, w.start - trim_start)
                            ne = min(trim_dur, w.end - trim_start)
                            if ne - ns >= 0.04:
                                ren_words.append(Word(start=round(ns, 3), end=round(ne, 3), text=w.text, prob=w.prob))
                    else:
                        ren_words = full_words
                    if ren_words:
                        tr_ren = Transcript(language=str(tr_data.get("language") or "en"), words=ren_words,
                                            script=str(tr_data.get("script") or "latin"))
                        fd, tmp_name = tempfile.mkstemp(prefix="flickcut_edit_", suffix=".ass", dir=str(edit_dir))
                        os.close(fd)
                        ass_tmp = Path(tmp_name)
                        captions.build_ass(tr_ren, ass_tmp, geo, style=ass_style)
                        if not trimmed:
                            base_ass_bytes = ass_tmp.read_bytes()
                    if trimmed:
                        # Build full un-shifted ASS for background base.mp4 refresh
                        fd_b, tn_b = tempfile.mkstemp(prefix="flickcut_bass_", suffix=".ass", dir=str(edit_dir))
                        os.close(fd_b)
                        bp = Path(tn_b)
                        try:
                            tr_full = Transcript(language=str(tr_data.get("language") or "en"), words=full_words,
                                                 script=str(tr_data.get("script") or "latin"))
                            captions.build_ass(tr_full, bp, geo, style=ass_style)
                            base_ass_bytes = bp.read_bytes()
                        finally:
                            bot.safe_unlink(bp)

                render.render_short(
                    raw_mp4, used_plan, mp4,
                    ass_path=ass_tmp,
                    hook_text=(hook_text or None) if geo.mode in ("gameplay", "fit") else None,
                    watermark=wm_text,
                    zooms=r_zooms or None,
                    sfx=r_sfx or None,
                    text_overlays=r_texts or None,
                    split_bg_path=bg_path,
                    sfx_custom_dir=u_paths.sfx_custom_dir,
                    out_quality=out_quality,
                    encoder="auto",
                    start=trim_start if trimmed else 0.0,
                    duration=trim_dur if trimmed else None,
                    track_timebase="source",
                    info=rinfo,
                )
            finally:
                if ass_tmp:
                    bot.safe_unlink(ass_tmp)

            base_dirty = (
                words_changed
                or redone_subs
                or bool(d.get("burn_extra_captions"))
                or req_style != (prev_edits.get("caption_style") or m.get("caption_style") or "classic")
                or captions_enabled != bool(prev_edits.get("captions_enabled", True))
                or caption_size != _cap_size_px(prev_edits.get("caption_size"))
                or caption_layout != _cap_layout(prev_edits.get("caption_layout"))
                or caption_keywords != bool(prev_edits.get("caption_keywords"))
                or req_layout != (prev_edits.get("layout") or m.get("layout") or "auto")
                or cam_override != _sanitize_cam_override(prev_edits.get("cam_override"))
                or game_focus != _sanitize_game_focus(prev_edits.get("game_focus_x"))
                or caption_pos != _cap_offset_px(prev_edits.get("caption_pos"))
                or hook_text != (prev_edits.get("hook_text") or "")
                or req_bg != (prev_edits.get("split_bg_video") or m.get("split_bg_video") or "")
            )
            if not trimmed and not r_zooms and not r_sfx and not r_texts:
                tmp_b = edit_dir / f"base.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                shutil.copyfile(mp4, tmp_b)
                os.replace(tmp_b, base_mp4)
                with a.lock:
                    BASE_BUSY.pop(ck, None)           # an older refresh still running is thrown away (BASE_GEN)
            elif base_dirty or not base_mp4.exists():
                # Keep full-duration Live Edit preview base synced without delaying response or racing with /reject
                done_evt = threading.Event()
                with a.lock:
                    BASE_BUSY[ck] = done_evt          # the preview video route waits for this (BASE_WAIT_S)

                def _refresh_base(clip_ck=ck, gen=my_gen, p_raw=raw_mp4, p_plan=used_plan, p_base=base_mp4,
                                  p_ass_b=base_ass_bytes, p_bg=bg_path, p_qual=out_quality, p_rdir=u_paths.review_dir,
                                  p_hook=(hook_text or None) if geo.mode in ("gameplay", "fit") else None, p_wm=wm_text,
                                  p_done=done_evt, app_mod=a):
                    a_p = None
                    tmp_out_b = None
                    try:
                        with app_mod.lock:
                            if BASE_GEN.get(clip_ck) != gen:
                                return
                        if not p_raw.exists() or not p_base.parent.exists():
                            return
                        if p_ass_b:
                            fd2, tn2 = tempfile.mkstemp(prefix="flickcut_base_", suffix=".ass", dir=str(p_base.parent))
                            os.close(fd2)
                            a_p = Path(tn2)
                            a_p.write_bytes(p_ass_b)
                        tmp_out_b = p_base.parent / f"base.{uuid.uuid4().hex[:6]}.mp4"
                        render.render_short(p_raw, p_plan, tmp_out_b, ass_path=a_p, hook_text=p_hook,
                                            watermark=p_wm, zooms=None, sfx=None, split_bg_path=p_bg,
                                            out_quality=p_qual, encoder="auto", track_timebase="source")
                        with app_mod.lock:
                            still_valid = (BASE_GEN.get(clip_ck) == gen and p_base.parent.exists())
                        if still_valid and tmp_out_b.exists():
                            os.replace(tmp_out_b, p_base)
                        elif tmp_out_b and tmp_out_b.exists():
                            bot.safe_unlink(tmp_out_b)
                    except Exception as ex:
                        with app_mod.lock:
                            stale = (BASE_GEN.get(clip_ck) != gen)
                        if not stale and p_raw.exists():
                            app_mod.log.warning("Background base.mp4 refresh failed: %s", ex)
                    finally:
                        if a_p:
                            bot.safe_unlink(a_p)
                        if tmp_out_b and tmp_out_b.exists() and tmp_out_b != p_base:
                            bot.safe_unlink(tmp_out_b)
                        if not (p_rdir / f"{clip_ck[1]}.mp4").exists() and p_base.parent.exists():
                            shutil.rmtree(p_base.parent, ignore_errors=True)
                        with app_mod.lock:
                            if BASE_BUSY.get(clip_ck) is p_done:
                                BASE_BUSY.pop(clip_ck, None)
                        p_done.set()
                threading.Thread(target=_refresh_base, daemon=True).start()
            if redone_subs:
                tr_data.pop("base_stale", None)
                a.write_json(tr_file, tr_data)
        else:
            # Older clip without raw.mp4: snapshot unedited base.mp4 once and render trim + canvas zooms + text + SFX + split BG
            if not base_mp4.exists():
                tmp_b = edit_dir / f"base.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
                shutil.copyfile(mp4, tmp_b)
                os.replace(tmp_b, base_mp4)
            ass_tmp_fallback: Path | None = None
            try:
                if ((words_changed or d.get("burn_extra_captions")
                     or caption_layout != _cap_layout(prev_edits.get("caption_layout"))
                     or caption_keywords != bool(prev_edits.get("caption_keywords")))
                        and captions_enabled and (tr_data.get("words") or [])):
                    full_words = [Word(start=float(w["start"]), end=float(w["end"]), text=str(w["text"]),
                                       prob=float(w.get("prob", 1.0))) for w in (tr_data.get("words") or []) if w.get("text")]
                    if trimmed:
                        ren_words = []
                        for w in full_words:
                            if w.end <= trim_start + 0.02 or w.start >= trim_end - 0.02:
                                continue
                            ns = max(0.0, w.start - trim_start)
                            ne = min(trim_dur, w.end - trim_start)
                            if ne - ns >= 0.04:
                                ren_words.append(Word(start=round(ns, 3), end=round(ne, 3), text=w.text, prob=w.prob))
                    else:
                        ren_words = full_words
                    if ren_words:
                        from layout_types import LayoutPlan
                        fb_plan = LayoutPlan(mode=final_layout or "fullcam", src_w=1080, src_h=1920)
                        fb_geo = _place_captions(render.layout_geometry(fb_plan, split_bg=(bg_path is not None)),
                                                 caption_pos)
                        ass_style = dict(captions.style_preset(req_style))
                        ass_style["font_size"] = caption_size
                        ass_style["layout"], ass_style["keywords"] = caption_layout, caption_keywords
                        tr_ren = Transcript(language=str(tr_data.get("language") or "en"), words=ren_words,
                                            script=str(tr_data.get("script") or "latin"))
                        fd_fb, tn_fb = tempfile.mkstemp(prefix="flickcut_fb_", suffix=".ass", dir=str(edit_dir))
                        os.close(fd_fb)
                        ass_tmp_fallback = Path(tn_fb)
                        captions.build_ass(tr_ren, ass_tmp_fallback, fb_geo, style=ass_style)
                render.apply_canvas_edits(
                    base_mp4, mp4, zooms=r_zooms or None, sfx=r_sfx or None,
                    text_overlays=r_texts or None,
                    trim_start=trim_start if trimmed else 0.0,
                    trim_end=trim_end if trimmed else None,
                    split_bg_path=bg_path,
                    ass_path=ass_tmp_fallback,
                    sfx_custom_dir=u_paths.sfx_custom_dir,
                    out_quality=out_quality,
                    encoder="auto",
                    info=rinfo,
                )
            finally:
                if ass_tmp_fallback:
                    bot.safe_unlink(ass_tmp_fallback)

        out_dur = trim_dur
        if r_hits:                          # before cuts and speed changes, so hit times stay on the clip's own timeline
            try:
                render.apply_hits(mp4, mp4, r_hits, out_quality=out_quality, encoder="auto", info=rinfo)
            except Exception as e:
                warnings.append(f"Shake / flash skipped: {e}")
        if r_freezes:                       # freeze frames make the clip longer: later cuts / speed changes move with it
            try:
                render.add_freezes(mp4, mp4, r_freezes, out_quality=out_quality, encoder="auto", info=rinfo)
                r_cuts = render.shift_for_freezes(r_cuts, r_freezes)
                r_speeds = render.shift_for_freezes(r_speeds, r_freezes)
                trim_dur += sum(f["dur"] for f in r_freezes)
                out_dur = trim_dur
            except Exception as e:
                warnings.append(f"Freeze frame skipped: {e}")
                r_freezes = []
        if r_cuts:
            render.apply_cuts(mp4, mp4, r_cuts, out_quality=out_quality, encoder="auto", info=rinfo)
            r_speeds = _speeds_after_cuts(r_speeds, r_cuts, trim_dur)
        if r_speeds:
            render.apply_speed_segments(mp4, mp4, r_speeds, out_quality=out_quality, encoder="auto", info=rinfo)
        if r_cuts or r_speeds or r_freezes:
            try:
                pr_out = render.probe(mp4)
                out_dur = float(pr_out.get("v_duration") or pr_out.get("duration") or trim_dur)
            except Exception:
                pass
        # "start with the peak" teaser: re-added after every Studio render (positions after cuts/speeds are unknown)
        cold_at = prev_edits.get("cold_open")
        cold_on = bool(d.get("cold_open", True)) and isinstance(cold_at, (int, float))
        if cold_on and not r_cuts and not r_speeds and not r_freezes and trim_start + 2.0 <= float(cold_at) <= trim_end - 0.8:
            try:
                cw = prev_edits.get("cold_open_win")
                cw = cw if isinstance(cw, list) and len(cw) == 2 else [0.9, 0.6]
                render.add_cold_open(mp4, mp4, at=float(cold_at) - trim_start, before=float(cw[0]),
                                     after=float(cw[1]), out_quality=out_quality, encoder="auto", info=rinfo)
                out_dur += float(rinfo.get("cold_open") or 0.0)
            except Exception as e:
                warnings.append(f"Peak intro skipped: {e}")

        # Finishing look last (colour, clip volume, music, fades), so fades sit on the real first / last frame
        finish = _sanitize_finish(d, prev_edits)
        mus = finish["music"]
        mus_p = a.music_path(mus["id"], uid) if mus else None
        if mus and not mus_p:
            warnings.append("The chosen song is no longer in your music library.")
        finished = False
        fmus = {**mus, "path": str(mus_p)} if (mus and mus_p) else None
        if not render.finish_is_noop(finish["adjust"], finish["volume"], fmus, finish["fade_in"], finish["fade_out"],
                                     finish["clean_audio"]):
            try:
                render.apply_finish(mp4, mp4, adjust=finish["adjust"], volume=finish["volume"], music=fmus,
                                    fade_in=finish["fade_in"], fade_out=finish["fade_out"],
                                    clean_audio=finish["clean_audio"], info=rinfo,
                                    out_quality=out_quality, encoder="auto")
                finished = True
            except Exception as e:
                warnings.append(f"Colour / music / fades skipped: {e}")

        bot.safe_unlink(edit_dir / "poster.jpg")

        now_ts = time.time()
        if "title" in d and isinstance(d["title"], str) and d["title"].strip():
            m.setdefault("body", {}).setdefault("snippet", {})["title"] = d["title"].strip()[:100]
        a.write_json(edits_file, {
            "zooms": zooms, "sfx": sfx_cues, "text_overlays": text_overlays, "speeds": speeds, "cuts": cuts,
            "hits": hits, "freezes": freezes,
            "cam_override": cam_override, "game_focus_x": game_focus, "caption_pos": caption_pos,
            "caption_style": req_style,
            "captions_enabled": captions_enabled, "caption_size": caption_size,
            "caption_layout": caption_layout, "caption_keywords": caption_keywords,
            "trim_start": round(trim_start, 2), "trim_end": round(trim_end, 2),
            "layout": req_layout, "hook_text": hook_text, "watermark_text": wm_text or "",
            "split_bg_video": req_bg if bg_path else "", "output_quality": out_quality,
            **({"cold_open_win": prev_edits["cold_open_win"]} if isinstance(prev_edits.get("cold_open_win"), list) and isinstance(cold_at, (int, float)) and bool(d.get("cold_open", True)) else {}),
            **({"cold_open": cold_at} if isinstance(cold_at, (int, float)) and bool(d.get("cold_open", True)) else {}),
            **finish, "finished": finished,
        })
        m["layout"] = final_layout
        m["caption_style"] = req_style
        m["watermark"] = bool(wm_text)
        m["split_bg_video"] = req_bg if bg_path else ""
        m["output_quality"] = out_quality
        m["zoom_count"] = len(r_zooms)
        m["sfx_names"] = [s["id"] for s in r_sfx]
        m["text_count"] = len(r_texts)
        m["speed_count"] = len(r_speeds)
        m["hit_count"] = len(r_hits)
        m["edited_at"] = now_ts
        a.write_json(meta_p, m)

        warnings.extend(rinfo.get("warnings") or [])
        ver = int(now_ts * 1000)
        total_sec = round(float(rinfo.get("seconds", 0)) + float(rinfo.get("speed_seconds", 0)), 2)
        return jsonify({
            "ok": True,
            "title": m.get("body", {}).get("snippet", {}).get("title", "") or name,
            "video_url": f"/api/review/{name}/video?v={ver}",
            "base_video_url": f"/api/review/{name}/base_video?v={ver}",
            "seconds": total_sec,
            "duration": round(out_dur, 2),
            "trim_start": round(trim_start, 2),
            "trim_end": round(trim_end, 2),
            "layout": final_layout,
            "caption_style": req_style,
            "captions_enabled": captions_enabled,
            "caption_size": caption_size,
            "caption_layout": caption_layout, "caption_keywords": caption_keywords,
            "split_bg_video": req_bg if bg_path else "",
            "output_quality": out_quality,
            "cam_override": cam_override,
            "zooms": zooms,
            "sfx": sfx_cues,
            "text_overlays": text_overlays,
            "speeds": speeds,
            "hits": hits, "freezes": freezes,
            **finish,
            "warnings": warnings[:6],
        })
    except Exception as e:
        a.log.exception("Live edit render failed for %s", name)
        return jsonify(error=a._safe_error("Re-render failed", e)), 500
    finally:
        if acquired_render:
            with a.lock:
                a.RENDERING.discard(ck)
        a._RENDER_SEM.release()
