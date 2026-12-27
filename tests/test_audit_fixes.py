"""tests/test_audit_fixes.py - Regression tests for bugs fixed in the codebase audit."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import _isolate  # noqa: E402

HOME = _isolate.temp_home("af_audit_")

import numpy as np  # noqa: E402

import app as af_app  # noqa: E402
import bot  # noqa: E402
import captions  # noqa: E402
import db  # noqa: E402
import facecam  # noqa: E402
import hype  # noqa: E402
import render  # noqa: E402
import sfx  # noqa: E402
import updater  # noqa: E402
from layout_types import Box, LayoutPlan, Word  # noqa: E402


def _make_mp4(out: Path, dur_s: float = 4.0, *, audio_dur: float | None = None, rotate: int = 0) -> Path:
    ff = render._find_tool("ffmpeg")
    adur = dur_s if audio_dur is None else audio_dur
    cmd = [ff, "-hide_banner", "-v", "error", "-y"]
    if rotate:
        cmd += ["-display_rotation", str(rotate)]
    cmd += [
        "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={dur_s}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={adur}:sample_rate=48000",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        str(out),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out


def test_db_legacy_migration() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / "channels.json").write_text(json.dumps([{"id": "UC_OLD", "name": "Old"}]), encoding="utf-8")
        dbf = p / "audit.db"
        db.init_db(dbf)
        assert len(db.list_channels(path=dbf)) == 1
        assert not (p / "channels.json").exists() and (p / "channels.json.migrated").exists()
        db.delete_channel("UC_OLD", path=dbf)
        db._INITIALIZED_PATHS.discard(str(dbf.resolve()))
        db.init_db(dbf)
        assert db.list_channels(path=dbf) == [], "Deleted channel must not resurrect"
    print("  ok  db legacy channel migration")


def test_updater_versions_and_ytdlp_relocation() -> None:
    assert updater.is_newer("0.1.0", "0.1") is False
    assert updater.is_newer("0.1.1", "0.1") is True
    assert updater.is_newer("2026.10.26.0", "2026.10.26") is False
    assert updater.is_newer("0.1.0", "unknown") is True
    assert updater.is_newer("0.1.0-beta.2", "0.1.0-beta.1") is True

    upd_dir = HOME / "updates"
    upd_dir.mkdir(parents=True, exist_ok=True)
    ver_dir = upd_dir / "ytdlp-2026.11.01"
    (ver_dir / "yt_dlp").mkdir(parents=True, exist_ok=True)
    (ver_dir / "yt_dlp" / "__init__.py").write_text("# ok", encoding="utf-8")
    (upd_dir / "ytdlp_active.json").write_text(json.dumps({
        "version": "2026.11.01",
        "dir": "ytdlp-2026.11.01",
        "path": "C:/nonexistent/Flickcut/updates/ytdlp-2026.11.01",
    }), encoding="utf-8")
    act = updater.active_ytdlp()
    assert act and Path(act["path"]).resolve() == ver_dir.resolve(), act

    (upd_dir / "ytdlp_active.json").write_text(json.dumps({
        "version": "2026.11.01",
        "dir": "ytdlp-missing",
        "path": "C:/nonexistent/missing",
    }), encoding="utf-8")
    assert updater.active_ytdlp() == {}
    print("  ok  updater version tuple & yt-dlp directory relocation")


def test_app_security_and_studio_endpoints() -> None:
    c = af_app.app.test_client()
    # IPv6 loopback host must be accepted
    r = c.get("/api/health", headers={"Host": "[::1]:8765"})
    assert r.status_code == 200
    r = c.get("/api/settings", headers={"Host": "[::1]:8765"})
    assert r.status_code == 200
    # Cross-port localhost CSRF blocked
    r = c.post("/api/quit", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:3000"})
    assert r.status_code == 403, r.status_code

    # Partial render preserves saved zooms/sfx, and raw_frame?t=inf does not 500
    rdir = af_app.current_paths().review_dir
    rdir.mkdir(parents=True, exist_ok=True)
    name = "audit_clip_1"
    mp4 = rdir / f"{name}.mp4"
    meta = rdir / f"{name}.json"
    edir = rdir / f"{name}_edit"
    edir.mkdir(parents=True, exist_ok=True)
    _make_mp4(mp4, dur_s=3.0)
    (edir / "raw.mp4").write_bytes(mp4.read_bytes())
    (edir / "plan.json").write_text(json.dumps({"mode": "gameplay", "src_w": 640, "src_h": 360}), encoding="utf-8")
    (edir / "edits.json").write_text(json.dumps({
        "zooms": [{"t": 0.5, "zoom": 1.3, "in_s": 0.2, "hold_s": 0.6, "out_s": 0.3, "fx": 0.5, "fy": 0.5, "target": "canvas"}],
        "sfx": [{"t": 0.5, "id": "vine_boom", "gain_db": -6.0}],
    }), encoding="utf-8")
    meta.write_text(json.dumps({"body": {"snippet": {"title": "Audit Clip"}}}), encoding="utf-8")
    try:
        rf = c.get(f"/api/review/{name}/raw_frame?t=inf")
        assert rf.status_code == 200, rf.status_code
        with c.get(f"/api/review/{name}/download") as rdl:
            assert rdl.status_code == 200 and "attachment" in (rdl.headers.get("Content-Disposition") or ""), rdl.headers
            assert rdl.mimetype == "video/mp4" and len(rdl.data) > 0
        dl_tmp = Path(tempfile.mkdtemp(prefix="fc_dl_"))
        orig_dl_env = os.environ.get("FLICKCUT_DOWNLOADS_DIR")
        os.environ["FLICKCUT_DOWNLOADS_DIR"] = str(dl_tmp)
        try:
            rs1 = c.post(f"/api/review/{name}/save-download", json={"title": "Saved Clip #Shorts"})
            assert rs1.status_code == 200 and rs1.get_json()["filename"] == "Saved Clip.mp4", rs1.get_json()
            assert (dl_tmp / "Saved Clip.mp4").is_file() and (dl_tmp / "Saved Clip.mp4").stat().st_size > 0
            rs2 = c.post(f"/api/review/{name}/save-download", json={"title": "Saved Clip"})
            assert rs2.status_code == 200 and rs2.get_json()["filename"] == "Saved Clip (2).mp4", rs2.get_json()
            rz = c.post("/api/review/bulk-save-download", json={"names": [name]})
            assert rz.status_code == 200 and rz.get_json()["filename"] == "Flickcut_Shorts_1.zip", rz.get_json()
            import zipfile
            with zipfile.ZipFile(dl_tmp / "Flickcut_Shorts_1.zip") as zf:
                assert zf.namelist() == ["Audit Clip.mp4"], zf.namelist()
            assert c.post("/api/review/reveal-download", json={"filename": "../Saved Clip.mp4"}).status_code == 400
            assert c.post("/api/review/reveal-download", json={"filename": "notes.txt"}).status_code == 400
            assert c.post("/api/review/reveal-download", json={"filename": "Missing.mp4"}).status_code == 404
        finally:
            if orig_dl_env is None:
                os.environ.pop("FLICKCUT_DOWNLOADS_DIR", None)
            else:
                os.environ["FLICKCUT_DOWNLOADS_DIR"] = orig_dl_env
            import shutil as _sh
            _sh.rmtree(dl_tmp, ignore_errors=True)
        # CI release smoke test invokes `Flickcut.exe --check-ytdlp` without a target path argument
        r_chk = subprocess.run([sys.executable, str(ROOT / "launcher.py"), "--check-ytdlp"],
                               capture_output=True, text=True, timeout=30)
        assert r_chk.returncode == 0 and r_chk.stdout.strip(), (r_chk.returncode, r_chk.stdout, r_chk.stderr)
        rr = c.post(f"/api/review/{name}/render", json={"title": "Updated Only"})
        assert rr.status_code == 200, rr.get_json()
        saved_edits = json.loads((edir / "edits.json").read_text(encoding="utf-8"))
        assert len(saved_edits["zooms"]) == 1 and len(saved_edits["sfx"]) == 1, saved_edits
    finally:
        bot.safe_unlink(mp4, meta)
        import shutil
        shutil.rmtree(edir, ignore_errors=True)

    # Native pywebview window must enable ALLOW_DOWNLOADS or Download buttons are silently cancelled
    import types
    fake_wv = types.SimpleNamespace(
        settings={"ALLOW_DOWNLOADS": False},
        create_window=lambda *a, **kw: types.SimpleNamespace(
            events=types.SimpleNamespace(shown=_Evt(), closing=_Evt()),
        ),
        start=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("stop")),
    )
    class _Evt:
        def __iadd__(self, fn):
            return self
    orig_wv, orig_tray = sys.modules.get("webview"), af_app.start_tray_background
    sys.modules["webview"] = fake_wv
    af_app.start_tray_background = lambda: False
    try:
        assert af_app.run_native_window() is False
        assert fake_wv.settings["ALLOW_DOWNLOADS"] is True
    finally:
        af_app.start_tray_background = orig_tray
        if orig_wv is None:
            sys.modules.pop("webview", None)
        else:
            sys.modules["webview"] = orig_wv
    print("  ok  app IPv6 Host, cross-port/refresh CSRF, raw_frame?t=inf, partial render, download")


def test_bot_and_hype_fixes() -> None:
    for bad in (
        "https://127.0.0.1\\@twitch.tv/foo",
        "https://user@twitch.tv/foo",
        "https://twitch.tv:8443/foo",
    ):
        try:
            bot._validate_public_stream_url(bad)
            raise AssertionError(f"Should reject {bad!r}")
        except ValueError:
            pass
    jc = bot.JobConfig.from_dict({"HYPE_MIN_SCORE": "3.5", "HOOK_ENABLED": "false", "HYPE_TITLES": "One\nTwo"})
    assert jc.hype_min_score == 3.5 and jc.hook_enabled is False and jc.hype_titles == ("One", "Two")

    # hype: fetch_audio must not rewrite Kick /live/ URL to YouTube
    with tempfile.TemporaryDirectory() as td:
        kurl = "https://kick.com/live/somestreamer"
        key = "url_" + hashlib.sha1(kurl.encode("utf-8")).hexdigest()[:11]
        cached = Path(td) / f"{key}.audio.m4a"
        cached.write_bytes(b"cached")
        assert hype.fetch_audio(kurl, td) == cached

    st0 = hype.score_timeline(duration=0)
    assert len(st0["score"]) == 0
    assert hype.find_moments(duration=120, audio=np.zeros(16000 * 120, np.float32), limit=0) == []

    cs = hype._ChatStore()
    cs.add({"t": 5, "author": "u1", "text": "hello", "type": "superchat", "amount": float("nan")})
    assert np.isfinite(cs.window_arrays(0, 10)["money"]).all()

    lh = hype.LiveHype(min_score=1.0, events=False)
    t_arr = np.linspace(0, 120, 16000 * 120, endpoint=False, dtype=np.float32)
    sig = 0.01 * np.sin(2 * np.pi * 220 * t_arr)
    sig[16000 * 95:16000 * 100] = 0.6 * np.sin(2 * np.pi * 440 * t_arr[:16000 * 5])
    lh.feed_audio(0.0, sig)
    moms = lh.flush()
    assert all(m.end <= 120.0 for m in moms), moms
    print("  ok  bot SSRF/video_id/JobConfig & hype fetch_audio/duration=0/NaN/LiveHype.flush")


def test_media_fixes() -> None:
    b = Box(1919, 1079, 50, 50).clamp(1920, 1080)
    assert b.x + b.w <= 1920 and b.y + b.h <= 1080, b

    # captions: monotonic word fixes + CaptionStyle copy
    fixed = captions.apply_word_fixes([Word(1.00, 1.04, " lol", 0.9)], [("lol", "laugh out loud")])
    assert [w.text for w in fixed] == ["laugh", "out", "loud"], fixed
    assert all(w.start <= w.end for w in fixed), fixed
    assert all(fixed[i].start <= fixed[i + 1].start for i in range(len(fixed) - 1))

    st_orig = captions.CaptionStyle()
    st_copy = captions.CaptionStyle.from_any(st_orig)
    st_copy.font_name = "OtherFont"
    assert st_orig.font_name != "OtherFont"

    # render: zoom disjointness, clean_cuts negative t, split_bg fallback, apply_cuts past audio EOF, probe rotation
    zf = render._zoom_filter("in", "out", 1080, 1920, [{"t": 1.0, "zoom": 1.4, "in_s": 0.2, "hold_s": 1.3, "out_s": 0.5, "target": "canvas"}], targets={"canvas"})
    assert zf and "lt(t,1.200)" in zf and "lt(t,2.500)" in zf, zf
    assert render.clean_cuts([{"t": -2.0, "dur": 5.0}], 10.0) == [(0.0, 3.0)]

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        rot_mp4 = _make_mp4(td_p / "rot.mp4", dur_s=2.0, rotate=90)
        pr = render.probe(rot_mp4)
        assert (pr["w"], pr["h"]) == (360, 640), pr

        # facecam short sample count (n=3) should not IndexError
        plan = facecam.analyze_layout(td_p / "rot.mp4", samples=3)
        assert plan.mode in ("split", "fullcam", "gameplay", "dualcam")

        # render_short with bad split_bg on gameplay plan falls back cleanly
        src = _make_mp4(td_p / "src.mp4", dur_s=5.0, audio_dur=2.0)
        bad_bg = td_p / "bad_bg.mp4"
        bad_bg.write_bytes(b"not a valid video")
        out_fb = td_p / "fb.mp4"
        render.render_short(src, LayoutPlan(mode="gameplay", src_w=640, src_h=360), out_fb,
                            split_bg_path=bad_bg, start=0.0, duration=2.0, preset="ultrafast")
        assert out_fb.exists() and out_fb.stat().st_size > 5000

        # apply_cuts where kept segment is after audio EOF
        out_cut = td_p / "cut.mp4"
        render.apply_cuts(src, out_cut, [{"t": 0.0, "dur": 3.0}], preset="ultrafast")
        assert out_cut.exists() and out_cut.stat().st_size > 5000

    # sfx & packaging
    try:
        sfx.import_sfx_pack("bad.zip", b"not a real zip file" * 10)
        raise AssertionError("Corrupt zip should raise ValueError")
    except ValueError:
        pass
    assert sfx.plan_effects(float("nan"), mode="viral") == {"zooms": [], "sfx": []}
    assert (ROOT / "packaging" / "linux" / "flickcut.desktop").is_file()
    print("  ok  layout_types, facecam, captions, render, sfx & packaging fixes")


if __name__ == "__main__":
    print("=== test_audit_fixes ===")
    test_db_legacy_migration()
    test_updater_versions_and_ytdlp_relocation()
    test_app_security_and_studio_endpoints()
    test_bot_and_hype_fixes()
    test_media_fixes()
    print("ALL AUDIT FIX TESTS OK")
