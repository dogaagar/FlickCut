"""
render_effects.py - Post-render effects & merge passes extracted from render.py.

Includes speed ramps, jump cuts, cold-open teasers, Studio finishing (colour/volume/music/fades/clean audio),
impact hits, freeze frames, ranking overlay PNGs, and multi-clip merge transitions.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from layout_types import CANVAS_H, CANVAS_W

W, H = CANVAS_W, CANVAS_H


def _render():
    """Lazy lookup of the render module so monkeypatches on `render.*` work without circular imports."""
    mod = sys.modules.get("render")
    if mod is not None:
        return mod
    main = sys.modules.get("__main__")
    if main is not None and getattr(main, "__file__", "").endswith("render.py"):
        return main
    import render as _r
    return _r


def apply_speed_segments(src, out, speeds: list[dict] | None, *, info: dict | None = None,
                         out_quality: str | None = None, encoder: str = "auto",
                         crf: int = 20, preset: str = "veryfast") -> Path:
    """Apply dramatic slow-mo (0.5x–0.9x) or fast-forward (1.1x–2.0x) segments with locked A/V sync.

    Operates cleanly on a finished Short MP4 using FFmpeg trim/atrim + setpts + atempo + concat so video,
    zooms, subtitles, meme text, and audio/SFX remain 100% synchronized. Preserves 60fps on 1080p60 clips
    and uses NVENC GPU acceleration with automatic libx264 fallback.
    """
    ren = _render()
    t0 = time.time()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    if not src.exists():
        raise FileNotFoundError(src)
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    if dur < 0.6 or not speeds:
        if src != out:
            shutil.copyfile(src, out)
        return out

    # Normalize into non-overlapping sorted (s0, s1, rate) windows inside [0, dur]
    parsed_speeds: list[tuple[float, float, float]] = []
    for item in (speeds or []):
        if not isinstance(item, dict):
            continue
        try:
            raw_a = float(item.get("t", 0.0))
            raw_dur = max(0.25, min(15.0, float(item.get("dur", 2.0))))
            rate = ren._clampf(float(item.get("rate", 0.5)), 0.5, 2.0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(raw_a) and math.isfinite(raw_dur) and math.isfinite(rate)):
            continue
        raw_b = raw_a + raw_dur
        a = max(0.0, raw_a)
        b = min(dur, raw_b)
        if abs(rate - 1.0) >= 0.04 and b - a >= 0.25:
            parsed_speeds.append((a, b, rate))
    cleaned: list[tuple[float, float, float]] = []
    for a, b, rate in sorted(parsed_speeds)[:8]:
        if cleaned and a < cleaned[-1][1]:
            a = cleaned[-1][1]
            if b - a < 0.25:
                continue
        cleaned.append((round(a, 3), round(b, 3), round(rate, 3)))
    if not cleaned:
        if src != out:
            shutil.copyfile(src, out)
        return out

    segs: list[tuple[float, float, float]] = []
    cur = 0.0
    for a, b, rate in cleaned:
        if a - cur >= 0.08:
            segs.append((cur, a, 1.0))
        segs.append((a, b, rate))
        cur = b
    if dur - cur >= 0.08:
        segs.append((cur, dur, 1.0))

    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    work = Path(tempfile.mkdtemp(prefix="flickcut_speed_"))
    try:
        has_a = bool(pr.get("has_audio"))
        parts: list[str] = []
        cat_ins: list[str] = []
        if has_a:
            if len(segs) == 1:
                parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={dur:.3f}[ap0]")
            else:
                ap_outs = "".join(f"[ap{k}]" for k in range(len(segs)))
                parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                             f"apad=whole_dur={dur:.3f},asplit={len(segs)}{ap_outs}")
        for k, (a, b, rate) in enumerate(segs):
            parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=(PTS-STARTPTS)/{rate:.4f}[v{k}]")
            cat_ins.append(f"[v{k}]")
            if has_a:
                if abs(rate - 1.0) < 0.01:
                    parts.append(f"[ap{k}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{k}]")
                else:
                    parts.append(f"[ap{k}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,atempo={rate:.4f}[a{k}]")
                cat_ins.append(f"[a{k}]")
        if has_a:
            parts.append(f"{''.join(cat_ins)}concat=n={len(segs)}:v=1:a=1[vout][aout]")
        else:
            parts.append(f"{''.join(cat_ins)}concat=n={len(segs)}:v=1:a=0[vout]")
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".spd.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y", *ren._ffmpeg_global_thread_args(),
                   "-i", str(src), "-/filter_complex", "graph.txt", "-map", "[vout]"]
            if has_a:
                cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
            cmd += [*ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p",
                    "-r", f"{target_fps:g}", "-g", str(int(target_fps * 2)),
                    "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    info["speed_encoder"] = enc_try
                    ren._move_into_place(tmp_out, out)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Speed ramp render failed: {last_err}")
        info["speed_segments"] = len(cleaned)
        info["speed_seconds"] = round(time.time() - t0, 2)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def clean_cuts(cuts, dur: float) -> list[tuple[float, float]]:
    """Sorted, merged (start, end) parts to remove; always leaves at least one second of video."""
    spans = []
    for c in cuts or []:
        try:
            raw_a = float(c["t"])
            raw_dur = float(c["dur"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(raw_a) and math.isfinite(raw_dur)) or raw_dur <= 0:
            continue
        a = max(0.0, raw_a)
        b = min(float(dur), raw_a + raw_dur)
        if b - a >= 0.1:
            spans.append((a, b))
    merged: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    if dur - sum(b - a for a, b in merged) < 1.0:
        return []
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def time_after_cuts(t: float, cuts: list[tuple[float, float]]) -> float:
    """Where moment t of the uncut clip lands once the cut parts are gone."""
    removed = 0.0
    for a, b in cuts:
        if t >= b:
            removed += b - a
        elif t > a:
            removed += t - a
    return max(0.0, t - removed)


def apply_cuts(src, out, cuts, *, info: dict | None = None, out_quality: str | None = None, encoder: str = "auto",
               crf: int = 20, preset: str = "veryfast") -> Path:
    """Remove parts of a finished Short. Picture, burned-in subtitles, zooms and sound stay in sync; each join gets a
    tiny audio fade so it doesn't click."""
    ren = _render()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    spans = clean_cuts(cuts, dur)
    if not spans:
        if src != out:
            shutil.copyfile(src, out)
        return out
    keep, cur = [], 0.0
    for a, b in spans:
        if a - cur >= 0.05:
            keep.append((cur, a))
        cur = b
    if dur - cur >= 0.05:
        keep.append((cur, dur))
    has_a = bool(pr.get("has_audio"))
    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    parts, ins = [], []
    if has_a:
        if len(keep) == 1:
            parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={dur:.3f}[ap0]")
        else:
            ap_outs = "".join(f"[ap{k}]" for k in range(len(keep)))
            parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                         f"apad=whole_dur={dur:.3f},asplit={len(keep)}{ap_outs}")
    for k, (a, b) in enumerate(keep):
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{k}]")
        ins.append(f"[v{k}]")
        if has_a:
            fade = min(0.015, (b - a) / 3)
            parts.append(f"[ap{k}]atrim=start={a:.3f}:end={b:.3f},"
                         f"asetpts=PTS-STARTPTS,afade=t=in:d={fade:.3f},afade=t=out:st={b - a - fade:.3f}:d={fade:.3f}[a{k}]")
            ins.append(f"[a{k}]")
    parts.append(f"{''.join(ins)}concat=n={len(keep)}:v=1:a={1 if has_a else 0}[vout]" + ("[aout]" if has_a else ""))
    work = Path(tempfile.mkdtemp(prefix="flickcut_cuts_"))
    try:
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".cut.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y", *ren._ffmpeg_global_thread_args(),
                   "-i", str(src), "-/filter_complex", "graph.txt", "-map", "[vout]"]
            if has_a:
                cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
            cmd += [*ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}",
                    "-g", str(int(target_fps * 2)), "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info["cut_parts"] = len(spans)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Cutting the clip failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def cold_open_window(words, at: float, dur: float | None = None) -> tuple[float, float]:
    """How far before/after the peak the "start with the peak" teaser reaches, as (before, after) seconds.
    `words` are (start, end) pairs in the clip's time. The teaser should not start or stop in the middle of a word
    (2026-12-05: a cut word sounds broken and the viewer doesn't get what was said), so both ends move to the
    nearest word boundary or pause near the plain 0.9 s / 0.7 s, and the teaser stays between about 1.2 and 2.4 s.
    Without words (music, no speech) it is the plain 0.9 s + 0.7 s."""
    at = float(at)
    ws = sorted((float(a), float(b)) for a, b in (words or []) if b is not None and a is not None and b > a)
    lo_s, hi_s, want_s = at - 1.6, at - 0.45, at - 0.9
    lo_e, hi_e, want_e = at + 0.35, at + 1.3, at + 0.7
    if dur is not None:
        hi_e = min(hi_e, float(dur))
        lo_e = min(lo_e, hi_e)
        want_e = min(want_e, hi_e)
    lo_s = max(0.0, lo_s)

    def inside(t):
        return next(((a, b) for a, b in ws if a + 0.03 < t < b - 0.03), None)

    def pick(cands, want, lo, hi):
        c = [t for t in cands if lo <= t <= hi and not inside(t)]
        return min(c, key=lambda t: abs(t - want)) if c else None

    starts = [a for a, _ in ws] + [b for _, b in ws]          # a word's start, or the pause after a word
    ends = [b for _, b in ws] + [a for a, _ in ws]            # a word's end, or the pause before the next one
    s = want_s if not inside(want_s) else pick(starts, want_s, lo_s, hi_s)
    if s is None:
        s = want_s
    e = want_e if not inside(want_e) else pick(ends, want_e, lo_e, hi_e)
    if e is None:
        e = want_e
    if e - s > 2.4:
        e = s + 2.4
    return round(max(0.0, at - s), 3), round(max(0.0, e - at), 3)


