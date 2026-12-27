"""
render.py - compose the final 1080x1920 Reels-style Short with ONE ffmpeg filter_complex.

Public API (see CONTRACTS.md):
    layout_geometry(plan: LayoutPlan) -> Geometry
    render_short(src, plan, out, *, ass_path=None, hook_text=None, start=0.0, duration=None, fps=30,
                 info=None, loudnorm=True, crf=20, preset="veryfast", encoder="x264",
                 track_timebase="auto", min_duration=1.0, verify_fonts=True, font_retries=2) -> Path
    render_hook_png(text, out_png, *, max_w=920) -> (width, height) | None

Layouts (canvas 1080x1920):
    split     streamer cam on top (cover-cropped, never stretched), gameplay below, captions on the seam.
    fullcam   9:16 crop that smoothly follows the face track (dead-zone "camera operator", no jitter).
    gameplay  blurred/darkened stream as background, 4:3 centre crop in the middle, white "hook" title box on top.

Windows notes:
    * ffmpeg runs with cwd = a private temp work dir. The ASS file, hook PNG, filter graph script and a fonts/ dir
      are placed there and referenced by RELATIVE names, so no drive colons, spaces, quotes or non-ASCII
      characters ever end up inside filter arguments.
    * The filter graph is passed with `-/filter_complex graph.txt` (no command-line length limit).
    * libass gets `fontsdir=fonts` which holds copies of the project fonts (D:/Projects/FlickCut/fonts) plus the
      system fonts the ASS file asks for (resolved through the Windows font registry) plus Microsoft JhengHei
      Bold as a CJK fallback.  Passing all of C:/Windows/Fonts would make libass load ~370 MB per render.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import typing
from pathlib import Path

import numpy as np

from layout_types import (CANVAS_H, CANVAS_W, SAFE_TOP, SPLIT_CAM_MAX_H, SPLIT_CAM_MIN_H, Box, Geometry, LayoutPlan)

log = logging.getLogger("flickcut.render")

import paths  # noqa: E402

ROOT = paths.DATA_DIR
PROJECT_FONTS = paths.FONTS_DIR
WIN_FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
LINUX_FONT_DIRS = (
    Path("/usr/share/fonts/truetype/noto"),
    Path("/usr/share/fonts/opentype/noto"),
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/truetype/liberation"),
    Path("/usr/share/fonts"),
    Path("/usr/local/share/fonts"),
    Path.home() / ".local" / "share" / "fonts",
)
HOOK_FONT = WIN_FONTS / "msjhbd.ttc"          # Microsoft JhengHei Bold: Latin + Traditional Chinese (Windows)
CJK_FALLBACK_FONTS = ("msjhbd.ttc", "msjh.ttc")
EMOJI_FONT = WIN_FONTS / "seguiemj.ttf"


def _has_cjk(text: str) -> bool:
    for ch in text or "":
        o = ord(ch)
        if (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0x3040 <= o <= 0x30FF
                or 0xAC00 <= o <= 0xD7AF or 0xF900 <= o <= 0xFAFF):
            return True
    return False


def _find_hook_font_candidates(*, prefer_cjk: bool = True) -> list[Path]:
    cands: list[Path] = []
    latin_ext: list[Path] = []
    if sys.platform == "win32":
        for name in ("segoeuib.ttf", "seguibl.ttf", "arialbd.ttf"):
            p = WIN_FONTS / name
            if p.exists():
                latin_ext.append(p)
    else:
        for d in LINUX_FONT_DIRS:
            if not d.is_dir():
                continue
            for name in ("NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"):
                p = d / name
                if p.exists():
                    latin_ext.append(p)
    cjk_cands: list[Path] = []
    if sys.platform == "win32" and HOOK_FONT.exists():
        cjk_cands.append(HOOK_FONT)
    if PROJECT_FONTS.is_dir():
        cjk_cands += [p for p in sorted(PROJECT_FONTS.iterdir()) if p.suffix.lower() in _FONT_EXT and p.is_file()]
    if sys.platform != "win32":
        for d in LINUX_FONT_DIRS:
            if not d.is_dir():
                continue
            for name in ("NotoSansCJK-Bold.ttc",):
                p = d / name
                if p.exists():
                    cjk_cands.append(p)
    ordered = (cjk_cands + latin_ext) if prefer_cjk else (latin_ext + cjk_cands)
    seen: set[Path] = set()
    for p in ordered:
        if p not in seen:
            seen.add(p)
            cands.append(p)
    return cands


def _find_emoji_font() -> Path | None:
    if sys.platform == "win32" and EMOJI_FONT.exists():
        return EMOJI_FONT
    for d in LINUX_FONT_DIRS:
        p = d / "NotoColorEmoji.ttf"
        if p.exists():
            return p
    return None

# ---- canvas geometry (output px) ----------------------------------------------------------------------------
W, H = CANVAS_W, CANVAS_H
CAPTION_MAX_W = 900
FULLCAM_CAPTION_Y = 1340
GAMEPLAY_CAPTION_Y = 1450
GAMEPLAY_FG_Y = 520                      # foreground (stream) occupies y 520..1330
GAMEPLAY_FG_ASPECT = 4 / 3
HOOK_Y = 330                             # centre of the hook/title box
HOOK_MAX_W = 920                         # outer width of the hook box incl. padding
MIN_CLIP_S = 1.0                         # less video than this after `start` -> ValueError
SEAM_LINE_PX = 4                         # thin dark divider between cam and content (split)
FIT_MAX_CROP_LOSS = 0.15                 # portrait source: crop to 9:16 only if that keeps >= 85 % of the width

_FONT_EXT = (".ttf", ".otf", ".ttc", ".otc")
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0     # CREATE_NO_WINDOW (tray app has no console)


# ==============================================================================================================
# geometry
# ==============================================================================================================

def _even(v: float) -> int:
    return max(2, int(round(v / 2.0)) * 2)


def _usable_box(c: Box | None, src_w: int, src_h: int, *, allow_large: bool = False) -> Box | None:
    if c is None or src_w <= 0 or src_h <= 0:
        return None
    c = Box(int(c.x), int(c.y), int(c.w), int(c.h)).clamp(src_w, src_h)
    if c.w < 24 or c.h < 24:
        return None
    if not allow_large and c.w * c.h > 0.85 * src_w * src_h:      # "cam" covering the whole frame -> that's fullcam
        return None
    return c


def _usable_cam(plan: LayoutPlan) -> Box | None:
    return _usable_box(plan.cam, plan.src_w, plan.src_h, allow_large=(plan.mode == "dualcam"))


def _usable_cam2(plan: LayoutPlan) -> Box | None:
    return _usable_box(plan.cam2, plan.src_w, plan.src_h, allow_large=True)


def _portrait_needs_fit(plan: LayoutPlan) -> bool:
    """A portrait source that isn't (nearly) 9:16, e.g. 4:5 or 3:4: cropping it to 9:16 would cut away the sides."""
    if not plan.src_w or not plan.src_h or plan.src_w >= plan.src_h:
        return False
    keep = (W / H) / (plan.src_w / plan.src_h)          # fraction of the width a 9:16 crop keeps
    return keep < 1.0 - FIT_MAX_CROP_LOSS


def _effective_mode(plan: LayoutPlan) -> str:
    """The mode we will really render (split/camb/dualcam without usable cams degrade cleanly)."""
    mode = plan.mode if plan.mode in ("split", "camb", "fullcam", "gameplay", "dualcam", "fit") else "gameplay"
    if mode == "camb":
        return "camb" if _usable_cam(plan) is not None else "gameplay"
    if mode == "gameplay" and _portrait_needs_fit(plan):
        return "fit"                                    # 4:5 / 3:4 portrait: show it whole, not 30 % cropped
    if mode == "dualcam":
        if _usable_cam(plan) is not None and _usable_cam2(plan) is not None:
            return "dualcam"
        return "split" if _usable_box(plan.cam, plan.src_w, plan.src_h) is not None else "gameplay"
    if mode == "split" and _usable_cam(plan) is None:
        return "gameplay"
    return mode


def full_screen_game(plan: LayoutPlan) -> LayoutPlan:
    """"Full Screen Game" (2026-12-05): the game fills the whole 9:16 Short - a full-height slice of the frame at
    the gameplay position (content_focus_x, middle by default; movable in the Studio). It renders through the
    fullcam path with the face, its track and the cam boxes taken away, so the slice stays still instead of
    following a streamer."""
    dbg = {**(plan.debug or {}), "full_screen_game": True}
    return dataclasses.replace(plan, mode="fullcam", face=None, track=None, track2=None, cam=None, cam2=None,
                               debug=dbg)


def _split_cam_h(cam: Box) -> int:
    h = W * cam.h / max(1, cam.w)
    h = min(SPLIT_CAM_MAX_H, max(SPLIT_CAM_MIN_H, h))
    return min(SPLIT_CAM_MAX_H, max(SPLIT_CAM_MIN_H, _even(h)))


def _gameplay_fg_h() -> int:
    return _even(W / GAMEPLAY_FG_ASPECT)          # 810


def layout_geometry(plan: LayoutPlan, *, split_bg: bool = False) -> Geometry:
    """Where everything goes on the 1080x1920 canvas. Pure function; render_short() uses exactly this."""
    if split_bg:
        half_h = H // 2
        return Geometry(mode="split", cam_rect=(0, 0, W, half_h), content_rect=(0, half_h, W, H - half_h),
                        caption_y=half_h, caption_max_w=CAPTION_MAX_W, hook_y=None)
    mode = _effective_mode(plan)
    if mode == "fit":
        # the whole frame, as large as fits, on a blurred backdrop of itself; captions under it, hook above it
        sw, sh = max(1, plan.src_w), max(1, plan.src_h)
        fh = min(H, _even(W * sh / sw))
        fw = W if fh < H else _even(H * sw / sh)
        y0 = _even((H - fh) / 2 - (60 if fh < 1300 else 0))
        cap_y = min(1460, y0 + fh + 90) if fh < 1300 else 1460
        # hook box above the picture when there's room below the platforms' top bar, otherwise on its top edge
        hook_y = y0 - 110 if y0 >= 380 else max(SAFE_TOP + 90, y0 + 100)
        return Geometry(mode="fit", cam_rect=None, content_rect=((W - fw) // 2, y0, fw, fh),
                        caption_y=cap_y, caption_max_w=CAPTION_MAX_W, hook_y=hook_y)
    if mode == "camb":
        cam_h = _split_cam_h(_usable_cam(plan))
        return Geometry(mode="camb", cam_rect=(0, H - cam_h, W, cam_h), content_rect=(0, 0, W, H - cam_h),
                        caption_y=H - cam_h, caption_max_w=CAPTION_MAX_W, hook_y=None)
    if mode == "dualcam":
        half_h = H // 2                                     # 960 : 960 equal 50/50 split for 2 people
        return Geometry(mode="dualcam", cam_rect=(0, 0, W, half_h), content_rect=(0, half_h, W, H - half_h),
                        caption_y=half_h, caption_max_w=CAPTION_MAX_W, hook_y=None)
    if mode == "split":
        cam_h = _split_cam_h(_usable_cam(plan))
        return Geometry(mode="split", cam_rect=(0, 0, W, cam_h), content_rect=(0, cam_h, W, H - cam_h),
                        caption_y=cam_h, caption_max_w=CAPTION_MAX_W, hook_y=None)
    if mode == "fullcam":
        return Geometry(mode="fullcam", cam_rect=None, content_rect=(0, 0, W, H),
                        caption_y=FULLCAM_CAPTION_Y, caption_max_w=CAPTION_MAX_W, hook_y=None)
    if plan.src_w and plan.src_h and plan.src_w < plan.src_h:
        return Geometry(mode="gameplay", cam_rect=None, content_rect=(0, 0, W, H),
                        caption_y=FULLCAM_CAPTION_Y, caption_max_w=CAPTION_MAX_W, hook_y=None)
    return Geometry(mode="gameplay", cam_rect=None, content_rect=(0, GAMEPLAY_FG_Y, W, _gameplay_fg_h()),
                    caption_y=GAMEPLAY_CAPTION_Y, caption_max_w=CAPTION_MAX_W, hook_y=HOOK_Y)


# ==============================================================================================================
# tools
# ==============================================================================================================

def _find_tool(name: str) -> str:
    """ffmpeg/ffprobe: bundled, PATH, WinGet Gyan.FFmpeg install, or imageio-ffmpeg fallback."""
    exe = paths.find_tool(name)
    if not exe:
        raise RuntimeError(f"{name} not found - install it with:  winget install Gyan.FFmpeg  (then restart Flickcut)")
    return exe


def _run(cmd: list[str], *, cwd=None, timeout=None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, timeout=timeout, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)


def _float_or_none(v) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def probe(src: str | Path) -> dict:
    """{'w','h','duration','fps','has_audio','v_duration','a_duration'} of a media file (ffprobe, falls back to
    parsing `ffmpeg -i`). v_/a_duration are the per-stream durations when the container reports them (else None)."""
    src = str(src)
    info = {"w": 0, "h": 0, "duration": None, "fps": None, "has_audio": False, "v_duration": None, "a_duration": None}
    try:
        r = _run([_find_tool("ffprobe"), "-v", "error", "-show_entries",
                  "stream=codec_type,width,height,avg_frame_rate,r_frame_rate,start_time,duration"
                  ":stream_tags=rotate:stream_side_data=rotation:format=duration,start_time",
                  "-of", "json", src], timeout=60)
        j = json.loads(r.stdout or "{}")
        fmt_start = _float_or_none((j.get("format") or {}).get("start_time")) or 0.0
        for s in j.get("streams", []):
            sd = _float_or_none(s.get("duration"))
            if sd is not None:
                s_start = _float_or_none(s.get("start_time")) or 0.0
                sd += max(0.0, s_start - fmt_start)
            if s.get("codec_type") == "video" and not info["w"]:
                w, h = int(s.get("width") or 0), int(s.get("height") or 0)
                rot = 0
                raw_rot = (s.get("tags") or {}).get("rotate")
                if raw_rot is not None:
                    try:
                        rot = int(round(float(raw_rot)))
                    except (TypeError, ValueError):
                        rot = 0
                if not rot:
                    for sd_item in (s.get("side_data_list") or []):
                        if isinstance(sd_item, dict) and sd_item.get("rotation") is not None:
                            try:
                                rot = int(round(float(sd_item["rotation"])))
                                break
                            except (TypeError, ValueError):
                                pass
                if abs(rot) % 180 == 90:
                    w, h = h, w
                info["w"], info["h"] = w, h
                info["v_duration"] = sd
                for k in ("avg_frame_rate", "r_frame_rate"):
                    try:
                        a, b = (s.get(k) or "0/0").split("/")
                        if float(b) > 0 and float(a) > 0:
                            info["fps"] = float(a) / float(b)
                            break
                    except ValueError:
                        pass
            elif s.get("codec_type") == "audio" and not info["has_audio"]:
                info["has_audio"] = True
                info["a_duration"] = sd
        d = (j.get("format") or {}).get("duration")
        info["duration"] = float(d) if d not in (None, "N/A") else None
        if info["w"]:
            return info
    except Exception as e:                                  # ffprobe missing / broken -> parse ffmpeg banner
        log.debug("ffprobe failed (%s), falling back to ffmpeg -i", e)
    r = _run([_find_tool("ffmpeg"), "-hide_banner", "-i", src], timeout=60)
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", r.stderr)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        rm = re.search(r"(?:rotate\s*:\s*|rotation of\s*)(-?\d+(?:\.\d+)?)", r.stderr, re.I)
        if rm and abs(int(round(float(rm.group(1))))) % 180 == 90:
            w, h = h, w
        info["w"], info["h"] = w, h
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"([\d.]+)\s*fps", r.stderr)
    if m:
        info["fps"] = float(m.group(1))
    info["has_audio"] = "Audio:" in r.stderr
    return info


# ==============================================================================================================
# filter-graph escaping (used only for values we cannot make relative)
# ==============================================================================================================

def _esc_value(v: str) -> str:
    """Escape a filter OPTION VALUE for use inside a filter graph description (both escaping levels)."""
    lvl1 = "".join("\\" + c if c in "\\':" else c for c in str(v))
    return "".join("\\" + c if c in "\\'[],;" else c for c in lvl1)


# ==============================================================================================================
# crop maths
# ==============================================================================================================

