"""Fast regression guards for desktop startup, polling, and asset latency."""
from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_HOME = _isolate.temp_home(prefix="fc_perf_")


def _pick_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_firstrun_status_stays_lightweight() -> None:
    code = (
        "import sys, time; "
        "import firstrun; "
        "t0 = time.perf_counter(); "
        "st = firstrun.status(); "
        "dt = (time.perf_counter() - t0) * 1000; "
        "heavy = [m for m in ('cv2', 'faster_whisper', 'hype', 'facecam') if m in sys.modules]; "
        "print(json_out := f'{dt:.2f}|{heavy}|{len(st[\"items\"])}')"
    )
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), capture_output=True, text=True, check=True)
    dt_str, heavy_str, count_str = p.stdout.strip().split("|")
    assert heavy_str == "[]", f"firstrun.status() imported heavy modules: {heavy_str}"
    assert int(count_str) >= 6, f"unexpected firstrun item count: {count_str}"
    assert float(dt_str) < 80.0, f"firstrun.status() too slow: {dt_str} ms"


def test_already_running_closed_port_fast() -> None:
    import app

    old_host, old_port = app.HOST, app.PORT
    try:
        app.HOST = "127.0.0.1"
        app.PORT = _pick_unused_port()
        t0 = time.perf_counter()
        running = app.already_running()
        dt_ms = (time.perf_counter() - t0) * 1000
        assert running is False
        assert dt_ms < 50.0, f"already_running() on closed port took {dt_ms:.1f} ms (expected <50 ms)"
    finally:
        app.HOST, app.PORT = old_host, old_port


def test_cold_api_state_and_review_cache() -> None:
    import app
    import render

    # Simulate cold probe state
    app._TOOL_STATUS_CACHE = None
    app._TOOL_STATUS_AT = 0.0
    old_nvenc = render._NVENC_OK
    render._NVENC_OK = None
    try:
        client = app.app.test_client()
        client.get("/api/health")  # warm Flask request context
        t0 = time.perf_counter()
        resp = client.get("/api/state")
        cold_ms = (time.perf_counter() - t0) * 1000
        assert resp.status_code == 200
        data = resp.get_json()
        assert "tools" in data and isinstance(data["tools"].get("ffmpeg"), bool)
        assert cold_ms < 250.0, f"cold /api/state blocked on synchronous tool probe: {cold_ms:.1f} ms"
    finally:
        render._NVENC_OK = old_nvenc

    # Populate 150 clips and verify mtime-cached review_items stays fast and accurate
    rdir = app.current_paths().review_dir
    rdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "source_url": "https://youtube.com/watch?v=abc",
        "channel": "Demo",
        "body": {"snippet": {"title": "Clip A"}},
    }
    for i in range(150):
        (rdir / f"perf_{i:04d}.mp4").write_bytes(b"0" * 1024)
        (rdir / f"perf_{i:04d}.json").write_text(json.dumps(meta), encoding="utf-8")

    app.review_items()  # prime cache
    samples = []
    for _ in range(5):
        t1 = time.perf_counter()
        items = app.review_items()
        samples.append((time.perf_counter() - t1) * 1000)
    med_ms = statistics.median(samples)
    assert len(items) == 150
    assert med_ms < 10.0, f"review_items() for 150 clips too slow: {med_ms:.2f} ms"

    # Verify cache invalidation when a clip title changes or a clip is deleted
    updated = dict(meta, body={"snippet": {"title": "Updated Title"}})
    p0 = rdir / "perf_0149.json"
    p0.write_text(json.dumps(updated), encoding="utf-8")
    os.utime(p0, (time.time() + 2, time.time() + 2))
    items2 = app.review_items()
    hit = next(x for x in items2 if x["name"] == "perf_0149")
    assert hit["title"] == "Updated Title", hit
    (rdir / "perf_0149.mp4").unlink()
    (rdir / "perf_0149.json").unlink()
    assert len(app.review_items()) == 149