def add_cold_open(src, out, *, at: float, before: float = 0.9, after: float = 0.6, info: dict | None = None,
                  out_quality: str | None = None, encoder: str = "auto", crf: int = 20, preset: str = "veryfast") -> Path:
    """"Cold open": the finished Short starts with ~1.5 s of its peak (`at`, seconds into the clip), then a quick
    white flash and the clip plays from the beginning. Burned-in captions/zooms come along with the picture."""
    ren = _render()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    a = max(0.0, float(at) - before)
    b = min(dur, float(at) + after)
    if dur < 4.0 or b - a < 0.6:
        if src != out:
            shutil.copyfile(src, out)
        return out
    has_a = bool(pr.get("has_audio"))
    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    tl = b - a
    parts = [f"[0:v]split=2[vt0][vm0]",
             f"[vt0]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[vt]",
             f"[vm0]setpts=PTS-STARTPTS,fade=t=in:st=0:d=0.18:color=white[vm]"]
    ins = "[vt][vm]"
    if has_a:
        parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={dur:.3f},asplit=2[at0][am0]")
        parts.append(f"[at0]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.03,"
                     f"afade=t=out:st={tl - 0.12:.3f}:d=0.12[at]")
        parts.append(f"[am0]atrim=end={dur:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=0.05[am]")
        ins = "[vt][at][vm][am]"
    parts.append(f"{ins}concat=n=2:v=1:a={1 if has_a else 0}[vout]" + ("[aout]" if has_a else ""))
    work = Path(tempfile.mkdtemp(prefix="flickcut_cold_"))
    try:
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".cold.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y",
                   *ren._ffmpeg_global_thread_args(), "-i", str(src), "-/filter_complex", "graph.txt", "-map", "[vout]"]
            if has_a:
                cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
            cmd += [*ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}",
                    "-g", str(int(target_fps * 2)), "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info["cold_open"] = round(tl, 2)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Cold open failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


