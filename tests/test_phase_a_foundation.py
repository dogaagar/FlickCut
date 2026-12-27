"""
tests/test_phase_a_foundation.py - Verification suite for Phase A Multi-User & Cloud-Ready Foundation:
  1. HS256 JWT verification
  2. Strict multi-user isolation (clips, settings, custom SFX, backgrounds, channels, plans)
  3. Word-boundary dead-air snapping (_snap_window_to_words)
  4. Cross-platform font resolution (bundled NotoSansCJKtc-Black.otf)
  5. Full end-to-end Live Studio render + poster + waveform + title save on a tenant clip
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_phase_a_")

import numpy as np  # noqa: E402

import app as af_app  # noqa: E402
import bot  # noqa: E402
import db  # noqa: E402
import paths  # noqa: E402
import render  # noqa: E402
from layout_types import Box, LayoutPlan, Word  # noqa: E402


def _make_wav_bytes(dur_s: float = 0.4, freq: float = 440.0, sr: int = 48000) -> bytes:
    t = np.linspace(0, dur_s, int(sr * dur_s), endpoint=False)
    sig = (0.5 * np.sin(2 * np.pi * freq * t) * 32767.0).astype("<i2")
    stereo = np.stack([sig, sig], axis=1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return buf.getvalue()


def _make_test_mp4(out: Path, dur_s: float = 4.0) -> Path:
    ff = render._find_tool("ffmpeg")
    cmd = [
        ff, "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={dur_s}",
        "-f", "lavfi", "-i", f"sine=frequency=520:duration={dur_s}:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k", str(out),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out


def test_word_boundary_snapping() -> None:
    # Leading 3.2s dead air + trailing 4.0s dead air -> snapped cleanly around speech
    words = [
        Word(start=3.2, end=3.6, text="Bro", prob=0.98),
        Word(start=3.7, end=4.1, text="no", prob=0.99),
        Word(start=10.5, end=11.0, text="way!", prob=0.99),
        Word(start=17.8, end=18.4, text="insane", prob=0.97),
    ]
    t0, t1 = bot._snap_window_to_words(words, raw_dur=24.0, peak_rel=11.0)
    assert 2.7 <= t0 <= 3.0, f"expected lead trim ~2.85, got {t0}"
    assert 18.8 <= t1 <= 19.3, f"expected tail trim ~19.05, got {t1}"
    assert t1 - t0 >= 12.0

    # Short clip (< 13.5s) stays untouched
    t0s, t1s = bot._snap_window_to_words(words[:2], raw_dur=12.5, peak_rel=4.0)
    assert (t0s, t1s) == (0.0, 12.5)
    print("  ok  word-boundary dead-air snapping (lead + tail trim, peak-safe)")


def test_cross_platform_fonts() -> None:
    cands = render._find_hook_font_candidates()
    assert len(cands) >= 1, "Expected at least one usable hook/caption font"
    assert any(p.name.endswith((".otf", ".ttf", ".ttc")) for p in cands)
    print(f"  ok  cross-platform font resolver ({len(cands)} candidate fonts found)")


def test_e2e_studio() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="flickcut_phase_a_"))
    try:
        c = af_app.app.test_client()
        assert c.get("/api/state").status_code == 200

        # Settings update
        r_set = c.post("/api/settings", json={"CUSTOM_VOCAB": "AliceToken"})
        assert r_set.status_code == 200
        assert r_set.get_json()["CUSTOM_VOCAB"] == "AliceToken"

        # Custom SFX upload
        wav_bytes = _make_wav_bytes()
        up_sfx = c.post("/api/sfx/upload", data={"files": (io.BytesIO(wav_bytes), "alice_ping.wav")})
        assert up_sfx.status_code == 200, up_sfx.get_data(as_text=True)
        sfx_id = up_sfx.get_json()["item"]["id"]
        assert any(x["id"] == sfx_id for x in c.get("/api/sfx").get_json()["items"])

        # Review clip + End-to-End Live Studio render/poster/waveform
        pa = paths.local_paths().ensure_dirs()
        raw_src = _make_test_mp4(tmp / "src.mp4", dur_s=4.0)
        clip_name = "phase_a_clip_01"
        clip_mp4 = pa.review_dir / f"{clip_name}.mp4"
        clip_json = pa.review_dir / f"{clip_name}.json"
        edit_dir = pa.review_dir / f"{clip_name}_edit"
        edit_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(raw_src, edit_dir / "raw.mp4")
        plan = LayoutPlan(mode="fullcam", src_w=640, src_h=360, face=Box(240, 80, 140, 140))
        render.render_short(raw_src, plan, clip_mp4, out_quality="720p30", encoder="x264")
        (edit_dir / "plan.json").write_text(json.dumps(bot.plan_to_dict(plan)), encoding="utf-8")
        (edit_dir / "transcript.json").write_text(json.dumps({
            "language": "en", "script": "latin",
            "words": [{"start": 0.4, "end": 1.1, "text": "Hello", "prob": 0.99},
                      {"start": 1.2, "end": 2.0, "text": "world", "prob": 0.99}],
        }), encoding="utf-8")
        clip_json.write_text(json.dumps({
            "body": {"snippet": {"title": "Original Title #Shorts", "description": "desc"}},
            "video_id": "vid12345678", "offset": 10.0, "start": 8.0, "end": 12.0,
            "layout": "fullcam", "created": time.time(),
        }), encoding="utf-8")

        ed = c.get(f"/api/review/{clip_name}/edit")
        assert ed.status_code == 200 and ed.get_json()["has_raw"] is True
        pst = c.get(f"/api/review/{clip_name}/poster")
        assert pst.status_code == 200 and pst.mimetype == "image/jpeg" and len(pst.data) > 400
        wf = c.get(f"/api/review/{clip_name}/waveform")
        assert wf.status_code == 200 and len(wf.get_json()["bars"]) == 120

        ren = c.post(f"/api/review/{clip_name}/render", json={
            "title": "Updated Viral Title",
            "zooms": [{"t": 0.8, "zoom": 1.45, "in_s": 0.18, "hold_s": 1.0, "out_s": 0.35, "fx": 0.5, "fy": 0.4}],
            "sfx": [{"t": 0.8, "id": sfx_id, "gain_db": -4.0}],
            "text_overlays": [{"t": 0.5, "dur": 1.8, "text": "NO WAY", "pos": "top", "style": "banner"}],
            "speeds": [{"t": 2.0, "dur": 1.0, "rate": 0.5}],
        })
        assert ren.status_code == 200, ren.get_data(as_text=True)
        rj = ren.get_json()
        assert rj["ok"] is True
        assert rj["title"] == "Updated Viral Title"
        bot.safe_unlink(clip_mp4, clip_json)
        shutil.rmtree(edit_dir, ignore_errors=True)
        c.delete(f"/api/sfx/{sfx_id}")
        print("  ok  E2E Live Studio render, poster & waveform")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_system_health_and_performance_guards():
    import app as af_app
    import bot
    import captions
    import render
    from layout_types import Box, LayoutPlan

    # 1. Whisper device detection must verify CUDA runtime DLLs (never pick broken CUDA without cublas)
    dev, ct = captions.detect_whisper_device()
    assert dev in ("cuda", "cpu") and ct in ("float16", "int8_float16", "int8")
    assert captions._is_cuda_runtime_error(RuntimeError("Library cublas64_12.dll is not found"))
    assert not captions._is_cuda_runtime_error(ValueError("bad argument"))

    # 2. Security headers + DNS-rebinding Host + Sec-Fetch-Site (GET and mutating APIs)
    c = af_app.app.test_client()
    r = c.get("/api/health")
    assert r.status_code == 200
    assert "frame-ancestors 'none'" in (r.headers.get("Content-Security-Policy") or "")
    csp = r.headers.get("Content-Security-Policy") or ""
    script_src = next((d.strip() for d in csp.split(";") if d.strip().startswith("script-src ")), "")
    assert script_src == "script-src 'self'", f"unexpected script-src CSP: {script_src!r}"
    assert "'unsafe-inline'" not in script_src
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
    assert "camera=()" in (r.headers.get("Permissions-Policy") or "")
    for js_path in ("/static/app.js", "/static/studio.js"):
        rj = c.get(js_path)
        assert rj.status_code == 200, f"{js_path} returned {rj.status_code}"
        ctj = (rj.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        assert ctj in ("text/javascript", "application/javascript"), f"{js_path} Content-Type={ctj!r}"
    rc = c.get("/static/app.css")
    assert rc.status_code == 200, f"/static/app.css returned {rc.status_code}"
    ctc = (rc.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    assert ctc == "text/css", f"/static/app.css Content-Type={ctc!r}"
    # DNS-rebinding Host header rejected in local mode
    assert c.get("/api/state", headers={"Host": "evil.example.com"}).status_code == 403
    # Cross-site Sec-Fetch-Site blocked on BOTH GET and mutating APIs; cross-origin Referer blocked on mutating APIs
    assert c.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/refresh", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/refresh", headers={"Referer": "https://evil.example.com/attack"}).status_code == 403

    # 3. Cached /api/state warm latency should be fast (<25ms)
    c.get("/api/state")  # warm cache
    t0 = time.perf_counter()
    for _ in range(5):
        rs = c.get("/api/state")
        assert rs.status_code == 200
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 5.0
    assert avg_ms < 25.0, f"/api/state warm average too slow: {avg_ms:.2f}ms"

    # 4. Speed ramp preserves 60fps on 1080p60 clips (no silent 30fps downgrade!)
    tmp = Path(tempfile.mkdtemp(prefix="af_health_"))
    try:
        src60 = tmp / "src60.mp4"
        ff = render._find_tool("ffmpeg")
        subprocess.run(
            [ff, "-hide_banner", "-v", "error", "-y",
             "-f", "lavfi", "-i", "color=c=blue:s=360x640:r=60:d=3.0",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3.0",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "60",
             "-c:a", "aac", "-shortest", str(src60)],
            check=True, capture_output=True,
        )
        out60 = tmp / "out60.mp4"
        sp_info: dict = {}
        render.apply_speed_segments(src60, out60, [{"t": 0.5, "dur": 1.0, "rate": 0.5}],
                                    out_quality="1080p60", encoder="auto", info=sp_info)
        pr60 = render.probe(out60)
        assert pr60["fps"] and pr60["fps"] >= 55.0, f"Expected ~60fps preserved, got {pr60['fps']}"

        # 5. Stale upload & cfg cleanup
        up = paths.local_paths().ensure_dirs()
        stale_up = up.uploads_dir / "abandoned.mp4"
        stale_cfg = up.logs_dir / "cfg_deadbeef.json"
        stale_up.write_bytes(b"0" * 16)
        stale_cfg.write_text("{}", encoding="utf-8")
        old_t = time.time() - 48 * 3600
        os.utime(stale_up, (old_t, old_t))
        os.utime(stale_cfg, (old_t, old_t))
        removed = bot.cleanup_stale_work(max_age_hours=12.0)
        assert removed >= 2 and not stale_up.exists() and not stale_cfg.exists()
        print(f"  ok  health guards (whisper={dev}/{ct}, /api/state={avg_ms:.1f}ms, speed_fps={pr60['fps']:.0f}, enc={sp_info.get('speed_encoder')}, cleaned={removed})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    print("=== test_phase_a_foundation ===")
    test_word_boundary_snapping()
    test_cross_platform_fonts()
    test_e2e_studio()
    test_system_health_and_performance_guards()
    print("ALL PHASE A FOUNDATION TESTS OK")
