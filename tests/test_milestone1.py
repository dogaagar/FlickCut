"""
tests/test_milestone1.py - Verification for Milestone 1 (Free Launch + clip length presets):
  - bot.clip_length_bounds & JobConfig derivation (with explicit override preservation)
  - hype.find_moments(..., clip_len=(62, 85)) produces [62, 85]s setup-and-payoff moments
  - bot._snap_window_to_words(..., min_len=61.2) protects >60s clips from dead-air over-trimming
  - app.py API: CLIP_LENGTH / CLIP_SHORTCUT ("70") persistence & validation, 180s manual clip cap,
    TERMS_VERSION matches app.TERMS_VERSION
  - Contact & launch hygiene across UI, legal pages, website, and releases README
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
_LEGACY_WORD = "auto" + "farm"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402

_TEMP_HOME = _isolate.temp_home(prefix="fc_m1_")
os.environ["FLICKCUT_DB_PATH"] = str(_TEMP_HOME / "data" / "test_m1.db")

import app as app_mod  # noqa: E402
import bot  # noqa: E402
import db  # noqa: E402
import hype  # noqa: E402
from layout_types import Word  # noqa: E402


def test_clip_length_and_jobconfig() -> None:
    assert bot.clip_length_bounds("short") == (15, 45)
    assert bot.clip_length_bounds("standard") == (20, 60)
    assert "tiktok_60plus" not in bot.CLIP_LENGTH_PRESETS          # removed 2026-12-02
    assert bot.clip_length_bounds("unknown") == (20, 60)
    assert bot.clip_length_bounds(None) == (20, 60)


    cfg_short = bot.JobConfig.from_dict({"clip_length": "short"})
    assert cfg_short.clip_length == "short"
    assert (cfg_short.clip_min_seconds, cfg_short.clip_max_seconds) == (15, 45)

    cfg_explicit = bot.JobConfig.from_dict({
        "CLIP_LENGTH": "standard",
        "clip_min_seconds": 30,
        "clip_max_seconds": 50,
    })
    assert (cfg_explicit.clip_min_seconds, cfg_explicit.clip_max_seconds) == (30, 50)
    print("  ok  bot.clip_length_bounds & JobConfig derivation")


def test_hype_60plus_moments() -> None:
    rng = np.random.default_rng(42)
    sr = hype.SR
    dur = 600
    x = (rng.standard_normal(dur * sr) * 0.01).astype(np.float32)
    env = (np.sin(np.arange(dur * sr) / sr * 2 * np.pi * 0.37) > -0.3).astype(np.float32)
    x *= env
    burst = slice(350 * sr, 355 * sr)
    x[burst] += (np.sin(np.arange(5 * sr) / sr * 2 * np.pi * 880) * 0.5).astype(np.float32)
    feats = hype.audio_features(x, sr)

    ms_60plus = hype.find_moments(duration=dur, audio=feats, max_per_hour=6, min_gap=90,
                                  clip_len=(62, 85), min_score=-1e9)
    assert ms_60plus, "Expected at least 1 moment in 600s synthetic audio"
    for m in ms_60plus:
        span = m.end - m.start
        assert 62.0 <= span <= 85.0, f"Expected 62..85s clip, got {span:.2f}s ({m.start}..{m.end})"

    ms_std = hype.find_moments(duration=dur, audio=feats, max_per_hour=6, min_gap=90,
                               clip_len=(20, 60), min_score=-1e9)
    assert ms_std, "Expected standard moments too"
    for m in ms_std:
        span = m.end - m.start
        assert 20.0 <= span <= 60.0, f"Expected 20..60s clip, got {span:.2f}s"
    print("  ok  hype.find_moments clip_len=(62, 85) and (20, 60)")


def test_word_snap_protects_60plus() -> None:
    # 62.5s clip with 4s leading silence and 4s trailing silence
    words = [
        Word(4.2, 4.7, "Wait", 0.99),
        Word(4.8, 5.4, "for", 0.99),
        Word(5.5, 6.1, "it.", 0.99),
        Word(35.0, 35.8, "NO WAY!", 0.99),
        Word(57.5, 58.3, "Crazy.", 0.99),
    ]
    s0_60, s1_60 = bot._snap_window_to_words(words, 62.5, peak_rel=35.4, min_len=61.2)
    assert (s1_60 - s0_60) >= 61.2, f"60s+ clip trimmed too short: {s0_60}..{s1_60}"
    assert (s0_60, s1_60) == (0.0, 62.5)

    s0_std, s1_std = bot._snap_window_to_words(words, 62.5, peak_rel=35.4, min_len=12.0)
    assert s0_std > 2.0 and s1_std < 61.0, f"Standard min_len should trim dead air: {s0_std}..{s1_std}"
    print("  ok  bot._snap_window_to_words protects >60s clips")


def test_flask_api_milestone1() -> None:
    db.init_db()
    c = app_mod.app.test_client()

    r_terms = c.get("/api/terms")
    assert r_terms.status_code == 200
    assert r_terms.get_json()["version"] == app_mod.TERMS_VERSION

    r_set = c.post("/api/settings", json={"CLIP_LENGTH": "short", "CLIP_SHORTCUT": "30"})
    assert r_set.status_code == 200
    d = r_set.get_json()
    assert d["CLIP_LENGTH"] == "short" and d["CLIP_SHORTCUT"] == "30"
    r_old = c.post("/api/settings", json={"CLIP_LENGTH": "tiktok_60plus", "CLIP_SHORTCUT": "70"})
    assert r_old.status_code == 200
    d_old = r_old.get_json()          # the removed TikTok 60s+ choices fall back to the normal ones
    assert d_old["CLIP_LENGTH"] == "standard" and d_old["CLIP_SHORTCUT"] == "60", d_old

    r_bad = c.post("/api/settings", json={"CLIP_LENGTH": "invalid_mode", "CLIP_SHORTCUT": "999"})
    assert r_bad.status_code == 200
    d_bad = r_bad.get_json()
    assert d_bad["CLIP_LENGTH"] == "standard" and d_bad["CLIP_SHORTCUT"] == "60"

    # Manual clip cap raised to 180s
    r_too_long = c.post("/api/jobs/clip", json={
        "video": "https://www.twitch.tv/videos/2935613960",
        "start": "10",
        "end": "195",
    })
    assert r_too_long.status_code == 400
    assert "3 minutes" in r_too_long.get_json()["error"]

    with mock.patch.object(app_mod.JOBS, "start", return_value={"job_key": "dQw4w9WgXcQ", "video_id": "dQw4w9WgXcQ"}) as m_start:
        r_ok = c.post("/api/jobs/clip", json={
            "video": "https://www.twitch.tv/videos/2935613960",
            "start": "10",
            "end": "130",
        })
        assert r_ok.status_code == 200, r_ok.get_data(as_text=True)
        assert m_start.called
    print("  ok  Flask API (/api/terms, /api/settings CLIP_LENGTH/70, /api/jobs/clip 180s cap)")


def test_launch_hygiene() -> None:
    checked = [
        ROOT / "static" / "index.html",
        ROOT / "static" / "legal" / "terms.html",
        ROOT / "static" / "legal" / "privacy.html",
        ROOT / "website" / "index.html",
        ROOT / "website" / "terms.html",
        ROOT / "website" / "privacy.html",
    ]
    for p in checked:
        txt = p.read_text(encoding="utf-8")
        assert "support@flickcut.app" in txt, f"Missing support@flickcut.app in {p}"
    idx_html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert idx_html.index("/static/app.js") < idx_html.index("/static/studio.js"), "app.js must load before studio.js"

    site = (ROOT / "website" / "index.html").read_text(encoding="utf-8")
    assert "Linux" not in site, "website/index.html should be Windows-first (no Linux)"
    assert "$4.99" not in site and "Hour top-ups" not in site
    assert "Clipping" in site and "Unlimited" in site and "TikTok 60s+" not in site
    assert "Live Studio" in site and "while they're <em>live" in site
    assert "Launch Week" not in site and "launch-banner" not in site and "Dec 1" not in site, "no fixed launch date on the site"
    # finished project: no prices, no sign-up, no e-mail form, just the code
    assert "https://github.com/dogaagar/FlickCut\"" in site
    for gone in ("/account", "<form", "supabase", "#pricing", "YouTube"):
        assert gone not in site, gone
    for price in ("$12.99", "$24.99", "$39 once", "$99 / yr", "$199 / yr", "$7.99", "$19.99"):
        assert price not in site, price
    assert "checkout" not in site.lower() and "Vine Boom" not in site
    assert f"{_LEGACY_WORD}-releases" not in site.lower() and "data-download" not in site
    print("  ok  launch hygiene (support@flickcut.app, finished-project site)")


if __name__ == "__main__":
    print("=== test_milestone1 ===")
    test_clip_length_and_jobconfig()
    test_hype_60plus_moments()
    test_word_snap_protects_60plus()
    test_flask_api_milestone1()
    test_launch_hygiene()
    print("ALL MILESTONE 1 TESTS OK")