# Studio "finishing" looks: a colour filter preset on top of the brightness / contrast / saturation sliders
COLOR_FILTERS = {
    "none": "",
    "warm": "colorbalance=rs=0.07:gs=0.02:bs=-0.07:rm=0.05:bm=-0.04",
    "cool": "colorbalance=rs=-0.05:bs=0.08:rm=-0.03:bm=0.05",
    "vivid": "eq=saturation=1.35:contrast=1.06",
    "bw": "hue=s=0,eq=contrast=1.12",
    "vintage": "curves=preset=vintage",
    "punchy": "eq=contrast=1.18:saturation=1.15,unsharp=5:5:0.6",
}


def finish_is_noop(adjust: dict | None = None, volume: float = 1.0, music: dict | None = None,
                   fade_in: float = 0.0, fade_out: float = 0.0, clean_audio: bool = False) -> bool:
    a = adjust or {}
    return (not any(abs(float(a.get(k) or 0.0)) > 0.005 for k in ("brightness", "contrast", "saturation"))
            and (a.get("filter") or "none") == "none" and abs(float(volume) - 1.0) < 0.01
            and not (music and music.get("path")) and float(fade_in or 0) <= 0.01 and float(fade_out or 0) <= 0.01
            and not clean_audio)


# "Clean voice": takes out steady background hiss/hum and rumble (light, so game sounds stay), then evens the
# loudness to what phone apps play at (about -14 LUFS, peaks under -1.5 dB).
CLEAN_VOICE_AF = "highpass=f=70,afftdn=nr=8:nf=-40:tn=1"
LOUDNESS_AF = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000"


def apply_finish(src, out, *, adjust: dict | None = None, volume: float = 1.0, music: dict | None = None,
                 fade_in: float = 0.0, fade_out: float = 0.0, clean_audio: bool = False, info: dict | None = None,
                 out_quality: str | None = None, encoder: str = "auto", crf: int = 20, preset: str = "veryfast") -> Path:
    """Last Studio pass on the finished Short, like a phone video editor's basics:
      adjust   {brightness, contrast, saturation: -1..1, filter: COLOR_FILTERS key}
      volume   the clip's own sound, 0..2 (1 = unchanged)
      music    {path, volume 0..1.5, offset s into the song, duck: lower it while people talk}
      fade_in / fade_out  seconds of fade from / to black (sound fades too)."""
    ren = _render()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    if finish_is_noop(adjust, volume, music, fade_in, fade_out, clean_audio):
        if src != out:
            shutil.copyfile(src, out)
        return out
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    if not math.isfinite(dur) or dur <= 0.1:
        if src != out:
            shutil.copyfile(src, out)
        return out
    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    a = adjust or {}
    vf: list[str] = []
    br, ct, sa = (max(-1.0, min(1.0, float(a.get(k) or 0.0))) for k in ("brightness", "contrast", "saturation"))
    if abs(br) > 0.005 or abs(ct) > 0.005 or abs(sa) > 0.005:
        vf.append(f"eq=brightness={0.25 * br:.3f}:contrast={1 + 0.5 * ct:.3f}:saturation={1 + sa:.3f}")
    look = COLOR_FILTERS.get(str(a.get("filter") or "none"), "")
    if look:
        vf.append(look)
    fi = max(0.0, min(3.0, float(fade_in or 0.0)))
    fo = max(0.0, min(3.0, float(fade_out or 0.0)))
    if fi + fo > dur * 0.8:
        fi = fo = 0.0
    if fi > 0.01:
        vf.append(f"fade=t=in:st=0:d={fi:.2f}")
    if fo > 0.01:
        vf.append(f"fade=t=out:st={max(0.0, dur - fo):.3f}:d={fo:.2f}")
    copy_video = not vf                       # only the sound changes: keep the picture as it is (no re-encode)
    vf.append("format=yuv420p")
    parts = [] if copy_video else [f"[0:v]{','.join(vf)}[vout]"]
    cmd_in = ["-i", str(src)]
    if pr.get("has_audio"):
        clean = f"{CLEAN_VOICE_AF}," if clean_audio else ""
        parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,{clean}apad=whole_dur={dur:.3f},"
                     f"atrim=end={dur:.3f},volume={max(0.0, min(2.0, float(volume))):.3f}[a0]")
    else:
        cmd_in += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        parts.append("[1:a]anull[a0]")
    acur = "a0"
    mpath = Path(music["path"]) if music and music.get("path") else None
    if mpath is not None and mpath.exists():
        mi = 2 if not pr.get("has_audio") else 1
        off = max(0.0, float(music.get("offset") or 0.0))
        cmd_in += ["-stream_loop", "-1", "-ss", f"{off:.3f}", "-i", str(mpath)]
        mv = max(0.0, min(1.5, float(music.get("volume", 0.35))))
        parts.append(f"[{mi}:a]aformat=sample_rates=48000:channel_layouts=stereo,atrim=end={dur:.3f},asetpts=PTS-STARTPTS,"
                     f"volume={mv:.3f},afade=t=in:d=0.6,afade=t=out:st={max(0.0, dur - 1.2):.3f}:d=1.2[mus]")
        if music.get("duck", True):
            parts.append(f"[{acur}]asplit=2[amain][akey]")
            parts.append("[mus][akey]sidechaincompress=threshold=0.04:ratio=6:attack=40:release=400:makeup=1[musd]")
            parts.append("[amain][musd]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix]")
        else:
            parts.append(f"[{acur}][mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix]")
        acur = "amix"
        info["music"] = mpath.name
    afx = []
    if fi > 0.01:
        afx.append(f"afade=t=in:d={fi:.2f}")
    if fo > 0.01:
        afx.append(f"afade=t=out:st={max(0.0, dur - fo):.3f}:d={fo:.2f}")
    if clean_audio and pr.get("has_audio"):
        afx.insert(0, LOUDNESS_AF)            # before the fades, so a fade-out still ends in silence
        info["clean_audio"] = True
    afx.append("alimiter=limit=0.95")
    parts.append(f"[{acur}]{','.join(afx)}[aout]")
    work = Path(tempfile.mkdtemp(prefix="flickcut_finish_"))
    try:
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".finish.part" + out.suffix)
        last_err = ""
        for enc_try in (["copy"] if copy_video else ren._resolve_encoder_chain(encoder)):
            if copy_video:
                venc = ["-map", "0:v:0", "-map", "[aout]", "-c:v", "copy"]
            else:
                venc = ["-map", "[vout]", "-map", "[aout]", *ren._video_enc_args(enc_try, crf=crf, preset=preset),
                        "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}", "-g", str(int(target_fps * 2))]
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y",
                   *ren._ffmpeg_global_thread_args(), *cmd_in, "-/filter_complex", "graph.txt", *venc,
                   "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                   "-t", f"{dur:.3f}", "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info["finish"] = True
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Finishing (colour / music / fades) failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out