def _scale_plan(plan: LayoutPlan, w: int, h: int) -> LayoutPlan:
    """Rescale plan coordinates if the file's real size differs from plan.src_w/src_h."""
    if not plan.src_w or not plan.src_h or (plan.src_w == w and plan.src_h == h):
        return LayoutPlan(**{**plan.__dict__, "src_w": w, "src_h": h})
    sx, sy = w / plan.src_w, h / plan.src_h

    def sb(b):
        return None if b is None else Box(int(round(b.x * sx)), int(round(b.y * sy)),
                                          int(round(b.w * sx)), int(round(b.h * sy)))
    tr = None if plan.track is None else [(t, cx * sx, cy * sy) for t, cx, cy in plan.track]
    tr2 = None if plan.track2 is None else [(t, cx * sx, cy * sy) for t, cx, cy in plan.track2]
    fx = None if plan.content_focus_x is None else plan.content_focus_x * sx
    log.info("plan was made for %dx%d, video is %dx%d - rescaling", plan.src_w, plan.src_h, w, h)
    dbg = plan.debug
    sf = _stream_face(plan)
    if sf is not None:                                       # stream-level face is in plan px too
        dbg = dict(plan.debug)
        dbg["stream"] = dict(dbg.get("stream") or {})
        b = sb(sf)
        dbg["stream"]["face"] = [b.x, b.y, b.w, b.h]
    return LayoutPlan(mode=plan.mode, src_w=w, src_h=h, cam=sb(plan.cam), face=sb(plan.face), track=tr,
                      content_focus_x=fx, confidence=plan.confidence, face_kind=plan.face_kind, debug=dbg,
                      cam2=sb(plan.cam2), face2=sb(plan.face2), track2=tr2)


def _aspect_crop(sw: int, sh: int, aspect: float, zoom: float = 1.0) -> tuple[int, int]:
    """Largest (w, h) of the given aspect (w/h) inside sw x sh, divided by zoom; even numbers."""
    if sw / sh > aspect:
        ch = sh / zoom
        cw = ch * aspect
    else:
        cw = sw / zoom
        ch = cw / aspect
    return min(sw - sw % 2, _even(cw)), min(sh - sh % 2, _even(ch))


