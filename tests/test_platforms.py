"""tests/test_platforms.py - follow Twitch / Kick channels.

  python tests/test_platforms.py            offline: link parsing, platform ids, job keys match bot.resolve_source
  python tests/test_platforms.py network    + real lookups (Twitch streamertwo, Kick streamerthree, a missing channel)
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import platforms as P  # noqa: E402


def offline() -> None:
    ok = {
        "https://www.twitch.tv/StreamerTwo": ("twitch", "streamertwo"),
        "twitch.tv/streamerfour/": ("twitch", "streamerfour"),
        "twitch:xqc": ("twitch", "xqc"),
        "https://kick.com/StreamerThree": ("kick", "streamerthree"),
        "kick.com/some-streamer": ("kick", "some-streamer"),
        "kick: @streamerthree": ("kick", "streamerthree"),
    }
    for text, want in ok.items():
        assert P.parse_channel_input(text) == want, (text, P.parse_channel_input(text))
    for text in ("https://www.youtube.com/@streamertwo", "@streamertwo", "streamertwo", "https://twitch.tv/videos/123/"):
        try:
            got = P.parse_channel_input(text)
        except ValueError:
            got = "error"
        assert got in (None, "error"), (text, got)
    for bad in ("https://twitch.tv/directory", "kick.com/categories"):
        try:
            P.parse_channel_input(bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    assert P.platform_of("twitch:x") == "twitch" and P.platform_of("kick:x") == "kick" and P.platform_of("UCabc") == "youtube"
    import bot

    for url, plat in (("https://www.twitch.tv/videos/2935613960", "twitch"),
                      ("https://kick.com/streamerthree/videos/01a1fd74-0ea0-7e59-aab3-5fb5342e0f4a", "kick")):
        assert P.job_key(url, plat) == bot.resolve_source(url, allow_local=False)["video_id"], url

    # Twitch & Kick viewer clip URLs, channel /clips tabs, channel_clips, discover.from_link, and sfx.plan_auto_edit
    clip_urls = (
        ("https://clips.twitch.tv/FunnyMomentSlug-abc123", "twitch"),
        ("https://www.twitch.tv/streamer_one/clip/FunnyMomentSlug-abc123", "twitch"),
        ("https://kick.com/streamer-two/clips/clip_01JVZ8W7B060CSRDVMM7WHZM5H", "kick"),
        ("https://kick.com/streamer-two?clip=clip_01JVZ8W7B060CSRDVMM7WHZM5H", "kick"),
    )
    for curl, plat in clip_urls:
        assert P.is_clip_url(curl), curl
        assert not P.is_clips_tab_url(curl), curl
        assert P.parse_channel_input(curl) is None, curl
        assert P.job_key(curl, plat) == bot.resolve_source(curl, allow_local=False)["video_id"], curl
    assert P.parse_channel_input("https://www.twitch.tv/streamer_one/clips") == ("twitch", "streamer_one")
    assert P.parse_channel_input("https://kick.com/streamer-two/clips") == ("kick", "streamer-two")
    assert P.is_clips_tab_url("https://www.twitch.tv/streamer_one/clips")
    assert P.is_clips_tab_url("https://kick.com/streamer-two/clips?sort=view")

    import contextlib
    import discover
    import sfx
    from layout_types import Transcript, Word

    @contextlib.contextmanager
    def fake_ydl(_opts):
        class _Y:
            def extract_info(self, u, **_kw):
                if "/clips" in u and "filter=clips" in u:
                    return {"entries": [{
                        "id": "ClipSlug1", "url": "https://www.twitch.tv/streamer_one/clip/ClipSlug1",
                        "title": "Clutch Moment", "duration": 22.0, "view_count": 4200, "thumbnail": "https://img/1.jpg",
                    }]}
                return {"title": "Viewer Clip", "uploader": "StreamerTwo", "uploader_id": "streamer-two",
                        "duration": 24.0, "view_count": 900}
        yield _Y()

    got_link = discover.from_link("https://kick.com/streamer-two?clip=clip_01JVZ8W7B060CSRDVMM7WHZM5H", fake_ydl)
    assert got_link["results"][0]["is_clip"] is True and got_link["results"][0]["platform"] == "kick", got_link
    got_tab = discover.from_link("https://kick.com/streamer-two/clips", fake_ydl)
    assert got_tab["channel"]["id"] == "kick:streamer-two" and got_tab["channel"]["open_clips"] is True, got_tab
    tw_clips = P.channel_clips({"id": "twitch:streamer_one", "name": "StreamerOne"}, fake_ydl, n=5)
    assert len(tw_clips) == 1 and tw_clips[0]["is_clip"] is True, tw_clips
    assert tw_clips[0]["video_id"] == bot.resolve_source(tw_clips[0]["url"], allow_local=False)["video_id"]

    tr = Transcript(language="en", words=[
        Word(start=1.2, end=1.6, text="that"), Word(start=1.7, end=2.2, text="was"),
        Word(start=2.3, end=2.9, text="insane"), Word(start=11.0, end=11.6, text="clutch"),
    ])
    ae = sfx.plan_auto_edit(20.0, peak_rel=7.0, layout="split", transcript=tr, with_sfx=True)
    assert len(ae["zooms"]) >= 2 and all(z["fy"] == 0.25 and z["ease"] == "snap" for z in ae["zooms"]), ae
    assert len(ae["sfx"]) == 1 and ae["sfx"][0]["id"] == "vine_boom", ae
    print("  ok  offline: link parsing, platform ids, clip URLs, channel clips, auto-edit planner")


def network() -> None:
    import app

    tw = app.resolve_channel("https://www.twitch.tv/streamertwo")
    assert tw["id"] == "twitch:streamertwo" and tw["url"] == "https://www.twitch.tv/streamertwo", tw
    kk = app.resolve_channel("kick.com/streamerthree")
    assert kk["id"] == "kick:streamerthree" and kk["name"].lower() == "streamerthree", kk
    try:
        app.resolve_channel("twitch:zz_no_such_user_9x7q")
        raise AssertionError("missing Twitch channel was accepted")
    except ValueError as e:
        assert "No Twitch channel" in str(e), e
        print("  ok  missing channel refused:", e)
    for ch in (tw, kk):
        got = P.poll(ch, app.ydl)
        assert got["recent"], f"no broadcasts for {ch['id']}"
        r = got["recent"][0]
        assert r["source"].startswith(ch["url"].replace("www.", "https://www.").split("//")[0]) or r["source"].startswith("https://")
        assert r["clip_supported"] is True and r["video_id"].startswith(("tw_", "kk_"))
        state = "live" if got["live"] else "offline"
        print(f"  ok  {ch['id']}: {state}, {len(got['recent'])} broadcasts, latest '{r['title'][:40]}' ({r['source']})")
    print("  ok  network: resolve + poll for Twitch and Kick")


if __name__ == "__main__":
    offline()
    if "network" in sys.argv:
        network()
    print("ALL PLATFORM TESTS OK")