# ---------- hits: short "impact" effects on the finished Short (screen shake, white flash) ----------
HIT_KINDS = {"shake": 0.6, "flash": 0.25, "shakeflash": 0.6,          # kind -> default seconds
             "glitch": 0.5, "rgb": 1.0, "blur": 1.0, "vhs": 2.0,
             "handheld": 3.0, "impact": 0.4}


def clean_hits(hits, dur: float) -> list[dict]:
    """Valid hits inside [0, dur], sorted, at most 24: {t, kind, dur, strength 0.3..1.5}."""
    ren = _render()
    out = []
    for h in (hits or [])[:24]:
        if not isinstance(h, dict):
            continue
        kind = str(h.get("kind") or "").lower()
        if kind not in HIT_KINDS:
            continue
        try:
            t = float(h.get("t", 0.0))
            d = float(h.get("dur") or HIT_KINDS[kind])
            k = float(h.get("strength") or 1.0)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (t, d, k)) or t < 0 or t >= dur - 0.05:
            continue
        out.append({"t": round(t, 3), "kind": kind, "dur": round(ren._clampf(d, 0.1, 8.0), 3),
                    "strength": round(ren._clampf(k, 0.3, 1.5), 2)})
    return sorted(out, key=lambda x: x["t"])


def _hits_filter(pw: int, ph: int, hits: list[dict]) -> str:
    """Per-frame expressions: shake = a slight zoom-in that jitters around the centre and settles; flash = the
    picture jumps to near white and fades back."""
    sh, fl, looks = [], [], []
    for h in hits:
        t0, d, k = h["t"], h["dur"], h["strength"]
        # eased fall-off (fast at first, soft at the end) instead of a straight line
        env = f"if(between(t,{t0:.3f},{t0 + d:.3f}),pow(max(0,1-(t-{t0:.3f})/{d:.3f}),1.6),0)"
        on = f"between(t,{t0:.3f},{t0 + d:.3f})"
        kind = h["kind"]
        if kind in ("shake", "shakeflash"):
            sh.append((env, k, 0.07, 0.022, 13, 11))
        elif kind == "impact":                     # one hard hit: big jolt that dies away quickly
            sh.append((f"if(between(t,{t0:.3f},{t0 + d:.3f}),pow(max(0,1-(t-{t0:.3f})/{d:.3f}),2.4),0)", k, 0.09, 0.034, 17, 13))
        elif kind == "handheld":                   # a camera held in the hand: slow, small, never-repeating drift
            ramp = f"min(1,min((t-{t0:.3f}),({t0 + d:.3f}-t))/0.35)"
            sh.append((f"if({on},{ramp},0)", k, 0.045, 0.0075, (1.1, 1.7), (0.9, 1.45)))
        elif kind == "glitch":                     # fast, jumpy offsets + flickering colour split + grain
            win = f"if({on},1,0)"
            sh.append((win, k, 0.03, 0.012, 23, 17))
            px = max(4, int(16 * k))
            looks.append(f"rgbashift=rh=-{px}:bh={px}:enable='{on}*gt(sin(2*PI*9*t),-0.2)'")
            looks.append(f"noise=alls={int(22 * k)}:allf=t:enable='{on}'")
        elif kind == "rgb":                        # steady colour split
            px = max(3, int(10 * k))
            looks.append(f"rgbashift=rh=-{px}:bh={px}:rv=2:bv=-2:enable='{on}'")
        elif kind == "blur":
            looks.append(f"gblur=sigma={12 * k:.1f}:enable='{on}'")
        elif kind == "vhs":                        # old tape: grain, colour bleed, extra saturation, scan lines
            looks.append(f"noise=alls={int(16 * k)}:allf=t+u:enable='{on}'")
            looks.append(f"rgbashift=rh={max(2, int(5 * k))}:bh=-{max(2, int(5 * k))}:enable='{on}'")
            looks.append(f"eq=saturation={1 + 0.35 * k:.2f}:contrast=1.08:enable='{on}'")
            looks.append(f"drawgrid=w=iw:h=4:t=1:c=black@{min(0.4, 0.22 * k):.2f}:enable='{on}'")
        if h["kind"] in ("flash", "shakeflash"):
            fd = min(d, 0.3)
            fl.append(f"{0.85 * k:.3f}*pow(if(between(t,{t0:.3f},{t0 + fd:.3f}),1-(t-{t0:.3f})/{fd:.3f},0),2)")
    parts = []
    def _osc(f, fn):
        # one frequency, or two mixed like After Effects' wiggle (an irregular, natural-looking path)
        if isinstance(f, tuple):
            return f"(0.62*{fn}(2*PI*{f[0]}*t)+0.38*{fn}(2*PI*{f[1]}*t+1.3))"
        return f"{fn}(2*PI*{f}*t)"
    if sh:
        z = "+".join(f"{zs * k:.4f}*{e}" for e, k, zs, _a, _fx, _fy in sh)
        ax = "+".join(f"{am * k:.4f}*{e}*{_osc(fx, 'sin')}" for e, k, _z, am, fx, _fy in sh)   # jitter, share of width
        ay = "+".join(f"{am * k:.4f}*{e}*{_osc(fy, 'cos')}" for e, k, _z, am, _fx, fy in sh)
        z_e = f"(1+{z})"
        sw, shh = f"trunc({pw}*{z_e}/2)*2", f"trunc({ph}*{z_e}/2)*2"
        x_e = f"clip(({sw}-{pw})/2+{pw}*({ax}),0,{sw}-{pw})"
        y_e = f"clip(({shh}-{ph})/2+{pw}*({ay}),0,{shh}-{ph})"
        parts.append(f"scale=w='{sw}':h='{shh}':eval=frame:flags=bicubic,crop=w={pw}:h={ph}:x='{x_e}':y='{y_e}',setsar=1")
    parts += looks
    if fl:
        parts.append(f"eq=brightness='min(0.9,{'+'.join(fl)})':eval=frame")
    return ",".join(parts)


