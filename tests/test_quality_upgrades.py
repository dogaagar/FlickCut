"""
End-to-end verification of the quality upgrades + real SFX library + pixel-verified Zoom + Live Edit Studio:
  1. Subtitles: livestream slang correction ('w in the shot' -> 'W in the chat'), FPS false-positive safety,
     cleaned speech decode, and Whisper hotwords.
  2. Real Meme SFX Library: 112 real SFX (Vine Boom #1), custom SFX upload/delete, default EFFECTS_MODE='off',
     and high-precision optional auto-planner (zero random SFX on normal speech).
  3. Pixel-Accurate Zoom Verification (OpenCV): proves center (0.5, 0.5) and off-center (0.8, 0.78) zooms stay
     locked onto the exact clicked target and NEVER drift to the upper-left corner!
  4. Live Edit Studio API: /api/sfx, /api/sfx/upload, /api/review/<name>/edit, /api/review/<name>/render
     (both raw Edit Bundle re-render with edited subtitles + legacy canvas fallback), and /reject cleanup.
  5. Dual-Cam / Omegle & Edge-to-Edge Tracking renders with real Vine Boom / meme SFX.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_qa_")      # never write test clips into the real Clips list

import captions
import facecam
import render
import sfx
from layout_types import Box, LayoutPlan, Transcript, Word


def _words(sentence: str) -> list[Word]:
    toks = sentence.split()
    return [Word(i * 0.4, i * 0.4 + 0.35, (" " if i else "") + t, 0.9) for i, t in enumerate(toks)]


def _joined(ws: list[Word]) -> str:
    return "".join(w.text for w in ws).strip()


def test_subtitle_slang_and_safety() -> None:
    # Real mishearings -> fixed cleanly while keeping timestamps
    cases = [
        ("put w in the shot right now", "put w in the chat right now"),
        ("spam w's in the shot bro", "spam w's in the chat bro"),
        ("double you in the shot", "W in the chat"),
        ("huge L in the shot", "huge L in the chat"),
        ("yo shot look at this", "yo chat look at this"),
        ("what's up shot", "what's up chat"),
        ("shot is this real", "chat is this real"),
        ("mods click that right now", "mods clip that right now"),
        ("bro no cop that was crazy", "bro no cap that was crazy"),
        ("huge dub in the shot", "huge dub in the chat"),
        ("playing five m with the boys", "playing FiveM with the boys"),
    ]
    for raw_s, exp_s in cases:
        ws = _words(raw_s)
        fixed = captions.fix_stream_phrases(ws, "en")
        got = _joined(fixed)
        assert got.lower() == exp_s.lower(), f"{raw_s!r} -> {got!r} (expected {exp_s!r})"

    # Omegle context rule
    ws_om = _words("we are live on omega tonight")
    assert "Omegle" in _joined(captions.fix_stream_phrases(ws_om, "en", context="Omegle trolling stream"))
    assert "omega" in _joined(captions.fix_stream_phrases(ws_om, "en", context="Final Fantasy boss fight")).lower()

    # FPS / shooter false-positive safety: NEVER corrupt real "shot"
    safe_cases = [
        "he shot him through the wall",
        "bro shot me in the back",
        "nice shot bro",
        "what a crazy shot on him",
        "there is no cop nearby",
    ]
    for s in safe_cases:
        got = _joined(captions.fix_stream_phrases(_words(s), "en"))
        assert got == s, f"False positive! {s!r} -> {got!r}"

    # Verify speech-cleaned decode works on a real fixture
    sample = ROOT / "testdata" / "clips" / "cam_gta_en.mp4"
    if sample.exists():
        a = captions.load_audio(sample, start=0.0, duration=3.0, clean=True)
        assert len(a) > 40_000 and float(abs(a).max()) > 0.01
    print("  ok  subtitles: slang fixes ('w in the shot' -> 'w in the chat'), FPS safety, clean audio decode")


def _make_test_wav_bytes(dur_s: float = 0.6, freq: float = 440.0) -> bytes:
    sr = 48000
    t = np.arange(int(sr * dur_s)) / sr
    sig = (np.sin(2 * np.pi * freq * t) * np.exp(-t * 3.0) * 0.7 * 32767).astype("<i2")
    stereo = np.stack([sig, sig], axis=1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return buf.getvalue()


def test_sfx_catalog_custom_and_planner() -> None:
    files = sfx.ensure_sfx()
    assert "vine_boom" in files and files["vine_boom"].exists() and files["vine_boom"].stat().st_size > 20_000
    catalog = sfx.list_sfx()
    assert catalog and catalog[0]["id"] == "vine_boom", f"Expected vine_boom #1, got {catalog[:3]}"
    if sfx.CATALOG_FILE.exists():
        assert len(catalog) >= 100, f"Expected 100+ real meme SFX, got {len(catalog)}"

    # Default mode='off' -> clean clips with ZERO zooms and ZERO SFX
    fx_default = sfx.plan_effects(24.0, peak_rel=10.0, hype_kind="scream")
    assert not fx_default["zooms"] and not fx_default["sfx"], fx_default

    # Normal speech in 'viral' mode -> NO random SFX sprinkled onto unrelated clips
    tr_ok = Transcript("en", _words("lets go guys we are running to the next zone right now"))
    fx_norm = sfx.plan_effects(24.0, peak_rel=3.0, hype_kind="loud", transcript=tr_ok, mode="viral")
    assert not fx_norm["sfx"], f"Unexpected random SFX on normal speech: {fx_norm}"

    # Clear awkward/fail beat in 'viral' mode -> real vine_boom + zoom
    tr_fail = Transcript("en", _words("okay watch this wait what no way bruh"))
    fx_fail = sfx.plan_effects(24.0, peak_rel=3.5, hype_kind="loud", transcript=tr_fail, mode="viral")
    assert fx_fail["zooms"] and fx_fail["zooms"][0]["zoom"] >= 1.20, fx_fail
    assert fx_fail["sfx"] and fx_fail["sfx"][0]["id"] == "vine_boom", fx_fail

    # Zoom-only mode -> zoom present, NO sfx
    fx_zoom = sfx.plan_effects(24.0, peak_rel=10.0, hype_kind="scream", mode="zoom")
    assert fx_zoom["zooms"] and not fx_zoom["sfx"], fx_zoom

    # Custom SFX upload + lookup + delete round-trip
    wav_bytes = _make_test_wav_bytes()
    item = sfx.save_custom_sfx("qa_test_ding.wav", wav_bytes)
    try:
        assert item["custom"] is True and item["id"].startswith("custom_"), item
        p = sfx.sfx_path(item["id"])
        assert p is not None and p.exists()
        assert any(x["id"] == item["id"] for x in sfx.list_sfx())
    finally:
        assert sfx.delete_custom_sfx(item["id"]) is True
        assert sfx.sfx_path(item["id"]) is None
    print(f"  ok  sfx: {len(catalog)} real sounds (vine_boom #1), default OFF, zero random SFX, custom upload/delete")


def test_pixel_accurate_zoom_no_topleft_drift() -> None:
    """OpenCV pixel-centroid proof that dynamic zoom stays locked on (fx, fy) and NEVER drifts upper-left."""
    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # 1080x1920 3s silent clip: top-left BLUE, dead-center RED (200x200), lower-right GREEN (200x200)
        src = td_p / "grid.mp4"
        fc = (
            "color=c=black:s=1080x1920:d=3:r=30,"
            "drawbox=x=0:y=0:w=220:h=220:color=blue:t=fill,"
            "drawbox=x=440:y=860:w=200:h=200:color=red:t=fill,"
            "drawbox=x=760:y=1400:w=200:h=200:color=lime:t=fill"
        )
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", fc,
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", str(src)], check=True)

        # A: Center 1.5x zoom at (0.5, 0.5) + real Vine Boom SFX at t=0.6s
        out_center = td_p / "zoom_center.mp4"
        info_c: dict = {}
        render.apply_canvas_edits(
            src, out_center,
            zooms=[{"t": 0.4, "zoom": 1.5, "in_s": 0.15, "hold_s": 1.4, "out_s": 0.25, "fx": 0.5, "fy": 0.5}],
            sfx=[{"t": 0.6, "id": "vine_boom", "gain_db": -3.0}],
            info=info_c, preset="ultrafast",
        )
        assert info_c.get("dynamic_zoom") and info_c.get("sfx_mixed") == 1, info_c
        cap = cv2.VideoCapture(str(out_center))
        cap.set(cv2.CAP_PROP_POS_MSEC, 1200)
        ok, fr = cap.read()
        cap.release()
        assert ok and fr.shape[:2] == (1920, 1080)
        red = (fr[:, :, 2] > 180) & (fr[:, :, 1] < 80) & (fr[:, :, 0] < 80)
        blue = (fr[:, :, 0] > 180) & (fr[:, :, 2] < 80)
        ys, xs = np.where(red)
        assert len(xs) >= 82_000, f"Center RED box did not scale 1.5x (~90k px), got {len(xs)} px"
        assert abs(float(xs.mean()) - 540.0) < 12.0 and abs(float(ys.mean()) - 960.0) < 12.0, \
            f"Zoom drifted off center! RED centroid=({xs.mean():.1f}, {ys.mean():.1f})"
        assert int(blue.sum()) == 0, f"Top-left BLUE leaked into centered zoom ({int(blue.sum())} px)!"

        # Verify real Vine Boom audio actually mixed into the silent clip at t=0.6..1.5s
        aud = captions.load_audio(out_center, start=0.5, duration=1.2, clean=False)
        assert float(np.abs(aud).max()) > 0.15, "Vine Boom SFX was not mixed into output audio!"

        # B: Off-center 1.6x zoom at lower-right GREEN box (fx=0.80, fy=0.78)
        out_br = td_p / "zoom_br.mp4"
        render.apply_canvas_edits(
            src, out_br,
            zooms=[{"t": 0.4, "zoom": 1.6, "in_s": 0.15, "hold_s": 1.4, "out_s": 0.25, "fx": 0.80, "fy": 0.78}],
            preset="ultrafast",
        )
        cap = cv2.VideoCapture(str(out_br))
        cap.set(cv2.CAP_PROP_POS_MSEC, 1200)
        ok, fr2 = cap.read()
        cap.release()
        assert ok
        green = (fr2[:, :, 1] > 180) & (fr2[:, :, 2] < 80) & (fr2[:, :, 0] < 80)
        blue2 = (fr2[:, :, 0] > 180) & (fr2[:, :, 2] < 80)
        assert int(green.sum()) >= 90_000, f"Off-center GREEN box did not zoom 1.6x (~102k px), got {int(green.sum())}"
        assert int(blue2.sum()) == 0, f"Top-left BLUE leaked into bottom-right zoom ({int(blue2.sum())} px)!"
    print("  ok  pixel-verified zoom: center (540,960) & off-center (0.80,0.78) exact — ZERO upper-left drift + SFX audio verified")


def test_live_edit_api_end_to_end() -> None:
    """Test Flask Live Edit Studio + SFX Library endpoints end-to-end (raw Edit Bundle + legacy fallback + cleanup)."""
    import app as flickcut_app
    import bot

    client = flickcut_app.app.test_client()

    # 1. SFX Library endpoints
    r = client.get("/api/sfx")
    assert r.status_code == 200
    items = r.get_json()["items"]
    assert items and items[0]["id"] == "vine_boom"
    r_aud = client.get("/api/sfx/vine_boom/audio")
    assert r_aud.status_code == 200 and r_aud.data[:4] == b"RIFF"

    # Custom SFX upload & delete via HTTP
    r_up = client.post("/api/sfx/upload", data={"file": (io.BytesIO(_make_test_wav_bytes()), "api_pop.wav")},
                       content_type="multipart/form-data")
    assert r_up.status_code == 200, r_up.get_json()
    cid = r_up.get_json()["item"]["id"]
    try:
        assert client.get(f"/api/sfx/{cid}/audio").status_code == 200
    finally:
        assert client.delete(f"/api/sfx/{cid}").status_code == 200

    # 2. Live Edit with raw Edit Bundle + subtitle correction + style + zoom + Vine Boom
    ff = render._find_tool("ffmpeg")
    name_raw = "_qa_liveedit_bundle"
    name_leg = "_qa_liveedit_legacy"
    for nm in (name_raw, name_leg):
        bot.safe_unlink(bot.REVIEW_DIR / f"{nm}.mp4", bot.REVIEW_DIR / f"{nm}.json")
        shutil.rmtree(bot.REVIEW_DIR / f"{nm}_edit", ignore_errors=True)

    try:
        edit_dir = bot.REVIEW_DIR / f"{name_raw}_edit"
        edit_dir.mkdir(parents=True, exist_ok=True)
        raw_mp4 = edit_dir / "raw.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#223344:s=1280x720:d=3:r=30",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(raw_mp4)], check=True)
        plan = LayoutPlan(mode="gameplay", src_w=1280, src_h=720)
        mp4_raw = bot.REVIEW_DIR / f"{name_raw}.mp4"
        render.render_short(raw_mp4, plan, mp4_raw, duration=3.0, preset="ultrafast")
        (edit_dir / "plan.json").write_text(json.dumps(bot.plan_to_dict(plan)), encoding="utf-8")
        (edit_dir / "transcript.json").write_text(json.dumps({
            "language": "en", "script": "latin", "profile": {},
            "words": [{"start": 0.4, "end": 0.9, "text": "W", "prob": 0.95},
                      {"start": 0.9, "end": 1.4, "text": "in", "prob": 0.95},
                      {"start": 1.4, "end": 1.9, "text": "shot", "prob": 0.95}],
        }), encoding="utf-8")
        (edit_dir / "edits.json").write_text(json.dumps({"zooms": [], "sfx": [], "caption_style": "classic", "layout": "auto"}), encoding="utf-8")
        (bot.REVIEW_DIR / f"{name_raw}.json").write_text(json.dumps({
            "body": {"snippet": {"title": "QA Clip #Shorts", "description": "test"}},
            "layout": "gameplay", "caption_style": "classic", "created": 1700000000.0,
        }), encoding="utf-8")

        re_info = client.get(f"/api/review/{name_raw}/edit")
        assert re_info.status_code == 200
        info_d = re_info.get_json()
        assert info_d["has_raw"] is True and len(info_d["words"]) == 3
        assert (edit_dir / "base.mp4").exists()

        # Audio waveform endpoint returns 120 normalized bars and caches to waveform.json
        re_wf = client.get(f"/api/review/{name_raw}/waveform")
        assert re_wf.status_code == 200
        wf_d = re_wf.get_json()
        assert len(wf_d["bars"]) == 120 and all(0.0 <= b <= 1.0 for b in wf_d["bars"])
        assert (edit_dir / "waveform.json").exists()

        # Re-render with non-destructive trim [0.5, 2.3] + zoom + vine_boom + viral_pop + big size + corrected word
        re_ren = client.post(f"/api/review/{name_raw}/render", json={
            "trim_start": 0.5, "trim_end": 2.3,
            "zooms": [{"t": 0.9, "zoom": 1.45, "in_s": 0.15, "hold_s": 0.8, "out_s": 0.2, "fx": 0.5, "fy": 0.5, "target": "canvas"}],
            "sfx": [{"t": 1.0, "id": "vine_boom", "gain_db": -4.0}],
            "caption_style": "viral_pop",
            "captions_enabled": True,
            "caption_size": "big",
            "layout": "gameplay",
            "hook_text": "QA HOOK",
            "words": [{"start": 0.6, "end": 1.0, "text": "W", "prob": 1.0},
                      {"start": 1.0, "end": 1.4, "text": "in", "prob": 1.0},
                      {"start": 1.4, "end": 1.9, "text": "chat", "prob": 1.0}],
        })
        assert re_ren.status_code == 200, re_ren.get_json()
        ren_d = re_ren.get_json()
        assert ren_d["ok"] is True and ren_d["caption_style"] == "viral_pop" and ren_d["caption_size"] == 116
        pr = render.probe(mp4_raw)
        assert (pr["w"], pr["h"]) == (1080, 1920), pr
        assert 1.5 <= float(pr["v_duration"] or pr["duration"]) <= 2.1, f"Trimmed duration wrong: {pr}"
        meta_after = json.loads((bot.REVIEW_DIR / f"{name_raw}.json").read_text(encoding="utf-8"))
        assert meta_after["zoom_count"] == 1 and meta_after["sfx_names"] == ["vine_boom"] and meta_after.get("edited_at")
        tr_after = json.loads((edit_dir / "transcript.json").read_text(encoding="utf-8"))
        assert [w["text"] for w in tr_after["words"]] == ["W", "in", "chat"]

        # Verify non-destructive reset: widen trim back to full clip + turn captions OFF cleanly
        re_full = client.post(f"/api/review/{name_raw}/render", json={
            "trim_start": 0.0, "trim_end": 3.0, "zooms": [], "sfx": [], "captions_enabled": False,
        })
        assert re_full.status_code == 200, re_full.get_json()
        pr_full = render.probe(mp4_raw)
        assert float(pr_full["v_duration"] or pr_full["duration"]) >= 2.7, f"Reset trim did not restore full length: {pr_full}"

        # Reject cleans up mp4, json, AND _edit directory
        assert client.post(f"/api/review/{name_raw}/reject").status_code == 200
        assert not mp4_raw.exists() and not edit_dir.exists()

        # 3. Legacy clip (no raw.mp4) -> snapshots base.mp4 + renders trim + zoom + SFX via apply_canvas_edits
        mp4_leg = bot.REVIEW_DIR / f"{name_leg}.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#332244:s=1080x1920:d=3.0:r=30",
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=3.0",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(mp4_leg)], check=True)
        (bot.REVIEW_DIR / f"{name_leg}.json").write_text(json.dumps({
            "body": {"snippet": {"title": "Legacy Clip #Shorts", "description": "test"}},
            "layout": "split", "created": 1700000000.0,
        }), encoding="utf-8")
        r_leg = client.post(f"/api/review/{name_leg}/render", json={
            "trim_start": 0.5, "trim_end": 2.1,
            "zooms": [{"t": 0.8, "zoom": 1.35, "fx": 0.5, "fy": 0.4}],
            "sfx": [{"t": 0.9, "id": "vine_boom", "gain_db": -5.0}],
        })
        assert r_leg.status_code == 200, r_leg.get_json()
        pr_leg = render.probe(mp4_leg)
        assert 1.3 <= float(pr_leg["v_duration"] or pr_leg["duration"]) <= 1.9, pr_leg
        assert (bot.REVIEW_DIR / f"{name_leg}_edit" / "base.mp4").exists()
        assert client.post(f"/api/review/{name_leg}/reject").status_code == 200
        assert not (bot.REVIEW_DIR / f"{name_leg}_edit").exists()

        # 4. Manual clip timestamp parser & /api/jobs/clip validation
        assert bot.parse_timestamp("1:23:45") == 5025.0
        assert bot.parse_timestamp("12:30") == 750.0
        assert bot.parse_timestamp("95.5") == 95.5
        assert bot.parse_timestamp("2m15s") == 135.0
        assert client.post("/api/jobs/clip", json={"video": "dQw4w9WgXcQ", "start": "bad"}).status_code == 400
        assert client.post("/api/jobs/clip", json={"video": "dQw4w9WgXcQ", "start": "10", "end": "5"}).status_code == 400
        assert client.post("/api/jobs/clip", json={"video": "dQw4w9WgXcQ", "start": "10", "end": "200"}).status_code == 400
    finally:
        for nm in (name_raw, name_leg):
            bot.safe_unlink(bot.REVIEW_DIR / f"{nm}.mp4", bot.REVIEW_DIR / f"{nm}.json")
            shutil.rmtree(bot.REVIEW_DIR / f"{nm}_edit", ignore_errors=True)
    print("  ok  live edit API: /api/sfx, trim+shift+reset, captions on/off+size, legacy trim, manual clip validation")


def test_dualcam_omegle_and_render() -> None:
    src_a = ROOT / "testdata" / "clips" / "fullcam_chatting.mp4"
    src_b = ROOT / "testdata" / "clips" / "cam_overlay_streamerfour.mp4"
    if not (src_a.exists() and src_b.exists()):
        print("  skip dualcam test (fixtures missing)")
        return
    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # 1. Side-by-side Omegle / OmeTV (two real live human faces: left half + right half)
        sbs = td_p / "omegle_sbs.mp4"
        fc_sbs = (
            "[0:v]crop=960:1080:300:0,scale=960:1080,setsar=1[L];"
            "[1:v]crop=636:483:0:597,scale=960:1080:force_original_aspect_ratio=increase,crop=960:1080,setsar=1[R];"
            "[L][R]hstack=inputs=2[v]"
        )
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y", "-t", "6", "-i", str(src_a),
                        "-t", "6", "-i", str(src_b), "-filter_complex", fc_sbs, "-map", "[v]", "-map", "0:a:0",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-c:a", "aac", str(sbs)], check=True)
        plan_sbs = facecam.analyze_layout(sbs)
        assert plan_sbs.mode == "dualcam", f"Expected dualcam for Omegle SBS, got {plan_sbs.mode}: {plan_sbs.debug}"
        assert plan_sbs.cam is not None and plan_sbs.cam2 is not None
        assert plan_sbs.track and plan_sbs.track2
        assert plan_sbs.cam.cx < 960 and plan_sbs.cam2.cx > 960, (plan_sbs.cam, plan_sbs.cam2)

        # Render side-by-side Omegle to 50/50 vertical Short WITH dynamic zoom + bass drop SFX!
        out_sbs = td_p / "omegle_sbs_short.mp4"
        info_sbs: dict = {}
        fx = sfx.plan_effects(6.0, peak_rel=2.2, hype_kind="loud",
                              transcript=Transcript("en", _words("okay look at this wait what bruh")), mode="viral")
        render.render_short(sbs, plan_sbs, out_sbs, zooms=fx["zooms"], sfx=fx["sfx"],
                            start=0.0, duration=4.0, info=info_sbs, preset="ultrafast")
        assert out_sbs.exists() and out_sbs.stat().st_size > 40_000, info_sbs
        assert not info_sbs.get("degraded") and info_sbs.get("dynamic_zoom") and info_sbs.get("sfx_mixed") == 1, info_sbs

        # 2. Classic Omegle stacked left (top-left + bottom-left cams, dark chat sidebar on right)
        stk = td_p / "omegle_stacked.mp4"
        fc_stk = (
            "color=s=1920x1080:c=#18181b:d=6[bg];"
            "[0:v]crop=960:810:300:100,scale=720:520,setsar=1[T];"
            "[1:v]crop=636:483:0:597,scale=720:520,setsar=1[B];"
            "[bg][T]overlay=20:16[m1];[m1][B]overlay=20:546[v]"
        )
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y", "-t", "6", "-i", str(src_a),
                        "-t", "6", "-i", str(src_b), "-filter_complex", fc_stk, "-map", "[v]", "-map", "0:a:0",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-c:a", "aac", str(stk)], check=True)
        plan_stk = facecam.analyze_layout(stk)
        assert plan_stk.mode == "dualcam", f"Expected dualcam for Omegle stacked, got {plan_stk.mode}: {plan_stk.debug}"
        assert plan_stk.cam is not None and plan_stk.cam2 is not None
        assert plan_stk.cam.cy < 540 and plan_stk.cam2.cy > 540, (plan_stk.cam, plan_stk.cam2)
        # Right chat panel must be trimmed out cleanly
        assert plan_stk.cam.x + plan_stk.cam.w <= 1200 and plan_stk.cam2.x + plan_stk.cam2.w <= 1200, (plan_stk.cam, plan_stk.cam2)
    print("  ok  dualcam (Omegle side-by-side + classic stacked w/ chat trim) + 50/50 render w/ zoom & bass drop")


def test_edge_to_edge_tracking_and_zoom_sfx() -> None:
    src = ROOT / "testdata" / "clips" / "fullcam_chatting.mp4"
    if not src.exists():
        print("  skip edge-to-edge tracking test (fixture missing)")
        return
    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # Build a 8-second 1920x1080 clip where a real live human face moves smoothly from far LEFT to far RIGHT edge!
        moving = td_p / "moving_streamer.mp4"
        fc = (
            "color=s=1920x1080:c=#1a1d26:d=8[bg];"
            "[0:v]crop=620:760:430:180,scale=520:640,setsar=1[p];"
            "[bg][p]overlay=x='40+(1920-520-80)*t/8':y=220:shortest=1[v]"
        )
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y", "-t", "8", "-i", str(src),
                        "-filter_complex", fc, "-map", "[v]", "-map", "0:a:0",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-c:a", "aac", str(moving)], check=True)
        plan = facecam.analyze_layout(moving)
        assert plan.mode == "fullcam" and plan.track, f"Expected fullcam+track, got {plan.mode}: {plan.debug}"
        xs = [pt[1] for pt in plan.track]
        assert min(xs) < 480 and max(xs) > 1420, f"Track did not follow edge-to-edge: range {min(xs):.0f}..{max(xs):.0f}"

        # Render fullcam with edge-to-edge tracking + dynamic punch-zoom + vine_boom bass drop!
        out_fc = td_p / "moving_short.mp4"
        info_fc: dict = {}
        render.render_short(
            moving, plan, out_fc,
            zooms=[{"t": 2.5, "zoom": 1.24, "in_s": 0.18, "hold_s": 1.4, "out_s": 0.6, "target": "cam"}],
            sfx=[{"t": 2.5, "name": "vine_boom", "gain_db": -7.5}],
            start=0.0, duration=6.0, info=info_fc, preset="ultrafast",
        )
        assert out_fc.exists() and out_fc.stat().st_size > 40_000, info_fc
        assert not info_fc.get("degraded") and info_fc.get("dynamic_zoom") and info_fc.get("sfx_mixed") == 1, info_fc
        xr = info_fc.get("fullcam_x_range") or (0, 0)
        assert (xr[1] - xr[0]) > 650, f"Render crop did not pan across frame: {xr}"

        # Also test split layout with dynamic cam zoom + SFX
        src_sp = ROOT / "testdata" / "clips" / "cam_gta_en.mp4"
        if src_sp.exists():
            plan_sp = facecam.analyze_layout(src_sp)
            assert plan_sp.mode == "split" and plan_sp.track, plan_sp.debug
            out_sp = td_p / "split_fx.mp4"
            info_sp: dict = {}
            render.render_short(
                src_sp, plan_sp, out_sp,
                zooms=[{"t": 1.2, "zoom": 1.22, "in_s": 0.2, "hold_s": 1.2, "out_s": 0.5, "target": "cam"}],
                sfx=[{"t": 1.2, "id": "vine_boom", "gain_db": -8.0}],
                start=0.0, duration=3.5, info=info_sp, preset="ultrafast",
            )
            assert out_sp.exists() and not info_sp.get("degraded") and info_sp.get("dynamic_zoom") and info_sp.get("sfx_mixed") == 1, info_sp
    print("  ok  edge-to-edge fullcam tracking (left->right) + split tracking + zoom/SFX renders")


def test_stage1_text_speed_cam_and_bulk() -> None:
    import io
    import zipfile
    import cv2
    import app as flickcut_app
    import bot

    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # 1. Pixel-verified Meme Text Callout (appears during [0.5, 1.8], gone before & after)
        src_dark = td_p / "dark.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#101218:s=1280x720:d=3.0:r=30",
                        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=3.0",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src_dark)], check=True)
        out_txt = td_p / "out_txt.mp4"
        plan_gp = LayoutPlan(mode="gameplay", src_w=1280, src_h=720)
        render.render_short(
            src_dark, plan_gp, out_txt,
            text_overlays=[{"t": 0.5, "dur": 1.3, "text": "BRO IS COOKED 💀", "pos": "top", "style": "banner"}],
            start=0.0, duration=3.0, preset="ultrafast", loudnorm=False,
        )
        assert out_txt.exists() and out_txt.stat().st_size > 15_000
        cap = cv2.VideoCapture(str(out_txt))
        def _top_bright(sec: float) -> float:
            cap.set(cv2.CAP_PROP_POS_MSEC, sec * 1000.0)
            ok, fr = cap.read()
            assert ok and fr is not None
            roi = fr[200:440, 120:960]
            return float((roi[:, :, 2] > 170).mean())
        b_before = _top_bright(0.15)
        b_during = _top_bright(1.10)
        b_after = _top_bright(2.40)
        cap.release()
        assert b_before < 0.01, f"Text appeared too early: {b_before:.4f}"
        assert b_during > 0.08, f"Text banner not visible during active window: {b_during:.4f}"
        assert b_after < 0.01, f"Text stayed after end window: {b_after:.4f}"

        # 2. Speed Ramp (0.5x slow-mo expands 4s -> ~6s; 2.0x speed-up shrinks 4s -> ~3s)
        src_4s = td_p / "short_4s.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#223344:s=1080x1920:d=4.0:r=30",
                        "-f", "lavfi", "-i", "sine=f=330:r=48000:d=4.0",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src_4s)], check=True)
        out_slow = td_p / "slow.mp4"
        render.apply_speed_segments(src_4s, out_slow, [{"t": 1.0, "dur": 2.0, "rate": 0.5}], preset="ultrafast")
        pr_slow = render.probe(out_slow)
        d_slow = float(pr_slow["v_duration"] or pr_slow["duration"])
        assert 5.5 <= d_slow <= 6.5 and pr_slow["has_audio"], f"Slow-mo duration wrong: {pr_slow}"

        out_fast = td_p / "fast.mp4"
        render.apply_speed_segments(src_4s, out_fast, [{"t": 1.0, "dur": 2.0, "rate": 2.0}], preset="ultrafast")
        pr_fast = render.probe(out_fast)
        d_fast = float(pr_fast["v_duration"] or pr_fast["duration"])
        assert 2.6 <= d_fast <= 3.4 and pr_fast["has_audio"], f"Fast-forward duration wrong: {pr_fast}"

    # 3. Live Edit Stage 1 API (peak_rel, raw_frame, cam_override, text_overlays, speeds) + Bulk ZIP & Reject
    client = flickcut_app.app.test_client()
    name_a = "_qa_stage1_a"
    name_b = "_qa_stage1_b"
    try:
        bot.REVIEW_DIR.mkdir(parents=True, exist_ok=True)
        edit_dir = bot.REVIEW_DIR / f"{name_a}_edit"
        edit_dir.mkdir(parents=True, exist_ok=True)
        raw_a = edit_dir / "raw.mp4"
        mp4_a = bot.REVIEW_DIR / f"{name_a}.mp4"
        mp4_b = bot.REVIEW_DIR / f"{name_b}.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#203040:s=1280x720:d=3.0:r=30",
                        "-f", "lavfi", "-i", "sine=f=400:r=48000:d=3.0",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(raw_a)], check=True)
        plan_gp = LayoutPlan(mode="gameplay", src_w=1280, src_h=720)
        render.render_short(raw_a, plan_gp, mp4_a, start=0.0, duration=3.0, preset="ultrafast", loudnorm=False)
        shutil.copyfile(mp4_a, mp4_b)
        (edit_dir / "plan.json").write_text(json.dumps({"mode": "gameplay", "src_w": 1280, "src_h": 720}), encoding="utf-8")
        (edit_dir / "transcript.json").write_text(json.dumps({"language": "en", "script": "latin", "words": []}), encoding="utf-8")
        (bot.REVIEW_DIR / f"{name_a}.json").write_text(json.dumps({
            "body": {"snippet": {"title": "Stage One A #Shorts", "description": "d"}},
            "layout": "gameplay", "start": 100.0, "end": 103.0, "offset": 101.6, "kind": "scream", "score": 6.8,
            "created": 1700000001.0,
        }), encoding="utf-8")
        (bot.REVIEW_DIR / f"{name_b}.json").write_text(json.dumps({
            "body": {"snippet": {"title": "Stage One B #Shorts", "description": "d"}},
            "layout": "gameplay", "created": 1700000002.0,
        }), encoding="utf-8")

        # Edit metadata surfaces peak_rel, hype_score, raw_frame_url
        r_ed = client.get(f"/api/review/{name_a}/edit")
        assert r_ed.status_code == 200
        ed_d = r_ed.get_json()
        assert abs(ed_d["peak_rel"] - 1.6) < 0.05 and ed_d["hype_score"] == 6.8 and ed_d["raw_frame_url"]

        # Raw frame JPEG extraction & cache
        r_rf = client.get(f"/api/review/{name_a}/raw_frame")
        assert r_rf.status_code == 200 and r_rf.data[:2] == b"\xff\xd8" and (edit_dir / "raw_frame.jpg").exists()
        r_rf.close()

        # Render with cam_override + meme text popup + 0.5x slow-mo
        r_ren = client.post(f"/api/review/{name_a}/render", json={
            "zooms": [], "sfx": [],
            "text_overlays": [{"t": 0.4, "dur": 1.5, "text": "WAIT FOR IT... 👀", "pos": "top", "style": "yellow"}],
            "speeds": [{"t": 1.0, "dur": 1.0, "rate": 0.5}],
            "cam_override": {"x": 0.65, "y": 0.05, "w": 0.30, "h": 0.35},
            "layout": "auto",
        })
        assert r_ren.status_code == 200, r_ren.get_json()
        ren_d = r_ren.get_json()
        assert ren_d["layout"] == "split", ren_d
        assert 3.6 <= ren_d["duration"] <= 4.5, f"Expected slow-mo ~4s output, got {ren_d}"
        assert len(ren_d["text_overlays"]) == 1 and len(ren_d["speeds"]) == 1 and ren_d["cam_override"]
        m_after = json.loads((bot.REVIEW_DIR / f"{name_a}.json").read_text(encoding="utf-8"))
        assert m_after["text_count"] == 1 and m_after["speed_count"] == 1 and m_after["layout"] == "split"

        # Bulk download ZIP contains both MP4s
        r_zip = client.post("/api/review/bulk-download", json={"names": [name_a, name_b]})
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.data), "r") as zf:
            znames = zf.namelist()
            assert len(znames) == 2 and all(z.endswith(".mp4") for z in znames), znames
            assert all(zf.getinfo(z).file_size > 10_000 for z in znames)
        r_zip.close()

        # Bulk reject deletes both clips immediately; any finishing background base refresh cleans edit_dir cleanly
        r_brej = client.post("/api/review/bulk-reject", json={"names": [name_a, name_b]})
        assert r_brej.status_code == 200
        rj = r_brej.get_json()
        assert set(rj["removed"]) == {name_a, name_b} and not rj["skipped"]
        assert not mp4_a.exists() and not mp4_b.exists()
        import time as _t
        for _ in range(30):
            if not edit_dir.exists():
                break
            _t.sleep(0.1)
        assert not edit_dir.exists(), f"Orphaned edit dir left behind: {list(edit_dir.glob('*'))}"
    finally:
        for nm in (name_a, name_b):
            bot.safe_unlink(bot.REVIEW_DIR / f"{nm}.mp4", bot.REVIEW_DIR / f"{nm}.json")
            shutil.rmtree(bot.REVIEW_DIR / f"{nm}_edit", ignore_errors=True)
    print("  ok  Stage 1: pixel-verified meme text, 0.5x/2.0x speed ramps, peak_rel, raw_frame, cam_override, bulk ZIP & reject")


def test_web_saas_security_tiers_and_split_bg() -> None:
    import io
    import zipfile
    import app as flickcut_app
    import bot
    import db

    ff = render._find_tool("ffmpeg")
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        # 1. Security guards: resolve_source(allow_local=False) blocks local paths & private/loopback URLs
        sample = ROOT / "testdata" / "clips" / "nocam_gtarp_zh.mp4"
        for good, want in (("https://x.com/a/status/1", "x"), ("https://twitter.com/a/status/1", "x"),
                           ("https://vm.tiktok.com/ZM1/", "tiktok"), ("https://www.tiktok.com/@a/video/1", "tiktok")):
            assert bot.resolve_source(good, allow_local=False)["source_type"] == want, good
        for bad_in in (str(sample), "http://127.0.0.1:8765/api/state", "http://169.254.169.254/latest/meta-data", "https://evil.example.com/v.mp4",
                       "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ",
                       "https://x.com.evil.example/a", "https://notx.com/a", "https://tiktok.com.evil.example/v"):
            try:
                bot.resolve_source(bad_in, allow_local=False)
                raise AssertionError(f"Expected resolve_source(allow_local=False) to reject {bad_in}")
            except ValueError:
                pass
        # NaN/Inf timestamps rejected
        for bad_ts in ("nan", "inf", "-inf", float("nan"), float("inf")):
            try:
                bot.parse_timestamp(bad_ts)
                raise AssertionError(f"Expected parse_timestamp to reject {bad_ts}")
            except ValueError:
                pass

        # 2. 16 synthesized Starter SFX exist + .zip SFX pack import
        starters = sfx.ensure_starter_sfx()
        assert len(starters) >= 16 and all(p.exists() and p.stat().st_size > 1000 for p in starters.values())
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("pack_test_ping.wav", starters["cash_ding"].read_bytes())
        imported = sfx.import_sfx_pack("my_pack.zip", zbuf.getvalue())
        assert len(imported) == 1 and imported[0]["id"].startswith("custom_pack_test_ping")
        sfx.delete_custom_sfx(imported[0]["id"])

        # 3. 720p30 Free output quality + Split-Screen Satisfying Background Loop render + 9:16 portrait input
        src_top = td_p / "top_src.mp4"
        bg_loop = td_p / "bg_loop.mp4"
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#1e3a8a:s=1280x720:d=2.5:r=30",
                        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=2.5",
                        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src_top)], check=True)
        subprocess.run([ff, "-hide_banner", "-v", "error", "-y",
                        "-f", "lavfi", "-i", "color=c=#047857:s=640x360:d=1.2:r=30",
                        "-c:v", "libx264", "-preset", "ultrafast", str(bg_loop)], check=True)
        out_720 = td_p / "short_720p30.mp4"
        info_720: dict = {}
        plan_gp = LayoutPlan(mode="gameplay", src_w=1280, src_h=720)
        render.render_short(src_top, plan_gp, out_720, split_bg_path=bg_loop, out_quality="720p30",
                            start=0.0, duration=2.5, preset="ultrafast", loudnorm=False, info=info_720)
        pr_720 = render.probe(out_720)
        assert pr_720["w"] == 720 and pr_720["h"] == 1280 and info_720.get("split_bg") is True, (pr_720, info_720)

        # Native 9:16 portrait input in gameplay mode fills 1080x1920
        geo_vert = render.layout_geometry(LayoutPlan(mode="gameplay", src_w=1080, src_h=1920))
        assert geo_vert.content_rect == (0, 0, 1080, 1920), geo_vert

        # 4. Cross-origin CSRF header protection
        client = flickcut_app.app.test_client()
        r_csrf = client.post("/api/settings", json={"HYPE_MIN_SCORE": 3.2}, headers={"Origin": "https://evil.example.com"})
        assert r_csrf.status_code == 403
        assert r_csrf.headers.get("X-Content-Type-Options") == "nosniff"
    print("  ok  security guards, 16 starter SFX + ZIP pack, 720p30 + split-BG render")


if __name__ == "__main__":
    print("=== test_quality_upgrades ===")
    test_subtitle_slang_and_safety()
    test_sfx_catalog_custom_and_planner()
    test_pixel_accurate_zoom_no_topleft_drift()
    test_live_edit_api_end_to_end()
    test_stage1_text_speed_cam_and_bulk()
    test_web_saas_security_tiers_and_split_bg()
    test_dualcam_omegle_and_render()
    test_edge_to_edge_tracking_and_zoom_sfx()
    print("ALL QUALITY UPGRADE TESTS OK")