def _clampf(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _cam_bounds(cam: Box) -> tuple[int, int, int, int]:
    """Cam box shrunk by ~1% per side (hides 1-2 px borders / detection slop)."""
    inset = max(2, round(0.01 * min(cam.w, cam.h)))
    return cam.x + inset, cam.y + inset, cam.w - 2 * inset, cam.h - 2 * inset


def _stream_face(plan: LayoutPlan) -> Box | None:
    """Stream-level face box (same for every clip of a stream) from plan.debug['stream']['face'] = [x, y, w, h]
    in source px (written by facecam), else None."""
    try:
        f = ((plan.debug or {}).get("stream") or {}).get("face")
        if f is None:
            return None
        if isinstance(f, Box):
            b = f
        elif isinstance(f, dict):
            b = Box(*(int(round(float(f[k]))) for k in ("x", "y", "w", "h")))
        else:
            b = Box(*(int(round(float(v))) for v in list(f)[:4]))
        return b if b.w > 2 and b.h > 2 else None
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _framing_face(plan: LayoutPlan, cam: Box | None = None) -> Box | None:
    """Face used to frame the cam panel: the stream-level face (identical framing for all clips of a stream) when
    it lies inside the cam box, else plan.face (inside the cam box), else None."""
    for f in (_stream_face(plan), plan.face):
        if f is None:
            continue
        if cam is None or (cam.x <= f.cx <= cam.x + cam.w and cam.y <= f.cy <= cam.y + cam.h):
            return f
    return None


HEADROOM_FACE_H = 0.45          # wanted space above the face box (face heights) - YuNet boxes start at the brows


def _cam_y_range(cam: Box, face: Box | None, ch: float, src_h: int) -> tuple[float, float]:
    """Allowed range for the cam crop's top edge. Normally inside the (inset) cam box; when the face sits close to
    the box top (cut-out cams, tight detections) the crop may extend ABOVE the box, within the frame, so the head
    is not sliced off."""
    bx, by, bw, bh = _cam_bounds(cam)
    lo, hi = float(by), float(by + bh - ch)
    if face is not None:
        want_top = face.y - HEADROOM_FACE_H * face.h          # crop top that gives the head its headroom
        if want_top < lo:
            lo = max(0.0, want_top)
    if src_h:
        hi = min(hi, src_h - ch)
    return lo, max(lo, hi)


def _cam_crop(plan: LayoutPlan, cam: Box, panel_w: int, panel_h: int) -> tuple[int, int, int, int]:
    """Cover-crop of the cam box with the panel's aspect (no stretching), centred on the face when known.

    The face is the stream-level face when facecam provides one (plan.debug['stream']['face']) so every clip of a
    stream is framed identically, else plan.face. Gives the head ~0.45 face heights of headroom, extending above
    the cam box when the box is too tight at the top."""
    bx, by, bw, bh = _cam_bounds(cam)
    A = panel_w / panel_h
    if bw / bh > A:                                          # cam wider than panel -> trim the sides
        cw, ch = bh * A, bh
    else:                                                    # cam taller -> trim top/bottom
        cw, ch = bw, bw / A
    face = _framing_face(plan, cam)
    if face is not None:
        cx = _clampf(face.cx - cw / 2, bx, bx + bw - cw)
        lo, hi = _cam_y_range(cam, face, ch, plan.src_h)
        want = face.cy - 0.45 * ch                           # face slightly above centre ...
        want = min(want, face.y - HEADROOM_FACE_H * face.h)  # ... but never less headroom than that
        want = max(want, face.y + 1.1 * face.h - ch)         # (unless that would cut the chin)
        cy = _clampf(want, lo, hi)
    else:
        cx = bx + (bw - cw) / 2
        cy = by + (bh - ch) * 0.3                            # heads live in the upper part of a webcam
    cw, ch = max(2, int(cw)) & ~1, max(2, int(ch)) & ~1
    return cw, ch, int(round(cx)), int(round(cy))


def _overlap_1d(a0, a1, b0, b1) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _content_crop(plan: LayoutPlan, cam: Box | None, aspect: float) -> tuple[int, int, int, int]:
    """Crop of the source with `aspect`, centred on content_focus_x, avoiding the cam overlay when possible."""
    sw, sh = plan.src_w, plan.src_h
    focus = plan.content_focus_x if plan.content_focus_x is not None else sw / 2
    if (plan.debug or {}).get("focus_locked") and plan.content_focus_x is not None:
        # the user placed the gameplay window in the Studio: show exactly that, no automatic cam avoidance
        cw, ch = _aspect_crop(sw, sh, aspect, 1.0)
        return cw, ch, int(round(_clampf(focus - cw / 2, 0, sw - cw))), int(round((sh - ch) / 2))
    best = None
    for zoom in (1.0, 1.1, 1.2, 1.3):                         # prefer no extra zoom
        cw, ch = _aspect_crop(sw, sh, aspect, zoom)
        xs = [_clampf(focus - cw / 2, 0, sw - cw)]
        ys = [(sh - ch) / 2]
        if cam is not None:
            xs += [_clampf(cam.x - cw, 0, sw - cw), _clampf(cam.x + cam.w, 0, sw - cw)]
            ys += [_clampf(cam.y - ch, 0, sh - ch), _clampf(cam.y + cam.h, 0, sh - ch), 0, sh - ch]
        for x in xs:
            for y in ys:
                ov = 0.0
                if cam is not None:
                    ov = (_overlap_1d(x, x + cw, cam.x, cam.x + cam.w) *
                          _overlap_1d(y, y + ch, cam.y, cam.y + cam.h)) / max(1, cam.w * cam.h)
                # cost: cam inside the content (bad) > extra zoom > distance from the focus
                cost = ov * 10 + (zoom - 1) * 4 + abs((x + cw / 2) - focus) / sw + abs((y + ch / 2) - sh / 2) / sh
                if best is None or cost < best[0]:
                    best = (cost, cw, ch, int(round(x)), int(round(y)))
        if best is not None and best[0] < 0.6 and zoom == 1.0:   # cam avoided without zooming -> done
            break
    _, cw, ch, x, y = best
    return cw, ch, x, y


def preview_crops(plan: LayoutPlan, *, split_bg: bool = False) -> dict:
    """Which parts of the SOURCE frame end up in the Short, for the Studio's framing preview.

    Returns {"mode", "src_w", "src_h", "cam": [x, y, w, h] | None, "cam2": ..., "content": ... } in source pixels,
    using the same crop helpers as render_short (moving cam/face follow paths are shown at their resting place)."""
    sw, sh = plan.src_w, plan.src_h
    geo = layout_geometry(plan, split_bg=split_bg)
    out: dict = {"mode": geo.mode, "src_w": sw, "src_h": sh, "cam": None, "cam2": None, "content": None}

    def box(t):
        w, h, x, y = t
        return [int(x), int(y), int(w), int(h)]

    def at_focus(aspect: float):
        cw, ch = _aspect_crop(sw, sh, aspect)
        focus = plan.content_focus_x if plan.content_focus_x is not None else sw / 2
        return cw, ch, int(round(_clampf(focus - cw / 2, 0, sw - cw))), int(round((sh - ch) / 2))

    mode = geo.mode
    if split_bg:
        cam = _usable_cam(plan)
        out["cam" if cam is not None else "content"] = box(_cam_crop(plan, cam, W, H // 2) if cam is not None
                                                           else at_focus(W / (H // 2)))
    elif mode in ("split", "camb"):
        cam = _usable_cam(plan)
        cam_h = geo.cam_rect[3]
        out["cam"] = box(_cam_crop(plan, cam, W, cam_h))
        out["content"] = box(_content_crop(plan, cam, W / (H - cam_h)))
    elif mode == "dualcam":
        c1, c2 = _usable_cam(plan), _usable_cam2(plan)
        out["cam"] = [c1.x, c1.y, c1.w, c1.h] if c1 else None
        out["cam2"] = [c2.x, c2.y, c2.w, c2.h] if c2 else None
    elif mode == "fit":
        out["content"] = [0, 0, sw, sh]
    elif mode == "fullcam":
        cw, ch = _aspect_crop(sw, sh, W / H)
        face = plan.face
        cx = face.cx if face is not None else (plan.content_focus_x if plan.content_focus_x is not None else sw / 2)
        out["content"] = [int(round(_clampf(cx - cw / 2, 0, sw - cw))), int(round((sh - ch) / 2)), int(cw), int(ch)]
    else:                                                     # gameplay
        out["content"] = box(at_focus(W / H) if sw < sh else at_focus(W / geo.content_rect[3]))
    return out


FULLCAM_FACE_Y = 0.38              # where the face centre should sit in a fullcam Short (fraction of the height)
FULLCAM_MAX_YZOOM = 1.18           # most zoom spent just to move the face up


def _fullcam_headroom_zoom(sw: int, sh: int, face_cys: list[float]) -> float:
    """Zoom (>= 1) that gives a fullcam crop enough vertical freedom to put the face centre at FULLCAM_FACE_Y.

    On a 16:9 source the 9:16 crop is full height, so the face lands wherever it is in the frame (typically the
    middle). A crop of height h0/z (h0 = crop height at zoom 1) can move by sh - h0/z; the face (median cy)
    reaches the target when  cy - FULLCAM_FACE_Y * h0/z <= sh - h0/z  <=>  z >= (1 - FULLCAM_FACE_Y) * h0 / (sh - cy).
    Capped at FULLCAM_MAX_YZOOM; not applied when less than ~3% would be needed."""
    cys = [c for c in face_cys if c is not None and math.isfinite(c)]
    if not cys or sh <= 0:
        return 1.0
    cy = float(np.median(cys))
    if cy >= sh * 0.98:
        return FULLCAM_MAX_YZOOM
    _, h0 = _aspect_crop(sw, sh, W / H, 1.0)
    z = (1 - FULLCAM_FACE_Y) * h0 / (sh - cy)
    if z < 1.03:
        return 1.0
    return float(_clampf(z, 1.0, FULLCAM_MAX_YZOOM))


# ---- fullcam camera path -------------------------------------------------------------------------------------

def _gauss_smooth(x: np.ndarray, sigma: float) -> np.ndarray:
    if sigma <= 0.5 or len(x) < 3:
        return x.copy()
    r = int(3 * sigma)
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    xp = np.pad(x, r, mode="edge")
    return np.convolve(xp, k, mode="valid")


def _running_median(x: np.ndarray, win: int) -> np.ndarray:
    win = max(1, win) | 1
    if win == 1 or len(x) < 3:
        return x.copy()
    half = win // 2
    xp = np.pad(x, half, mode="reflect" if len(x) > half else "edge")   # reflect: an outlier at t=0 can't win
    return np.median(np.lib.stride_tricks.sliding_window_view(xp, win), axis=1)


def _camera_path(samples: list[tuple[float, float]], dur: float, fps: float, lo: float, hi: float,
                 crop_size: float) -> np.ndarray:
    """Per-output-frame centre position of a virtual camera following noisy `samples` [(t, pos)].

    Robust median -> gaussian -> dead-zone follower (only re-frames when the subject leaves the central zone,
    then eases back to centre with a speed limit) -> final gaussian so velocity is continuous. Clamped to [lo, hi].
    """
    n = max(1, int(math.ceil(dur * fps)))
    tt = np.arange(n) / fps
    s = sorted((float(t), float(v)) for t, v in samples if math.isfinite(t) and math.isfinite(v))
    if not s:
        return np.full(n, (lo + hi) / 2)
    ts = np.array([a for a, _ in s])
    vs = np.clip(np.array([b for _, b in s]), lo, hi)
    raw = np.interp(tt, ts, vs)
    med = _running_median(raw, int(fps * 1.0))
    sm = _gauss_smooth(med, fps * 0.4)

    dz_in, dz_out = 0.065 * crop_size, 0.018 * crop_size   # responsive edge-to-edge dead-zone thresholds
    alpha = 1 - math.exp(-1.0 / (fps * 0.25))              # ~0.25 s responsive time constant
    vmax = 1.65 * crop_size / fps                          # fast enough to track walks across the whole frame
    p = float(np.median(med[: max(1, int(fps * 1.5))]))    # start where the subject is in the first 1.5 s
    moving = False
    out = np.empty(n)
    for i, v in enumerate(sm):
        err = v - p
        if not moving and abs(err) > dz_in:
            moving = True
        if moving:
            p += _clampf(err * alpha, -vmax, vmax)
            if abs(v - p) < dz_out:
                moving = False
        out[i] = p
    out = _gauss_smooth(out, fps * 0.3)
    return np.clip(out, lo, hi)


def _finite_track(track) -> list[tuple[float, float, float]]:
    out = []
    for p in track or []:
        try:
            t, x, y = float(p[0]), float(p[1]), float(p[2])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(t) and math.isfinite(x) and math.isfinite(y):
            out.append((t, x, y))
    return out


def _resolve_track_timebase(track, start: float, dur: float, requested: str = "auto") -> tuple[str, str]:
    """-> ("source"|"clip", reason).  Which clock plan.track's times are on.

    "source": seconds into `src` (facecam ran on the whole file) -> shifted by `start`.
    "clip":   seconds from the clip start (facecam ran on the already-cut clip) -> used as is.
    An explicit `requested` value (or plan.debug["track_timebase"], passed in by render_short) always wins.
    "auto" guesses from how well each interpretation covers the rendered window; it is only a guess, so
    integrators should pass the timebase explicitly whenever start > 0.
    """
    req = (requested or "auto").lower()
    if req in ("source", "clip"):
        return req, "explicit"
    pts = _finite_track(track)
    if not pts or start <= 0:
        return "source", "start=0 (both timebases agree)" if pts else "no track"
    t0, t1 = min(p[0] for p in pts), max(p[0] for p in pts)

    def cover(a, b):                                   # fraction of window [a, b] spanned by the track
        return max(0.0, min(b, t1 + 0.5) - max(a, t0 - 0.5)) / max(1e-6, b - a)
    c_src, c_clip = cover(start, start + dur), cover(0.0, dur)
    if c_clip > c_src + 0.05:
        return "clip", f"auto: track {t0:.1f}..{t1:.1f}s covers the clip window, not source {start:.1f}s+"
    if c_src >= 0.5 and c_clip >= 0.5:
        return "source", "auto-ambiguous"
    return "source", "auto"


def _track_for_clip(track, start: float, dur: float, timebase: str = "auto") -> list[tuple[float, float, float]]:
    """plan.track -> clip-relative [(t, cx, cy)] inside the rendered window (+-3 s margin)."""
    good = _finite_track(track)
    if not good:
        return []
    tb, _ = _resolve_track_timebase(good, start, dur, timebase)
    off = start if tb == "source" else 0.0
    return [(t - off, x, y) for t, x, y in good if -3.0 <= t - off <= dur + 3.0]


def _simplify(tt: np.ndarray, xx: np.ndarray, tol: float) -> list[int]:
    """Douglas-Peucker on a 1-D time series -> indices of keyframes for piecewise-linear interpolation."""
    keep = {0, len(xx) - 1}
    stack = [(0, len(xx) - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        seg_t = tt[a:b + 1]
        lin = xx[a] + (xx[b] - xx[a]) * (seg_t - tt[a]) / max(1e-9, tt[b] - tt[a])
        err = np.abs(xx[a:b + 1] - lin)
        i = int(np.argmax(err))
        if err[i] > tol:
            m = a + i
            keep.add(m)
            stack += [(a, m), (m, b)]
    return sorted(keep)


def _piecewise_expr(tt: np.ndarray, xx: np.ndarray, max_keys: int = 300) -> str:
    """ffmpeg expression in `t` that linearly interpolates the path.

    x(t) = x0 + sum_i slope_i * clip(t - t_i, 0, d_i), written as a BALANCED tree of parenthesised sums:
    ffmpeg's expression parser refuses a flat chain of more than ~90 additions (recursion guard of 100), a
    balanced tree only nests log2(n) deep (tested OK with 1200 terms).
    """
    if float(np.ptp(xx)) < 1.0:
        return str(int(round(float(xx[0]))))
    tol = 0.75
    idx = _simplify(tt, xx, tol)
    while len(idx) > max_keys:
        tol *= 1.6
        idx = _simplify(tt, xx, tol)
    terms = [f"{xx[idx[0]]:.3f}"]
    for a, b in zip(idx, idx[1:]):
        d = tt[b] - tt[a]
        dx = xx[b] - xx[a]
        if d <= 0 or abs(dx) < 1e-6:
            continue
        terms.append(f"{dx / d:.5f}*clip(t-{tt[a]:.5f},0,{d:.5f})")

    def tree(ts: list[str]) -> str:
        if len(ts) <= 6:
            return "(" + "+".join(ts) + ")"
        m = len(ts) // 2
        return "(" + tree(ts[:m]) + "+" + tree(ts[m:]) + ")"
    return tree(terms)


# ==============================================================================================================
# hook / title PNG
# ==============================================================================================================

_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\u2B50\u2B55\u2934\u2935"
                       "\u3030\u303D\u3297\u3299\uFE0F\u200D\U000E0020-\U000E007F]")
_NO_LINE_START = set("，。！？、；：」』）》〉】,.!?;:)]}…~～%")
_NO_LINE_END = set("「『（《〈【([{")


def _load_font(size: int, text: str = ""):
    from PIL import ImageFont
    for p in _find_hook_font_candidates(prefer_cjk=_has_cjk(text)):
        try:
            return ImageFont.truetype(str(p), size, index=0)
        except Exception:
            continue
    return ImageFont.load_default(size)


def _tokens(text: str) -> list[str]:
    """Breakable units: latin words/numbers, whitespace runs, and single other characters (CJK, emoji...)."""
    return re.findall(r"[A-Za-z0-9À-ɏ'’\-_.@#&]+|\s+|.", text)


def _wrap2(tokens: list[str], width_of, max_w: float, max_checks: int = 24) -> list[str] | None:
    """Best 1- or 2-line layout (balanced) that fits max_w, or None.

    Linear-time: break candidates are ranked with per-token widths (prefix sums) and only the few best are
    measured exactly, so a long title costs O(tokens) font measurements instead of O(tokens^2).
    """
    one = "".join(tokens).strip()
    if not one:
        return None
    tw = [width_of(t) for t in tokens]
    total = sum(tw)
    if total <= max_w * 1.05 and width_of(one) <= max_w:
        return [one]
    if total > 2.15 * max_w:                                   # cannot possibly fit on two lines
        return None
    pre = [0.0]
    for w_ in tw:
        pre.append(pre[-1] + w_)
    cands = []
    for i in range(1, len(tokens)):
        a, b = "".join(tokens[:i]).strip(), "".join(tokens[i:]).strip()
        if not a or not b or b[0] in _NO_LINE_START or a[-1] in _NO_LINE_END:
            continue
        wa = pre[i] - (tw[i - 1] if tokens[i - 1].isspace() else 0.0)
        wb = pre[-1] - pre[i] - (tw[i] if tokens[i].isspace() else 0.0)
        if wa > max_w * 1.04 or wb > max_w * 1.04:
            continue
        score = max(wa, wb) + (0 if tokens[i - 1].isspace() or tokens[i].isspace() else 4)
        cands.append((score, i, a, b))
    cands.sort()
    for score, i, a, b in cands[:max_checks]:                 # exact check (kerning) of the best few
        if width_of(a) <= max_w and width_of(b) <= max_w:
            return [a, b]
    return None


# emoji sequences need complex text shaping (raqm), which this Pillow build lacks -> keep one glyph per sequence
_ZWJ_SEQ_RE = re.compile("(?:\u200d[\ufe0f\ufe0e]?[\u2600-\u27bf\U0001F000-\U0001FAFF][\ufe0f\ufe0e]?"
                         "[\U0001F3FB-\U0001F3FF]?)+")          # family ZWJ seq -> first person; rainbow flag -> white flag
_EMOJI_JUNK_RE = re.compile("[\ufe0e\ufe0f\u20e3\U0001F3FB-\U0001F3FF\U000E0020-\U000E007F]")  # VS, keycap, skin, tags
_FLAG_RE = re.compile("[\U0001F1E6-\U0001F1FF]{1,2}")        # regional-indicator flags draw as two letters


def _clean_hook(text: str) -> str:
    text = re.sub(r"\s+", " ", str(text))                     # newlines / tabs -> space FIRST (keeps words apart)
    text = _ZWJ_SEQ_RE.sub("", text)
    text = _FLAG_RE.sub("", _EMOJI_JUNK_RE.sub("", text))
    text = "".join(ch for ch in text if ch == " " or ch.isprintable())
    return re.sub(r" {2,}", " ", text).strip()


_EMOJI_INK: dict[tuple[int, str], tuple[float, float]] = {}


def _emoji_ink(efont, ch: str) -> tuple[float, float]:
    """(left, width) of the visible pixels of one colour-emoji glyph. Segoe UI Emoji's advance is ~40% wider
    than the drawn glyph, which leaves big gaps between emoji without a shaping engine."""
    key = (int(getattr(efont, "size", 0)), ch)
    if key not in _EMOJI_INK:
        from PIL import Image, ImageDraw
        adv = efont.getlength(ch)
        try:
            sz = max(4, int(efont.size * 2))
            im = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
            ImageDraw.Draw(im).text((0, 0), ch, font=efont, embedded_color=True)
            bb = im.getchannel("A").getbbox()
            _EMOJI_INK[key] = (float(bb[0]), float(bb[2] - bb[0])) if bb else (0.0, adv)
        except Exception:
            _EMOJI_INK[key] = (0.0, adv)
    return _EMOJI_INK[key]


def _emoji_advance(efont, ch: str) -> float:
    return _emoji_ink(efont, ch)[1] + 0.12 * efont.size


def render_hook_png(text: str | None, out_png: str | Path, *, max_w: int = HOOK_MAX_W,
                    max_size: int = 74, min_size: int = 44) -> tuple[int, int] | None:
    """White rounded box with black bold text (max 2 lines), transparent PNG of width 1080.

    Returns (png_w, png_h) or None when there is no text. Box is centred horizontally; the PNG is
    tight around the box (+ shadow margin) so the caller can centre it on hook_y.
    Text that does not fit on 2 lines at min_size is truncated with '…' (long words are cut inside).
    Runtime is bounded (well under a second) whatever the input length.
    """
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    text = _clean_hook(text or "")
    if not text:
        return None
    SS = 2                                                     # supersampling for smooth corners/text
    pad_x, pad_y = 38, 22
    inner_max = max_w - 2 * pad_x
    emoji_font_path = _find_emoji_font()
    emoji_ok = emoji_font_path is not None
    if not emoji_ok:
        text = _EMOJI_RE.sub("", text).strip() or text
    # Two lines at min_size hold at most ~2*inner_max/(0.22*min_size) glyphs (0.22 em = narrowest Latin glyph);
    # anything beyond that can never be shown, so drop it before any measuring (keeps runtime bounded).
    budget = int(2 * inner_max / (0.22 * min_size)) + 2
    cut = len(text) > budget
    if cut:
        text = text[:budget].rstrip()

    def runs(s):                                               # split into (is_emoji, chunk)
        out = []
        for ch in s:
            e = bool(_EMOJI_RE.match(ch)) and emoji_ok
            if out and out[-1][0] == e:
                out[-1][1] += ch
            else:
                out.append([e, ch])
        return out

    def measurer(size):
        font = _load_font(size, text)
        efont = None
        if emoji_ok and emoji_font_path is not None:
            try:
                efont = ImageFont.truetype(str(emoji_font_path), size)
            except Exception:
                efont = None
        cache: dict[str, float] = {}

        def width_of(s):
            w_ = cache.get(s)
            if w_ is None:
                w_ = cache[s] = sum(sum(_emoji_advance(efont, ch) for ch in c) if e and efont else font.getlength(c)
                                    for e, c in runs(s))
            return w_
        return font, efont, width_of

    chosen = None
    toks = _tokens(text)
    if not cut:
        for size in range(max_size, min_size - 1, -2):
            font, efont, width_of = measurer(size)
            lines = _wrap2(toks, width_of, inner_max)
            if lines:
                chosen = (size, font, efont, lines, width_of)
                break
    if chosen is None:                                         # too long even at min size -> truncate
        size = min_size
        font, efont, width_of = measurer(size)
        # a single token wider than a line (one long word / hashtag / URL) is broken into characters
        toks = [p for t in toks for p in (list(t) if len(t) > 1 and width_of(t) > inner_max * 0.98 else [t])]

        def fit(k):
            head = toks[:k]
            while head and head[-1].isspace():
                head = head[:-1]
            return _wrap2(head + ["…"], width_of, inner_max)
        lo, hi = 0, len(toks)                                  # largest k whose prefix + '…' fits (binary search)
        best = fit(0) or ["…"]
        while lo < hi:
            mid = (lo + hi + 1) // 2
            got = fit(mid)
            if got:
                lo, best = mid, got
            else:
                hi = mid - 1
        chosen = (size, font, efont, best, width_of)

    size, font, efont, lines, width_of = chosen
    line_h = int(size * 1.22)
    text_w = max(width_of(l) for l in lines)
    box_w = int(min(max_w, text_w + 2 * pad_x))
    box_h = int(line_h * len(lines) + 2 * pad_y)
    margin = 24                                                # room for the soft shadow
    png_w, png_h = W, box_h + 2 * margin
    # --- draw at SSx
    big_font = _load_font(size * SS, text)
    big_efont = None
    if efont is not None and emoji_font_path is not None:
        try:
            big_efont = ImageFont.truetype(str(emoji_font_path), size * SS)
        except Exception:
            big_efont = None
    img = Image.new("RGBA", (png_w * SS, png_h * SS), (0, 0, 0, 0))
    bx0 = (png_w - box_w) // 2
    by0 = margin
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [(bx0) * SS, (by0 + 6) * SS, (bx0 + box_w) * SS, (by0 + box_h + 6) * SS], radius=28 * SS,
        fill=(0, 0, 0, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(9 * SS))
    img.alpha_composite(shadow)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([bx0 * SS, by0 * SS, (bx0 + box_w) * SS, (by0 + box_h) * SS], radius=28 * SS,
                        fill=(255, 255, 255, 255))
    asc, desc = big_font.getmetrics()
    for i, line in enumerate(lines):
        lw = width_of(line) * SS
        x = (png_w * SS - lw) / 2
        # vertically centre the glyph box in the line slot
        y_slot = (by0 + pad_y + i * line_h) * SS
        y = y_slot + (line_h * SS - (asc + desc)) / 2
        for is_e, chunk in runs(line):
            if is_e and big_efont is not None:
                ey = y + (asc - big_efont.getmetrics()[0])
                for ch in chunk:                               # one glyph at a time, advanced by its ink width
                    left, _ = _emoji_ink(big_efont, ch)
                    try:
                        d.text((x - left + 0.06 * big_efont.size, ey), ch, font=big_efont, embedded_color=True)
                    except Exception:
                        d.text((x, y), ch, font=big_font, fill=(0, 0, 0, 255))
                    x += _emoji_advance(big_efont, ch)
            else:
                d.text((x, y), chunk, font=big_font, fill=(0, 0, 0, 255))
                x += big_font.getlength(chunk)
    img = img.resize((png_w, png_h), Image.LANCZOS)
    out_png = Path(out_png)
    img.save(out_png)
    return png_w, png_h


def render_watermark_png(text: str, out_png: str | Path) -> tuple[int, int] | None:
    """Render a subtle semi-transparent badge PNG for free-tier exports. Returns (w, h) or None."""
    text = re.sub(r"\s+", " ", (text or "").strip())[:48]
    if not text:
        return None
    from PIL import Image, ImageDraw

    SS = 2
    size = 28
    pad_x, pad_y = 22, 12
    font = _load_font(size * SS, text)
    tw = font.getlength(text) / SS
    asc, desc = font.getmetrics()
    th = (asc + desc) / SS
    pw = int(min(460, round(tw + 2 * pad_x)))
    ph = int(round(th + 2 * pad_y))
    img = Image.new("RGBA", (pw * SS, ph * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [0, 0, pw * SS - 1, ph * SS - 1], radius=(ph * SS) // 2,
        fill=(14, 17, 26, 155), outline=(255, 255, 255, 65), width=2 * SS,
    )
    tx = (pw * SS - font.getlength(text)) / 2
    ty = (ph * SS - (asc + desc)) / 2
    d.text((tx, ty), text, font=font, fill=(255, 255, 255, 225))
    img = img.resize((pw, ph), Image.LANCZOS)
    out_png = Path(out_png)
    img.save(out_png)
    return pw, ph


_TEXT_POS_Y = {"top": 320, "center": 840, "bottom": 1380}


TEXT_ANIMS = ("none", "pop", "fade", "type", "bounce", "shake", "words")
_TEXT_LOOP_ANIMS = ("bounce", "shake")       # these repeat for as long as the text is on screen
STICKER_MAX_PX = 420                         # a sticker image at size 1.0 fits in this box
_TEXT_FPS = 30


def _stage_text(item, k: int, work: Path, dur: float) -> dict | None:
    """One Studio text overlay -> PNG frame(s) in `work` + where / when to show it (1080x1920 canvas units).
    item: {text, t, dur, style, pos (top / center / bottom) or x, y (0..1 centre), size (0.5..2.5), color, anim}
    'pop' and 'fade' are baked into a few frames (same size, so the overlay never changes size mid-stream)."""
    if not isinstance(item, dict):
        return None
    txt = str(item.get("text") or "").strip()
    if not txt and not item.get("image"):
        return None
    try:
        t0_raw = float(item.get("t", 0.0))
        dur_raw = float(item.get("dur", 2.2))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(t0_raw) and math.isfinite(dur_raw)):
        return None
    t0 = max(0.0, t0_raw)
    t1 = min(dur, t0 + max(0.3, min(12.0, dur_raw)))
    if t1 <= t0 + 0.1:
        return None
    pos = str(item.get("pos") or "top").strip().lower()
    yc = _TEXT_POS_Y.get(pos, _TEXT_POS_Y["top"])
    xc = W // 2
    try:
        if item.get("y") is not None:
            fy = float(item["y"])
            if math.isfinite(fy):
                yc = int(round(_clampf(fy, 0.0, 1.0) * H))
        if item.get("x") is not None:
            fx = float(item["x"])
            if math.isfinite(fx):
                xc = int(round(_clampf(fx, 0.0, 1.0) * W))
    except (TypeError, ValueError):
        pass
    try:
        fsz = float(item.get("size") or 1.0)
        scale = _clampf(fsz, 0.4, 2.6) if math.isfinite(fsz) else 1.0
    except (TypeError, ValueError):
        scale = 1.0
    anim = str(item.get("anim") or "none").lower()
    anim = anim if anim in TEXT_ANIMS else "none"
    from PIL import Image, ImageSequence
    style = str(item.get("style") or "impact").lower()
    img_path = Path(str(item.get("image"))) if item.get("image") else None
    base_frames: list = []                       # sticker image (GIF: several frames, one per 1/30 s)
    if img_path is not None:
        if anim in ("type", "words"):
            anim = "pop"
        try:
            with Image.open(img_path) as im0:
                raw = []
                for fr in ImageSequence.Iterator(im0):
                    raw.append((fr.convert("RGBA"), max(20, int(fr.info.get("duration") or 100))))
                    if len(raw) >= 120:
                        break
        except Exception:
            return None
        if not raw:
            return None
        side = STICKER_MAX_PX * scale
        w0, h0 = raw[0][0].size
        f = side / max(w0, h0, 1)
        tw, th = max(2, int(w0 * f)), max(2, int(h0 * f))
        if len(raw) == 1:
            base_frames = [raw[0][0].resize((tw, th), Image.LANCZOS)]
        else:                                     # resample the GIF to 30 fps
            total = sum(d for _, d in raw)
            n_out = max(1, min(150, int(round(total / 1000 * _TEXT_FPS))))
            if anim in ("pop", "fade"):           # an entrance would replay on every loop of the GIF
                anim = "none"
            for i in range(n_out):
                tms, acc, j = i * 1000 / _TEXT_FPS, 0, 0
                for j, (_, d) in enumerate(raw):
                    acc += d
                    if acc > tms:
                        break
                base_frames.append(raw[j][0].resize((tw, th), Image.LANCZOS))
        full_src = None
    else:
        full = work / f"txt_{k}_full.png"
        sz = render_text_callout_png(txt, full, style=style, scale=scale, color=item.get("color"))
        if not sz:
            return None
        tw, th = sz
        full_src = Image.open(full).convert("RGBA")
        full.unlink(missing_ok=True)
    pad = 0.22 if anim in ("bounce", "shake") else 0.1
    fw, fh = (int(math.ceil(tw * (1 + pad))) + 1) & ~1, (int(math.ceil(th * (1 + pad))) + 1) & ~1
    word_ends: list[int] = []
    if anim == "words" and full_src is not None:
        word_ends = [m.end() for m in re.finditer(r"\S+", txt)]
        if len(word_ends) < 2:
            anim = "pop"
    if anim == "type" and full_src is not None:
        n_chars = len(txt)
        n = max(6, min(60, n_chars * 2))                                    # ~2 frames per letter
    elif anim == "words" and full_src is not None:
        n = min(90, 5 * len(word_ends))                                   # one word every 5 frames (0.17 s)
    elif anim in ("pop", "fade"):
        n = 8                                                             # 8 frames at 30 fps = 0.27 s
    elif anim == "bounce":
        n = 18                                                            # one hop every 0.6 s
    elif anim == "shake":
        n = 10                                                            # one wiggle every 0.33 s
    else:
        n = 1
    if len(base_frames) > 1:
        n = len(base_frames)
    loop = anim in _TEXT_LOOP_ANIMS or len(base_frames) > 1
    for i in range(n):
        u = 1.0 if n == 1 else i / (n - 1)
        sc, a, dy, rot = 1.0, 1.0, 0.0, 0.0
        if anim == "pop":
            u2 = min(1.0, i / 7)
            sc, a = 0.55 + 0.45 * u2 + 0.09 * math.sin(math.pi * u2), min(1.0, u2 * 2.5)
        elif anim == "fade":
            u2 = min(1.0, i / 7)
            a = u2 * u2 * (3 - 2 * u2)                                    # eased (smoothstep), not a straight line
        elif anim == "bounce":
            dy = -abs(math.sin(math.pi * i / n)) * th * 0.09
        elif anim == "shake":
            rot = 5.0 * math.sin(2 * math.pi * i / n)
        if full_src is not None:
            if anim in ("type", "words"):
                if anim == "words":
                    vis = word_ends[min(len(word_ends) - 1, i // 5)]
                else:
                    vis = int(math.ceil(len(txt) * (i + 1) / n))
                tmp = work / f"txt_{k}_type.png"
                render_text_callout_png(txt, tmp, style=style, scale=scale, color=item.get("color"), visible_chars=vis)
                src = Image.open(tmp).convert("RGBA")
                if src.size != (tw, th):
                    src = src.resize((tw, th), Image.LANCZOS)
                tmp.unlink(missing_ok=True)
            else:
                src = full_src
        else:
            src = base_frames[i % len(base_frames)]
        fr = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
        w2, h2 = max(2, int(tw * sc)), max(2, int(th * sc))
        im = src.resize((w2, h2), Image.LANCZOS) if (w2, h2) != (tw, th) else src.copy()
        if rot:
            im = im.rotate(rot, resample=Image.BICUBIC, expand=True)
            w2, h2 = im.size
        if a < 0.999:
            im.putalpha(im.getchannel("A").point(lambda v, _a=a: int(v * _a)))
        fr.alpha_composite(im, (max(0, (fw - w2) // 2), max(0, int((fh - h2) // 2 + dy))))
        fr.save(work / f"txt_{k}_{i:03d}.png")
    path = None
    raw_path = item.get("path")
    if isinstance(raw_path, list) and len(raw_path) >= 2:       # follows the face: [[t, x, y], ...] (0..1 canvas)
        try:
            pts = []
            for a, b, c in raw_path[:400]:
                fa, fb, fc = float(a), float(b), float(c)
                if math.isfinite(fa) and math.isfinite(fb) and math.isfinite(fc):
                    pts.append((fa, _clampf(fb, 0.0, 1.0), _clampf(fc, 0.0, 1.0)))
            pts = sorted(q for q in pts if t0 - 0.5 <= q[0] <= t1 + 0.5)
            if len(pts) >= 2:
                path = pts
        except (TypeError, ValueError):
            path = None
    return {"rel": f"txt_{k}_%03d.png", "w": fw, "h": fh, "xc": xc, "yc": yc, "t0": t0, "t1": t1, "anim": anim,
            "loop": loop, "path": path}


def _text_input_args(spec: dict) -> list[str]:
    return (["-loop", "1"] if spec.get("loop") else []) + ["-framerate", str(_TEXT_FPS), "-i", spec["rel"]]


def _text_overlay_filter(idx: int, k: int, last: str, spec: dict, cw: int, ch: int) -> str:
    """Overlay one staged text on a cw x ch canvas, centred on its (xc, yc); the animation starts at t0."""
    fx, fy = cw / W, ch / H
    tx = int(max(0, min(cw - spec["w"], spec["xc"] * fx - spec["w"] / 2)))
    ty = int(max(0, min(ch - spec["h"], spec["yc"] * fy - spec["h"] / 2)))
    t0, t1 = spec["t0"], spec["t1"]
    xs, ys = str(tx), str(ty)
    if spec.get("path"):                       # moves with the face: piecewise-linear x(t), y(t)
        pts = spec["path"]
        tt = np.array([q[0] for q in pts], dtype=float)
        xx = np.array([q[1] * cw - spec["w"] / 2 for q in pts], dtype=float)
        yy = np.array([q[2] * ch - spec["h"] / 2 for q in pts], dtype=float)
        xs = f"'clip({_piecewise_expr(tt, xx, max_keys=120)},0,{max(0, cw - spec['w'])})'"
        ys = f"'clip({_piecewise_expr(tt, yy, max_keys=120)},0,{max(0, ch - spec['h'])})'"
    cut = f"trim=duration={t1 - t0 + 0.1:.3f}," if spec.get("loop") else ""      # a looping input never ends by itself
    return (f"[{idx}:v]format=rgba,{cut}setpts=PTS-STARTPTS+{t0:.3f}/TB[txi{k}];[{last}][txi{k}]overlay=x={xs}:y={ys}"
            f":eof_action=repeat:format=auto:enable='between(t,{t0:.3f},{t1:.3f})'[txo{k}]")


def render_text_callout_png(text: str, out_png: str | Path, *, style: str = "impact",
                            max_w: int = 960, scale: float = 1.0, color: str | None = None,
                            visible_chars: int | None = None) -> tuple[int, int] | None:
    """Render a crisp transparent meme callout PNG (up to 2 lines, emoji-safe) for timed Short overlays.

    Styles:
      'impact' : bold white text with thick black outline (classic viral meme style)
      'yellow' : bold yellow text (#FFE81F) with thick black outline
      'banner' : bold white text on a vibrant red rounded banner
      'pill'   : bold white text on a dark translucent rounded pill with accent border
    """
    from PIL import Image, ImageDraw, ImageFont

    text = re.sub(r"\s+", " ", (text or "").strip())[:90]
    if not text:
        return None
    st = (style or "impact").strip().lower()
    if st not in ("impact", "yellow", "banner", "pill"):
        st = "impact"

    SS = 2
    k = max(0.4, min(2.6, float(scale or 1.0)))
    if k > 1.0:
        max_w = max(max_w, 1040)
    pad_x, pad_y = (36, 20) if st in ("banner", "pill") else (22, 16)
    pad_x, pad_y = int(round(pad_x * min(k, 1.6))), int(round(pad_y * min(k, 1.6)))
    inner_max = max_w - 2 * pad_x
    emoji_font_path = _find_emoji_font()
    emoji_ok = emoji_font_path is not None
    if not emoji_ok:
        text = _EMOJI_RE.sub("", text).strip() or text

    def runs(s):
        out = []
        for ch in s:
            e = bool(_EMOJI_RE.match(ch)) and emoji_ok
            if out and out[-1][0] == e:
                out[-1][1] += ch
            else:
                out.append([e, ch])
        return out

    toks = _tokens(text)
    chosen = None
    top_sz, low_sz = max(20, int(74 * k)), max(16, int(42 * k))
    for size in range(top_sz, low_sz, -4):
        font = _load_font(size, text)
        efont = None
        if emoji_ok and emoji_font_path is not None:
            try:
                efont = ImageFont.truetype(str(emoji_font_path), size)
            except Exception:
                efont = None
        wcache: dict[str, float] = {}

        def width_of(s, _f=font, _ef=efont, _wc=wcache):
            v = _wc.get(s)
            if v is None:
                v = _wc[s] = sum(sum(_emoji_advance(_ef, ch) for ch in c) if e and _ef else _f.getlength(c)
                                 for e, c in runs(s))
            return v

        lines = _wrap2(toks, width_of, inner_max)
        if lines:
            chosen = (size, lines, width_of)
            break

    if chosen is None:
        size = low_sz
        font = _load_font(size, text)
        width_of = lambda s: font.getlength(s)  # noqa: E731
        lo, hi = 1, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if width_of(text[:mid].rstrip() + "…") <= inner_max:
                lo = mid
            else:
                hi = mid - 1
        cand = text[:lo].rstrip()
        lines = [(cand + "…") if len(cand) < len(text) else cand]
    else:
        size, lines, width_of = chosen

    big_font = _load_font(size * SS, text)
    big_efont = None
    if emoji_ok and emoji_font_path is not None:
        try:
            big_efont = ImageFont.truetype(str(emoji_font_path), size * SS)
        except Exception:
            big_efont = None

    asc, desc = big_font.getmetrics()
    line_h = int(round((asc + desc) / SS * 1.15))
    max_lw = max((width_of(ln) for ln in lines), default=100.0)
    stroke = max(2, int(round((8 if st in ("impact", "yellow") else 4) * min(1.5, max(0.6, size / 74))))) * SS
    pw = int(min(W - 40, math.ceil(max_lw + 2 * pad_x + 24)))
    ph = int(math.ceil(len(lines) * line_h + 2 * pad_y + 18))
    img = Image.new("RGBA", (pw * SS, ph * SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    if st == "banner":
        d.rounded_rectangle([6 * SS, 6 * SS, (pw - 6) * SS, (ph - 6) * SS], radius=24 * SS,
                            fill=(228, 38, 68, 240), outline=(255, 255, 255, 235), width=4 * SS)
    elif st == "pill":
        d.rounded_rectangle([6 * SS, 6 * SS, (pw - 6) * SS, (ph - 6) * SS], radius=24 * SS,
                            fill=(15, 18, 28, 228), outline=(255, 77, 109, 235), width=4 * SS)

    fill_col = (255, 232, 31, 255) if st == "yellow" else (255, 255, 255, 255)
    m_col = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(color or "").strip())
    if m_col:
        h = m_col.group(1)
        fill_col = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)
    shown = 10 ** 9 if visible_chars is None else max(0, int(visible_chars))   # typewriter: draw only the first N
    for i, ln in enumerate(lines):
        lw = sum(sum(_emoji_advance(big_efont, ch) for ch in c) if e and big_efont else big_font.getlength(c)
                 for e, c in runs(ln))
        x = (pw * SS - lw) / 2
        y_slot = (pad_y + 9 + i * line_h) * SS
        y = y_slot + (line_h * SS - (asc + desc)) / 2
        for is_e, chunk in runs(ln):
            if is_e and big_efont is not None:
                ey = y + (asc - big_efont.getmetrics()[0])
                for ch in chunk:
                    left, _ = _emoji_ink(big_efont, ch)
                    if shown > 0:
                        try:
                            d.text((x - left + 0.06 * big_efont.size, ey), ch, font=big_efont, embedded_color=True)
                        except Exception:
                            d.text((x, y), ch, font=big_font, fill=fill_col, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
                    shown -= 1
                    x += _emoji_advance(big_efont, ch)
            else:
                part = chunk[:max(0, shown)]
                if part:
                    d.text((x, y), part, font=big_font, fill=fill_col, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
                shown -= len(chunk)
                x += big_font.getlength(chunk)

    img = img.resize((pw, ph), Image.LANCZOS)
    img.save(Path(out_png))
    return pw, ph


# ==============================================================================================================
# fonts for libass
# ==============================================================================================================

def _ass_font_names(ass_text: str) -> set[str]:
    names: set[str] = set()
    fmt = None
    for line in ass_text.splitlines():
        s = line.strip()
        if s.lower().startswith("format:") and fmt is None and "fontname" in s.lower():
            fmt = [x.strip().lower() for x in s.split(":", 1)[1].split(",")]
        elif s.lower().startswith("style:") and fmt:
            vals = [x.strip() for x in s.split(":", 1)[1].split(",")]
            if "fontname" in fmt and len(vals) > fmt.index("fontname"):
                names.add(vals[fmt.index("fontname")].lstrip("@"))
    for m in re.finditer(r"\\fn([^\\}]+)", ass_text):
        names.add(m.group(1).strip().lstrip("@"))
    return {n for n in names if n}


def _windows_font_files(names: set[str]) -> list[Path]:
    """Resolve family names to font files via the Windows font registry (HKLM + HKCU)."""
    if sys.platform != "win32" or not names:
        return []
    try:
        import winreg
    except ImportError:
        return []
    want = {n.lower() for n in names}
    hits: list[Path] = []
    key_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            k = winreg.OpenKey(hive, key_path)
        except OSError:
            continue
        i = 0
        while True:
            try:
                name, val, _ = winreg.EnumValue(k, i)
            except OSError:
                break
            i += 1
            fams = [re.sub(r"\s*\((TrueType|OpenType)\)\s*$", "", f).strip().lower() for f in name.split("&")]
            fams_base = {re.sub(r"\s+(bold|italic|light|semibold|black|regular|medium)(\s+\w+)*$", "", f) for f in fams}
            if want & (set(fams) | fams_base):
                p = Path(val)
                if not p.is_absolute():
                    p = WIN_FONTS / p
                if p.exists():
                    hits.append(p)
    return hits


def _norm_name(s: str) -> str:
    return re.sub(r"[^0-9a-z]", "", str(s).lower())


_FACE_CACHE: dict[tuple[str, float, int], list[dict]] = {}


def _sfnt_faces(path: Path) -> list[dict]:
    """Minimal OpenType/TrueType(-collection) reader (stdlib only): for every face in the file ->
    {'index', 'names' (normalised family / full / PostScript / typographic family names), 'ps', 'cmap' (set of
    code points or None when the cmap could not be read)}. Returns [] for unreadable files. Cached per mtime."""
    import struct
    try:
        st = path.stat()
        key = (str(path), st.st_mtime, st.st_size)
        if key in _FACE_CACHE:
            return _FACE_CACHE[key]
        data = path.read_bytes()
    except OSError:
        return []
    faces: list[dict] = []
    try:
        offs = [0]
        if data[:4] == b"ttcf":
            n = struct.unpack(">I", data[8:12])[0]
            offs = list(struct.unpack(f">{n}I", data[12:12 + 4 * n]))
        for idx, off in enumerate(offs):
            num = struct.unpack(">H", data[off + 4:off + 6])[0]
            tables = {}
            for i in range(num):
                rec = data[off + 12 + 16 * i: off + 28 + 16 * i]
                tables[rec[:4]] = struct.unpack(">III", rec[4:16])[1:]
            names, ps = set(), ""
            if b"name" in tables:
                to, _ = tables[b"name"]
                _, count, soff = struct.unpack(">HHH", data[to:to + 6])
                for i in range(count):
                    pid, eid, lid, nid, ln, so = struct.unpack(">6H", data[to + 6 + 12 * i: to + 18 + 12 * i])
                    if nid not in (1, 4, 6, 16, 21):
                        continue
                    raw = data[to + soff + so: to + soff + so + ln]
                    s = raw.decode("utf-16-be", "replace") if pid in (0, 3) else raw.decode("latin-1", "replace")
                    if _norm_name(s):
                        names.add(_norm_name(s))
                        if nid == 6 and not ps:
                            ps = s
            cps = None
            if b"cmap" in tables:
                co, _ = tables[b"cmap"]
                n_sub = struct.unpack(">H", data[co + 2:co + 4])[0]
                subs = {}
                for i in range(n_sub):
                    pid, eid, so = struct.unpack(">HHI", data[co + 4 + 8 * i: co + 12 + 8 * i])
                    fmt = struct.unpack(">H", data[co + so: co + so + 2])[0]
                    subs.setdefault(fmt, co + so)
                if 12 in subs:
                    o = subs[12]
                    ng = struct.unpack(">I", data[o + 12:o + 16])[0]
                    cps = set()
                    for g in range(ng):
                        a, b, gid = struct.unpack(">III", data[o + 16 + 12 * g: o + 28 + 12 * g])
                        if gid or a != b:
                            cps.update(range(a, b + 1))
                elif 4 in subs:
                    o = subs[4]
                    segx2 = struct.unpack(">H", data[o + 6:o + 8])[0]
                    seg = segx2 // 2
                    ends = struct.unpack(f">{seg}H", data[o + 14:o + 14 + segx2])
                    starts = struct.unpack(f">{seg}H", data[o + 16 + segx2:o + 16 + 2 * segx2])
                    cps = set()
                    for a, b in zip(starts, ends):
                        if a != 0xFFFF:
                            cps.update(range(a, b + 1))
            faces.append(dict(index=idx, names=names, ps=ps, cmap=cps))
    except (struct.error, IndexError, ValueError) as e:
        log.debug("cannot parse font %s: %s", path, e)
        faces = []
    _FACE_CACHE[key] = faces
    return faces


def _expected_fonts(font_files, families: set[str]) -> dict[str, dict]:
    """ASS family -> {'ps': set of acceptable PostScript names, 'cmap': union of their code points (or None)}
    for every family the given font files (the SOURCES of the staged fonts, or a directory) provide.
    Families with no staged file are not checked (libass resolves them through DirectWrite)."""
    out: dict[str, dict] = {}
    if isinstance(font_files, (str, Path)):
        d = Path(font_files)
        font_files = sorted(d.iterdir()) if d.is_dir() else []
    faces = [f for p in font_files if Path(p).suffix.lower() in _FONT_EXT for f in _sfnt_faces(Path(p))]
    for fam in families:
        nf = _norm_name(fam)
        hit = [f for f in faces if nf in f["names"]]
        if not hit:
            continue
        cm = None
        if all(f["cmap"] is not None for f in hit):
            cm = set().union(*(f["cmap"] for f in hit))
        out[fam] = dict(ps={_norm_name(f["ps"]) for f in hit if f["ps"]}, cmap=cm)
    return out


_INST_RE = re.compile(r"@\s*([0-9A-Fa-fx]+)\]")
_FONTSELECT_RE = re.compile(r"fontselect:\s*\((?P<fam>.*?),\s*-?\d+,\s*-?\d+\)\s*->"
                            r"\s*(?P<a>[^,]*),\s*(?P<idx>-?\d+),\s*(?P<ps>.*)$")
_GLYPH_RE = re.compile(r"Glyph 0x(?P<cp>[0-9A-Fa-f]+) not found, selecting one more "
                       r"font for \((?P<fam>.*?),\s*-?\d+,\s*-?\d+\)")
_MEMFONT_ERR_RE = re.compile(r"Error opening (?:memory )?font '?(?P<f>[^']*)'?")


def _check_fonts(stderr: str, expected: dict[str, dict]) -> list[str]:
    """Problems with the fonts libass really used (empty list = every staged caption family was used as is).

    A problem is: the PRIMARY face libass selected for a staged family is not one of that family's staged faces
    (e.g. the 17 MB memory font failed to load and DirectWrite substituted Arial + a thin CJK fallback), a
    'Glyph not found' for a code point the staged font does contain, or a staged font that could not be opened.
    """
    probs: list[str] = []
    if not expected:
        return probs
    exp_n = {_norm_name(k): v for k, v in expected.items()}
    fallback_pending: set[tuple[str, str]] = set()          # (instance, family) waiting for its fallback select
    seen_primary: set[tuple[str, str]] = set()
    for line in stderr.splitlines():
        mi = _INST_RE.search(line)
        inst = mi.group(1) if mi else ""
        m = _GLYPH_RE.search(line)
        if m:
            fam = _norm_name(m.group("fam"))
            fallback_pending.add((inst, fam))
            e = exp_n.get(fam)
            cp = int(m.group("cp"), 16)
            if e is not None and (e["cmap"] is None or cp in e["cmap"]):
                probs.append(f"glyph U+{cp:04X} missing although the staged font for '{m.group('fam')}' has it")
            continue
        m = _FONTSELECT_RE.search(line)
        if m:
            fam = _norm_name(m.group("fam"))
            if (inst, fam) in fallback_pending:                # this select is the per-glyph fallback
                fallback_pending.discard((inst, fam))
                continue
            if (inst, fam) in seen_primary:
                continue
            seen_primary.add((inst, fam))
            e = exp_n.get(fam)
            got = {_norm_name(m.group("ps")), _norm_name(m.group("a"))}
            if e is not None and e["ps"] and not (got & e["ps"]):
                probs.append(f"libass selected '{m.group('ps').strip()}' for '{m.group('fam')}' "
                             f"(expected {sorted(e['ps'])[0]})")
            continue
        m = _MEMFONT_ERR_RE.search(line)
        if m and "Parsed_" in line:
            probs.append(f"libass could not open font {m.group('f')}")
    return list(dict.fromkeys(probs))


SAFE_CAPTION_FONT = "Microsoft JhengHei" if sys.platform == "win32" else "Noto Sans CJK TC"


def _linux_fallback_fonts() -> list[Path]:
    out: list[Path] = []
    for d in LINUX_FONT_DIRS:
        if not d.is_dir():
            continue
        for name in ("NotoSansCJK-Bold.ttc", "NotoSans-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"):
            p = d / name
            if p.exists():
                out.append(p)
                break
    return out


def _ass_with_family(ass_text: str, family: str) -> str:
    """Same ASS with every Style's Fontname (and every \\fn override) replaced by `family`, Bold switched on."""
    out, fmt = [], None
    for line in ass_text.splitlines():
        s = line.strip()
        if s.lower().startswith("format:") and "fontname" in s.lower():
            fmt = [x.strip().lower() for x in s.split(":", 1)[1].split(",")]
        elif s.lower().startswith("style:") and fmt and "fontname" in fmt:
            head, rest = line.split(":", 1)
            vals = rest.split(",")
            i = fmt.index("fontname")
            if len(vals) > i:
                vals[i] = (" " if vals[i].startswith(" ") else "") + family
            if "bold" in fmt and len(vals) > fmt.index("bold"):
                vals[fmt.index("bold")] = "-1"
            line = head + ":" + ",".join(vals)
        out.append(line)
    return re.sub(r"\\fn[^\\}]+", lambda m: "\\fn" + family, "\n".join(out) + "\n")


def _prepare_fonts(fonts_dir: Path, ass_text: str, *, copy: bool = False, sources: list | None = None) -> list[str]:
    """Fill the work-dir fonts/ folder; returns the file names placed there.

    Only what the ASS needs is staged: the project fonts, the system fonts its families resolve to and - only
    when some ASS family is NOT provided by those files - a platform CJK/Latin bold fallback. libass
    reads every file in fontsdir into RAM (per filter instance), so fewer files = less memory pressure.
    copy=True copies instead of hard-linking (used for the retry after a font-selection failure).
    `sources` (optional list) receives the source path of every staged file."""
    fonts_dir.mkdir(parents=True, exist_ok=True)
    srcs: list[Path] = []
    if PROJECT_FONTS.is_dir():
        srcs += [p for p in PROJECT_FONTS.rglob("*") if p.suffix.lower() in _FONT_EXT and p.is_file()]
    fams = _ass_font_names(ass_text)
    if sys.platform == "win32":
        srcs += _windows_font_files(fams)
    provided = set().union(*[f["names"] for p in srcs for f in _sfnt_faces(p)]) if srcs else set()
    if not fams or any(_norm_name(f) not in provided for f in fams):
        if sys.platform == "win32":
            srcs += [WIN_FONTS / f for f in CJK_FALLBACK_FONTS[:1] if (WIN_FONTS / f).exists()]
        else:
            srcs += _linux_fallback_fonts()
    placed: list[str] = []
    total = 0
    for p in srcs:
        dst = fonts_dir / re.sub(r"[^A-Za-z0-9._-]", "_", p.name)
        if dst.exists():
            continue
        try:
            size = p.stat().st_size
            if total + size > 400 * 2 ** 20:
                log.warning("fonts dir too large, skipping %s", p)
                continue
            try:
                if copy:
                    raise OSError("copy requested")
                os.link(p, dst)                    # hard link when possible (same volume) - instant
            except OSError:
                shutil.copyfile(p, dst)
            total += size
            placed.append(dst.name)
            if sources is not None:
                sources.append(p)
        except OSError as e:
            log.warning("could not stage font %s: %s", p, e)
    return placed


# ==============================================================================================================
# filter graph
# ==============================================================================================================

def _zoom_filter(in_lbl: str, out_lbl: str, pw: int, ph: int, zooms: list[dict] | None, *,
                 targets: set[str], default_fx: float = 0.5, default_fy: float = 0.42) -> str | None:
    """Build a pixel-accurate FFmpeg dynamic scale+crop filter for matching zoom cues, else None.

    IMPORTANT: FFmpeg's `crop` filter treats `iw`/`ih` as static init-time constants, NOT per-frame
    scaled sizes from `scale=eval=frame`. Computing x(t) and y(t) explicitly from z(t) guarantees
    the zoom stays centered on the exact target point (fx, fy) instead of drifting to the top-left!
    """
    cues: list[tuple[str, float, float]] = []
    blur_win: list[tuple[float, float]] = []      # fast zoom moves get a light motion blur (After Effects lesson)
    for z in (zooms or []):
        if not isinstance(z, dict):
            continue
        tgt = str(z.get("target") or "canvas").lower()
        if tgt not in targets and not (tgt == "all" and "canvas" in targets):
            continue
        try:
            t0 = max(0.0, float(z.get("t", 0.0)))
            z_add = _clampf(float(z.get("zoom", 1.25)) - 1.0, 0.03, 1.20)
            in_s = max(0.06, float(z.get("in_s", 0.22)))
            hold_s = max(0.15, float(z.get("hold_s", 1.3)))
            out_s = max(0.10, float(z.get("out_s", 0.55)))
            fx = _clampf(float(z.get("fx", default_fx)), 0.0, 1.0)
            fy = _clampf(float(z.get("fy", default_fy)), 0.0, 1.0)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (t0, z_add, in_s, hold_s, out_s, fx, fy)):
            continue
        t1, t2, t3 = t0 + in_s, t0 + in_s + hold_s, t0 + in_s + hold_s + out_s
        ease = str(z.get("ease") or "smooth")
        u_in = f"(t-{t0:.3f})/{in_s:.3f}"
        u_out = f"(t-{t2:.3f})/{out_s:.3f}"
        if ease == "snap":            # fast start, soft landing (the old punch-in)
            e_in, e_out = f"sin(PI/2*{u_in})", f"0.5*(1+cos(PI*{u_out}))"
        elif ease == "bounce":        # overshoots a little and settles back (back-out), eases out softly
            e_in = f"(1+2.70158*pow({u_in}-1,3)+1.70158*pow({u_in}-1,2))"
            e_out = f"0.5*(1+cos(PI*{u_out}))"
        elif ease == "linear":
            e_in, e_out = u_in, f"(1-{u_out})"
        else:                         # smooth: slow start and slow end both ways (ease-in-out)
            e_in, e_out = f"0.5*(1-cos(PI*{u_in}))", f"0.5*(1+cos(PI*{u_out}))"
        p_in = f"if(gte(t,{t0:.3f})*lt(t,{t1:.3f}),{z_add:.4f}*{e_in},0)"
        p_hold = f"if(gte(t,{t1:.3f})*lt(t,{t2:.3f}),{z_add:.4f},0)"
        p_out = f"if(between(t,{t2:.3f},{t3:.3f}),{z_add:.4f}*{e_out},0)"
        cues.append((f"({p_in}+{p_hold}+{p_out})", fx, fy))
        if z.get("blur", True) is not False:
            if ease in ("snap", "bounce") or in_s <= 0.3:
                blur_win.append((t0, t1))
            if out_s <= 0.3:
                blur_win.append((t2, t3))
    if not cues:
        return None
    z_sum = "+".join(c[0] for c in cues)
    z_e = f"min(2.2,1+({z_sum}))"
    if len(cues) == 1 or all(abs(c[1] - cues[0][1]) < 1e-3 and abs(c[2] - cues[0][2]) < 1e-3 for c in cues):
        fx_e = f"{cues[0][1]:.4f}"
        fy_e = f"{cues[0][2]:.4f}"
    else:
        w_den = f"(0.0001+{z_sum})"
        fx_num = "+".join(f"({c[0]}*{c[1]:.4f})" for c in cues)
        fy_num = "+".join(f"({c[0]}*{c[2]:.4f})" for c in cues)
        fx_e = f"((0.0001*{default_fx:.4f}+{fx_num})/{w_den})"
        fy_e = f"((0.0001*{default_fy:.4f}+{fy_num})/{w_den})"
    sw_e = f"trunc({pw}*({z_e})/2)*2"
    sh_e = f"trunc({ph}*({z_e})/2)*2"
    x_e = f"clip({pw}*(({z_e})*({fx_e})-0.5),0,max(0,{sw_e}-{pw}))"
    y_e = f"clip({ph}*(({z_e})*({fy_e})-0.5),0,max(0,{sh_e}-{ph}))"
    blur = ""
    if blur_win:
        en = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in blur_win[:24])
        blur = f",tmix=frames=3:weights='1 2 1':enable='{en}'"
    return (f"[{in_lbl}]scale=w='{sw_e}':h='{sh_e}':eval=frame:flags=bicubic,"
            f"crop=w={pw}:h={ph}:x='{x_e}':y='{y_e}',setsar=1{blur}[{out_lbl}]")


def _panel_cam_crop(cam: Box, face: Box | None, track, src_w: int, src_h: int, panel_w: int, panel_h: int,
                    *, start: float, dur: float, fps: float, simple: bool, stream_face: Box | None = None):
    """Cover-crop + optional smooth face tracking for one camera panel (used by split & dualcam)."""
    bx, by, bw, bh = _cam_bounds(cam)
    A = panel_w / panel_h
    if bw / bh > A:
        cw, ch = bh * A, bh
    else:
        cw, ch = bw, bw / A
    use_face = None
    for f in (stream_face, face):
        if f is not None and cam.x <= f.cx <= cam.x + cam.w and cam.y <= f.cy <= cam.y + cam.h:
            use_face = f
            break
    if use_face is not None:
        cx = _clampf(use_face.cx - cw / 2, bx, bx + bw - cw)
        lo, hi = _cam_y_range(cam, use_face, ch, src_h)
        want = min(use_face.cy - 0.45 * ch, use_face.y - HEADROOM_FACE_H * use_face.h)
        want = max(want, use_face.y + 1.1 * use_face.h - ch)
        cy = _clampf(want, lo, hi)
    else:
        cx = bx + (bw - cw) / 2
        cy = by + (bh - ch) * 0.3
    ccw, cch = max(2, int(cw)) & ~1, max(2, int(ch)) & ~1
    ccx, ccy = int(round(cx)), int(round(cy))
    cxe, cye = str(ccx), str(ccy)
    followed = False
    if track and not simple and (bw - ccw > 8 or bh - cch > 8):
        allp = _track_for_clip(track, start, dur, "source")
        pts = [p for p in allp if cam.x <= p[1] <= cam.x + cam.w and cam.y <= p[2] <= cam.y + cam.h]
        if len(pts) >= 3 and len(pts) >= 0.35 * len(allp):
            xs = _camera_path([(t, x) for t, x, _ in pts], dur, fps, bx + ccw / 2, bx + bw - ccw / 2, ccw)
            ylo, yhi = _cam_y_range(cam, use_face, cch, src_h)
            ys = _camera_path([(t, y + 0.05 * cch) for t, _, y in pts], dur, fps,
                              ylo + cch / 2, yhi + cch / 2, cch)
            tt = np.arange(len(xs)) / fps
            cxe, cye = _piecewise_expr(tt, xs - ccw / 2), _piecewise_expr(tt, ys - cch / 2)
            followed = True
    return ccw, cch, ccx, ccy, cxe, cye, followed


def _build_graph(plan: LayoutPlan, geo: Geometry, *, fps: float, dur: float, start: float, subs: str | None,
                 hook_png: tuple[str, int, int] | None, simple: bool, info: dict,
                 watermark_png: tuple[str, int, int] | None = None, wm_input_idx: int | None = None,
                 zooms: list[dict] | None = None,
                 sfx_inputs: list[tuple[int, float, float]] | None = None,
                 text_inputs: list[tuple[int, dict]] | None = None,
                 split_bg_idx: int | None = None, out_quality: str = "1080p30",
                 audio_in: str = "0:a:0", loud: bool = True, has_audio: bool = True,
                 fontsdir: str = "fonts", src_fps: float | None = None) -> tuple[str, str, str | None]:
    """Returns (filter_complex text, video output label, optional audio output label)."""
    sw, sh = plan.src_w, plan.src_h
    pre = f"[0:v]fps={fps:g},setsar=1"
    parts: list[str] = []
    mode = geo.mode
    eff_zooms = None if simple else zooms
    can_defer_fps = bool(
        src_fps and 1.0 <= float(src_fps) < float(fps) - 0.5
        and not eff_zooms
        and split_bg_idx is None
        and mode in ("split", "camb", "fit", "gameplay")
    )
    deferred_fps = False

    if split_bg_idx is not None and not simple:
        top_h = H // 2
        bot_h = H - top_h
        cam = _usable_cam(plan)
        if cam is not None:
            ccw, cch, ccx, ccy = _cam_crop(plan, cam, W, top_h)
        else:
            ccw, cch = _aspect_crop(sw, sh, W / top_h)
            focus = plan.content_focus_x if plan.content_focus_x is not None else sw / 2
            ccx = int(round(_clampf(focus - ccw / 2, 0, sw - ccw)))
            ccy = int(round((sh - cch) / 2))
        info["split_bg"] = True
        info["fg_crop"] = (ccx, ccy, ccw, cch)
        z_top = _zoom_filter("top_raw", "top_v", W, top_h, eff_zooms, targets={"cam", "top", "gameplay"}, default_fy=0.45)
        top_lbl = "top_raw" if z_top else "top_v"
        parts.append(f"{pre},crop={ccw}:{cch}:{ccx}:{ccy},scale={W}:{top_h}:flags=bicubic,setsar=1[{top_lbl}]")
        if z_top:
            parts.append(z_top)
            info["dynamic_zoom"] = True
        parts.append(f"[{split_bg_idx}:v]fps={fps:g},scale={W}:{bot_h}:force_original_aspect_ratio=increase:flags=bicubic,"
                     f"crop={W}:{bot_h},setsar=1[bot_v]")
        parts.append("[top_v][bot_v]vstack=inputs=2[stk]")
        if SEAM_LINE_PX:
            parts.append(f"[stk]drawbox=x=0:y={top_h - SEAM_LINE_PX // 2}:w={W}:h={SEAM_LINE_PX}"
                         f":color=black@0.9:t=fill[base]")
        else:
            parts.append("[stk]null[base]")

    elif mode == "dualcam":
        cam1, cam2 = _usable_cam(plan), _usable_cam2(plan)
        top_h = geo.cam_rect[3]
        bot_h = H - top_h
        cw1, ch1, cx1, cy1, xe1, ye1, fol1 = _panel_cam_crop(
            cam1, plan.face, plan.track, sw, sh, W, top_h, start=start, dur=dur, fps=fps, simple=simple)
        cw2, ch2, cx2, cy2, xe2, ye2, fol2 = _panel_cam_crop(
            cam2, plan.face2, plan.track2, sw, sh, W, bot_h, start=start, dur=dur, fps=fps, simple=simple)
        info["cam_crop"] = (cx1, cy1, cw1, ch1)
        info["cam2_crop"] = (cx2, cy2, cw2, ch2)
        if fol1 or fol2:
            info["cam_follow"] = True
        parts.append(f"{pre},split=2[s_top][s_bot]")
        z1 = _zoom_filter("cam1_raw", "cam1", W, top_h, eff_zooms, targets={"cam", "top", "both"}, default_fy=0.42)
        z2 = _zoom_filter("cam2_raw", "cam2", W, bot_h, eff_zooms, targets={"cam", "bottom", "both"}, default_fy=0.42)
        top_lbl = "cam1_raw" if z1 else "cam1"
        bot_lbl = "cam2_raw" if z2 else "cam2"
        parts.append(f"[s_top]crop={cw1}:{ch1}:{_esc_value(xe1)}:{_esc_value(ye1)},"
                     f"scale={W}:{top_h}:flags=lanczos,setsar=1[{top_lbl}]")
        if z1:
            parts.append(z1)
            info["dynamic_zoom"] = True
        parts.append(f"[s_bot]crop={cw2}:{ch2}:{_esc_value(xe2)}:{_esc_value(ye2)},"
                     f"scale={W}:{bot_h}:flags=lanczos,setsar=1[{bot_lbl}]")
        if z2:
            parts.append(z2)
            info["dynamic_zoom"] = True
        parts.append("[cam1][cam2]vstack=inputs=2[stk]")
        if SEAM_LINE_PX:
            parts.append(f"[stk]drawbox=x=0:y={top_h - SEAM_LINE_PX // 2}:w={W}:h={SEAM_LINE_PX}"
                         f":color=black@0.9:t=fill[base]")
        else:
            parts.append("[stk]null[base]")

    elif mode == "split":
        cam = _usable_cam(plan)
        cam_h = geo.cam_rect[3]
        cont_h = H - cam_h
        ccw, cch, ccx, ccy = _cam_crop(plan, cam, W, cam_h)
        kcw, kch, kcx, kcy = _content_crop(plan, cam, W / cont_h)
        info["cam_crop"] = (ccx, ccy, ccw, cch)
        ff = _framing_face(plan, cam)
        info["cam_face"] = None if ff is None else ("stream" if ff is _stream_face(plan) or (
            _stream_face(plan) is not None and ff == _stream_face(plan)) else "clip")
        info["content_crop"] = (kcx, kcy, kcw, kch)
        cxe, cye = str(ccx), str(ccy)
        bx, by, bw, bh = _cam_bounds(cam)
        if plan.track and not simple and (bw - ccw > 8 or bh - cch > 8):
            # the face moves inside the cam overlay -> let the cover crop follow it (same smooth path logic)
            allp = _track_for_clip(plan.track, start, dur, "source")
            pts = [p for p in allp if cam.x <= p[1] <= cam.x + cam.w and cam.y <= p[2] <= cam.y + cam.h]
            if len(pts) >= 3 and len(pts) >= 0.4 * len(allp):
                xs = _camera_path([(t, x) for t, x, _ in pts], dur, fps, bx + ccw / 2, bx + bw - ccw / 2, ccw)
                ylo, yhi = _cam_y_range(cam, _framing_face(plan, cam), cch, sh)
                ys = _camera_path([(t, y + 0.05 * cch) for t, _, y in pts], dur, fps,
                                  ylo + cch / 2, yhi + cch / 2, cch)
                tt = np.arange(len(xs)) / fps
                cxe, cye = _piecewise_expr(tt, xs - ccw / 2), _piecewise_expr(tt, ys - cch / 2)
                info["cam_follow"] = True
        if can_defer_fps and not info.get("cam_follow"):
            pre_split = "[0:v]setsar=1"
            deferred_fps = True
        else:
            pre_split = pre
        parts.append(f"{pre_split},split=2[s_cam][s_cont]")
        z_cam = _zoom_filter("cam_raw", "cam", W, cam_h, eff_zooms, targets={"cam", "top", "both"}, default_fy=0.42)
        cam_lbl = "cam_raw" if z_cam else "cam"
        parts.append(f"[s_cam]crop={ccw}:{cch}:{_esc_value(cxe)}:{_esc_value(cye)},"
                     f"scale={W}:{cam_h}:flags=lanczos,setsar=1[{cam_lbl}]")
        if z_cam:
            parts.append(z_cam)
            info["dynamic_zoom"] = True
        z_ct = _zoom_filter("cont_raw", "cont", W, cont_h, eff_zooms, targets={"gameplay", "bottom", "both"}, default_fy=0.5)
        ct_lbl = "cont_raw" if z_ct else "cont"
        parts.append(f"[s_cont]crop={kcw}:{kch}:{kcx}:{kcy},scale={W}:{cont_h}:flags=bicubic,setsar=1[{ct_lbl}]")
        if z_ct:
            parts.append(z_ct)
            info["dynamic_zoom"] = True
        parts.append("[cam][cont]vstack=inputs=2[stk]")
        if SEAM_LINE_PX:
            parts.append(f"[stk]drawbox=x=0:y={cam_h - SEAM_LINE_PX // 2}:w={W}:h={SEAM_LINE_PX}"
                         f":color=black@0.9:t=fill[base]")
        else:
            parts.append("[stk]null[base]")

    elif mode == "camb":
        cam = _usable_cam(plan)
        cam_h = geo.cam_rect[3]
        cont_h = H - cam_h
        ccw, cch, ccx, ccy = _cam_crop(plan, cam, W, cam_h)
        kcw, kch, kcx, kcy = _content_crop(plan, cam, W / cont_h)
        info["cam_crop"] = (ccx, ccy, ccw, cch)
        info["content_crop"] = (kcx, kcy, kcw, kch)
        pre_camb = "[0:v]setsar=1" if can_defer_fps else pre
        deferred_fps = can_defer_fps
        parts.append(f"{pre_camb},split=2[s_cam][s_cont]")
        z_cam = _zoom_filter("cam_raw", "cam", W, cam_h, eff_zooms, targets={"cam", "bottom"}, default_fy=0.42)
        cam_lbl = "cam_raw" if z_cam else "cam"
        parts.append(f"[s_cam]crop={ccw}:{cch}:{ccx}:{ccy},scale={W}:{cam_h}:flags=lanczos,setsar=1[{cam_lbl}]")
        if z_cam:
            parts.append(z_cam)
            info["dynamic_zoom"] = True
        z_ct = _zoom_filter("cont_raw", "cont", W, cont_h, eff_zooms, targets={"gameplay", "top"}, default_fy=0.5)
        ct_lbl = "cont_raw" if z_ct else "cont"
        parts.append(f"[s_cont]crop={kcw}:{kch}:{kcx}:{kcy},scale={W}:{cont_h}:flags=bicubic,setsar=1[{ct_lbl}]")
        if z_ct:
            parts.append(z_ct)
            info["dynamic_zoom"] = True
        parts.append("[cont][cam]vstack=inputs=2[stk]")
        if SEAM_LINE_PX:
            parts.append(f"[stk]drawbox=x=0:y={cont_h - SEAM_LINE_PX // 2}:w={W}:h={SEAM_LINE_PX}"
                         f":color=black@0.9:t=fill[base]")
        else:
            parts.append("[stk]null[base]")

    elif mode == "fit":
        fx, fy, fw, fh = geo.content_rect
        bw, bh = W // 4, H // 4
        info["fit_rect"] = (fx, fy, fw, fh)
        pre_fit = "[0:v]setsar=1" if can_defer_fps else pre
        deferred_fps = can_defer_fps
        parts.append(f"{pre_fit},split=2[s_bg][s_fg]")
        parts.append(f"[s_bg]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,"
                     f"crop={bw}:{bh},gblur=sigma=10,lutyuv=y=val*0.42:u=128+(val-128)*0.85:v=128+(val-128)*0.85,"
                     f"scale={W}:{H}:flags=bilinear,setsar=1[bg]")
        z_ft = _zoom_filter("fit_raw", "fitv", fw, fh, eff_zooms, targets={"cam", "gameplay", "fullcam"}, default_fy=0.5)
        ft_lbl = "fit_raw" if z_ft else "fitv"
        parts.append(f"[s_fg]scale={fw}:{fh}:flags=lanczos,setsar=1[{ft_lbl}]")
        if z_ft:
            parts.append(z_ft)
            info["dynamic_zoom"] = True
        if hook_png is not None and geo.hook_y is not None:
            parts.append(f"[bg][fitv]overlay=x={fx}:y={fy}:eof_action=pass[bgfg]")
            name, pw, ph = hook_png
            hy = int(round(geo.hook_y - ph / 2))
            hy = max(SAFE_TOP + 10, min(fy - ph - 16, hy)) if fy - ph - 16 >= SAFE_TOP + 10 else max(SAFE_TOP + 10, hy)
            info["hook_png_y"] = hy
            parts.append(f"[1:v]format=rgba[hook];[bgfg][hook]overlay=x={(W - pw) // 2}:y={hy}"
                         f":eof_action=repeat:format=auto[base]")
        else:
            parts.append(f"[bg][fitv]overlay=x={fx}:y={fy}:eof_action=pass[base]")

    elif mode == "fullcam":
        face = plan.face
        zoom = 1.0
        if face is not None and 0 < face.h < 0.13 * sh:     # tiny face (wide IRL shot) -> zoom in a bit
            zoom = _clampf(0.17 * sh / face.h, 1.0, 1.5)
        pts = _track_for_clip(plan.track, start, dur, "source")
        zoom_y = _fullcam_headroom_zoom(sw, sh, [p[2] for p in pts] or ([face.cy] if face is not None else []))
        info["fullcam_zoom_y"] = round(zoom_y, 3)
        zoom = max(zoom, zoom_y)
        cw, ch = _aspect_crop(sw, sh, W / H, zoom)
        info["fullcam_crop_size"] = (cw, ch)
        info["fullcam_zoom"] = round(zoom, 3)
        if not pts and face is not None:
            pts = [(0.0, face.cx, face.cy)]
        if not pts:
            fx = plan.content_focus_x if plan.content_focus_x is not None else sw / 2
            pts = [(0.0, fx, sh / 2)]
        # x follows cx; y follows cy (face ~38% from the top) only when the crop is shorter than the frame
        xs = _camera_path([(t, cx) for t, cx, _ in pts], dur, fps, cw / 2, sw - cw / 2, cw)
        ys = _camera_path([(t, cy + 0.12 * ch) for t, _, cy in pts], dur, fps, ch / 2, sh - ch / 2, ch)
        tt = np.arange(len(xs)) / fps
        x_left, y_top = xs - cw / 2, ys - ch / 2
        if simple:                                                # fallback: static crop at the median
            xe, ye = str(int(np.median(x_left))), str(int(np.median(y_top)))
        else:
            xe, ye = _piecewise_expr(tt, x_left), _piecewise_expr(tt, y_top)
        info["fullcam_x_range"] = (round(float(x_left.min()), 1), round(float(x_left.max()), 1))
        info["fullcam_expr_len"] = len(xe) + len(ye)
        z_fc = _zoom_filter("base_raw", "base", W, H, eff_zooms, targets={"cam", "fullcam"}, default_fy=FULLCAM_FACE_Y)
        fc_lbl = "base_raw" if z_fc else "base"
        parts.append(f"{pre},crop=w={cw}:h={ch}:x={_esc_value(xe)}:y={_esc_value(ye)},"
                     f"scale={W}:{H}:flags=bicubic,setsar=1[{fc_lbl}]")
        if z_fc:
            parts.append(z_fc)
            info["dynamic_zoom"] = True

    else:  # gameplay
        pre_gp = "[0:v]setsar=1" if can_defer_fps else pre
        deferred_fps = can_defer_fps
        if sw < sh:
            # Native vertical 9:16 portrait input -> fill full 1080x1920 cleanly without boxing into 4:3
            fcw, fch = _aspect_crop(sw, sh, W / H)
            fcx = int(round((sw - fcw) / 2))
            fcy = int(round((sh - fch) / 2))
            info["fg_crop"] = (fcx, fcy, fcw, fch)
            z_gp = _zoom_filter("fg_raw", "base", W, H, eff_zooms, targets={"cam", "gameplay"}, default_fy=0.5)
            fg_lbl = "fg_raw" if z_gp else "base"
            parts.append(f"{pre_gp},crop={fcw}:{fch}:{fcx}:{fcy},scale={W}:{H}:flags=bicubic,setsar=1[{fg_lbl}]")
            if z_gp:
                parts.append(z_gp)
                info["dynamic_zoom"] = True
        else:
            fg_h = geo.content_rect[3]
            bw, bh = W // 4, H // 4
            fcw, fch = _aspect_crop(sw, sh, W / fg_h)
            focus = plan.content_focus_x if plan.content_focus_x is not None else sw / 2
            fcx = int(round(_clampf(focus - fcw / 2, 0, sw - fcw)))
            fcy = int(round((sh - fch) / 2))
            info["fg_crop"] = (fcx, fcy, fcw, fch)
            parts.append(f"{pre_gp},split=2[s_bg][s_fg]")
            parts.append(f"[s_bg]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,"
                         f"crop={bw}:{bh},gblur=sigma=9,lutyuv=y=val*0.5:u=128+(val-128)*0.9:v=128+(val-128)*0.9,"
                         f"scale={W}:{H}:flags=bilinear,setsar=1[bg]")
            z_gp = _zoom_filter("fg_raw", "fg", W, fg_h, eff_zooms, targets={"cam", "gameplay"}, default_fy=0.5)
            fg_lbl = "fg_raw" if z_gp else "fg"
            parts.append(f"[s_fg]crop={fcw}:{fch}:{fcx}:{fcy},scale={W}:{fg_h}:flags=bicubic,setsar=1[{fg_lbl}]")
            if z_gp:
                parts.append(z_gp)
                info["dynamic_zoom"] = True
            if hook_png is not None:
                parts.append(f"[bg][fg]overlay=x=0:y={geo.content_rect[1]}:eof_action=pass[bgfg]")
                name, pw, ph = hook_png
                hy = int(round(geo.hook_y - ph / 2))
                hy = max(0, min(geo.content_rect[1] - ph + 20, hy))
                info["hook_png_y"] = hy
                parts.append(f"[1:v]format=rgba[hook];[bgfg][hook]overlay=x={(W - pw) // 2}:y={hy}"
                             f":eof_action=repeat:format=auto[base]")
            else:
                parts.append(f"[bg][fg]overlay=x=0:y={geo.content_rect[1]}:eof_action=pass[base]")

    last = "base"
    if deferred_fps:
        parts.append(f"[{last}]fps={fps:g}[base_fps]")
        last = "base_fps"
    z_canvas = _zoom_filter(last, "zcanvas", W, H, eff_zooms, targets={"canvas"}, default_fx=0.5, default_fy=0.42)
    if z_canvas:
        parts.append(z_canvas)
        last = "zcanvas"
        info["dynamic_zoom"] = True
    if subs:
        flt = "ass" if subs.lower().endswith(".ass") else "subtitles"
        parts.append(f"[{last}]{flt}=filename={_esc_value(subs)}:fontsdir={_esc_value(fontsdir)}[subbed]")
        last = "subbed"
    for k, (tidx, spec) in enumerate(text_inputs or []):
        parts.append(_text_overlay_filter(tidx, k, last, spec, W, H))
        last = f"txo{k}"
    if watermark_png is not None and wm_input_idx is not None:
        _, ww, wh = watermark_png
        wx = max(24, W - ww - 32)
        wy = 155
        parts.append(f"[{wm_input_idx}:v]format=rgba[wm];[{last}][wm]overlay=x={wx}:y={wy}"
                     f":eof_action=repeat:format=auto[wmed]")
        last = "wmed"
    if str(out_quality or "").lower().startswith("720p"):
        parts.append(f"[{last}]scale=720:1280:flags=bicubic,format=yuv420p[vout]")
    else:
        parts.append(f"[{last}]format=yuv420p[vout]")

    alabel = None
    if sfx_inputs:
        base_afx = ["aformat=sample_rates=48000:channel_layouts=stereo", "aresample=48000"]
        if loud and has_audio:
            base_afx.append("loudnorm=I=-14:TP=-1.5:LRA=11")
        base_afx.append("apad")
        parts.append(f"[{audio_in}]{','.join(base_afx)}[amain]")
        mix_ins = ["[amain]"]
        for k, (idx, t_s, gain_db) in enumerate(sfx_inputs):
            ms = max(0, int(round(t_s * 1000.0)))
            parts.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                         f"volume={gain_db:.1f}dB,adelay={ms}|{ms}[asfx{k}]")
            mix_ins.append(f"[asfx{k}]")
        parts.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:"
                     f"dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]")
        alabel = "aout"
        info["sfx_mixed"] = len(sfx_inputs)
    return ";\n".join(parts), "vout", alabel


# ==============================================================================================================
# render
# ==============================================================================================================

def _parse_libass_log(stderr: str, info: dict) -> None:
    fonts, warns = [], []
    for line in stderr.splitlines():
        if "fontselect:" in line:
            fonts.append(line.split("fontselect:", 1)[1].strip())
        elif "Glyph 0x" in line and "not found" in line:
            warns.append(line.split("]", 1)[-1].strip())
        elif "Error opening font" in line or "No usable fontconfig" in line:
            warns.append(line.split("]", 1)[-1].strip())
    info["fonts_used"] = sorted(set(fonts))
    if warns:
        info.setdefault("warnings", []).extend(sorted(set(warns))[:10])
        log.warning("libass: %s", "; ".join(sorted(set(warns))[:3]))


def _move_into_place(tmp: Path, out: Path) -> None:
    """os.replace with retries: on Windows a video player / antivirus may hold `out` open for a moment."""
    for i in range(10):
        try:
            os.replace(tmp, out)
            return
        except PermissionError:
            if i == 9:
                raise RuntimeError(f"cannot overwrite {out} - is it open in a video player? "
                                   f"The finished render is at {tmp}")
            time.sleep(0.5)


# stderr lines that mean the subtitle FILE is unusable (as opposed to a graph/encoder problem)
_SUBS_ERR_RE = re.compile(r"Could not create a libass track|Unable to open subs|Error (?:initializing|opening|while "
                          r"processing) (?:the )?filter '?(?:subtitles|ass)'?|Parsed_(?:subtitles|ass)_\d+ @ [^]]*\] "
                          r"(?:Unable|Could not|Error|Failed)", re.I)

_NVENC_OK: bool | None = None


def _nvenc_available() -> bool:
    """True when ffmpeg's h264_nvenc works here (needs only the NVIDIA driver, not the CUDA toolkit)."""
    global _NVENC_OK
    if _NVENC_OK is None:
        try:
            r = _run([_find_tool("ffmpeg"), "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                      "color=s=1080x1920:d=0.2", "-c:v", "h264_nvenc", "-f", "null", "-"], timeout=60)
            _NVENC_OK = r.returncode == 0
        except Exception:
            _NVENC_OK = False
    return _NVENC_OK


class _RenderAttempt(typing.TypedDict, total=False):
    simple: bool
    hook: tuple[str, int, int] | None
    wm: tuple[str, int, int] | None
    subs: str | None
    loud: bool
    enc: str
    zooms: list[dict] | None
    sfx: list[tuple[str, float, float]]
    texts: list[tuple[str, int, int, int, float, float]]
    bg: Path | None
    font_fallback: bool
    expected: dict[str, dict]


def _video_enc_args(enc: str, *, crf: int = 20, preset: str = "veryfast") -> list[str]:
    if enc == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", str(crf + 3),
                "-b:v", "0", "-maxrate", "14M", "-bufsize", "28M", "-spatial-aq", "1", "-bf", "2"]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-threads", str(_work_threads())]


def _work_threads() -> int:
    """FFmpeg encode/filter threads: a share of the CPU cores (loadctl), so a render never takes the whole PC."""
    try:
        import loadctl
        return loadctl.thread_budget()
    except Exception:
        return 0                                # ffmpeg default (all cores)


def _ffmpeg_global_thread_args() -> list[str]:
    n = _work_threads()
    return ["-filter_complex_threads", str(n), "-filter_threads", str(n)] if n > 0 else []


def _resolve_encoder_chain(encoder: str | None) -> list[str]:
    enc = (encoder or "auto").strip().lower()
    if enc == "auto":
        return ["nvenc", "x264"] if _nvenc_available() else ["x264"]
    if enc == "nvenc":
        return ["nvenc", "x264"] if _nvenc_available() else ["x264"]
    return ["x264"]


def _resolve_target_fps(src_fps: float | None, out_quality: str | None = None) -> float:
    oq = str(out_quality or "").strip().lower()
    if "720" in oq or "30" in oq:
        return 30.0
    if "60" in oq:
        return 60.0
    if src_fps and src_fps >= 50.0:
        return 60.0
    return 30.0


def _stage_sfx(sfx: list[dict] | None, work: Path, sfx_custom_dir: str | Path | None,
               info: dict) -> list[tuple[str, float, float]]:
    """Copy valid SFX files into `work` and return [(rel_name, t_seconds, gain_db), ...]."""
    staged: list[tuple[str, float, float]] = []
    if not sfx:
        return staged
    try:
        import sfx as sfx_mod
        sfx_root = sfx_mod.SFX_DIR.resolve()
        c_dir = Path(sfx_custom_dir).resolve() if sfx_custom_dir else None
        for k, item in enumerate(sfx[:16]):
            if not isinstance(item, dict):
                continue
            try:
                t_s = float(item.get("t", 0.0))
                g_db = float(item.get("gain_db", -5.0))
                if not (math.isfinite(t_s) and math.isfinite(g_db)):
                    continue
                sid = item.get("id") or item.get("sfx_id") or item.get("name") or ""
                sp = sfx_mod.sfx_path(sid, custom_dir=c_dir)
                if sp is None and item.get("path"):
                    cand = Path(item["path"]).resolve()
                    allowed_roots = [sfx_root] + ([c_dir] if c_dir else [])
                    if cand.exists() and any(r in cand.parents for r in allowed_roots):
                        sp = cand
                if sp and sp.exists():
                    rel = f"sfx_{k}{sp.suffix.lower() or '.wav'}"
                    shutil.copyfile(sp, work / rel)
                    staged.append((rel, max(0.0, t_s), g_db))
            except Exception as e:
                info.setdefault("warnings", []).append(f"sfx {k} staging failed: {e}")
                log.warning("sfx %d staging failed: %s", k, e)
    except Exception as e:
        info.setdefault("warnings", []).append(f"sfx staging failed: {e}")
        log.warning("sfx staging failed: %s", e)
    return staged


def render_short(src, plan: LayoutPlan, out, *, ass_path=None, hook_text=None, watermark: str | None = None,
                 zooms: list[dict] | None = None, sfx: list[dict] | None = None,
                 text_overlays: list[dict] | None = None, split_bg_path: str | Path | None = None,
                 sfx_custom_dir: str | Path | None = None,
                 out_quality: str = "1080p30",
                 start: float = 0.0, duration: float | None = None, fps: int = 30, info: dict | None = None,
                 loudnorm: bool = True, crf: int = 20, preset: str = "veryfast", encoder: str = "x264",
                 track_timebase: str = "auto", min_duration: float = MIN_CLIP_S, verify_fonts: bool = True,
                 font_retries: int = 2) -> Path:
    """Render `src[start:start+duration]` as a 1080x1920 Short laid out according to `plan`.

    ass_path   ASS (or SRT) subtitles timed relative to the clip start, made for the 1080x1920 canvas.
    hook_text  title for the gameplay layout's white box (ignored in other modes; None = no box).
    track_timebase  clock of plan.track times: "source" (seconds into `src`, shifted by `start`), "clip" (seconds
               from the clip start, e.g. facecam ran on the cut clip) or "auto" (default: plan.debug["track_timebase"]
               if set, else guessed from which interpretation covers the clip window; ambiguous guesses add a
               warning). Integrators should pass it explicitly whenever start > 0.
    min_duration    raise ValueError when less than this much video is left after `start` (default 1 s) instead of
               producing a few-frame "Short". A clip shortened by the end of the file gets a warning in info.
    The output always lasts the full clip duration: source audio that ends early is padded with silence.
    verify_fonts  check libass's log that every caption family provided by a staged font file really used that
               file (and that no glyph it contains was reported missing). On failure the render is retried up to
               `font_retries` times with freshly copied fonts, then once with the system font Microsoft JhengHei
               Bold (logged as an ERROR, info["font_fallback"]). info["font_check"] = "ok" | "failed: ...".
    info       optional dict that receives diagnostics (timings, crops, fonts libass selected, warnings, cmd).
    loudnorm   normalise speech loudness to -14 LUFS (YouTube's reference level).
    encoder    "x264" (default, libx264 `preset`/`crf`), "nvenc" or "auto" (= NVIDIA GPU encoder when it works,
               ~2.4x faster and leaves the CPU to Whisper; any GPU failure falls back to libx264 automatically).
    Raises RuntimeError with ffmpeg's error tail if every attempt fails.
    """
    t_begin = time.time()
    info = info if info is not None else {}
    info.setdefault("warnings", [])
    src = Path(src).resolve()
    out = Path(out).resolve()
    if not src.exists():
        raise FileNotFoundError(src)
    out.parent.mkdir(parents=True, exist_ok=True)
    pr = probe(src)
    if not pr["w"] or not pr["h"]:
        raise RuntimeError(f"no video stream in {src}")
    plan = _scale_plan(plan, pr["w"], pr["h"])
    start = max(0.0, float(start or 0.0))
    total = pr.get("v_duration") or pr["duration"]           # the VIDEO stream decides where the clip can end
    if total is not None and start >= total - 0.05:
        raise ValueError(f"start={start:.2f}s is beyond the end of {src.name} ({total:.2f}s)")
    req = float(duration) if duration and float(duration) > 0 else None
    dur = req if req else ((total - start) if total else None)
    if dur is None:
        raise ValueError("duration unknown - pass duration=")
    if total is not None:
        dur = min(dur, total - start)
    if dur < min(float(min_duration or 0.0), req or float("inf")):
        raise ValueError(f"only {dur:.2f}s of video left after start={start:.2f}s in {src.name} "
                         f"({total:.2f}s long) - too short for a Short")
    dur = max(0.1, dur)
    if req and dur < req - 0.05:
        info["warnings"].append(f"clip shortened: {req:.1f}s requested but the video ends {dur:.1f}s after start")
        info["shortened"] = True
    a_end = pr.get("a_duration")
    if pr["has_audio"] and a_end is not None and a_end < start + dur - 0.5:
        info["warnings"].append(f"source audio ends at {a_end:.1f}s (clip ends at {start + dur:.1f}s) - "
                                f"padded with silence")
    tb, why = _resolve_track_timebase(plan.track, start, dur,
                                      track_timebase if (track_timebase or "auto") != "auto"
                                      else str((plan.debug or {}).get("track_timebase", "auto")))
    info["track_timebase"] = tb
    if plan.track and why == "auto-ambiguous":
        info["warnings"].append("plan.track timebase is ambiguous - assumed SOURCE times; pass "
                                "track_timebase='source'|'clip' to render_short")
    if plan.track and tb == "clip":                          # normalise to source times for the graph builder
        plan.track = [(t + start, x, y) for t, x, y in _finite_track(plan.track)]
    if plan.track2 and tb == "clip":
        plan.track2 = [(t + start, x, y) for t, x, y in _finite_track(plan.track2)]
    oq = str(out_quality or "1080p30").strip().lower()
    if "60" in oq and not fps:
        fps = 60.0
    elif "60" in oq and int(fps) == 30:
        fps = 60.0
    else:
        fps = float(fps or 30)
    bg_src = Path(split_bg_path).resolve() if split_bg_path else None
    if bg_src is not None and not bg_src.exists():
        info["warnings"].append(f"split background missing: {bg_src}")
        bg_src = None
    geo = layout_geometry(plan, split_bg=(bg_src is not None))
    info.update(mode=geo.mode, requested_mode=plan.mode, start=start, duration=round(dur, 3),
                src_size=(pr["w"], pr["h"]), out_quality=oq)
    if geo.mode != plan.mode:
        why = "portrait source shown whole" if geo.mode == "fit" else "no usable cam rectangle"
        info["warnings"].append(f"mode {plan.mode} -> {geo.mode} ({why})")
        log.warning("render: %s plan -> %s layout (%s)", plan.mode, geo.mode, why)

    ass_src = Path(ass_path).resolve() if ass_path else None
    if ass_src is not None and not ass_src.exists():
        info["warnings"].append(f"subtitle file missing: {ass_src}")
        log.warning("subtitle file %s does not exist - rendering without captions", ass_src)
        ass_src = None

    work = Path(tempfile.mkdtemp(prefix="flickcut_render_"))
    try:
        subs_name = None
        ass_text = ""
        expected: dict = {}
        if ass_src is not None:
            subs_name = "subs" + (ass_src.suffix.lower() if ass_src.suffix.lower() in (".ass", ".ssa", ".srt") else ".ass")
            raw = ass_src.read_bytes()
            (work / subs_name).write_bytes(raw)
            ass_text = raw.decode("utf-8-sig", "replace")
            font_srcs: list = []
            info["fonts_staged"] = _prepare_fonts(work / "fonts", ass_text, sources=font_srcs)
            expected = _expected_fonts(font_srcs, _ass_font_names(ass_text))
            info["fonts_expected"] = {k: sorted(v["ps"]) for k, v in expected.items()}
        else:
            (work / "fonts").mkdir()
        hook = None
        if (geo.mode == "gameplay" or (geo.mode == "fit" and geo.hook_y is not None)) and hook_text:
            try:
                sz = render_hook_png(hook_text, work / "hook.png")
                if sz:
                    hook = ("hook.png", *sz)
            except Exception as e:                             # a broken title must never kill the render
                info["warnings"].append(f"hook box failed: {e}")
                log.warning("hook PNG failed: %s", e)
        wm = None
        if watermark:
            try:
                wsz = render_watermark_png(watermark, work / "watermark.png")
                if wsz:
                    wm = ("watermark.png", *wsz)
            except Exception as e:
                info["warnings"].append(f"watermark failed: {e}")
                log.warning("watermark PNG failed: %s", e)

        staged_texts: list[dict] = []
        if text_overlays:
            for k, item in enumerate(text_overlays[:12]):
                try:
                    spec = _stage_text(item, k, work, dur)
                    if spec:
                        staged_texts.append(spec)
                except Exception as e:
                    info["warnings"].append(f"text overlay {k} failed: {e}")

        staged_sfx = _stage_sfx(sfx, work, sfx_custom_dir, info)

        tmp_out = out.with_name(out.stem + ".part" + out.suffix)
        enc = (encoder or "x264").lower()
        if enc == "auto":
            enc = "nvenc" if _nvenc_available() else "x264"
        elif enc == "nvenc" and not _nvenc_available():
            info["warnings"].append("NVENC not available - using libx264")
            enc = "x264"
        info["encoder"] = enc
        attempts: list[_RenderAttempt] = [
            _RenderAttempt(simple=False, hook=hook, wm=wm, subs=subs_name, loud=loudnorm, enc=enc,
                           zooms=zooms, sfx=staged_sfx, texts=staged_texts, bg=bg_src),
        ]
        if enc != "x264":                                     # GPU encoder hiccup -> same render on the CPU
            attempts.append(_RenderAttempt(simple=False, hook=hook, wm=wm, subs=subs_name, loud=loudnorm, enc="x264",
                                           zooms=zooms, sfx=staged_sfx, texts=staged_texts, bg=bg_src))
        if zooms or staged_sfx or staged_texts or bg_src:     # effects hiccup -> clean render without zooms/SFX/text
            attempts.append(_RenderAttempt(simple=False, hook=hook, wm=wm, subs=subs_name, loud=loudnorm, enc="x264",
                                           zooms=None, sfx=[], texts=[], bg=None))
        attempts.append(_RenderAttempt(simple=True, hook=None, wm=wm, subs=subs_name, loud=False, enc="x264",
                                       zooms=None, sfx=[], texts=[], bg=None))
        if subs_name:
            attempts.append(_RenderAttempt(simple=True, hook=None, wm=None, subs=None, loud=False, enc="x264",
                                           zooms=None, sfx=[], texts=[], bg=None))
        last_err = ""
        font_tries = 0
        queue: list[_RenderAttempt] = list(attempts)
        n = 0
        while queue:
            a = queue.pop(0)
            n += 1
            a_hook = a.get("hook")
            a_wm = a.get("wm")
            a_bg = a.get("bg")
            a_subs = a.get("subs")
            a_simple = bool(a.get("simple"))
            a_loud = bool(a.get("loud"))
            a_enc = a.get("enc", "x264")
            a_texts = a.get("texts") or []
            a_sfx = a.get("sfx") or []
            attempt_geo = layout_geometry(plan, split_bg=(a_bg is not None and not a_simple))
            next_idx = 1
            if a_hook is not None and a_bg is None:
                next_idx += 1
            wm_idx = None
            if a_wm is not None:
                wm_idx = next_idx
                next_idx += 1
            bg_idx = None
            if a_bg is not None:
                bg_idx = next_idx
                next_idx += 1
            text_idx_list: list[tuple[int, dict]] = []
            for spec in a_texts:
                text_idx_list.append((next_idx, spec))
                next_idx += 1
            if pr["has_audio"]:
                audio_in = "0:a:0"
            else:
                audio_in = f"{next_idx}:a:0"
                next_idx += 1
            sfx_idx_list: list[tuple[int, float, float]] = []
            for _rel, t_s, g_db in a_sfx:
                sfx_idx_list.append((next_idx, t_s, g_db))
                next_idx += 1
            graph, vlabel, alabel = _build_graph(
                plan, attempt_geo, fps=fps, dur=dur, start=start, subs=a_subs,
                hook_png=(a_hook if a_bg is None else None),
                simple=a_simple, info=info, watermark_png=a_wm, wm_input_idx=wm_idx,
                zooms=a.get("zooms"), sfx_inputs=sfx_idx_list, text_inputs=text_idx_list,
                split_bg_idx=bg_idx, out_quality=oq,
                audio_in=audio_in, loud=a_loud, has_audio=pr["has_audio"],
                fontsdir=("fonts_fb" if a.get("font_fallback") else "fonts"),
                src_fps=pr.get("fps"),
            )
            (work / "graph.txt").write_text(graph, encoding="utf-8")
            cmd = [_find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-y", *_ffmpeg_global_thread_args()]
            if start > 0:
                cmd += ["-ss", f"{start:.3f}"]
            cmd += ["-t", f"{dur:.3f}", "-i", str(src)]
            if a_hook is not None and a_bg is None:
                cmd += ["-i", a_hook[0]]
            if a_wm is not None:
                cmd += ["-i", a_wm[0]]
            if a_bg is not None:
                cmd += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(a_bg)]
            for spec in a_texts:
                cmd += _text_input_args(spec)
            if not pr["has_audio"]:
                cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            for rel, _, _ in a_sfx:
                cmd += ["-i", rel]
            if alabel is not None:
                cmd += ["-/filter_complex", "graph.txt", "-map", f"[{vlabel}]", "-map", f"[{alabel}]"]
            else:
                cmd += ["-/filter_complex", "graph.txt", "-map", f"[{vlabel}]", "-map", audio_in]
                # apad + output -t: audio that ends before the video is padded with silence instead of cutting the
                # Short short (the old -shortest did that silently); -t keeps the padded audio from running on.
                afx = ["loudnorm=I=-14:TP=-1.5:LRA=11", "aresample=48000"] if (a_loud and pr["has_audio"]) else []
                cmd += ["-af", ",".join(afx + ["apad"])]
            cmd += _video_enc_args(a_enc, crf=crf, preset=preset)
            cmd += ["-pix_fmt", "yuv420p", "-profile:v", "high", "-r", f"{fps:g}", "-g", str(int(fps * 2)),
                    "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                    "-movflags", "+faststart", "-t", f"{dur:.3f}", "-f", "mp4", str(tmp_out)]
            info["cmd"] = " ".join(f'"{c}"' if " " in c else c for c in cmd)
            t0 = time.time()
            try:
                r = _run(cmd, cwd=str(work), timeout=max(300.0, dur * 30))
                ok = r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 1000
                stderr = r.stderr
            except subprocess.TimeoutExpired as e:
                ok, stderr = False, f"timeout after {e.timeout:.0f}s"
            info["attempt"] = n
            info["ffmpeg_seconds"] = round(time.time() - t0, 2)
            if ok and a_subs and verify_fonts:
                probs = _check_fonts(stderr, a.get("expected", expected))
                if probs and font_tries < font_retries:
                    # libass did not use the staged caption font (seen under memory pressure with several renders
                    # at once: the 17 MB memory font failed to load -> Arial + a thin CJK fallback). Re-stage the
                    # fonts as real copies and render again after a short pause.
                    font_tries += 1
                    msg = f"caption font check failed ({'; '.join(probs[:2])}) - retry {font_tries}/{font_retries}"
                    log.warning("render: %s", msg)
                    info["warnings"].append(msg)
                    info["font_problems"] = list(dict.fromkeys(info.get("font_problems", []) + probs[:4]))
                    try:
                        tmp_out.unlink()
                    except OSError:
                        pass
                    shutil.rmtree(work / "fonts", ignore_errors=True)
                    _prepare_fonts(work / "fonts", ass_text, copy=True)
                    time.sleep(min(6.0, 1.5 * font_tries))
                    queue.insert(0, a)
                    continue
                if probs and not a.get("font_fallback"):
                    # last resort: a known-good system font (DirectWrite memory-maps it, nothing to load into RAM)
                    msg = (f"caption font still wrong after {font_tries} retries ({'; '.join(probs[:2])}) - "
                           f"falling back to {SAFE_CAPTION_FONT} Bold")
                    log.error("render: %s", msg)
                    info["warnings"].append(msg)
                    info["font_problems"] = list(dict.fromkeys(info.get("font_problems", []) + probs[:4]))
                    try:
                        tmp_out.unlink()
                    except OSError:
                        pass
                    fb_name = "subs_fallback.ass"
                    (work / fb_name).write_text(_ass_with_family(ass_text, SAFE_CAPTION_FONT), encoding="utf-8")
                    fb_dir = work / "fonts_fb"
                    fb_dir.mkdir(exist_ok=True)        # separate empty fontsdir -> system fonts without wiping work/fonts
                    fb_sources = (_windows_font_files({SAFE_CAPTION_FONT}) if sys.platform == "win32"
                                  else _linux_fallback_fonts())
                    fb_exp = _expected_fonts(fb_sources, {SAFE_CAPTION_FONT})
                    fb_attempt: _RenderAttempt = dict(a)  # type: ignore[assignment]
                    fb_attempt["subs"] = fb_name
                    fb_attempt["font_fallback"] = True
                    fb_attempt["expected"] = fb_exp
                    queue.insert(0, fb_attempt)
                    continue
                info["font_check"] = "ok" if not probs else "failed: " + "; ".join(probs[:3])
                if probs:
                    log.error("render: caption font wrong even with the fallback font: %s", "; ".join(probs[:3]))
                if a.get("font_fallback"):
                    info["font_fallback"] = SAFE_CAPTION_FONT
            if ok:
                _parse_libass_log(stderr, info)
                _move_into_place(tmp_out, out)
                break
            tail = "\n".join(l for l in stderr.splitlines()[-25:] if l.strip())
            last_err = tail
            log.warning("render attempt %d failed (%s):\n%s", n, a, tail)
            info["warnings"].append(f"attempt {n} failed: {tail.splitlines()[-1] if tail else '?'}")
            try:
                tmp_out.unlink()
            except OSError:
                pass
            if a_subs and _SUBS_ERR_RE.search(stderr):
                # the subtitle file itself is broken: drop ONLY the captions, keep hook/loudnorm/follow-crop
                info["warnings"].append("subtitle file rejected by libass - rendering without captions")
                nxt: list[_RenderAttempt] = []
                for x in [a] + queue:
                    nx: _RenderAttempt = dict(x)  # type: ignore[assignment]
                    nx["subs"] = None
                    if nx not in nxt:
                        nxt.append(nx)
                queue = nxt
        else:
            info["graph"] = graph
            raise RuntimeError(f"ffmpeg render failed for {src.name}:\n{last_err}")
        if n > 1 and any(a.get(k) != attempts[0].get(k) for k in ("simple", "hook", "subs", "loud", "enc")):
            info["degraded"] = True             # (a plain font retry with identical settings is not a degradation)
            if not a.get("subs") and subs_name:
                info["warnings"].append("rendered WITHOUT captions (subtitle filter failed)")
        info["graph"] = graph
    finally:
        if os.environ.get("FLICKCUT_KEEP_RENDER_TMP") != "1":
            shutil.rmtree(work, ignore_errors=True)
        else:
            info["workdir"] = str(work)
    info["seconds"] = round(time.time() - t_begin, 2)
    log.info("render %s [%s] %.1fs clip in %.1fs", out.name, geo.mode, dur, info["seconds"])
    return out


def apply_canvas_edits(src, out, *, zooms: list[dict] | None = None, sfx: list[dict] | None = None,
                       text_overlays: list[dict] | None = None,
                       trim_start: float = 0.0, trim_end: float | None = None,
                       split_bg_path: str | Path | None = None,
                       ass_path: str | Path | None = None,
                       sfx_custom_dir: str | Path | None = None,
                       out_quality: str | None = None,
                       encoder: str = "auto",
                       info: dict | None = None, crf: int = 20, preset: str = "veryfast") -> Path:
    """Fast non-destructive post-render editor: applies optional trim, canvas zooms (x, y, z), timed meme text
    popups, optional bottom split-screen background loop, optional ASS subtitles, and SFX cues directly onto an
    already-rendered 1080x1920 Short MP4 (used when no raw bundle exists).
    Note: zoom/SFX/text timestamps passed in should already be relative to `trim_start`."""
    t0 = time.time()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    if not src.exists():
        raise FileNotFoundError(src)
    pr = probe(src)
    raw_w, raw_h = int(pr["w"] or W), int(pr["h"] or H)
    pw, ph = max(2, raw_w & ~1), max(2, raw_h & ~1)
    full_dur = float(pr.get("v_duration") or pr["duration"] or 1.0)
    t_start = max(0.0, min(full_dur - 0.5, float(trim_start or 0.0)))
    t_end = full_dur if (trim_end is None or float(trim_end) <= 0) else min(full_dur, float(trim_end))
    if t_end - t_start < 0.5:
        t_start, t_end = 0.0, full_dur
    dur = max(0.5, t_end - t_start)
    trimmed = (t_start > 0.02) or (t_end < full_dur - 0.02)
    bg_src = Path(split_bg_path).resolve() if split_bg_path else None
    if bg_src is not None and not bg_src.exists():
        bg_src = None
    ass_src = Path(ass_path).resolve() if ass_path else None
    if ass_src is not None and not ass_src.exists():
        ass_src = None
    oq = str(out_quality or "").strip().lower()
    want_720 = ("720" in oq) and (pw > 720)
    target_fps = _resolve_target_fps(pr.get("fps"), oq)
    fps_change = bool(pr.get("fps") and abs(float(pr["fps"]) - target_fps) > 5.0 and oq)
    if not zooms and not sfx and not text_overlays and not trimmed and not bg_src and not ass_src and not want_720 and not fps_change:
        if src != out:
            shutil.copyfile(src, out)
        info["seconds"] = round(time.time() - t0, 2)
        return out
    work = Path(tempfile.mkdtemp(prefix="flickcut_edit_"))
    try:
        subs_name = None
        if ass_src is not None:
            subs_name = "subs.ass"
            raw_ass = ass_src.read_bytes()
            (work / subs_name).write_bytes(raw_ass)
            _prepare_fonts(work / "fonts", raw_ass.decode("utf-8-sig", "replace"))

        staged_texts: list[dict] = []
        for k, item in enumerate((text_overlays or [])[:12]):
            try:
                spec = _stage_text(item, k, work, dur)
            except Exception as e:
                info.setdefault("warnings", []).append(f"text overlay {k} failed: {e}")
                spec = None
            if spec:
                staged_texts.append(spec)

        staged_sfx = _stage_sfx(sfx, work, sfx_custom_dir, info)

        base_cmd = [_find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y", *_ffmpeg_global_thread_args()]
        if t_start > 0.02:
            base_cmd += ["-ss", f"{t_start:.3f}"]
        base_cmd += ["-t", f"{dur:.3f}", "-i", str(src)]
        next_idx = 1

        parts: list[str] = []
        vcur = "0:v"
        if raw_w != pw or raw_h != ph:
            parts.append(f"[{vcur}]crop={pw}:{ph}:0:0[veven]")
            vcur = "veven"
        if bg_src is not None:
            bg_idx = next_idx
            next_idx += 1
            base_cmd += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(bg_src)]
            top_h = (ph // 2) & ~1
            bot_h = ph - top_h
            top_y = max(0, min(ph - top_h, int(ph * 0.10) & ~1))
            parts.append(f"[{vcur}]crop={pw}:{top_h}:0:{top_y},setsar=1[vtop]")
            parts.append(f"[{bg_idx}:v]fps={target_fps:g},scale={pw}:{bot_h}:force_original_aspect_ratio=increase:flags=lanczos,"
                         f"crop={pw}:{bot_h},setsar=1[vbg]")
            parts.append("[vtop][vbg]vstack=inputs=2[vbgstack]")
            vcur = "vbgstack"

        norm_zooms = [{**z, "target": "canvas"} for z in (zooms or []) if isinstance(z, dict)]
        zf = _zoom_filter(vcur, "vz", pw, ph, norm_zooms, targets={"canvas"}, default_fx=0.5, default_fy=0.42)
        if zf:
            parts.append(zf)
            vcur = "vz"
            info["dynamic_zoom"] = True

        if subs_name:
            parts.append(f"[{vcur}]subtitles=filename={subs_name}:fontsdir=fonts[vsub]")
            vcur = "vsub"

        for k, spec in enumerate(staged_texts):
            base_cmd += _text_input_args(spec)
            parts.append(_text_overlay_filter(next_idx, k, vcur, spec, pw, ph))
            vcur = f"txo{k}"
            next_idx += 1
        if want_720:
            parts.append(f"[{vcur}]scale=720:1280:flags=lanczos,setsar=1,format=yuv420p[vout]")
        else:
            parts.append(f"[{vcur}]format=yuv420p[vout]")

        if pr["has_audio"]:
            ain = "0:a:0"
        else:
            base_cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            ain = f"{next_idx}:a:0"
            next_idx += 1
        for rel, _, _ in staged_sfx:
            base_cmd += ["-i", rel]
        if staged_sfx:
            parts.append(f"[{ain}]aformat=sample_rates=48000:channel_layouts=stereo,aresample=48000,apad[amain]")
            mix_ins = ["[amain]"]
            for k, (_, t_s, g_db) in enumerate(staged_sfx):
                ms = max(0, int(round(t_s * 1000.0)))
                parts.append(f"[{next_idx + k}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                             f"volume={g_db:.1f}dB,adelay={ms}|{ms}[asfx{k}]")
                mix_ins.append(f"[asfx{k}]")
            parts.append(f"{''.join(mix_ins)}amix=inputs={len(mix_ins)}:duration=first:"
                         f"dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]")
            info["sfx_mixed"] = len(staged_sfx)
            amap = "[aout]"
        else:
            amap = ain
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".part" + out.suffix)
        last_err = ""
        for enc_try in _resolve_encoder_chain(encoder):
            cmd = list(base_cmd) + [
                "-/filter_complex", "graph.txt", "-map", "[vout]", "-map", amap,
                *_video_enc_args(enc_try, crf=crf, preset=preset),
                "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}", "-g", str(int(target_fps * 2)),
                "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart", "-t", f"{dur:.3f}", "-f", "mp4", str(tmp_out),
            ]
            try:
                r = _run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    info["encoder"] = enc_try
                    _move_into_place(tmp_out, out)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Live edit render failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    info["seconds"] = round(time.time() - t0, 2)
    return out


from render_effects import (  # noqa: E402
    CLEAN_VOICE_AF,
    COLOR_FILTERS,
    HIT_KINDS,
    LOUDNESS_AF,
    MERGE_TRANSITIONS,
    RANK_HIGHLIGHT,
    RANK_LIST_BOTTOM,
    _MERGE_AUTO_CYCLE,
    _RichText,
    _fit_lines,
    _hits_filter,
    add_cold_open,
    add_freezes,
    apply_cuts,
    apply_finish,
    apply_hits,
    apply_speed_segments,
    clean_cuts,
    clean_freezes,
    clean_hits,
    cold_open_window,
    finish_is_noop,
    merge_clips,
    merge_transition_plan,
    render_ranking_pngs,
    shift_for_freezes,
    time_after_cuts,
)


__all__ = ["layout_geometry", "render_short", "apply_canvas_edits", "apply_speed_segments", "apply_cuts",
           "add_cold_open", "cold_open_window", "full_screen_game", "apply_finish", "merge_clips", "merge_transition_plan", "apply_hits", "clean_hits", "add_freezes", "clean_freezes", "shift_for_freezes", "render_ranking_pngs", "MERGE_TRANSITIONS", "finish_is_noop", "COLOR_FILTERS",
           "render_hook_png", "render_watermark_png", "render_text_callout_png", "probe"]