def apply_hits(src, out, hits, *, info: dict | None = None, out_quality: str | None = None, encoder: str = "auto",
               crf: int = 20, preset: str = "veryfast") -> Path:
    """Add shake / flash hits (times in seconds on this video). Sound is copied unchanged."""
    ren = _render()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    hs = clean_hits(hits, dur)
    if not hs:
        if src != out:
            shutil.copyfile(src, out)
        return out
    pw, ph = max(2, int(pr["w"] or W) & ~1), max(2, int(pr["h"] or H) & ~1)
    vf = _hits_filter(pw, ph, hs)
    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    work = Path(tempfile.mkdtemp(prefix="flickcut_hits_"))
    try:
        (work / "graph.txt").write_text(f"[0:v]{vf},format=yuv420p[vout]", encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".hits.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y",
                   *ren._ffmpeg_global_thread_args(), "-i", str(src), "-/filter_complex", "graph.txt", "-map", "[vout]"]
            if pr.get("has_audio"):
                cmd += ["-map", "0:a:0", "-c:a", "copy"]
            cmd += [*ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}",
                    "-g", str(int(target_fps * 2)), "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info["hits"] = len(hs)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Adding the hits failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


# ---------- freeze frame: hold one picture for a moment (sound pauses too), then play on ----------
def clean_freezes(freezes, dur: float) -> list[dict]:
    ren = _render()
    out = []
    for f in (freezes or [])[:6]:
        if not isinstance(f, dict):
            continue
        try:
            t, d = float(f.get("t", 0.0)), float(f.get("dur") or 1.0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(t) and math.isfinite(d)) or t < 0.05 or t > dur - 0.05:
            continue
        if any(abs(t - o["t"]) < 0.1 for o in out):
            continue
        out.append({"t": round(t, 3), "dur": round(ren._clampf(d, 0.3, 5.0), 3)})
    return sorted(out, key=lambda x: x["t"])


def shift_for_freezes(items: list[dict], freezes: list[dict]) -> list[dict]:
    """Move timed items ({t, dur}) to where they land after the freezes are inserted; an item that spans a freeze
    point gets longer by the freeze."""
    out = []
    for it in items or []:
        a = float(it["t"])
        b = a + float(it.get("dur") or 0.0)
        na, nb = a, b
        for f in freezes:
            if f["t"] <= a:
                na += f["dur"]
                nb += f["dur"]
            elif f["t"] < b:
                nb += f["dur"]
        out.append({**it, "t": round(na, 3), **({"dur": round(nb - na, 3)} if "dur" in it else {})})
    return out


