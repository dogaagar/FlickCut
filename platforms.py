"""
platforms.py - follow Twitch and Kick channels.

No API keys: live status and past broadcasts come from yt-dlp (the same tool that downloads them). Kick's
public channel page adds the display name, avatar and follower count; a followed Twitch channel shows its login name.

Channel ids encode the platform: "twitch:<login>", "kick:<slug>". Ids without a prefix are YouTube channels followed in versions
before ADR-009; the app no longer uses them.

What works per platform (2026-11):
  live alert + "live now" card ............ Twitch, Kick
  past broadcasts (clip with one click) ... Twitch, Kick
  auto-clip ............................... clips the stream live (bot.LiveRecorder records it locally); if the app
                                            missed the live part, the broadcast recording is clipped once it ends
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request

TWITCH = "twitch"
KICK = "kick"

_TW_RE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?twitch\.tv/([A-Za-z0-9_]{3,25})(?:/clips)?/?(?:[?#].*)?$", re.I)
_KK_RE = re.compile(r"^(?:https?://)?(?:www\.)?kick\.com/([A-Za-z0-9_\-]{2,30})(?:/clips)?/?(?:[?#].*)?$", re.I)
_TW_CLIP_RE = re.compile(
    r"^(?:https?://)?(?:clips\.twitch\.tv/(?:embed\?(?:[^#]*&)?clip=)?[A-Za-z0-9_\-]+"
    r"|(?:(?:www|m|go)\.)?twitch\.tv/[A-Za-z0-9_]{2,25}/clip/[A-Za-z0-9_\-]+)(?:[/?#].*)?$",
    re.I,
)
_KK_CLIP_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?kick\.com/[A-Za-z0-9_\-]{2,30}"
    r"(?:/clips/clip_[A-Za-z0-9_\-]+|/?\?(?:[^#]*&)?clip=clip_[A-Za-z0-9_\-]+)(?:[/?#&].*)?$",
    re.I,
)
_CLIPS_TAB_RE = re.compile(
    r"^(?:https?://)?(?:(?:www|m)\.)?(?:twitch\.tv|kick\.com)/[A-Za-z0-9_\-]{2,30}/clips/?(?:[?#].*)?$",
    re.I,
)
_TW_RESERVED = {"videos", "directory", "search", "settings", "subscriptions", "inventory", "wallet", "downloads",
                "p", "jobs", "turbo", "prime", "store", "friends", "messages", "following", "clips"}
_KK_RESERVED = {"categories", "search", "browse", "following", "dashboard", "settings", "video", "videos", "clips"}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36", "Accept": "application/json"}


def is_clip_url(url: str | None) -> bool:
    """True for a single viewer-made Twitch or Kick clip link (not a channel's /clips list or a full broadcast)."""
    t = str(url or "").strip()
    return bool(t) and bool(_TW_CLIP_RE.match(t) or _KK_CLIP_RE.match(t))


def is_clips_tab_url(url: str | None) -> bool:
    t = str(url or "").strip()
    return bool(t) and not is_clip_url(t) and bool(_CLIPS_TAB_RE.match(t))


def parse_channel_input(text: str) -> tuple[str, str] | None:
    """'twitch.tv/name', 'twitch:name', 'kick.com/name', 'kick:name' -> (platform, slug). Else None."""
    t = (text or "").strip()
    if is_clip_url(t):
        return None
    m = re.fullmatch(r"(twitch|kick)\s*:\s*@?([A-Za-z0-9_\-]{2,30})", t, re.I)
    if m:
        plat, slug = m.group(1).lower(), m.group(2)
        if plat == TWITCH and not re.fullmatch(r"[A-Za-z0-9_]{3,25}", slug):
            raise ValueError("That isn't a valid Twitch username")
        return plat, slug.lower()
    m = _TW_RE.match(t)
    if m:
        if m.group(1).lower() in _TW_RESERVED:
            raise ValueError("Paste a Twitch channel link, like twitch.tv/name")
        return TWITCH, m.group(1).lower()
    m = _KK_RE.match(t)
    if m:
        if m.group(1).lower() in _KK_RESERVED:
            raise ValueError("Paste a Kick channel link, like kick.com/name")
        return KICK, m.group(1).lower()
    return None


def platform_of(channel_id: str) -> str:
    cid = str(channel_id or "")
    if cid.startswith("twitch:"):
        return TWITCH
    if cid.startswith("kick:"):
        return KICK
    return "youtube"


def channel_url(platform: str, slug: str) -> str:
    return f"https://www.twitch.tv/{slug}" if platform == TWITCH else f"https://kick.com/{slug}"


def _vods_url(platform: str, slug: str) -> str:
    return (f"https://www.twitch.tv/{slug}/videos?filter=archive&sort=time" if platform == TWITCH
            else f"https://kick.com/{slug}/videos")


def job_key(url: str, platform: str) -> str:
    """The job id bot.resolve_source() gives a Twitch/Kick URL (so cards can show 'job running')."""
    pref = "tw" if platform == TWITCH else "kk"
    return f"{pref}_{hashlib.sha1(url.encode('utf-8')).hexdigest()[:11]}"


def _kick_profile(slug: str) -> dict:
    req = urllib.request.Request(f"https://kick.com/api/v2/channels/{slug}", headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8"))
    user = d.get("user") or {}
    return {"name": user.get("username") or d.get("slug") or slug, "avatar": user.get("profile_pic") or "",
            "followers": d.get("followers_count")}


def resolve(platform: str, slug: str, ydl) -> dict:
    """Validate the channel exists and build the stored channel record. `ydl(opts)` makes a YoutubeDL."""
    name, avatar, followers = slug, "", None
    if platform == KICK:
        try:
            prof = _kick_profile(slug)
            name, avatar, followers = prof["name"], prof["avatar"], prof["followers"]
        except Exception:
            _check_exists(platform, slug, ydl)
    else:
        _check_exists(platform, slug, ydl)
    return {"id": f"{platform}:{slug}", "name": name, "url": channel_url(platform, slug), "handle": slug,
            "avatar": avatar, "followers": followers, "notify": True, "auto_clip": False}


def _check_exists(platform: str, slug: str, ydl) -> None:
    """The live check tells a missing channel ('does not exist') apart from an offline one."""
    try:
        with ydl({}) as y:
            y.extract_info(channel_url(platform, slug), download=False, process=False)
        return                                   # live right now
    except Exception as e:
        if _is_offline_error(e):
            return                               # exists, just offline
        msg = str(e).lower()
        if "does not exist" in msg or "not found" in msg or "404" in msg:
            raise ValueError(f"No {platform.title()} channel called '{slug}'") from None
    try:
        with ydl({"extract_flat": True, "playlistend": 1}) as y:
            y.extract_info(_vods_url(platform, slug), download=False, process=False)
    except Exception as e:
        msg = str(e).lower()
        if "does not exist" in msg or "not found" in msg or "404" in msg:
            raise ValueError(f"No {platform.title()} channel called '{slug}'") from None
        raise ValueError(f"Couldn't reach {platform.title()} right now - try again in a moment") from None


def _is_offline_error(e: Exception) -> bool:
    m = str(e).lower()
    return "not currently live" in m or "is offline" in m or "channel is offline" in m


def poll(ch: dict, ydl, n_recent: int = 3) -> dict:
    """One followed Twitch/Kick channel -> {"live": [item], "recent": [items]} for the Streams page."""
    platform = platform_of(ch["id"])
    slug = ch["id"].split(":", 1)[1]
    url = channel_url(platform, slug)
    base = {"channel": ch.get("name") or slug, "channel_id": ch["id"], "avatar": ch.get("avatar"),
            "platform": platform}
    live: list[dict] = []
    try:
        with ydl({}) as y:
            info = y.extract_info(url, download=False, process=False)
        if isinstance(info, dict):
            stream_id = str(info.get("id") or info.get("display_id") or "live")
            live.append({**base, "video_id": job_key(url, platform), "source": url, "url": url,
                         "live_key": f"{ch['id']}:{stream_id}", "title": info.get("description") if platform == TWITCH
                         and info.get("description") else (info.get("title") or "Live"),
                         "viewers": info.get("concurrent_view_count"),
                         "thumb": info.get("thumbnail") or (f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{slug}-640x360.jpg"
                                                            if platform == TWITCH else ""),
                         "status": "is_live", "clip_supported": True})
    except Exception as e:
        if not _is_offline_error(e):
            raise
    recent: list[dict] = []
    try:
        with ydl({"extract_flat": True, "playlistend": n_recent}) as y:
            tab = y.extract_info(_vods_url(platform, slug), download=False, process=False)
            entries = list((tab or {}).get("entries") or [])[:n_recent] if isinstance(tab, dict) else []
        for e in entries:
            if not isinstance(e, dict):
                continue
            vurl = str(e.get("url") or "").split("#", 1)[0]
            if not vurl:
                continue
            recent.append({**base, "video_id": job_key(vurl, platform), "source": vurl, "url": vurl,
                           "vod_key": f"{ch['id']}:{e.get('id')}", "title": e.get("title") or "Broadcast",
                           "views": e.get("view_count"), "duration": e.get("duration"),
                           "thumb": e.get("thumbnail") or "", "status": "was_live", "clip_supported": True})
    except Exception:
        pass
    return {"live": live, "recent": recent}


def channel_clips(ch: dict, ydl, n: int = 12) -> list[dict]:
    """Popular viewer-made clips of a Twitch or Kick channel, ready for one-click vertical Auto edit."""
    platform = platform_of(ch["id"])
    if platform not in (TWITCH, KICK):
        return []
    slug = ch["id"].split(":", 1)[1]
    base = {"channel": ch.get("name") or slug, "channel_id": ch["id"], "avatar": ch.get("avatar"),
            "platform": platform, "status": "was_live", "is_clip": True, "clip_supported": True}
    out: list[dict] = []
    if platform == KICK:
        for span in ("week", "month", "all"):
            try:
                u = (f"https://kick.com/api/v2/channels/{urllib.parse.quote(slug)}/clips"
                     f"?cursor=0&sort=view&time={span}")
                with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=12) as r:
                    d = json.loads(r.read().decode("utf-8"))
                raw_clips = d.get("clips") or (d.get("data") or {}).get("clips") or []
            except Exception:
                continue
            for c in raw_clips:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "").strip()
                if not re.fullmatch(r"clip_[A-Za-z0-9_\-]+", cid):
                    continue
                curl = f"https://kick.com/{slug}/clips/{cid}"
                views = c.get("view_count") if c.get("view_count") is not None else c.get("views")
                out.append({**base, "video_id": job_key(curl, KICK), "source": curl, "url": curl,
                            "clip_id": cid, "title": str(c.get("title") or "Clip")[:200],
                            "views": views, "duration": c.get("duration"),
                            "thumb": str(c.get("thumbnail_url") or "")})
                if len(out) >= n:
                    break
            if out:
                break
        return out

    for rng in ("7d", "30d", "all"):
        try:
            with ydl({"extract_flat": True, "playlistend": n}) as y:
                tab = y.extract_info(f"https://www.twitch.tv/{slug}/clips?filter=clips&range={rng}",
                                     download=False, process=False)
                entries = list((tab or {}).get("entries") or [])[:n] if isinstance(tab, dict) else []
        except Exception:
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            curl = str(e.get("url") or "").split("#", 1)[0]
            if not curl:
                continue
            out.append({**base, "video_id": job_key(curl, TWITCH), "source": curl, "url": curl,
                        "clip_id": str(e.get("id") or ""), "title": str(e.get("title") or "Clip")[:200],
                        "views": e.get("view_count"), "duration": e.get("duration"),
                        "thumb": str(e.get("thumbnail") or "")})
            if len(out) >= n:
                break
        if out:
            break
    return out