def test_sfx_catalog_cached_and_custom_fresh() -> None:
    import sfx

    custom = _HOME / "custom_sfx"
    custom.mkdir(parents=True, exist_ok=True)
    sfx.list_sfx(custom_dir=custom)  # prime builtin cache
    samples = []
    for _ in range(5):
        t0 = time.perf_counter()
        sfx.list_sfx(custom_dir=custom)
        samples.append((time.perf_counter() - t0) * 1000)
    med_ms = statistics.median(samples)
    assert med_ms < 4.0, f"sfx.list_sfx() warm call too slow: {med_ms:.2f} ms"

    # Adding a custom wav appears immediately despite builtin cache
    import wave

    wav_p = custom / "instant_ping.wav"
    with wave.open(str(wav_p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    ids = {x["id"] for x in sfx.list_sfx(custom_dir=custom)}
    assert "custom_instant_ping" in ids


def test_website_below_fold_media_lazy_guarded() -> None:
    import re

    html = (ROOT / "website" / "index.html").read_text(encoding="utf-8")
    imgs = re.findall(r"<img\b[^>]*>", html, flags=re.I)
    assert imgs, "expected below-the-fold demo images in website/index.html"
    for tag in imgs:
        low = tag.lower()
        assert 'loading="lazy"' in low, f"img missing loading=lazy: {tag}"
        assert "width=" in low and "height=" in low, f"img missing explicit dimensions: {tag}"

    videos = re.findall(r"<video\b[^>]*>", html, flags=re.I)
    assert videos, "expected below-the-fold demo videos in website/index.html"
    for tag in videos:
        low = tag.lower()
        assert 'loading="lazy"' in low, f"video missing loading=lazy: {tag}"
        assert 'preload="none"' in low, f"video must default to preload=none for cross-browser deferral: {tag}"
        assert "width=" in low and "height=" in low, f"video missing explicit dimensions: {tag}"


def test_render_graph_defers_fps_upsample_safely() -> None:
    import layout_types
    import render

    plan_gp = layout_types.LayoutPlan(mode="gameplay", src_w=1920, src_h=1080)
    geo_gp = render.layout_geometry(plan_gp)
    g_static, _, _ = render._build_graph(
        plan_gp, geo_gp, fps=60.0, dur=15.0, start=0.0, subs="subs.ass",
        hook_png=None, simple=False, info={}, out_quality="1080p60", src_fps=30.0,
    )
    assert "[0:v]setsar=1,split=2" in g_static, g_static
    assert "[base]fps=60[base_fps]" in g_static, g_static

    # Dynamic zooms or fullcam motion must keep fps=60 at the input so camera motion stays 60fps
    g_zoom, _, _ = render._build_graph(
        plan_gp, geo_gp, fps=60.0, dur=15.0, start=0.0, subs=None,
        hook_png=None, simple=False, info={}, zooms=[{"t": 2.0, "dur": 1.5, "zoom": 1.25}],
        out_quality="1080p60", src_fps=30.0,
    )
    assert "[0:v]fps=60,setsar=1" in g_zoom, g_zoom

    plan_fc = layout_types.LayoutPlan(
        mode="fullcam", src_w=1920, src_h=1080,
        face=layout_types.Box(800, 300, 300, 300),
        track=[(0.0, 950.0, 450.0), (5.0, 1000.0, 450.0)],
    )
    geo_fc = render.layout_geometry(plan_fc)
    g_fc, _, _ = render._build_graph(
        plan_fc, geo_fc, fps=60.0, dur=10.0, start=0.0, subs=None,
        hook_png=None, simple=False, info={}, out_quality="1080p60", src_fps=30.0,
    )
    assert "[0:v]fps=60,setsar=1" in g_fc, g_fc


def main() -> None:
    test_firstrun_status_stays_lightweight()
    test_already_running_closed_port_fast()
    test_cold_api_state_and_review_cache()
    test_sfx_catalog_cached_and_custom_fresh()
    test_website_below_fold_media_lazy_guarded()
    test_render_graph_defers_fps_upsample_safely()
    print("ALL PERF GUARD TESTS OK")


if __name__ == "__main__":
    main()