def add_freezes(src, out, freezes, *, info: dict | None = None, out_quality: str | None = None, encoder: str = "auto",
                crf: int = 20, preset: str = "veryfast") -> Path:
    """Insert freeze frames: at each {t, dur} the picture stops for `dur` seconds (silence), then the clip goes on."""
    ren = _render()
    info = info if info is not None else {}
    src, out = Path(src).resolve(), Path(out).resolve()
    pr = ren.probe(src)
    dur = float(pr.get("v_duration") or pr["duration"] or 0.0)
    fz = clean_freezes(freezes, dur)
    if not fz:
        if src != out:
            shutil.copyfile(src, out)
        return out
    has_a = bool(pr.get("has_audio"))
    target_fps = ren._resolve_target_fps(pr.get("fps"), out_quality)
    bounds = [0.0] + [f["t"] for f in fz] + [dur]
    n = len(bounds) - 1
    parts = [f"[0:v]fps={target_fps:g},split={n}" + "".join(f"[vs{i}]" for i in range(n))]
    if has_a:
        parts.append(f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={dur:.3f},asplit={n}"
                     + "".join(f"[as{i}]" for i in range(n)))
    ins = []
    for i in range(n):
        a, b = bounds[i], bounds[i + 1]
        hold = fz[i]["dur"] if i < len(fz) else 0.0
        v = f"[vs{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS"
        if hold:
            v += f",tpad=stop_mode=clone:stop_duration={hold:.3f}"
        parts.append(v + f"[v{i}]")
        ins.append(f"[v{i}]")
        if has_a:
            aa = f"[as{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS"
            if hold:
                aa += f",afade=t=out:st={max(0.0, b - a - 0.02):.3f}:d=0.02,apad=pad_dur={hold:.3f}"
            parts.append(aa + f"[a{i}]")
            ins.append(f"[a{i}]")
    parts.append(f"{''.join(ins)}concat=n={n}:v=1:a={1 if has_a else 0}[vout]" + ("[aout]" if has_a else ""))
    work = Path(tempfile.mkdtemp(prefix="flickcut_freeze_"))
    try:
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".freeze.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y",
                   *ren._ffmpeg_global_thread_args(), "-i", str(src), "-/filter_complex", "graph.txt", "-map", "[vout]"]
            if has_a:
                cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
            cmd += [*ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p", "-r", f"{target_fps:g}",
                    "-g", str(int(target_fps * 2)), "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(180.0, dur * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info["freezes"] = len(fz)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Adding the freeze frame failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


# ---------- ranking layout ("TOP 5 ... WAIT FOR #1"): a headline bar and a numbered list revealed clip by clip ----------
RANK_HIGHLIGHT = (108, 255, 79, 255)          # the entry playing now
RANK_LIST_BOTTOM = 1260                        # keep the list above the usual caption area


class _RichText:
    """Text with colour emoji, measured and drawn with an outline (same fonts as the hook and callouts)."""

    def __init__(self, size: int, sample: str = ""):
        from PIL import ImageFont
        ren = _render()
        self.size = size
        self.font = ren._load_font(size, sample)
        self.efont = None
        ep = ren._find_emoji_font()
        if ep is not None:
            try:
                self.efont = ImageFont.truetype(str(ep), size)
            except Exception:
                self.efont = None

    def runs(self, s: str):
        emoji_re = _render()._EMOJI_RE
        out = []
        for ch in s:
            e = bool(emoji_re.match(ch))
            if e and self.efont is None:
                continue
            if out and out[-1][0] == e:
                out[-1][1] += ch
            else:
                out.append([e, ch])
        return out

    def width(self, s: str) -> float:
        ren = _render()
        return sum(sum(ren._emoji_advance(self.efont, ch) for ch in c) if e else self.font.getlength(c) for e, c in self.runs(s))

    def draw(self, d, x: float, y: float, s: str, fill, stroke: int) -> float:
        ren = _render()
        asc = self.font.getmetrics()[0]
        for is_e, chunk in self.runs(s):
            if is_e:
                ey = y + (asc - self.efont.getmetrics()[0])
                for ch in chunk:
                    left, _ = ren._emoji_ink(self.efont, ch)
                    try:
                        d.text((x - left + 0.06 * self.efont.size, ey), ch, font=self.efont, embedded_color=True)
                    except Exception:
                        pass
                    x += ren._emoji_advance(self.efont, ch)
            else:
                d.text((x, y), chunk, font=self.font, fill=fill, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
                x += self.font.getlength(chunk)
        return x

    def clip(self, s: str, max_w: float) -> str:
        if self.width(s) <= max_w:
            return s
        while s and self.width(s.rstrip() + "…") > max_w:
            s = s[:-1]
        return s.rstrip() + "…"


def _fit_lines(text: str, max_w: float, top: int, low: int, step: int = 4) -> tuple["_RichText", list[str]]:
    ren = _render()
    for size in range(top, low - 1, -step):
        rt = _RichText(size, text)
        lines = ren._wrap2(ren._tokens(text), rt.width, max_w)
        if lines:
            return rt, lines
    rt = _RichText(low, text)
    return rt, [rt.clip(text, max_w)]


def render_ranking_pngs(out_dir, *, headline: str, hook: str = "", labels: list[str], min_band_h: int = 0) -> list[Path]:
    """One transparent 1080x1920 overlay per clip, in play order. `labels[i]` names the clip that plays i-th; with
    n clips the first one is #n and the last one is #1 (countdown). The list shows #1 at the top; each label appears
    when its clip starts, drawn in the highlight colour while it plays and in white afterwards. `min_band_h` makes the
    headline bar at least that tall (to hide the clips' own headline boxes); the text is centred in it."""
    from PIL import Image, ImageDraw
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(labels)
    if n < 2:
        raise ValueError("A ranking needs at least two clips")
    headline = re.sub(r"\s+", " ", str(headline or "").strip())[:80] or f"TOP {n} MOMENTS"
    hook = re.sub(r"\s+", " ", str(hook or "").strip())[:80]
    labels = [re.sub(r"\s+", " ", str(x or "").strip())[:40] for x in labels]
    max_w = W - 2 * 56
    # headline bar
    t_rt, t_lines = _fit_lines(headline, max_w, 84, 48)
    t_asc, t_desc = t_rt.font.getmetrics()
    t_lh = int((t_asc + t_desc) * 1.08)
    h_rt, h_lines = (_fit_lines(hook, max_w, 52, 34) if hook else (None, []))
    h_lh = int(sum(h_rt.font.getmetrics()) * 1.08) if h_rt else 0
    text_h = len(t_lines) * t_lh + (14 + h_lh if h_rt else 0)
    band_h = max(64 + text_h + 30, int(min_band_h or 0))
    top_pad = max(64, int((band_h - text_h) / 2 + 12))
    # list rows
    list_top = band_h + 48
    row_h = int(max(66, min(118, (max(list_top + 66 * n, RANK_LIST_BOTTOM) - list_top) / n)))
    lab_max = W * 0.74
    size = int(min(row_h * 0.58, 66))
    while True:                                # one size for every row: shrink until the longest label fits
        r_rt = _RichText(size, "".join(labels))
        num_w = r_rt.font.getlength(f"{n}.") + r_rt.size * 0.35
        lab_w = lab_max - num_w
        if size <= 40 or max((r_rt.width(x) for x in labels), default=0) <= lab_w:
            break
        size -= 3
    stroke = max(4, int(r_rt.size * 0.12))
    paths: list[Path] = []
    for i in range(n):
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W, band_h], fill=(0, 0, 0, 255))
        y = top_pad
        for ln in t_lines:
            t_rt.draw(d, (W - t_rt.width(ln)) / 2, y, ln, (255, 255, 255, 255), 0)
            y += t_lh
        if h_rt:
            y += 14
            ln = h_lines[0] if len(h_lines) == 1 else h_rt.clip(" ".join(h_lines), max_w)
            h_rt.draw(d, (W - h_rt.width(ln)) / 2, y, ln, RANK_HIGHLIGHT, 0)
        for rank in range(1, n + 1):
            play_idx = n - rank                          # #n plays first, #1 plays last
            ry = list_top + (rank - 1) * row_h + (row_h - sum(r_rt.font.getmetrics())) / 2
            x = r_rt.draw(d, 40, ry, f"{rank}.", (255, 255, 255, 255), stroke)
            if play_idx <= i and labels[play_idx]:
                col = RANK_HIGHLIGHT if play_idx == i else (255, 255, 255, 255)
                r_rt.draw(d, 40 + num_w, ry, r_rt.clip(labels[play_idx], lab_w), col, stroke)
        p = out_dir / f"rank_{i:02d}.png"
        img.save(p)
        paths.append(p)
    return paths


