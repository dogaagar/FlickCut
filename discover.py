"""
discover.py - the Discover search on the Streams page: one query, results from Twitch and Kick.

    search(q, platforms, ydl) -> {"results": [item], "notes": [{platform, text}]}   keyword search, sites side by side
    is_link(q) / from_link(q, ydl) -> {"results": [item]} | {"channel": {...}}

Where the results come from (the app holds no keys):
    Twitch .... an exact channel name, checked with yt-dlp (Twitch's own search needs a developer key, and the app
                has no server to keep one on: ADR-009)
    Kick ...... kick.com's public website search (channels + categories) and the live list of a matching category
    TikTok .... TikTok has no search for apps and answers non-browsers with a challenge page: a pasted link works

An item: {"kind": "live" | "video" | "channel", "platform", "title", "channel", "channel_id", "url", "video_id",
          "thumb", "avatar", "viewers", "views", "duration", "followers", "live", "game"}
`video_id` is the job key bot.resolve_source() gives the same URL, so the page can tell a result is being clipped.
`channel_id` is what /api/channels accepts to follow it ("twitch:<login>", "kick:<slug>").
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import platforms

log = logging.getLogger("flickcut.discover")

PLATFORMS = ("twitch", "kick", "tiktok")
SEARCHABLE = ("twitch", "kick")
NAMES = {"twitch": "Twitch", "kick": "Kick", "tiktok": "TikTok", "x": "X"}
NO_TIKTOK_SEARCH = "TikTok doesn't let apps search its videos. Paste a TikTok video link to clip or save it."
TWITCH_EXACT = "Twitch finds a channel by its exact name. Type the name as it is in the link, or paste the link."
MAX_RESULTS = 60
_LINK_RE = re.compile(r"^(?:https?://)?(?:[\w-]+\.)*(?:youtube\.com|youtu\.be|twitch\.tv|kick\.com|tiktok\.com|"
                      r"x\.com|twitter\.com)(?:[/?#]|$)", re.I)

def _norm(s) -> str:
    return re.sub(r"[\W_]+", "", str(s or "").lower())


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _get_json(url: str, timeout: float = 12.0):
    req = urllib.request.Request(url, headers=platforms.UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------------------------------------------------
# Twitch (exact channel name)
# ---------------------------------------------------------------------------------------------------------------

class _NotFound(Exception):
    """No Twitch channel with exactly this name (shown as TWITCH_EXACT, not as an outage)."""


def _twitch(q: str, ydl) -> list[dict]:
    login = q.strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{3,25}", login):
        raise _NotFound
    url = platforms.channel_url(platforms.TWITCH, login)
    base = {"platform": "twitch", "channel": login, "channel_id": f"twitch:{login}", "url": url,
            "video_id": platforms.job_key(url, platforms.TWITCH), "avatar": ""}
    try:
        with ydl({"socket_timeout": 10, "source_address": "0.0.0.0"}) as y:
            info = y.extract_info(url, download=False, process=False) or {}
    except Exception as e:
        if platforms._is_offline_error(e):
            return [{**base, "kind": "channel", "title": login, "live": False}]
        if "does not exist" in str(e).lower():
            raise _NotFound from None
        raise
    return [{**base, "kind": "live", "channel": info.get("uploader") or login,
             "title": info.get("description") or info.get("title") or "Live",
             "thumb": info.get("thumbnail") or f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-440x248.jpg",
             "viewers": _int(info.get("concurrent_view_count"))}]


# ---------------------------------------------------------------------------------------------------------------
# Kick (public website API, the same one platforms.py reads channel pages from)
# ---------------------------------------------------------------------------------------------------------------

def _kick_live_item(s: dict, ch: dict) -> dict | None:
    slug = str(ch.get("slug") or "").lower()
    if not re.fullmatch(r"[a-z0-9_\-]{2,30}", slug):
        return None
    user = ch.get("user") or {}
    url = platforms.channel_url(platforms.KICK, slug)
    th = s.get("thumbnail") or {}
    thumb = (th.get("src") or th.get("url") or "") if isinstance(th, dict) else ""
    if not thumb and ch.get("id"):
        thumb = f"https://web.kick.com/api/v1/channels/{_int(ch.get('id')) or 0}/thumbnail.jpeg?height=360"
    cats = s.get("categories") or []
    return {"kind": "live", "platform": "kick", "title": s.get("session_title") or "Live",
            "channel": user.get("username") or slug, "channel_id": f"kick:{slug}", "url": url,
            "video_id": platforms.job_key(url, platforms.KICK), "thumb": thumb,
            "avatar": user.get("profile_pic") or user.get("profilePic") or "",
            "viewers": _int(s.get("viewer_count") if s.get("viewer_count") is not None else s.get("viewers")),
            "game": (cats[0] or {}).get("name") or "" if cats and isinstance(cats[0], dict) else ""}


def _kick(q: str) -> list[dict]:
    d = _get_json(f"https://kick.com/api/search?searched_word={urllib.parse.quote(q)}")
    qn = _norm(q)
    out: list[dict] = []
    seen: set[str] = set()

    def add(item: dict | None) -> None:
        if item and item["channel_id"] not in seen:
            seen.add(item["channel_id"])
            out.append(item)

    # a game named like the query (e.g. "valorant"): its live streams, most watched first
    cats = sorted((c for c in d.get("categories") or [] if isinstance(c, dict) and c.get("slug")),
                  key=lambda c: -(_int(c.get("viewers")) or 0))
    cat = next((c for c in cats if len(qn) >= 3 and qn in _norm(c.get("name"))), None)
    if cat:
        try:
            ls = _get_json("https://kick.com/stream/livestreams/en?page=1&limit=16&sort=desc&subcategory="
                           + urllib.parse.quote(str(cat["slug"])))
            for s in ls.get("data") or []:
                if isinstance(s, dict) and s.get("is_live", True):
                    add(_kick_live_item(s, s.get("channel") or {}))
        except Exception as e:
            log.info("Kick category %s live list failed: %s", cat.get("slug"), e)

    # channels whose name matches: the live ones get their stream title and viewers (a few look-ups)
    chans = [c for c in d.get("channels") or [] if isinstance(c, dict) and c.get("slug")]
    live = [c for c in chans if c.get("isLive") and f"kick:{str(c['slug']).lower()}" not in seen][:4]

    def details(c: dict) -> dict | None:
        try:
            ch = _get_json(f"https://kick.com/api/v2/channels/{urllib.parse.quote(str(c['slug']))}")
        except Exception:
            return None
        ls = ch.get("livestream") or {}
        return _kick_live_item(ls, ch) if ls.get("is_live") else None

    if live:
        with ThreadPoolExecutor(len(live)) as ex:
            for item in ex.map(details, live):
                add(item)
    n = 0
    for c in sorted(chans, key=lambda c: -(_int(c.get("followers_count")) or 0)):
        slug = str(c["slug"]).lower()
        if f"kick:{slug}" in seen or not re.fullmatch(r"[a-z0-9_\-]{2,30}", slug) or n >= 6:
            continue
        user = c.get("user") or {}
        url = platforms.channel_url(platforms.KICK, slug)
        add({"kind": "channel", "platform": "kick", "title": user.get("username") or slug,
             "channel": user.get("username") or slug, "channel_id": f"kick:{slug}", "url": url,
             "video_id": platforms.job_key(url, platforms.KICK), "avatar": user.get("profilePic") or "",
             "followers": _int(c.get("followers_count")), "live": bool(c.get("isLive"))})
        n += 1
    return out


# ---------------------------------------------------------------------------------------------------------------
# search + ranking
# ---------------------------------------------------------------------------------------------------------------

def _failed_note(platform: str, e: Exception) -> str:
    if isinstance(e, _NotFound):
        return TWITCH_EXACT
    return f"{NAMES.get(platform, platform)} didn't answer. Try again in a moment."


def rank(q: str, items: list[dict]) -> list[dict]:
    """A channel named exactly like the query first, then live streams (most watched first), videos in the sites'
    own order, and other matching channels (live ones first, then the most followed)."""
    qn = _norm(q)

    def exact(i: dict) -> bool:
        return bool(qn) and qn in (_norm(i.get("channel")), _norm(str(i.get("channel_id") or "").split(":", 1)[-1]))

    top = [i for i in items if exact(i)]
    top.sort(key=lambda i: (i["kind"] != "live", i["kind"] != "channel"))
    rest = [i for i in items if not exact(i)]
    live = sorted((i for i in rest if i["kind"] == "live"), key=lambda i: -(i.get("viewers") or 0))
    vids = [i for i in rest if i["kind"] == "video"]
    chans = sorted((i for i in rest if i["kind"] == "channel"),
                   key=lambda i: (not i.get("live"), -(i.get("followers") or 0)))
    out, seen = [], set()
    for i in top + live + vids + chans:
        key = (i["kind"], i["url"])
        if key not in seen:
            seen.add(key)
            out.append(i)
    return out


def search(q: str, plats: list[str], ydl) -> dict:
    q = " ".join(str(q or "").split())[:100]
    want = [p for p in plats if p in PLATFORMS] or list(SEARCHABLE)
    notes: list[dict] = []
    fns = {"twitch": lambda: _twitch(q, ydl), "kick": lambda: _kick(q)}
    jobs = {p: fns[p] for p in SEARCHABLE if p in want}
    items: list[dict] = []
    if jobs:
        with ThreadPoolExecutor(len(jobs)) as ex:
            futs = {p: ex.submit(fn) for p, fn in jobs.items()}
        for p, f in futs.items():
            try:
                items += f.result()
            except Exception as e:
                if not isinstance(e, _NotFound):
                    log.warning("Discover %s search failed: %s", p, e)
                notes.append({"platform": p, "text": _failed_note(p, e)})
    if "tiktok" in want:
        notes.append({"platform": "tiktok", "text": NO_TIKTOK_SEARCH})
    return {"results": rank(q, items)[:MAX_RESULTS], "notes": notes}


# ---------------------------------------------------------------------------------------------------------------
# a pasted link
# ---------------------------------------------------------------------------------------------------------------

def is_link(q: str) -> bool:
    q = str(q or "").strip()
    return bool(q) and " " not in q and bool(_LINK_RE.match(q))


def from_link(q: str, ydl) -> dict:
    """A pasted link -> one result (a video or a live stream) or a channel to open. ValueError for links the app
    can't use (the message is for the user)."""
    import bot

    url = str(q or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        plat = platforms.parse_channel_input(url)
    except ValueError:
        plat = None
    if plat:                                                    # twitch.tv/name, kick.com/name (or .../clips)
        return {"channel": {"id": f"{plat[0]}:{plat[1]}", "name": plat[1], "platform": plat[0],
                            "url": platforms.channel_url(*plat), "avatar": "",
                            "open_clips": platforms.is_clips_tab_url(url)}}
    src = bot.resolve_source(url, allow_local=False)            # checks the site; ValueError with a message
    stype = src["source_type"]
    link = src["url"] or url
    clip_link = platforms.is_clip_url(link)
    item = {"kind": "video", "platform": stype, "title": "", "channel": "", "channel_id": "", "url": link,
            "video_id": src["video_id"], "thumb": "", "avatar": "", "viewers": None, "views": None, "duration": None,
            "is_clip": clip_link}
    if clip_link and stype in (platforms.TWITCH, platforms.KICK):
        m_ch = re.match(r"^https?://(?:(?:www|m|go)\.)?(?:twitch\.tv|kick\.com)/([A-Za-z0-9_\-]{2,30})(?:[/?#]|$)",
                        link, re.I)
        if m_ch and m_ch.group(1).lower() not in ("clip", "clips", "videos", "video"):
            slug0 = m_ch.group(1).lower()
            item["channel"] = slug0
            item["channel_id"] = f"{stype}:{slug0}"
    try:
        with ydl({"socket_timeout": 10}) as y:
            info = y.extract_info(link, download=False, process=False)
        if info.get("_type") == "playlist":                     # an X post with several videos: the first one
            info = next((e for e in info.get("entries") or [] if isinstance(e, dict)), {}) or {}
        live = bool(info.get("is_live")) or info.get("live_status") == "is_live"
        item.update(kind="live" if live else "video",
                    title=str(info.get("title") or info.get("description") or "")[:200],
                    channel=info.get("channel") or info.get("uploader") or "",
                    duration=None if live else info.get("duration"),
                    views=None if live else _int(info.get("view_count")),
                    viewers=_int(info.get("concurrent_view_count")) if live else None,
                    thumb=info.get("thumbnail") or "")
        if stype in (platforms.TWITCH, platforms.KICK):
            slug = str(info.get("uploader_id") or info.get("channel_id") or "").lower()
            if re.fullmatch(r"[a-z0-9_\-]{2,30}", slug):
                item["channel_id"] = f"{stype}:{slug}"
    except Exception as e:
        log.info("Link details failed (%s): %s", link, e)       # the buttons still work with the bare link
    if not item["title"]:
        item["title"] = link
    return {"results": [item]}
