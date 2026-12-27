"""
Shared data types + canvas geometry for the Reels-style Shorts pipeline.

Pipeline:  hype.py (when)  ->  facecam.py (where is the cam)  ->  captions.py (what is said)
           -> render.py (compose 1080x1920 with ffmpeg)

This file is the contract between those modules. Keep it dependency-free (stdlib only).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

CANVAS_W, CANVAS_H = 1080, 1920

# YouTube Shorts UI covers the bottom ~18% (title, channel, music) and a ~150px column on the right
# (like/comment/share buttons). Captions and faces must stay inside this safe zone.
SAFE_TOP, SAFE_BOTTOM = 220, 1540
SAFE_LEFT, SAFE_RIGHT = 60, 960

# Split layout: cam panel on top, content below, captions straddling the seam between them.
# Cam panel height follows the detected cam's own aspect ratio, clamped between
# 1:2.5 (cam:content heights, very wide cam strip) and ~1:1.5 (tall/square cams).
SPLIT_CAM_MIN_H = 548     # 548 : 1372  == 1 : 2.5
SPLIT_CAM_MAX_H = 760     # 760 : 1160  ~= 1 : 1.5


@dataclass
class Box:
    """Rectangle in SOURCE video pixels."""
    x: int
    y: int
    w: int
    h: int

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def clamp(self, W: int, H: int) -> "Box":
        x = max(0, min(self.x, max(0, W - 2)))
        y = max(0, min(self.y, max(0, H - 2)))
        w = max(1 if W < 2 else 2, min(self.w, max(0, W - x)))
        h = max(1 if H < 2 else 2, min(self.h, max(0, H - y)))
        return Box(x, y, w, h)


LayoutMode = Literal["split", "fullcam", "gameplay", "dualcam"]


@dataclass
class LayoutPlan:
    """Output of facecam.analyze_layout().

    mode = "split":    streamer cam overlay detected. `cam` = the cam overlay rectangle (whole overlay,
                       not just the face). Rendered on top; the rest of the stream below.
    mode = "dualcam":  two distinct live cameras (e.g. Omegle, Discord call, podcast, 2-person reaction).
                       `cam` = top panel source rect, `cam2` = bottom panel source rect, stacked 50/50.
    mode = "fullcam":  the camera (or VTuber avatar) IS the whole stream (Just Chatting / IRL / VTuber).
                       `track` gives the face centre over time for a smooth 9:16 follow-crop.
    mode = "gameplay": no usable face. Gameplay-only layout.
    """
    mode: LayoutMode
    src_w: int
    src_h: int
    cam: Box | None = None                 # split/dualcam: primary cam rect
    face: Box | None = None                # representative face box (median), any mode
    track: list[tuple[float, float, float]] | None = None   # fullcam/split/dualcam: [(t_seconds, cx, cy)] in source px
    content_focus_x: float | None = None   # split/gameplay: x (source px) the content crop should centre on
    confidence: float = 0.0
    face_kind: Literal["human", "anime", "none"] = "none"
    debug: dict = field(default_factory=dict)
    cam2: Box | None = None                # dualcam: secondary cam rect (bottom panel)
    face2: Box | None = None               # dualcam: secondary person's face box
    track2: list[tuple[float, float, float]] | None = None  # dualcam: secondary face track [(t_seconds, cx, cy)]


@dataclass
class Geometry:
    """Where things go on the 1080x1920 canvas (output pixels). Produced by render.layout_geometry()."""
    mode: LayoutMode
    cam_rect: tuple[int, int, int, int] | None      # x, y, w, h on canvas (split)
    content_rect: tuple[int, int, int, int]         # x, y, w, h on canvas
    caption_y: int                                  # vertical CENTRE of the caption block (canvas px)
    caption_max_w: int                              # max caption line width (canvas px)
    hook_y: int | None = None                       # gameplay mode: centre of the hook/title box


@dataclass
class Word:
    start: float      # seconds, relative to the clip start
    end: float
    text: str         # as displayed (already converted, e.g. Traditional Chinese)
    prob: float = 1.0


@dataclass
class Transcript:
    language: str                 # ISO code, e.g. "en", "zh", "nl"
    words: list[Word]
    script: str = "latin"         # "latin" | "cjk" | other - drives chunking rules
    debug: dict = field(default_factory=dict)


@dataclass
class Moment:
    """A hype moment chosen by hype.py. Times are seconds from stream start."""
    peak: float                   # when the action happens (not when chat reacts)
    start: float                  # suggested clip start
    end: float                    # suggested clip end
    score: float                  # comparable within one stream (higher = better)
    reasons: dict = field(default_factory=dict)   # e.g. {"chat_z": 4.1, "audio_z": 3.2, "laughter": 0.8}