# ---------- merging several finished Shorts into one (compilations, rankings) ----------
# name -> (xfade transition, seconds); "cut" joins with no overlap.
MERGE_TRANSITIONS: dict[str, tuple[str | None, float]] = {
    "cut": (None, 0.0),
    "flash": ("fadewhite", 0.30),
    "whip": ("slideleft", 0.22),
    "zoom": ("zoomin", 0.35),
    "pixel": ("pixelize", 0.35),
    "fade": ("fadeblack", 0.45),
}
_MERGE_AUTO_CYCLE = ("flash", "whip", "zoom", "pixel")


def merge_transition_plan(n: int, transition: str | list | None = "cut") -> list[str]:
    """The n-1 transitions between n clips. A list is taken as is (unknown names become "cut"); "auto" mixes the
    lively ones so no two joins in a row look the same."""
    k = max(0, n - 1)
    if isinstance(transition, (list, tuple)):
        out = [str(t or "cut").strip().lower() for t in list(transition)[:k]]
        out += ["cut"] * (k - len(out))
        return [t if t in MERGE_TRANSITIONS else "cut" for t in out]
    t = str(transition or "cut").strip().lower()
    if t == "auto":
        return [_MERGE_AUTO_CYCLE[i % len(_MERGE_AUTO_CYCLE)] for i in range(k)]
    return [t if t in MERGE_TRANSITIONS else "cut"] * k


def merge_clips(srcs, out, *, transition: str | list | None = "cut", whoosh: bool = True, whoosh_path=None,
                out_quality: str | None = None, encoder: str = "auto", crf: int = 20, preset: str = "veryfast",
                overlays: list | None = None, info: dict | None = None) -> Path:
    """Join finished vertical Shorts into one video, with a transition between each pair (see MERGE_TRANSITIONS).
    Every clip is scaled to 1080x1920 and one frame rate first, so clips from different streams join cleanly.
    Clips without sound get silence. With `whoosh` and a sound file, a whoosh plays on every join.
    `overlays[i]` (optional, a full-frame transparent PNG) shows while clip i is on screen (see render_ranking_pngs)."""
    ren = _render()
    info = info if info is not None else {}
    srcs = [Path(x).resolve() for x in srcs]
    out = Path(out).resolve()
    if len(srcs) < 2:
        raise ValueError("Pick at least two clips to merge")
    probes = [ren.probe(x) for x in srcs]
    durs = [float(pr.get("v_duration") or pr.get("duration") or 0.0) for pr in probes]
    if any(d < 0.5 for d in durs):
        raise ValueError("One of the clips is empty or unreadable")
    fps = max(ren._resolve_target_fps(pr.get("fps"), out_quality) for pr in probes)
    trans = merge_transition_plan(len(srcs), transition)
    W, H = 1080, 1920
    parts: list[str] = []
    for i, (pr, d) in enumerate(zip(probes, durs)):
        parts.append(f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,"
                     f"setsar=1,fps={fps:g},format=yuv420p,trim=duration={d:.3f},setpts=PTS-STARTPTS,settb=AVTB[v{i}]")
        if pr.get("has_audio"):
            parts.append(f"[{i}:a]aformat=sample_rates=48000:channel_layouts=stereo,atrim=duration={d:.3f},"
                         f"apad=whole_dur={d:.3f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            parts.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={d:.3f}[a{i}]")
    vcur, acur, length = "v0", "a0", durs[0]
    joins: list[float] = []                                  # time of each join in the output (for the whoosh)
    for i in range(1, len(srcs)):
        name = trans[i - 1]
        xf, td = MERGE_TRANSITIONS[name]
        td = min(td, durs[i - 1] / 3, durs[i] / 3)
        vo, ao = f"vx{i}", f"ax{i}"
        if xf is None or td < 0.05:
            parts.append(f"[{vcur}][v{i}]concat=n=2:v=1:a=0[{vo}]")
            parts.append(f"[{acur}][a{i}]concat=n=2:v=0:a=1[{ao}]")
            joins.append(length)
            length += durs[i]
        else:
            off = length - td
            parts.append(f"[{vcur}][v{i}]xfade=transition={xf}:duration={td:.3f}:offset={off:.3f}[{vo}]")
            parts.append(f"[{acur}][a{i}]acrossfade=d={td:.3f}:c1=tri:c2=tri[{ao}]")
            joins.append(off + td / 2)
            length += durs[i] - td
        vcur, acur = vo, ao
    n_in = len(srcs)
    wpath = Path(whoosh_path) if (whoosh and whoosh_path) else None
    if wpath is not None and wpath.exists() and joins:
        outs = "".join(f"[w{k}]" for k in range(len(joins)))
        parts.append(f"[{n_in}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.55,asplit={len(joins)}{outs}"
                     if len(joins) > 1 else f"[{n_in}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.55[w0]")
        for k, t in enumerate(joins):
            ms = max(0, int(round((t - 0.18) * 1000)))
            parts.append(f"[w{k}]adelay={ms}|{ms}[wd{k}]")
        ins = "".join(f"[wd{k}]" for k in range(len(joins)))
        parts.append(f"[{acur}]{ins}amix=inputs={len(joins) + 1}:duration=first:dropout_transition=0:normalize=0,"
                     f"alimiter=limit=0.95[aout]")
        acur = "aout"
    else:
        wpath = None
    ov_inputs: list[Path] = []
    if overlays:
        starts = [0.0] + list(joins)                         # each clip "owns" the screen from the middle of its join
        ends = list(joins) + [length + 1.0]
        base = n_in + (1 if wpath is not None else 0)
        for i, png in enumerate(list(overlays)[:len(srcs)]):
            if not png or not Path(png).exists():
                continue
            k = base + len(ov_inputs)
            ov_inputs.append(Path(png).resolve())
            a, b = starts[i], ends[i]
            parts.append(f"[{vcur}][{k}:v]overlay=0:0:format=auto:enable='gte(t,{a:.3f})*lt(t,{b:.3f})'[vo{i}]")
            vcur = f"vo{i}"
        if ov_inputs:
            parts.append(f"[{vcur}]format=yuv420p[vfin]")
            vcur = "vfin"
    work = Path(tempfile.mkdtemp(prefix="flickcut_merge_"))
    try:
        (work / "graph.txt").write_text(";\n".join(parts), encoding="utf-8")
        tmp_out = out.with_name(out.stem + ".merge.part" + out.suffix)
        last_err = ""
        for enc_try in ren._resolve_encoder_chain(encoder):
            cmd = [ren._find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-y",
                   *ren._ffmpeg_global_thread_args()]
            for x in srcs:
                cmd += ["-i", str(x)]
            if wpath is not None:
                cmd += ["-i", str(wpath)]
            for png in ov_inputs:
                cmd += ["-i", str(png)]
            cmd += ["-/filter_complex", "graph.txt", "-map", f"[{vcur}]", "-map", f"[{acur}]",
                    "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
                    *ren._video_enc_args(enc_try, crf=crf, preset=preset), "-pix_fmt", "yuv420p", "-r", f"{fps:g}",
                    "-g", str(int(fps * 2)), "-movflags", "+faststart", "-f", "mp4", str(tmp_out)]
            try:
                r = ren._run(cmd, cwd=str(work), timeout=max(240.0, length * 15))
                if r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 1000:
                    ren._move_into_place(tmp_out, out)
                    info.update(merged=len(srcs), transitions=trans, duration=round(length, 3), joins=joins)
                    break
                last_err = r.stderr[-400:]
            except subprocess.TimeoutExpired:
                last_err = f"{enc_try} timed out"
            try:
                tmp_out.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            raise RuntimeError(f"Merging the clips failed: {last_err}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out
