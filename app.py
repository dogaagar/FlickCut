"""
Flickcut desktop app - local control panel for the Shorts bot.

  * Home:     live / upcoming / recent streams from the channels you follow
  * Alerts:   Windows notifications when a followed channel goes live or a clip is ready
  * Bots:     start/stop the clipping bot per stream (or automatically when a channel goes live)
  * Review:   watch finished clips, edit the title, approve (upload) or reject (delete)
  * Settings: promo text, sensitivity, subtitles, speed

Everything runs on this PC at http://127.0.0.1:8765 - nothing is hosted anywhere.
Start it with the "Flickcut" desktop shortcut (or FlickCut.vbs).
"""

from __future__ import annotations

import collections
import io
import json
import logging
import logging.handlers
import math
import mimetypes
import os

# Guard against Windows registry overrides mapping .js to text/plain under nosniff.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, abort, g, jsonify, request, send_file, send_from_directory

import paths     # noqa: E402  (per-OS data folder + bundled tools)
import platforms  # noqa: E402  (follow Twitch / Kick channels)

BASE = paths.DATA_DIR                       # everything Flickcut writes (clips, state, settings, logs, db)
os.chdir(BASE)
sys.path.insert(0, str(paths.SOURCE_DIR))

import bot       # noqa: E402  (shares config and the clipping code)
import captions  # noqa: E402  (caption style preset labels)
import discover  # noqa: E402  (Discover search on the Streams page)
import db        # noqa: E402  (SQLite SaaS data layer + credit ledger)
import render    # noqa: E402  (fast Short rendering + Live Edit re-render)
import translate  # noqa: E402  (English captions for other languages)
import sfx       # noqa: E402  (real meme SFX catalog + custom SFX uploads)
import loadctl   # noqa: E402  (low priority + shared heavy-work slots for clipping workers)
import taste     # noqa: E402  (learns which moments the user keeps)

HOST, PORT = os.environ.get("FLICKCUT_HOST", "127.0.0.1"), int(os.environ.get("FLICKCUT_PORT", "8765"))
APP_URL = f"http://{HOST}:{PORT}"
DATA = BASE / "data"
LOGS = BASE / "logs"
STATIC = paths.STATIC_DIR
CHANNELS_FILE = DATA / "channels.json"
ICON_PNG = STATIC / "icon.png"
POLL_SECONDS = 180
MAX_JOBS = 8                               # clipping jobs at a time, all sources together
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

for d in (DATA, LOGS, bot.REVIEW_DIR, bot.WORK_DIR / "uploads", bot.BACKGROUNDS_DIR):
    d.mkdir(parents=True, exist_ok=True)
db.init_db()
sfx.ensure_starter_sfx()

_log_handler = logging.handlers.RotatingFileHandler(
    LOGS / "app.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
logging.basicConfig(handlers=[_log_handler], level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("app")
lock = threading.RLock()


# --------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------

def read_json(path: Path, default):
    return paths.read_json(path, default)


def write_json(path: Path, data) -> None:
    paths.write_json(path, data, indent=2)


def tool_env() -> dict:
    """Bundled ffmpeg + deno first; from source also finds winget installs Windows hasn't added to PATH yet."""
    env = paths.tool_env()
    extra = []
    for name in ("ffmpeg", "deno"):
        if not shutil.which(name, path=env.get("PATH")):
            exe = paths.find_tool(name)
            if exe:
                extra.append(str(Path(exe).parent))
    if extra:
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
    return env


ENV = tool_env()
os.environ["PATH"] = ENV["PATH"]          # so bot.ffmpeg_exe() works inside this process too


def notify(title: str, msg: str, url: str | None = None) -> None:
    with lock:
        EVENTS.insert(0, {"t": time.time(), "title": title, "msg": msg})
        del EVENTS[50:]
    try:
        _os_notify(title, msg, url)
    except Exception as e:
        log.warning("notification failed: %s", e)


def _os_notify(title: str, msg: str, url: str | None = None) -> None:
    """Native desktop notification on Windows (toast), macOS (Notification Center) and Linux (notify-send)."""
    if sys.platform.startswith("win"):
        from winotify import Notification, audio

        n = Notification(app_id=paths.STORE_APP_ID or "Flickcut", title=title, msg=msg,
                         icon=str(ICON_PNG) if ICON_PNG.exists() else "", launch=url or APP_URL)
        n.set_audio(audio.Default, loop=False)
        n.show()
    elif sys.platform == "darwin":
        q = lambda t: str(t).replace("\\", "\\\\").replace('"', '\\"')
        subprocess.run(["osascript", "-e", f'display notification "{q(msg)}" with title "{q(title)}"'],
                       capture_output=True, timeout=10)
    else:
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "--app-name=Flickcut",
                            *(["--icon", str(ICON_PNG)] if ICON_PNG.exists() else []), "--", title, msg],
                           capture_output=True, timeout=10)


EVENTS: list[dict] = []


def ydl(opts=None):
    """YoutubeDL for lookups."""
    return bot.guarded_ydl({"quiet": True, "no_warnings": True, "skip_download": True, **(opts or {})})


def ydl_tk(opts=None):
    """YoutubeDL for Twitch/Kick lookups: over IPv4 (see bot.net_opts)."""
    return ydl({**bot.net_opts("twitch"), **(opts or {})})


def current_user_id() -> str:
    return db.DEFAULT_USER_ID


def current_paths(user_id: str | None = None) -> paths.LocalPaths:
    return paths.local_paths(base_dir=BASE).ensure_dirs()


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Cross-platform process-tree termination (Windows taskkill /T /F; POSIX killpg)."""
    pid = proc.pid
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           capture_output=True, creationflags=NO_WINDOW, timeout=10)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        pgid = os.getpgid(pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


# --------------------------------------------------------------------------------------
# channels + feed polling
# --------------------------------------------------------------------------------------

def load_channels(user_id: str | None = None) -> list[dict]:
    """Followed Twitch / Kick channels. YouTube ones followed in older versions stay in the database, unused."""
    return [c for c in db.list_channels(user_id or db.DEFAULT_USER_ID) if platforms.platform_of(c["id"]) != "youtube"]


def save_channels(chs: list[dict], user_id: str | None = None) -> None:
    uid = user_id or db.DEFAULT_USER_ID
    existing = {c["id"] for c in db.list_channels(uid)}
    wanted = {c["id"] for c in chs}
    for cid in existing - wanted:
        db.delete_channel(cid, user_id=uid)
    for c in chs:
        db.upsert_channel(c, user_id=uid)


def resolve_channel(text: str) -> dict:
    text = text.strip()
    plat = platforms.parse_channel_input(text)
    if plat:
        return platforms.resolve(plat[0], plat[1], ydl_tk)
    raise ValueError("paste a Twitch or Kick channel link, like twitch.tv/name or kick.com/name")


FEED: dict = {"live": [], "recent": [], "updated": 0, "polling": False, "errors": []}
_seen_live: set[str] = set()
_live_started_at: dict[str, float] = {}   # live_key -> last time auto-clip started a job for it
_live_user_stopped: set[str] = set()      # live streams the user stopped by hand: never restart those
_live_capacity_told: set[str] = set()     # "already clipping N live streams" said once per stream
LIVE_RESTART_SECONDS = 600                # a live job that died (network) is restarted at most every 10 min
_low_disk_told_at = 0.0
_first_poll = True
_poll_now = threading.Event()
_seen_vods: dict[str, set[str]] = {}      # Twitch/Kick channel id -> broadcast keys already seen (auto-clip new ones)


def poll_once() -> None:
    global _first_poll
    chs = load_channels()
    live, recent, errors = [], [], []
    FEED["polling"] = True
    for ch in chs:
        try:
            got = platforms.poll(ch, ydl_tk)
            live += got["live"]
            recent += got["recent"]
            _auto_clip_new_broadcasts(ch, got)
        except Exception as e:
            errors.append(f"{ch['name']}: {str(e)[:120]}")
            log.warning("poll %s failed: %s", ch["name"], e)

    by_id = {c["id"]: c for c in chs}
    try:
        max_live = int(bot.load_user_config(current_paths(db.DEFAULT_USER_ID).config_file).get("MAX_LIVE_JOBS")
                       or bot.MAX_LIVE_JOBS)
    except Exception:
        max_live = bot.MAX_LIVE_JOBS
    live_running = JOBS.live_count()
    now_ts = time.time()
    for item in live:
        vid, ch = item["video_id"], by_id.get(item["channel_id"], {})
        seen_key = item.get("live_key") or vid
        first_sight = seen_key not in _seen_live
        if first_sight and ch.get("notify") and not _first_poll:
            notify(f"{item['channel']} is live", item["title"], item["url"])
        if item.get("clip_supported") is False or not ch.get("auto_clip") or JOBS.is_running(vid):
            continue
        if seen_key in _live_user_stopped:
            continue                     # stopped by hand: leave it alone until the next broadcast
        if not first_sight and now_ts - _live_started_at.get(seen_key, 0.0) < LIVE_RESTART_SECONDS:
            continue                     # just (re)started, or not started because of the limit a moment ago
        if live_running >= max_live:
            if seen_key not in _live_capacity_told:
                _live_capacity_told.add(seen_key)
                notify(f"{item['channel']} is live", f"Not auto-clipping it: already clipping {live_running} live "
                       f"streams (you can raise the limit in Settings). It starts as soon as one ends.")
            continue
        try:
            # the channel link: clipped live from a local recording
            JOBS.start(item.get("source") or vid, item["title"], item["channel"], auto=True, live_key=seen_key)
            _live_started_at[seen_key] = now_ts
            live_running += 1
            if first_sight or seen_key in _live_capacity_told:
                notify("Auto-clipping started", f"{item['channel']}: {item['title']}")
            else:
                log.info("auto-clip: live job for %s had stopped - restarted it", item["channel"])
        except ValueError as e:
            _live_started_at[seen_key] = now_ts
            log.warning("Auto-clip skipped for %s: %s", vid, e)
            if first_sight:
                notify("Auto-clip paused", str(e))
    _seen_live.update(i.get("live_key") or i["video_id"] for i in live)
    _check_disk_space()
    _first_poll = False
    FEED.update(live=live, recent=recent, updated=time.time(), polling=False, errors=errors)


_live_jobs_at: dict[str, float] = {}     # Twitch/Kick channel job key -> when a live clipping job last started


def _check_disk_space() -> None:
    """Warn (at most every 6 h) when the drive with Flickcut's data is getting full."""
    global _low_disk_told_at
    free = bot.disk_free_gb(BASE)
    if free < 5.0 and time.time() - _low_disk_told_at > 6 * 3600:
        _low_disk_told_at = time.time()
        notify("Disk space is running low", f"{free:.1f} GB free. Flickcut needs room for recordings and clips; "
               "it pauses live recording below 2 GB.")


def _auto_clip_new_broadcasts(ch: dict, got: dict) -> None:
    """Twitch/Kick: when a NEW broadcast recording appears (the stream just ended), clip it automatically - unless
    it was already clipped live (then the recording would only give the same moments again)."""
    keys = {i["vod_key"] for i in got["recent"] if i.get("vod_key")}
    first_time = ch["id"] not in _seen_vods
    seen = _seen_vods.setdefault(ch["id"], set())
    new = [i for i in got["recent"] if i.get("vod_key") and i["vod_key"] not in seen]
    seen |= keys
    if first_time or got["live"] or not ch.get("auto_clip"):
        return                           # don't clip old broadcasts on first sight, or one still being recorded
    plat = platforms.platform_of(ch["id"])
    live_key = platforms.job_key(platforms.channel_url(plat, ch["id"].split(":", 1)[-1]), plat)
    if time.time() - _live_jobs_at.get(live_key, 0.0) < 24 * 3600:
        return                           # this broadcast was clipped while it was live
    for item in new:
        if JOBS.is_running(item["video_id"]):
            continue
        try:
            JOBS.start(item["source"], item["title"], item["channel"], auto=True)
            notify("Auto-clipping started", f"{item['channel']}: {item['title']}")
        except ValueError as e:
            log.warning("Auto-clip skipped for %s: %s", item["source"], e)


def poller() -> None:
    while True:
        try:
            poll_once()
        except Exception as e:
            log.exception("poller: %s", e)
            FEED["polling"] = False
        _poll_now.wait(POLL_SECONDS)
        _poll_now.clear()


# --------------------------------------------------------------------------------------
# bot jobs
# --------------------------------------------------------------------------------------

def _describe_stream_url(url: str, stype: str) -> tuple[str, str]:
    """Readable channel + title for a pasted Twitch/Kick link (instead of the internal job id)."""
    from urllib.parse import urlparse

    parts = [p for p in urlparse(url).path.split("/") if p]
    site = "Twitch" if stype == "twitch" else "Kick"
    if not parts:
        return site, f"{site} stream"
    if parts[0].lower() in ("videos", "video"):
        return site, f"{site} past broadcast"
    slug = parts[0]
    if len(parts) == 1:
        return slug, f"{slug} live on {site}"
    kind = "clip" if "clip" in [p.lower() for p in parts] else "past broadcast"
    return slug, f"{slug} {kind}"


def _remove_job_leftovers(video_id: str) -> None:
    """A stopped job is killed mid-way: remove its half-downloaded files and live recording right away (otherwise
    they'd sit in work/ until the 12-hour clean-up)."""
    if not video_id or not bot.WORK_DIR.exists():
        return
    time.sleep(0.5)                          # let Windows release the killed processes' file handles
    cands = list(bot.WORK_DIR.glob(f"*_{video_id}_*"))
    if bot.AUDIO_CACHE_DIR.exists():
        cands += [p for p in bot.AUDIO_CACHE_DIR.glob(f"*{video_id}*") if ".part" in p.name]
    for p in cands:
        try:
            if p.is_dir() and p.name.endswith("_rec"):
                shutil.rmtree(p, ignore_errors=True)
            elif p.is_file() and (p.suffix in (".part", ".ytdl", ".tmp") or ".part-Frag" in p.name
                                  or p.name.endswith((".v.mp4", ".a.m4a", "_raw.mp4", "_short.mp4", ".temp.mp4"))):
                p.unlink()
        except OSError:
            pass


class _EndedProc:
    """Stands in for the worker process of a job restored after a restart (it has already ended)."""
    pid = None

    def __init__(self, code: int):
        self.returncode = code

    def poll(self):
        return self.returncode


def _frame_path(user_id: str, vid: str) -> Path:
    """A still frame of an uploaded video, shown on its job card (the upload itself is deleted after clipping)."""
    return paths.local_paths(base_dir=BASE).state_dir / "frames" / f"{re.sub(r'[^\w-]', '_', vid)}.jpg"


def _save_frame(src: Path, out: Path, duration: float) -> None:
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        at = max(0.0, min(duration * 0.2, 30.0)) if duration else 1.0
        subprocess.run([bot.ffmpeg_exe(), "-hide_banner", "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(src),
                        "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", str(out)],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                       creationflags=NO_WINDOW if os.name == "nt" else 0)
    except Exception as e:                      # only a picture on the card: never fail the upload for it
        log.debug("job frame for %s failed: %s", src.name, e)


class Jobs:
    def __init__(self):
        self.jobs: dict[str, dict] = {}

    @staticmethod
    def _k(user_id: str, job_key: str) -> str:
        return f"{user_id}:{job_key}"

    def get(self, vid: str, user_id: str = db.DEFAULT_USER_ID) -> dict | None:
        return self.jobs.get(self._k(user_id, vid))

    def is_running(self, vid: str, user_id: str = db.DEFAULT_USER_ID) -> bool:
        j = self.jobs.get(self._k(user_id, vid))
        return bool(j and j["proc"].poll() is None)

    def live_count(self) -> int:
        """Running jobs that auto-clip started for a live stream."""
        with lock:
            return sum(1 for j in self.jobs.values() if j.get("live_key") and j["proc"].poll() is None)

    def active_count(self, user_id: str | None = None) -> int:
        with lock:
            return sum(
                1 for j in self.jobs.values()
                if j["proc"].poll() is None and (user_id is None or j.get("user_id") == user_id)
            )

    def limit_error(self) -> str:
        """'' if one more job may start, else a message for the user (keeps one PC from drowning in jobs)."""
        return (f"Flickcut runs up to {MAX_JOBS} jobs at a time. Stop a running job first."
                if self.active_count() >= MAX_JOBS else "")

    def start(self, source_input: str, title: str = "", channel: str = "", auto: bool = False,
              user_id: str = db.DEFAULT_USER_ID, clip_start: float | None = None,
              clip_end: float | None = None, *, allow_local: bool = False, live_key: str | None = None,
              scan_from: float | None = None, scan_to: float | None = None) -> dict:
        src = bot.resolve_source(source_input, allow_local=allow_local)
        vid = src["video_id"]
        stype = src["source_type"]
        source_ref = str(src["local_path"]) if src.get("local_path") else (src.get("url") or vid)
        manual = clip_start is not None
        job_key = f"{vid}_c{int(clip_start)}_{int(clip_end or 0)}" if manual else vid
        store_key = self._k(user_id, job_key)
        if stype in ("twitch", "kick") and not (title and channel):
            auto_ch, auto_title = _describe_stream_url(src.get("url") or "", stype)
            channel = channel or auto_ch
            title = title or auto_title
        base_title = title or src.get("title") or vid
        title = (f"{base_title} · clip ({bot.hms(clip_start)}–{bot.hms(clip_end if clip_end is not None else clip_start + 30)})"
                 if manual else base_title)
        if not manual and (scan_from is not None or scan_to is not None) and " · only " not in title:
            title += f" · only {bot.hms(scan_from or 0)}–{bot.hms(scan_to) if scan_to is not None else 'end'}"
        channel = channel or src.get("channel") or stype.title()
        u_paths = paths.local_paths(base_dir=BASE).ensure_dirs()
        with lock:
            if self.is_running(job_key, user_id=user_id):
                return self.jobs[store_key]
            busy = self.limit_error()
            if busy:
                raise ValueError(busy)
            job_id = uuid.uuid4().hex[:12]
            user_cfg = bot.load_user_config(u_paths.config_file)
            job_cfg = bot.JobConfig.from_dict({
                **user_cfg,
                "user_id": user_id,
                "job_id": job_id,
                "scan_from": -1.0 if manual or scan_from is None else float(scan_from),
                "scan_to": -1.0 if manual or scan_to is None else float(scan_to),
            })
            cfg_path = u_paths.logs_dir / f"cfg_{job_id}.json"
            write_json(cfg_path, job_cfg.to_dict())
            db.record_job(job_id, video_id=vid, source_type=stype, source_ref=source_ref,
                          title=title, channel=channel, status="running", auto_started=auto,
                          config={**job_cfg.to_dict(), "_job": {"key": job_key, "manual": manual,
                                                                "clip_start": clip_start, "clip_end": clip_end}},
                          user_id=user_id)
            logf = u_paths.logs_dir / f"bot_{job_key}.log"
            try:
                if logf.exists() and logf.stat().st_size > 5_000_000:
                    tail = logf.read_bytes()[-200_000:]
                    logf.write_bytes(tail)
            except OSError:
                pass
            cmd = paths.bot_command([source_ref, "--review", "--config-json", str(cfg_path),
                                     "--user-id", user_id, "--job-id", job_id])
            if manual:
                cmd += ["--clip-start", f"{float(clip_start):.2f}"]
                if clip_end is not None:
                    cmd += ["--clip-end", f"{float(clip_end):.2f}"]
            perf = loadctl.normalize_mode(user_cfg.get("PERFORMANCE_MODE"))   # Settings -> Speed
            popen_kw: dict = {
                "cwd": BASE, "env": loadctl.worker_env(ENV, perf), "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
            }
            if os.name == "nt":                     # below-normal priority keeps the PC usable while it clips
                popen_kw["creationflags"] = NO_WINDOW | loadctl.worker_creationflags(perf)
            else:
                popen_kw["start_new_session"] = True
            try:
                with open(logf, "a", encoding="utf-8") as fh:
                    fh.write(f"\n===== started {time.ctime()} [{stype}{' manual' if manual else ''}] =====\n")
                    fh.flush()
                    proc = subprocess.Popen(cmd, stdout=fh, **popen_kw)
            except Exception:
                bot.safe_unlink(cfg_path)
                db.update_job_status(job_id, "error")
                raise
            if stype in ("twitch", "kick") and not manual and not _is_vod_url(source_ref):
                _live_jobs_at[vid] = time.time()
            self.jobs[store_key] = {
                "proc": proc, "log": logf, "cfg_path": cfg_path, "title": title, "channel": channel,
                "started": time.time(), "auto": auto, "stopped": False,
                "source_type": stype, "source_ref": source_ref, "manual": manual,
                "clip_start": clip_start, "clip_end": clip_end,
                "job_id": job_id, "user_id": user_id, "video_id": vid, "job_key": job_key,
                "live_key": live_key, "scan_from": scan_from, "scan_to": scan_to,
            }
            log.info("started bot for %s [%s] (user %s, pid %s, job %s)", job_key, stype, user_id, proc.pid, job_id)
            return self.jobs[store_key]

    def stop(self, vid: str, user_id: str = db.DEFAULT_USER_ID) -> None:
        store_key = self._k(user_id, vid)
        with lock:
            j = self.jobs.get(store_key)
            proc = j["proc"] if (j and j["proc"].poll() is None) else None
            job_id = j.get("job_id") if j else None
            src_vid = (j.get("video_id") if j else None) or vid
            if j and proc is not None:
                j["stopped"] = True
                if j.get("live_key"):
                    _live_user_stopped.add(j["live_key"])     # the user said stop: auto-clip won't restart it
        if proc is not None:
            _kill_process_tree(proc)
            with lock:
                other_running = any(
                    k != store_key and j.get("video_id") == src_vid and j["proc"].poll() is None
                    for k, j in self.jobs.items()
                )
            if not other_running:
                _remove_job_leftovers(src_vid)
            if job_id:
                db.update_job_status(job_id, "stopped")

    def remove(self, vid: str, user_id: str = db.DEFAULT_USER_ID) -> None:
        self.stop(vid, user_id=user_id)
        with lock:
            j = self.jobs.pop(self._k(user_id, vid), None)
        if j and j.get("job_id"):
            db.update_job_status(j["job_id"], "removed")      # so it doesn't come back after a restart

    def stop_all(self) -> None:
        with lock:
            pairs = [(j.get("job_key", ""), j.get("user_id", db.DEFAULT_USER_ID)) for j in self.jobs.values()]
        for jk, uid in pairs:
            if jk:
                self.stop(jk, user_id=uid)

    def prune_finished(self, max_age_hours: float = 24.0, max_per_user: int = 50) -> int:
        """Drop old completed/stopped/error job entries from RAM so long-running web servers stay bounded."""
        cutoff = time.time() - max_age_hours * 3600.0
        removed = 0
        with lock:
            by_user: dict[str, list[tuple[str, dict]]] = {}
            for sk, j in list(self.jobs.items()):
                if j["proc"].poll() is None:
                    continue
                if j.get("started", 0.0) < cutoff:
                    self.jobs.pop(sk, None)
                    removed += 1
                else:
                    by_user.setdefault(j.get("user_id", db.DEFAULT_USER_ID), []).append((sk, j))
            for _uid, entries in by_user.items():
                if len(entries) > max_per_user:
                    entries.sort(key=lambda kv: kv[1].get("started", 0.0), reverse=True)
                    for sk, _ in entries[max_per_user:]:
                        self.jobs.pop(sk, None)
                        removed += 1
        return removed

    def restore_recent(self, max_age_hours: float = 24.0, limit: int = 30) -> int:
        """After a restart, show the jobs of the last day again (finished, stopped, failed or cut off by the restart)
        so the Jobs page doesn't start empty. They are read-only entries: nothing runs."""
        n = 0
        for r in db.recent_jobs(since=time.time() - max_age_hours * 3600.0, limit=limit):
            try:
                meta = (json.loads(r["config_json"] or "{}") or {}).get("_job") or {}
            except ValueError:
                meta = {}
            key = meta.get("key") or (None if str(r["title"]).startswith("✂️") or " · clip (" in str(r["title"]) else r["video_id"])
            if not key:
                continue
            uid = r["user_id"]
            sk = self._k(uid, key)
            status = str(r["status"])
            with lock:
                if sk in self.jobs:
                    continue
                self.jobs[sk] = {
                    "proc": _EndedProc(0 if status == "finished" else 1),
                    "log": paths.local_paths(base_dir=BASE).logs_dir / f"bot_{key}.log",
                    "cfg_path": None, "title": r["title"], "channel": r["channel"],
                    "started": float(r["created_at"]), "auto": bool(r["auto_started"]),
                    "stopped": status == "stopped", "source_type": r["source_type"], "source_ref": r["source_ref"],
                    "manual": bool(meta.get("manual")), "clip_start": meta.get("clip_start"),
                    "clip_end": meta.get("clip_end"), "job_id": r["id"], "user_id": uid, "video_id": r["video_id"],
                    "job_key": key, "live_key": None, "_reconciled": True,
                    "note": "Cut off when Flickcut closed. Start it again to finish it." if status == "interrupted" else "",
                }
            n += 1
        return n

    def summary(self, user_id: str | None = None) -> list[dict]:
        out = []
        with lock:
            items = sorted(self.jobs.items(), key=lambda kv: -kv[1]["started"])
        for _sk, j in items:
            j_uid = j.get("user_id", db.DEFAULT_USER_ID)
            if user_id is not None and j_uid != user_id:
                continue
            vid = j.get("job_key") or j.get("video_id", "")
            code = j["proc"].poll()
            status = "running" if code is None else "stopped" if j["stopped"] else "finished" if code == 0 else "error"
            if code is not None and j.get("job_id") and not j.get("_reconciled"):
                j["_reconciled"] = True
                db.update_job_status(j["job_id"], status)
                if j.get("cfg_path"):
                    bot.safe_unlink(j["cfg_path"])
            u_state_dir = paths.local_paths(base_dir=BASE).state_dir
            st_json = read_json(u_state_dir / f"{j.get('video_id', vid)}.json", {})
            clips = st_json.get("clips", {})
            counts: dict[str, int] = {}
            for c in clips.values():
                counts[c.get("status", "?")] = counts.get(c.get("status", "?"), 0) + 1
            activity = j.get("note") or ("Stopped by you" if status == "stopped" else last_activity(j["log"], status))
            if (status == "finished" and not counts and not j.get("manual")
                    and activity not in {m for _, m in FRIENDLY_ERRORS}):
                activity = ("No moment was exciting enough to clip. To get more clips, set "
                            "Settings → Clipping → How picky to “More clips”.")
            elif status == "finished" and counts and activity not in {m for _, m in FRIENDLY_ERRORS}:
                made = sum(counts.get(k, 0) for k in ("review", "rendered", "pending_upload", "uploaded"))
                left_out = counts.get("skipped", 0) + counts.get("failed", 0)
                activity = (f"Done: {made} clip{'' if made == 1 else 's'} ready" if made else "Done, but no clip was made")
                if left_out:
                    activity += f", {left_out} moment{'' if left_out == 1 else 's'} left out (see Log)"
            stype = j.get("source_type", "youtube")
            raw_vid = j.get("video_id", vid)
            progress = None
            pg = st_json.get("progress") or {}
            if status == "running" and not st_json.get("live_mode") and pg.get("stage") in _STAGES:
                stage = pg["stage"]
                frac = float(pg.get("frac") or 0.0)
                if stage == "clips":
                    total = sum(counts.values())
                    done = total - counts.get("queued", 0) - counts.get("processing", 0)
                    frac = (done / total) if total else 0.0
                lo, hi = _STAGES[stage]
                progress = {"stage": stage, "pct": round(100 * (lo + (hi - lo) * max(0.0, min(1.0, frac))), 1),
                            "local": stype == "local"}
            out.append({
                "progress": progress,
                "video_id": vid, "source_video_id": raw_vid, "title": j["title"], "channel": j["channel"],
                "live": bool(status == "running" and st_json.get("live_mode")),
                "meter": (st_json.get("live_meter") if status == "running" and st_json.get("live_mode")
                          and time.time() - float((st_json.get("live_meter") or {}).get("t") or 0) < 90 else None),
                "status": status, "started": j["started"], "auto": j["auto"], "manual": bool(j.get("manual")),
                "clip_start": j.get("clip_start"), "clip_end": j.get("clip_end"),
                "counts": counts, "source_type": stype, "source_ref": j.get("source_ref", vid),
                "activity": activity,
                "thumb": f"/api/jobs/{raw_vid}/frame" if _frame_path(j_uid, raw_vid).exists() else "",
            })
        return out


# job stage -> its share of the progress bar (download, listen to the audio, look closer at candidates, make clips)
_STAGES = {"download": (0.0, 0.25), "listen": (0.25, 0.55), "look": (0.55, 0.65), "clips": (0.65, 1.0)}


# What usually goes wrong, in plain words (checked newest line first, only once a job has stopped)
FRIENDLY_ERRORS: list[tuple[str, str]] = [
    (r"Private video|This video is private", "This video is private, so Flickcut can't open it."),
    (r"members-only|Join this channel to get access|available to this channel's members",
     "This video is only for the channel's members."),
    (r"Sign in to confirm your age|age-restricted|inappropriate for some users",
     "This video is age-restricted, so Flickcut can't open it."),
    (r"not available in your country|uploader has not made this video available|geo.?restrict",
     "This video isn't available in your country."),
    (r"Video (?:is )?unavailable|This video has been removed|account associated with this video has been terminated",
     "This video can't be found. It may have been deleted, or the link may be wrong."),
    (r"is not currently live", "This channel isn't live right now."),
    (r"does not exist|Unable to find channel|HTTP Error 404", "Couldn't find that channel or video. Check the link."),
    (r"HTTP Error 429|Too Many Requests", "The site is limiting downloads right now. Try again in a few minutes."),
    (r"(?:\[ERROR\]|^\w*(?:Error|Exception):|^yt_dlp\.utils\.\w+:).*(?:10054|10053|forcibly closed|Connection reset|Connection aborted|RemoteDisconnected)",
     "The connection to the video site kept breaking, even after several tries. This comes from the internet "
     "connection or the site itself, not from your settings. Check that your internet works, then run it again."),
    (r"(?:\[ERROR\]|^\w*(?:Error|Exception):|^yt_dlp\.utils\.\w+:).*(?:getaddrinfo failed|WinError 10013|Name or service not known|No address associated|Temporary failure in name resolution)",
     "Flickcut couldn't reach the video site: your computer seems to be offline, or something (a firewall, "
     "antivirus or your internet provider) is blocking it."),
    (r"(?:\[ERROR\]|^\w*(?:Error|Exception):|^yt_dlp\.utils\.\w+:).*(?:timed out|Read timed out|ConnectTimeout)",
     "The video site took too long to answer, even after several tries. Your internet may be slow right now, "
     "or the site is busy. Run it again in a little while."),
    (r"No space left on device|\[Errno 28\]", "Your disk is full. Free up some space, then run it again."),
    (r"MemoryError|out of memory", "Your computer ran out of memory. Close some programs, then run it again."),
    (r"ffmpeg not found", "Flickcut's video tool is missing. Reinstalling Flickcut fixes this."),
    (r"no Whisper model could be loaded|Could not load/download Whisper model",
     "The subtitle model couldn't be loaded. Reinstalling Flickcut fixes this."),
]


def friendly_error(lines: list[str]) -> str | None:
    for line in reversed(lines):
        for pat, msg in FRIENDLY_ERRORS:
            if re.search(pat, line, re.IGNORECASE):
                return msg
    return None


def last_activity(logf: Path, status: str = "running") -> str:
    try:
        if not logf.exists():
            return ""
        sz = logf.stat().st_size
        with open(logf, "rb") as fh:
            if sz > 16384:
                fh.seek(sz - 16384)
            tail = fh.read().decode("utf-8", errors="replace")
        all_lines = tail.splitlines()
        lines = all_lines[-40:]
    except Exception:
        return ""
    if status in ("error", "finished"):
        friendly = friendly_error(lines[-25:])
        if friendly:
            return friendly
        if status == "error" and any(l.startswith("Traceback") or "[ERROR]" in l for l in lines[-25:]):
            last_err = next((l for l in reversed(lines) if "[ERROR]" in l), "")
            m = re.match(r"\d\d:\d\d:\d\d \[ERROR\] [\w\-]+: (.*)", last_err)
            if m and len(m.group(1)) < 200 and "Traceback" not in m.group(1):
                return m.group(1)
            return "Something went wrong. Press Log to see the details."
    for line in reversed(lines):
        m = re.match(r"\d\d:\d\d:\d\d \[(?:INFO|WARNING|ERROR)\] [\w\-]+: (.*)", line)
        if m and not m.group(1).startswith("Using ffmpeg:"):
            return _hide_scores(m.group(1))[:160]
    return ""


def _hide_scores(msg: str) -> str:
    """The job card never shows moment scores: people judge clips, not numbers (the full log still has them)."""
    m = re.match(r"\W*HYPE \[[^\]]*\] at (\S+) \([^)]*\) -> clip (\S+), (\d+) waiting", msg)
    if m:
        return f"Moment at {m.group(1)}, clip {m.group(2)} ({m.group(3)} waiting)"
    if msg.startswith("No moment reached score"):
        return "No moment was big enough to clip. Settings → How picky makes more clips."
    msg = re.sub(r"\s*\([^)]*\bscore\b[^)]*\)", "", msg)
    return re.sub(r"\bhype moments\b", "moments", msg)


JOBS = Jobs()


# --------------------------------------------------------------------------------------
# review queue
# --------------------------------------------------------------------------------------

RENDERING: set[tuple[str, str]] = set()
import studio_api  # noqa: E402
from studio_api import (  # noqa: E402
    BASE_BUSY,
    BASE_GEN,
    BASE_WAIT_S,
    MAX_SPEEDS,
    _CAPTION_POS,
    _CAPTION_SIZES,
    _TEXT_POSITIONS,
    _TEXT_STYLES,
    _apply_cam_override,
    _apply_game_focus,
    _apply_layout_override,
    _attach_face_paths,
    _cap_layout,
    _cap_offset_px,
    _cap_size_px,
    _cuts_for_trim,
    _face_at,
    _face_track,
    _load_plan_full,
    _num,
    _place_captions,
    _sanitize_cam_override,
    _sanitize_cuts,
    _sanitize_finish,
    _sanitize_game_focus,
    _sanitize_sfx,
    _sanitize_speeds,
    _sanitize_texts,
    _sanitize_zooms,
    _shift_sfx_for_trim,
    _shift_speeds_for_trim,
    _shift_texts_for_trim,
    _shift_zooms_for_trim,
    _speeds_after_cuts,
    _studio_title_options,
    studio_bp,
)


def _clip_key(name: str, user_id: str | None = None) -> tuple[str, str]:
    return (user_id or current_user_id(), name)


def edit_dir_for(name: str, user_id: str | None = None) -> Path:
    if not re.fullmatch(r"[\w\-]+", name):
        abort(400)
    return current_paths(user_id).review_dir / f"{name}_edit"


def _clean_edit_dir(name: str, user_id: str | None = None) -> None:
    ck = _clip_key(name, user_id)
    with lock:
        BASE_GEN[ck] = BASE_GEN.get(ck, 0) + 1
    try:
        shutil.rmtree(current_paths(ck[0]).review_dir / f"{name}_edit", ignore_errors=True)
    except Exception:
        pass


_REVIEW_ITEMS_CACHE: dict[tuple[str, str], tuple[tuple[int, int, int, int, bool], float, dict]] = {}
_REVIEW_CACHE_LOCK = threading.Lock()


def review_items(user_id: str | None = None) -> list[dict]:
    uid = user_id or current_user_id()
    rdir = current_paths(uid).review_dir
    if not rdir.is_dir():
        return []
    now_ts = time.time()
    json_entries: list[tuple[int, str, Path, int]] = []
    mp4_stats: dict[str, tuple[int, int, Path]] = {}
    edit_dirs: set[str] = set()
    try:
        with os.scandir(rdir) as it:
            for entry in it:
                ename = entry.name
                if ename.endswith(".json"):
                    try:
                        st = entry.stat()
                        json_entries.append((st.st_mtime_ns, ename[:-5], Path(entry.path), st.st_size))
                    except OSError:
                        continue
                elif ename.endswith(".mp4"):
                    try:
                        st = entry.stat()
                        mp4_stats[ename[:-4]] = (st.st_mtime_ns, st.st_size, Path(entry.path))
                    except OSError:
                        continue
                elif ename.endswith("_edit") and entry.is_dir():
                    edit_dirs.add(ename[:-5])
    except OSError:
        return []

    json_entries.sort(key=lambda row: row[0], reverse=True)
    items: list[dict] = []
    live_keys: set[tuple[str, str]] = set()
    for j_mtime_ns, name, meta, j_size in json_entries:
        mp4_info = mp4_stats.get(name)
        if mp4_info is None:
            continue
        m_mtime_ns, m_size, mp4 = mp4_info
        has_bundle = (name in edit_dirs) and (rdir / f"{name}_edit" / "raw.mp4").exists()
        ck = (uid, name)
        sig = (j_mtime_ns, j_size, m_mtime_ns, m_size, has_bundle)
        with _REVIEW_CACHE_LOCK:
            cached = _REVIEW_ITEMS_CACHE.get(ck)
        if cached is not None and cached[0] == sig:
            _, exp_ts, item = cached
            if exp_ts > 0 and now_ts >= exp_ts:
                with lock:
                    busy = ck in RENDERING
                if not busy:
                    bot.safe_unlink(mp4, meta)
                    _clean_edit_dir(name, user_id=uid)
                    with _REVIEW_CACHE_LOCK:
                        _REVIEW_ITEMS_CACHE.pop(ck, None)
                    continue
            live_keys.add(ck)
            items.append(dict(item))
            continue

        size_mb = round(m_size / 1e6, 1)
        m = read_json(meta, {})
        exp_ts = float(m.get("expires_at") or 0.0)
        if exp_ts > 0 and now_ts >= exp_ts:
            with lock:
                busy = ck in RENDERING
            if not busy:
                bot.safe_unlink(mp4, meta)
                _clean_edit_dir(name, user_id=uid)
                continue
        why, best = _why_badges(m)
        item = {
            "why": why, "best": best,
            "name": name, "title": m.get("body", {}).get("snippet", {}).get("title", ""),
            "description": m.get("body", {}).get("snippet", {}).get("description", ""),
            "channel": m.get("channel"), "stream_title": m.get("stream_title"), "video_id": m.get("video_id"),
            "source_type": m.get("source_type") or "youtube", "source_url": m.get("source_url") or "",
            "offset": m.get("offset"), "source": m.get("source"), "created": m.get("created"),
            "expires_at": exp_ts if exp_ts > 0 else None,
            "retention_hours": m.get("retention_hours") or 0,
            "edited_at": m.get("edited_at"),
            "has_edit_bundle": has_bundle,
            "layout": m.get("layout"), "kind": m.get("kind"), "language": m.get("language"),
            "label": m.get("label") or "",
            "caption_style": m.get("caption_style") or "classic", "watermark": bool(m.get("watermark")),
            "output_quality": m.get("output_quality") or "1080p60",
            "split_bg_video": m.get("split_bg_video") or "",
            "effects_mode": m.get("effects_mode") or "off", "sfx_names": m.get("sfx_names") or [],
            "zoom_count": m.get("zoom_count") or 0,
            "text_count": m.get("text_count") or 0, "speed_count": m.get("speed_count") or 0,
            "start": m.get("start"), "end": m.get("end"), "score": m.get("score"),
            "caption_coverage": m.get("caption_coverage"), "budget_hit": m.get("budget_hit"),
            "size_mb": size_mb,
        }
        with _REVIEW_CACHE_LOCK:
            _REVIEW_ITEMS_CACHE[ck] = (sig, exp_ts, item)
        live_keys.add(ck)
        items.append(dict(item))

    with _REVIEW_CACHE_LOCK:
        stale = [k for k in _REVIEW_ITEMS_CACHE if k[0] == uid and k not in live_keys]
        for k in stale:
            _REVIEW_ITEMS_CACHE.pop(k, None)
    return items


_WHY_EMOTION = {"happiness": ("😂", "Laughing"), "surprise": ("😲", "Shocked"), "fear": ("😱", "Scared"),
                "anger": ("😡", "Raging"), "disgust": ("🤢", "Grossed out"), "sadness": ("😢", "Sad")}
_WHY_WORD = {"win": "🏆", "kill": "🎯", "death": "💀", "alert": "💸"}


def _why_badges(m: dict) -> tuple[list[dict], float]:
    """Why this clip was picked, as up to 3 short badges for the clip card, and a "best first" sort value
    (the hype score nudged by the signals that matter most: viewers, the streamer's face, on-screen events)."""
    f = m.get("features") or {}
    num = lambda k: float(f.get(k) or 0.0)
    out: list[tuple[float, str, str]] = []           # (priority, icon, text)
    if m.get("source") == "manual":
        out.append((10, "✂️", "You clipped it"))
    if num("audience_peak") > 0:
        out.append((9, "🔁", "Most rewatched"))
    if num("viewers") > 0:
        out.append((8.5, "👀", "Viewers pointed here"))
    if num("ocr") > 0 and f.get("ocr_words"):
        word = str(f["ocr_words"][0])
        what = ""
        try:
            import screentext
            what = screentext.EVENTS.get(word.replace(" ", ""), ("", 0))[0]
        except Exception:
            pass
        out.append((8 + num("ocr"), _WHY_WORD.get(what, "📺"), word.upper()[:18]))
    emo = _WHY_EMOTION.get(str(f.get("face_emotion") or ""))
    if emo and num("face") >= 0.5:
        out.append((7 + num("face"), *emo))
    elif num("laugh") >= 0.3:
        out.append((6 + num("laugh"), "😂", "Laughter"))
    if num("scream") >= 0.3 and not (emo and num("face") >= 0.5):
        out.append((6 + num("scream"), "😱", "Screaming"))
    if num("chat_z") >= 2:
        out.append((5.5 + min(2.0, num("chat_z") / 4), "💬", "Chat exploded"))
    if num("motion") >= 0.65:
        out.append((5 + num("motion"), "💥", "Lots of action"))
    if num("taste") >= 1.15:
        out.append((4.5, "❤️", "Your taste"))
    if f.get("quality") == "strong":
        out.append((4, "🔥", "Big moment"))
    if num("loud_z") >= 2.5 and len(out) < 2:
        out.append((3, "🔊", "Loud"))
    if not out and m.get("kind") and m.get("kind") != "manual":     # a clip the user picked needs no reason
        k = str(m["kind"])
        out.append((1, {"laugh": "😂", "scream": "😱", "action": "💥", "chat": "💬", "manual": "🎞️"}.get(k, "⚡"),
                    {"laugh": "Laughter", "scream": "Screaming", "action": "Action", "chat": "Chat hype",
                     "loud": "Loud", "audio": "Hype", "manual": "Whole video"}.get(k, k.title())))
    out.sort(key=lambda x: -x[0])
    score = float(m.get("score") or 0.0)
    best = score * (1 + 0.5 * max(num("face") - 0.3, 0) + 0.4 * num("ocr") + 0.3 * max(num("motion") - 0.35, 0)) \
        + (1.5 if num("audience_peak") or num("viewers") else 0) + (5 if m.get("source") == "manual" else 0)
    return [{"icon": i, "text": t} for _, i, t in out[:3]], round(best, 3)


def clip_paths(name: str, user_id: str | None = None) -> tuple[Path, Path]:
    if not re.fullmatch(r"[\w\-]+", name):
        abort(400)
    rdir = current_paths(user_id).review_dir
    return rdir / f"{name}.mp4", rdir / f"{name}.json"


def review_watcher() -> None:
    """Notify when bots put new clips into the review folder, and run periodic disk/TTL/job janitor."""
    known = {p.name for p in bot.REVIEW_DIR.glob("*.json")}
    last_janitor = 0.0
    while True:
        time.sleep(5)
        try:
            now_set = {p.name for p in bot.REVIEW_DIR.glob("*.json")}
            new = now_set - known
            if new:
                if len(new) == 1:
                    m = read_json(bot.REVIEW_DIR / next(iter(new)), {})
                    title = (((m.get("body") or {}).get("snippet") or {}).get("title") or "").replace(" #Shorts", "")
                    who = m.get("channel") or "New clip"
                    notify(f"{who}", title or "A new clip is ready", APP_URL + "/#review")
                else:
                    notify("New clips ready", f"{len(new)} new clips are waiting in Clips", APP_URL + "/#review")
            known = now_set
            if time.time() - last_janitor >= 300.0:
                last_janitor = time.time()
                JOBS.summary()
                JOBS.prune_finished()
                review_items()
                bot.cleanup_stale_work(max_age_hours=12.0)
        except Exception:
            pass


# --------------------------------------------------------------------------------------
# web API
# --------------------------------------------------------------------------------------

_MUSIC_EXT = (".mp3", ".wav", ".m4a", ".ogg", ".aac", ".flac")


def music_dir(user_id: str | None = None) -> Path:
    """The user's own background songs for Studio (next to the split-screen background videos)."""
    return current_paths(user_id).backgrounds_dir.parent / "music"


def list_music(user_id: str | None = None) -> list[dict]:
    d = music_dir(user_id)
    if not d.exists():
        return []
    out = []
    for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() in _MUSIC_EXT:
            out.append({"id": p.stem, "label": p.stem.replace("_", " ").strip().title(), "file": p.name,
                        "size_mb": round(p.stat().st_size / 1e6, 1)})
    return out


def music_path(music_id, user_id: str | None = None) -> Path | None:
    mid = re.sub(r"[^a-zA-Z0-9_\-]", "", str(music_id or "").strip())
    d = music_dir(user_id)
    if not mid or not d.exists():
        return None
    for ext in _MUSIC_EXT:
        cand = d / f"{mid}{ext}"
        if cand.is_file():
            return cand
    return None


def list_backgrounds(user_id: str | None = None) -> list[dict]:
    items = []
    seen: set[str] = set()
    u_dir = current_paths(user_id).backgrounds_dir
    dirs = [u_dir]
    if bot.BACKGROUNDS_DIR not in dirs:
        dirs.append(bot.BACKGROUNDS_DIR)
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_file() or p.suffix.lower() not in (".mp4", ".webm", ".mov", ".mkv"):
                continue
            bid = p.stem
            if bid in seen:
                continue
            seen.add(bid)
            items.append({
                "id": bid,
                "label": bid.replace("_", " ").strip().title(),
                "file": p.name,
                "size_mb": round(p.stat().st_size / 1e6, 1),
            })
    return items


app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024  # 512 MB cap to prevent disk/RAM exhaustion


_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[tuple[str, str], collections.deque[float]] = {}


def _rate_limit_key() -> str:
    uid = current_user_id()
    if uid != db.DEFAULT_USER_ID:
        return f"u:{uid}"
    return f"ip:{request.remote_addr or 'local'}"


def _check_rate_limit(bucket: str, limit: int, window_s: float = 60.0):
    """Per-user/IP sliding-window rate limiter. Returns (error_response, 429) or None."""
    now = time.monotonic()
    cutoff = now - window_s
    k = (bucket, _rate_limit_key())
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.get(k)
        if dq is None:
            if len(_RATE_BUCKETS) > 4096:
                _RATE_BUCKETS.clear()
            dq = collections.deque()
            _RATE_BUCKETS[k] = dq
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return jsonify(error="Too many requests — please wait a moment and try again."), 429
        dq.append(now)
    return None


def _json_body() -> dict:
    """The request's JSON object. Anything else (broken JSON, a list, a bare number, NaN/Infinity) counts as empty."""
    if not request.is_json:
        return {}

    def refuse(_constant):
        raise ValueError("NaN/Infinity is not valid JSON")

    try:
        d = json.loads(request.get_data(cache=True), parse_constant=refuse)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return d if isinstance(d, dict) else {}


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def _safe_error(public_msg: str, exc: Exception) -> str:
    return f"{public_msg}: {str(exc)[:180]}"


@app.before_request
def _security_check():
    if request.path == "/api/health":
        return None
    rh, rp = "", None
    if request.host:
        try:
            req_p = urllib.parse.urlparse(f"http://{request.host}")
            rh = (req_p.hostname or "").strip().lower()
            rp = req_p.port
        except ValueError:
            return jsonify(error="Invalid Host header"), 403
    if request.host and rh not in ("127.0.0.1", "localhost", "::1"):
        return jsonify(error="Invalid Host header"), 403
    if request.path.startswith("/api/"):
        sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            return jsonify(error="Cross-site request blocked"), 403
    if request.method in ("POST", "PATCH", "PUT", "DELETE") and request.path.startswith("/api/"):
        origin = (request.headers.get("Origin") or "").strip()
        ref = (request.headers.get("Referer") or "").strip()
        src_hdr = origin or ref
        if src_hdr:
            try:
                p = urllib.parse.urlparse(src_hdr)
                oh = (p.hostname or "").lower()
                op = p.port
            except ValueError:
                return jsonify(error="Cross-origin request blocked"), 403
            local_hosts = ("127.0.0.1", "localhost", "::1")
            same_host_port = bool(oh) and (oh == rh and (op == rp or (op is None and rp in (80, 443))))
            same_local = (oh in local_hosts) and (op == rp or (rp is None and op is None))
            if not (same_host_port or same_local):
                return jsonify(error="Cross-origin request blocked"), 403


_TOOL_STATUS_LOCK = threading.Lock()
_TOOL_STATUS_CACHE: dict | None = None
_TOOL_STATUS_AT = 0.0
_RENDER_SEM = threading.Semaphore(2)       # cap concurrent FFmpeg live-edit renders to avoid CPU/VRAM thrashing
_TRANSCRIBE_SEM = threading.Semaphore(1)   # cap concurrent on-demand Whisper runs to avoid RAM/VRAM OOM
WHISPER_IDLE_FREE_S = 180.0                # the Studio's "Redo subtitles" model (~1.5 GB) is freed after this idle
_whisper_last_use = 0.0
_whisper_free_timer: threading.Timer | None = None


def _free_whisper_later() -> None:
    """Free the in-window Whisper model once it sat unused for WHISPER_IDLE_FREE_S (clipping workers free theirs
    after every clip already; this keeps an idle Flickcut window from holding it until it quits)."""
    global _whisper_last_use, _whisper_free_timer
    _whisper_last_use = time.time()

    def check() -> None:
        if time.time() - _whisper_last_use >= WHISPER_IDLE_FREE_S - 1 and _TRANSCRIBE_SEM.acquire(blocking=False):
            try:
                n = captions.release_models()
                if n:
                    log.info("Freed %d idle subtitle model(s)", n)
            finally:
                _TRANSCRIBE_SEM.release()
    if _whisper_free_timer is not None:
        _whisper_free_timer.cancel()
    _whisper_free_timer = threading.Timer(WHISPER_IDLE_FREE_S, check)
    _whisper_free_timer.daemon = True
    _whisper_free_timer.start()


_TOOL_PROBE_RUNNING = False


def _warm_tool_status_async() -> None:
    """Run slow GPU/NVENC probes in the background so cold /api/state returns in <5ms."""
    global _TOOL_PROBE_RUNNING
    with _TOOL_STATUS_LOCK:
        if _TOOL_PROBE_RUNNING:
            return
        _TOOL_PROBE_RUNNING = True

    def _probe() -> None:
        global _TOOL_PROBE_RUNNING, _TOOL_STATUS_CACHE
        try:
            w_dev, w_ct = captions.detect_whisper_device()
            nv = bool(render._nvenc_available())
            with _TOOL_STATUS_LOCK:
                if _TOOL_STATUS_CACHE is not None:
                    _TOOL_STATUS_CACHE = {**_TOOL_STATUS_CACHE, "nvenc": nv, "whisper_device": f"{w_dev} ({w_ct})"}
        except Exception:
            pass
        finally:
            with _TOOL_STATUS_LOCK:
                _TOOL_PROBE_RUNNING = False

    threading.Thread(target=_probe, name="tool-probe", daemon=True).start()


def _get_tool_status(ttl: float = 60.0, *, wait: bool = False) -> dict:
    """Cache PATH/GPU probes so 4-second /api/state polls stay <4ms without blocking cold startup."""
    global _TOOL_STATUS_CACHE, _TOOL_STATUS_AT
    now = time.time()
    w_cached = getattr(captions, "_DEVICE_CACHE", None)
    nv_cached = getattr(render, "_NVENC_OK", None)

    if wait and (w_cached is None or nv_cached is None):
        w_cached = captions.detect_whisper_device()
        nv_cached = bool(render._nvenc_available())
    elif w_cached is None or nv_cached is None:
        _warm_tool_status_async()

    w_str = f"{w_cached[0]} ({w_cached[1]})" if w_cached is not None else "cpu (int8)"
    nv_bool = bool(nv_cached) if nv_cached is not None else False

    with _TOOL_STATUS_LOCK:
        if _TOOL_STATUS_CACHE is not None and (now - _TOOL_STATUS_AT) < ttl:
            if _TOOL_STATUS_CACHE.get("whisper_device") != w_str or _TOOL_STATUS_CACHE.get("nvenc") != nv_bool:
                _TOOL_STATUS_CACHE = {**_TOOL_STATUS_CACHE, "whisper_device": w_str, "nvenc": nv_bool}
            return _TOOL_STATUS_CACHE
    status = {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "deno": bool(shutil.which("deno")),
        "nvenc": nv_bool,
        "whisper_device": w_str,
    }
    with _TOOL_STATUS_LOCK:
        _TOOL_STATUS_CACHE = status
        _TOOL_STATUS_AT = now
    return status


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        "img-src 'self' https: data: blob:; media-src 'self' blob:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'",
    )
    return resp


@app.get("/api/setup")
def api_setup_status():
    """First-run model downloads (Getting ready screen)."""
    import firstrun

    st = firstrun.status()
    return jsonify(st)


@app.post("/api/setup/start")
def api_setup_start():
    import firstrun

    return jsonify(firstrun.start())


# Terms of Use / Privacy Policy acceptance (desktop). Bump TERMS_VERSION when static/legal/terms.html changes in a way
# users must agree to again; they're asked once per version.
TERMS_VERSION = "2026-12-28"
TERMS_FILE = paths.DATA_DIR / "terms.json"


@app.get("/api/terms")
def api_terms():
    try:
        accepted = json.loads(TERMS_FILE.read_text(encoding="utf-8")).get("version") == TERMS_VERSION
    except Exception:
        accepted = False
    return jsonify(version=TERMS_VERSION, accepted=accepted)


@app.post("/api/terms/accept")
def api_terms_accept():
    d = _json_body()
    if d.get("version") != TERMS_VERSION:
        return jsonify(error="These terms have changed. Please read them again."), 409
    write_json(TERMS_FILE, {"version": TERMS_VERSION, "accepted_at": time.time()})
    return jsonify(version=TERMS_VERSION, accepted=True)


# First-run tour (desktop): shown once after sign-in and model setup; Settings -> App can show it again.
TOUR_FILE = paths.DATA_DIR / "tour.json"


@app.get("/api/tour")
def api_tour():
    return jsonify(seen=bool(read_json(TOUR_FILE, {}).get("seen")))


@app.post("/api/tour/seen")
def api_tour_seen():
    write_json(TOUR_FILE, {"seen": True, "seen_at": time.time()})
    return jsonify(seen=True)


@app.get("/api/autostart")
def api_autostart():
    import autostart

    return jsonify(supported=autostart.supported(), enabled=autostart.is_enabled(), store=bool(paths.STORE_FAMILY))


@app.post("/api/autostart")
def api_autostart_set():
    import autostart

    if paths.STORE_FAMILY:                      # Windows owns this switch for Store apps: open its settings page
        os.startfile("ms-settings:startupapps")
        return jsonify(supported=True, enabled=False, store=True)
    d = _json_body()
    try:
        return jsonify(supported=True, enabled=autostart.set_enabled(bool(d.get("enabled"))))
    except OSError as e:
        return jsonify(error=f"Couldn't change the startup setting: {e}"), 500


@app.get("/api/gpu")
def api_gpu():
    import gpu

    return jsonify(gpu.status())


@app.post("/api/gpu/install")
def api_gpu_install():
    import gpu

    try:
        return jsonify(gpu.start())
    except RuntimeError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/gpu/remove")
def api_gpu_remove():
    import gpu

    try:
        return jsonify(gpu.remove())
    except RuntimeError as e:
        return jsonify(error=str(e)), 409


@app.get("/api/updates")
def api_updates():
    import updater

    return jsonify(updater.status())


@app.post("/api/updates/check")
def api_updates_check():
    import updater

    updater.check_app_update()
    return jsonify(updater.status())


@app.post("/api/updates/install")
def api_updates_install():
    import updater

    try:
        res = updater.install_app_update(on_quit=shutdown)
        return jsonify(res), (200 if res.get("ok") else 409)
    except Exception as e:
        log.warning("app update failed: %s", e)
        return jsonify(ok=False, error="The update could not be downloaded. Try again later."), 502


@app.post("/api/app/show")
def api_app_show():
    open_window()
    return jsonify(ok=True)


@app.post("/api/app/titlebar")
def api_app_titlebar():
    """Paint the native window's title bar in the page's current theme (light or dark)."""
    dark = bool((request.get_json(silent=True) or {}).get("dark"))
    return jsonify(ok=_paint_title_bar(dark))


@app.get("/api/health")
def api_health():
    return jsonify(ok=True, mode="local", time=time.time())


@app.get("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.get("/static/<path:p>")
def static_files(p):
    return send_from_directory(STATIC, p)


@app.get("/api/state")
def api_state():
    uid = current_user_id()
    return jsonify({
        "feed": FEED,
        "channels": load_channels(uid),
        "jobs": JOBS.summary(user_id=uid),
        "review": review_items(user_id=uid),
        "events": EVENTS[:15],
        "backgrounds": list_backgrounds(user_id=uid),
        "caption_presets": {k: v.get("label", k) for k, v in captions.STYLE_PRESETS.items()},
        "tools": _get_tool_status(),
        "now": time.time(),
    })


@app.post("/api/channels")
def api_add_channel():
    uid = current_user_id()
    d = _json_body()
    text = str(d.get("query") or "")
    if not text.strip():
        return jsonify(error="Paste a Twitch or Kick channel link"), 400
    try:
        ch = resolve_channel(text)
    except Exception as e:
        return jsonify(error=f"Couldn't find that channel ({str(e)[:120]})"), 400
    with lock:
        if any(c["id"] == ch["id"] for c in db.list_channels(uid)):
            return jsonify(error=f"You already follow {ch['name']}"), 400
        db.upsert_channel(ch, user_id=uid)
    if uid == db.DEFAULT_USER_ID:
        _poll_now.set()
    return jsonify(ch)


@app.patch("/api/channels/<cid>")
def api_update_channel(cid):
    uid = current_user_id()
    d = _json_body()
    db.update_channel(
        cid,
        notify=bool(d["notify"]) if "notify" in d else None,
        auto_clip=bool(d["auto_clip"]) if "auto_clip" in d else None,
        user_id=uid,
    )
    return jsonify(ok=True)


@app.delete("/api/channels/<cid>")
def api_delete_channel(cid):
    uid = current_user_id()
    db.delete_channel(cid, user_id=uid)
    if uid == db.DEFAULT_USER_ID:
        _poll_now.set()
    return jsonify(ok=True)


@app.post("/api/refresh")
def api_refresh():
    if current_user_id() == db.DEFAULT_USER_ID:
        _poll_now.set()
    return jsonify(ok=True)


@app.get("/api/discover")
def api_discover():
    """Discover on Streams: a search on Twitch / Kick (p=twitch,kick,tiktok; none = all), or a pasted
    link -> that one video / stream, or a channel to open."""
    rl = _check_rate_limit("discover", 30, 60.0)
    if rl is not None:
        return rl
    uid = current_user_id()
    q = " ".join((request.args.get("q") or "").split())[:300]
    if not q:
        return jsonify(error="Type what you're looking for"), 400
    plats = [p for p in (request.args.get("p") or "").lower().split(",") if p]
    try:
        if discover.is_link(q):
            out = discover.from_link(q, ydl)
        else:
            out = discover.search(q, plats, ydl)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log.warning("Discover failed: %s", e)
        return jsonify(error=_safe_error("Search isn't working right now. Try again in a moment.", e)), 503
    followed = {c["id"] for c in load_channels(uid)}
    for i in out.get("results") or []:
        i["followed"] = bool(i.get("channel_id")) and i["channel_id"] in followed
    if out.get("channel"):
        out["channel"]["followed"] = out["channel"]["id"] in followed
    out.setdefault("results", [])
    out.setdefault("notes", [])
    return jsonify(out)


def channel_videos(ch: dict, n: int = 12) -> dict:
    """Live and recent broadcasts and viewer clips of one channel, for the channel view on Streams."""
    with ThreadPoolExecutor(2) as ex:
        f_poll = ex.submit(platforms.poll, ch, ydl_tk, n)
        f_clips = ex.submit(platforms.channel_clips, ch, ydl_tk, n)
    got = f_poll.result()
    try:
        clips = f_clips.result()
    except Exception as e:
        log.info("channel clips failed for %s: %s", ch["id"], e)
        clips = []
    return {"live": got["live"], "recent": got["recent"], "clips": clips}


@app.get("/api/channel/videos")
def api_channel_videos():
    """?id=<channel id> (a followed one, or "twitch:<login>" / "kick:<slug>" from a search)."""
    rl = _check_rate_limit("channel_videos", 30, 60.0)
    if rl is not None:
        return rl
    uid = current_user_id()
    cid = (request.args.get("id") or "").strip()[:120]
    chs = {c["id"]: c for c in load_channels(uid)}
    ch = chs.get(cid)
    if ch is None:
        m = re.fullmatch(r"(twitch|kick):([A-Za-z0-9_\-]{2,30})", cid)
        if m:
            slug = m.group(2).lower()
            ch = {"id": f"{m.group(1)}:{slug}", "name": slug, "url": platforms.channel_url(m.group(1), slug),
                  "avatar": ""}
        else:
            return jsonify(error="Unknown channel"), 400
    try:
        got = channel_videos(ch)
    except Exception as e:
        log.warning("Channel videos failed for %s: %s", cid, e)
        return jsonify(error=_safe_error("Couldn't load this channel's videos right now", e)), 503
    plat = platforms.platform_of(ch["id"])
    for i in got["live"] + got["recent"] + got["clips"]:
        i.setdefault("platform", plat)
    return jsonify(followed=ch["id"] in chs, **got)


@app.post("/api/jobs")
def api_start_job():
    uid = current_user_id()
    d = _json_body()
    c_start = d.get("clip_start")
    c_end = d.get("clip_end")
    try:
        cs_f: float | None = None
        ce_f: float | None = None
        if c_start is not None:
            cs_f = float(c_start)
            if not math.isfinite(cs_f) or cs_f < 0:
                raise ValueError("Invalid clip_start value")
        if c_end is not None:
            ce_f = float(c_end)
            if not math.isfinite(ce_f) or ce_f < 0:
                raise ValueError("Invalid clip_end value")
        if cs_f is not None and ce_f is not None:
            if ce_f <= cs_f + 1.5:
                raise ValueError("End time must be at least 2 seconds after Start time")
            if ce_f - cs_f > 180.0:
                raise ValueError("A clip can be up to 3 minutes (180 seconds) long.")
        sf = st = None
        try:
            if str(d.get("scan_from") or "").strip():
                sf = float(bot.parse_timestamp(d.get("scan_from")))
            if str(d.get("scan_to") or "").strip():
                st = float(bot.parse_timestamp(d.get("scan_to")))
        except ValueError:
            raise ValueError("Enter the part as times like 5:34:02 (hours:minutes:seconds)")
        if sf is not None and st is not None and st - sf < 30:
            raise ValueError("The part to look in must be at least 30 seconds long")
        j = JOBS.start(
            str(d.get("video") or ""), str(d.get("title") or ""), str(d.get("channel") or ""),
            user_id=uid,
            clip_start=cs_f,
            clip_end=ce_f,
            allow_local=False,
            scan_from=sf, scan_to=st,
        )
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, video_id=j["video_id"], source_type=j.get("source_type", "youtube"))


@app.post("/api/jobs/clip")
def api_manual_clip():
    """Clip one exact timestamp window [start, end] from any Twitch/Kick/TikTok/X link."""
    uid = current_user_id()
    d = _json_body()
    video = str(d.get("video") or "").strip()
    if not video:
        return jsonify(error="Paste a Twitch, Kick, TikTok or X link first"), 400
    try:
        t0 = bot.parse_timestamp(d.get("start", ""))
    except ValueError:
        return jsonify(error="Enter a valid Start time (e.g. 1:23:10, 12:30, or 90)"), 400
    raw_end = str(d.get("end") or "").strip()
    if raw_end:
        try:
            t1 = bot.parse_timestamp(raw_end)
        except ValueError:
            return jsonify(error="Enter a valid End time (e.g. 1:23:45 or 125)"), 400
    else:
        t1 = t0 + 30.0
    if t1 <= t0 + 1.5:
        return jsonify(error="End time must be at least 2 seconds after Start time"), 400
    if t1 - t0 > 180.0:
        return jsonify(error="A clip can be up to 3 minutes (180 seconds) long."), 400
    try:
        j = JOBS.start(video, str(d.get("title") or ""), str(d.get("channel") or ""),
                       user_id=uid, clip_start=t0, clip_end=t1, allow_local=False)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, job_key=j.get("job_key", j["video_id"]), video_id=j["video_id"],
                   start=round(t0, 2), end=round(t1, 2))


_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".flv", ".ts", ".m4v", ".avi"}


@app.post("/api/jobs/upload")
def api_upload_job():
    rl = _check_rate_limit("job_upload", 10, 60.0)
    if rl is not None:
        return rl
    uid = current_user_id()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose a video file first"), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in _VIDEO_EXTS:
        return jsonify(error=f"Unsupported video format ({ext or 'none'}). Use MP4, MKV, MOV, or WebM."), 400
    busy = JOBS.limit_error()
    if busy:
        return jsonify(error=busy), 409
    up_dir = current_paths(uid).uploads_dir
    up_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w\- ]+", "_", Path(f.filename).stem).strip()[:60] or "video"
    dst = up_dir / f"{uuid.uuid4().hex[:8]}_{stem}{ext}"
    f.save(str(dst))
    try:
        pr = render.probe(dst)
    except Exception:
        pr = {}
    if not pr.get("w") or not pr.get("h"):
        bot.safe_unlink(dst)
        return jsonify(error="That file does not contain a readable video stream. Upload a valid MP4, MKV, MOV, or WebM."), 400
    dur_s = float(pr.get("v_duration") or pr.get("duration") or 0.0)
    try:
        j = JOBS.start(str(dst), title=Path(f.filename).stem, channel="Local Video", user_id=uid, allow_local=True)
    except ValueError as e:
        bot.safe_unlink(dst)
        return jsonify(error=str(e)), 400
    except Exception:
        bot.safe_unlink(dst)
        raise
    threading.Thread(target=_save_frame, args=(dst, _frame_path(uid, j["video_id"]), dur_s), daemon=True).start()
    return jsonify(ok=True, video_id=j["video_id"], source_type="local", title=j["title"])


@app.get("/api/jobs/<vid>/frame")
def api_job_frame(vid):
    f = _frame_path(current_user_id(), vid)
    if not f.exists():
        abort(404)
    return send_file(f, mimetype="image/jpeg", max_age=3600)


@app.post("/api/jobs/<vid>/stop")
def api_stop_job(vid):
    JOBS.stop(vid, user_id=current_user_id())
    return jsonify(ok=True)


def _live_jobs_now(user_id: str = db.DEFAULT_USER_ID) -> list[dict]:
    """Running jobs that are following a live stream right now, newest first."""
    state_dir = current_paths(user_id).state_dir
    with lock:
        jobs = [j for j in JOBS.jobs.values() if j.get("user_id", user_id) == user_id and j["proc"].poll() is None]
    jobs = [j for j in jobs if read_json(state_dir / f"{j.get('video_id')}.json", {}).get("live_mode")]
    return sorted(jobs, key=lambda j: -j.get("started", 0.0))


def request_clip_now(j: dict, seconds: int, user_id: str = db.DEFAULT_USER_ID) -> None:
    state_dir = current_paths(user_id).state_dir
    write_json(state_dir / f"{j.get('video_id')}.clipnow.{uuid.uuid4().hex[:8]}.json",
               {"seconds": int(seconds), "at": time.time()})


def clip_that(seconds: int | None = None) -> None:
    """Shortcut / tray: clip the last N seconds of the live stream being followed (the newest one if several)."""
    if seconds is None:
        cfg = bot.load_user_config(current_paths(db.DEFAULT_USER_ID).config_file)
        seconds = {"30": 30, "60": 60}.get(str(cfg.get("CLIP_SHORTCUT", "60")), 60)
    lives = _live_jobs_now()
    if not lives:
        notify("Nothing to clip", "Flickcut isn't following a live stream right now.")
        return
    j = lives[0]
    request_clip_now(j, seconds)
    who = j.get("channel") or j.get("title") or "the stream"
    notify(f"Clipping {who}", f"The last {seconds} seconds - it'll be in Clips in about 20 s.")


@app.post("/api/clip-that")
def api_clip_that():
    d = _json_body()
    try:
        seconds = max(10, min(120, int(d.get("seconds") or 60)))
    except (TypeError, ValueError):
        seconds = 60
    lives = _live_jobs_now(current_user_id())
    if not lives:
        return jsonify(error="Flickcut isn't following a live stream right now."), 409
    request_clip_now(lives[0], seconds, current_user_id())
    return jsonify(ok=True, seconds=seconds, channel=lives[0].get("channel"))


_HOTKEY = {"registered": False, "error": None}


def start_clip_hotkey() -> None:
    """Ctrl+Alt+C from any app (Windows): clip the live stream. Other systems use the tray menu item."""
    if not sys.platform.startswith("win"):
        _HOTKEY["error"] = "not available on this system"
        return

    def loop():
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, WM_HOTKEY = 0x1, 0x2, 0x4000, 0x0312
        if not user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("C")):
            _HOTKEY["error"] = "Ctrl+Alt+C is already used by another app"
            log.warning("clip shortcut: %s", _HOTKEY["error"])
            return
        _HOTKEY["registered"] = True
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                try:
                    cfg = bot.load_user_config(current_paths(db.DEFAULT_USER_ID).config_file)
                    if str(cfg.get("CLIP_SHORTCUT", "60")) != "off":
                        clip_that()
                except Exception as e:
                    log.warning("clip shortcut failed: %s", e)

    threading.Thread(target=loop, name="clip-hotkey", daemon=True).start()


@app.get("/api/clip-that")
def api_clip_that_status():
    return jsonify(shortcut="Ctrl+Alt+C" if _HOTKEY["registered"] else None, error=_HOTKEY["error"],
                   live=len(_live_jobs_now(current_user_id())))


@app.post("/api/jobs/<vid>/clip-now")
def api_clip_now(vid):
    """'Clip that!' on a live stream: ask the running job to clip the last N seconds."""
    uid = current_user_id()
    j = JOBS.get(vid, user_id=uid)
    if not j or j["proc"].poll() is not None:
        return jsonify(error="This job isn't running."), 409
    state_dir = current_paths(uid).state_dir
    src_vid = j.get("video_id", vid)
    if not read_json(state_dir / f"{src_vid}.json", {}).get("live_mode"):
        return jsonify(error="Instant clips work while the stream is live."), 409
    d = _json_body()
    try:
        seconds = max(10, min(120, int(d.get("seconds") or 60)))
    except (TypeError, ValueError):
        seconds = 60
    request_clip_now(j, seconds, uid)
    return jsonify(ok=True, seconds=seconds)


# clips that are not the user's yet: a fresh look at the video makes these again (or better ones)
_START_OVER_DROP = {"failed", "queued", "processing", "waiting", "skipped", None}


def reset_analysis(state_file: Path) -> tuple[int, int]:
    """"Start over": forget what Flickcut found in a video so the next run listens to it from the beginning.
    Clips the user already has (ready, approved, deleted) stay, and the new run skips those moments, so it brings
    new ones. Returns (dropped, kept)."""
    st = read_json(state_file, {})
    if not isinstance(st, dict):
        st = {}
    clips = st.get("clips") or {}
    keep = {k: v for k, v in clips.items() if (v or {}).get("status") not in _START_OVER_DROP}
    for k in ("vod_analyzed", "analysis_version", "audio_scanned_to", "progress", "catchup_done"):
        st.pop(k, None)
    st["clips"] = keep
    write_json(state_file, st)
    return len(clips) - len(keep), len(keep)


@app.post("/api/jobs/<vid>/start-over")
def api_job_start_over(vid):
    """Stop the job if it runs, forget its analysis and run it again from the beginning."""
    uid = current_user_id()
    j = JOBS.get(vid, user_id=uid)
    if not j:
        return jsonify(error="This job isn't in the list any more. Paste the link again to start it."), 404
    if j.get("manual"):
        return jsonify(error="A time-range clip has nothing to analyse. Use Run again."), 400
    src_vid = j.get("video_id") or vid
    state_file = current_paths(uid).state_dir / f"{src_vid}.json"
    if read_json(state_file, {}).get("live_mode"):
        return jsonify(error="A live stream can't be started over. Stop it and start it again."), 400
    if JOBS.is_running(vid, user_id=uid):
        JOBS.stop(vid, user_id=uid)
    dropped, kept = reset_analysis(state_file)
    log.info("start over %s: forgot the analysis, dropped %d unfinished clips, kept %d", src_vid, dropped, kept)
    try:
        nj = JOBS.start(j.get("source_ref") or src_vid, j.get("title") or "", j.get("channel") or "", user_id=uid,
                        allow_local=j.get("source_type") == "local", scan_from=j.get("scan_from"),
                        scan_to=j.get("scan_to"))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, video_id=nj["video_id"], kept=kept, dropped=dropped)


@app.delete("/api/jobs/<vid>")
def api_remove_job(vid):
    JOBS.remove(vid, user_id=current_user_id())
    return jsonify(ok=True)


@app.get("/api/jobs/<vid>/log")
def api_job_log(vid):
    j = JOBS.get(vid, user_id=current_user_id())
    if not j:
        abort(404)
    logf: Path = j["log"]
    if not logf.exists():
        return jsonify(lines=[])
    try:
        sz = logf.stat().st_size
        with open(logf, "rb") as fh:
            if sz > 65536:
                fh.seek(sz - 65536)
                fh.readline()  # discard partial first line
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return jsonify(lines=[])
    lines = [l for l in tail.splitlines() if not l.startswith(("  ", "WARNING: [youtube]"))][-150:]
    return jsonify(lines=lines)


@app.get("/api/review/<name>/video")
def api_review_video(name):
    mp4, _ = clip_paths(name)
    if not mp4.exists():
        abort(404)
    return send_file(mp4, mimetype="video/mp4", conditional=True)


def _learn(name: str, action: str, meta: dict | None = None, uid: str | None = None) -> None:
    """Teach taste.py what the user did with a clip (keep: download/upload/edit/widen, discard: reject)."""
    try:
        uid = uid or current_user_id()
        if meta is None:
            meta = read_json(clip_paths(name, user_id=uid)[1], {})
        taste.record(current_paths(uid).state_dir, Path(name).name, meta, action)
    except Exception as e:
        log.debug("taste: %s", e)


@app.get("/api/taste")
def api_taste():
    return jsonify(taste.summary(current_paths().state_dir))


@app.post("/api/taste/reset")
def api_taste_reset():
    taste.reset(current_paths().state_dir)
    return jsonify(ok=True)


_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
})


def user_downloads_dir() -> Path:
    """The OS user Downloads folder (supports moved Windows Known Folders and FLICKCUT_DOWNLOADS_DIR test override)."""
    override = os.environ.get("FLICKCUT_DOWNLOADS_DIR", "").strip()
    if override:
        d = Path(override).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        return d
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
            ) as k:
                raw = str(winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")[0] or "").strip()
            if raw:
                d = Path(os.path.expandvars(raw))
                d.mkdir(parents=True, exist_ok=True)
                return d
        except Exception:
            pass
    d = Path.home() / "Downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _unique_download_path(folder: Path, stem: str, ext: str, fallback: str = "Flickcut_Short") -> Path:
    safe = re.sub(r"[^\w\- ]+", "", stem, flags=re.UNICODE).strip()[:60] or fallback
    if safe.upper() in _WIN_RESERVED_NAMES:
        safe = f"_{safe}"
    cand = folder / f"{safe}{ext}"
    if not cand.exists():
        return cand
    for idx in range(2, 10000):
        cand = folder / f"{safe} ({idx}){ext}"
        if not cand.exists():
            return cand
    return folder / f"{safe}_{uuid.uuid4().hex[:6]}{ext}"


@app.get("/api/review/<name>/download")
def api_review_download(name):
    mp4, meta_p = clip_paths(name)
    if not mp4.exists():
        abort(404)
    m = read_json(meta_p, {})
    _learn(name, "download", m)
    title = (m.get("body", {}).get("snippet", {}).get("title") or name).replace("#Shorts", "").strip()
    safe = re.sub(r"[^\w\- ]+", "", title, flags=re.UNICODE).strip()[:60] or name
    return send_file(mp4, mimetype="video/mp4", as_attachment=True, download_name=f"{safe}.mp4")


@app.post("/api/review/<name>/save-download")
def api_review_save_download(name):
    mp4, meta_p = clip_paths(name)
    if not mp4.exists():
        abort(404)
    m = read_json(meta_p, {})
    _learn(name, "download", m)
    d = _json_body()
    raw_title = str(d.get("title") or "").strip() or (m.get("body", {}).get("snippet", {}).get("title") or name)
    title = raw_title.replace("#Shorts", "").strip() or name
    dl_dir = user_downloads_dir()
    dest = _unique_download_path(dl_dir, title, ".mp4", fallback=Path(name).name)
    tmp = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex[:6]}.part")
    try:
        shutil.copy2(mp4, tmp)
        os.replace(tmp, dest)
    except Exception as e:
        bot.safe_unlink(tmp)
        return jsonify(error=_safe_error("Couldn't save to Downloads", e)), 500
    return jsonify(ok=True, filename=dest.name)


@app.post("/api/review/reveal-download")
def api_review_reveal_download():
    d = _json_body()
    fname = str(d.get("filename") or "").strip()
    if not fname or fname != Path(fname).name or Path(fname).suffix.lower() not in (".mp4", ".zip"):
        return jsonify(error="Invalid file name"), 400
    dl_dir = user_downloads_dir().resolve()
    target = (dl_dir / fname).resolve()
    if target.parent != dl_dir or not target.exists():
        return jsonify(error="File not found in Downloads"), 404
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer.exe", f"/select,{target}"], creationflags=NO_WINDOW)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(dl_dir)])
    except Exception as e:
        return jsonify(error=_safe_error("Couldn't open Downloads folder", e)), 500
    return jsonify(ok=True)


def _is_vod_url(url: str) -> bool:
    u = (url or "").lower()
    return "/videos/" in u or "/video/" in u or "/clip/" in u or platforms.is_clip_url(url)


@app.post("/api/review/<name>/widen")
def api_review_widen(name):
    """Re-cut a clip a little earlier/later: from the running live job's recording if it still has it, otherwise
    from the original video (a Twitch/Kick past broadcast, TikTok or X)."""
    uid = current_user_id()
    rdir = current_paths(uid).review_dir
    meta_path = rdir / f"{Path(name).name}.json"
    if not meta_path.exists():
        abort(404)
    m = read_json(meta_path, {})
    _learn(name, "widen", m, uid)
    d = _json_body()
    try:
        before = max(0.0, min(30.0, float(d.get("before", 8))))
        after = max(0.0, min(30.0, float(d.get("after", 8))))
    except (TypeError, ValueError):
        before = after = 8.0
    try:
        start, end = float(m["start"]), float(m["end"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="This clip has no time range to widen."), 409
    new_start, new_end = max(0.0, start - before), end + after
    if new_end - new_start > 180:
        return jsonify(error="Clips can be at most 3 minutes long."), 409
    vid = m.get("video_id") or ""
    live = [j for j in _live_jobs_now(uid) if j.get("video_id") == vid]
    if live and m.get("source_type") in ("twitch", "kick") and time.time() - float(m.get("created") or 0) > 25 * 60:
        return jsonify(error="The live recording only keeps the last 30 minutes, and this clip is older."), 409
    if live:
        write_json(current_paths(uid).state_dir / f"{vid}.clipnow.{uuid.uuid4().hex[:8]}.json",
                   {"start": new_start, "end": new_end, "at": time.time()})
        return jsonify(ok=True, how="live", start=new_start, end=new_end)
    src = m.get("source_url") or ""
    stype = m.get("source_type") or ""
    if not src or (stype in ("twitch", "kick") and not _is_vod_url(src)) or stype == "local":
        return jsonify(error="The stream recording for this clip is gone, so it can't be widened."), 409
    try:
        JOBS.start(src, m.get("stream_title") or "", m.get("channel") or "", user_id=uid,
                   clip_start=new_start, clip_end=new_end)
    except ValueError as e:
        return jsonify(error=str(e)), 409
    return jsonify(ok=True, how="source", start=new_start, end=new_end)


@app.post("/api/review/<name>/reject")
def api_reject(name):
    uid = current_user_id()
    mp4, meta = clip_paths(name, user_id=uid)
    ck = _clip_key(name, uid)
    with lock:
        if ck in RENDERING:
            return jsonify(error="Clip is currently re-rendering"), 409
    m = read_json(meta, {})
    _learn(name, "reject", m, uid)
    if m.get("video_id"):
        bot.State(m["video_id"], state_dir=current_paths(uid).state_dir).mark_clip(
            float(m.get("offset", 0)), status="rejected", file=None)
    bot.safe_unlink(mp4, meta)
    _clean_edit_dir(name, user_id=uid)
    return jsonify(ok=True)


def diagnostics_text() -> str:
    """Support info the user can paste into an email: versions, system, speed-up, recent problems.
    The user's home folder is replaced by "~" so names in paths aren't shared."""
    import platform as _pf

    import updater

    home = str(Path.home())
    lines = [f"Flickcut {updater.APP_VERSION}", f"System: {_pf.system()} {_pf.release()} ({_pf.machine()})",
             f"Installed app: {'yes' if paths.FROZEN else 'no (running from source)'}"]
    try:
        import yt_dlp
        lines.append(f"Video downloader: {yt_dlp.version.__version__}")
    except Exception:
        pass
    tools = _get_tool_status(wait=True)
    lines.append(f"Video encoder: {'graphics card (NVENC)' if tools.get('nvenc') else 'processor (x264)'}; "
                 f"subtitles: {tools.get('whisper_device')}; ffmpeg found: {tools.get('ffmpeg')}")
    try:
        lines.append(f"Free disk space: {bot.disk_free_gb(BASE):.1f} GB")
    except Exception:
        pass
    with lock:
        jobs = list(JOBS.jobs.values())
    lines.append(f"Jobs this session: {len(jobs)} ({sum(1 for j in jobs if j['proc'].poll() is None)} running)")
    lines.append("")
    lines.append("Recent problems:")
    problems = []
    logs = [paths.LOGS_DIR / "app.log", paths.DATA_DIR / "logs" / "app.log"]
    logs += sorted((current_paths(db.DEFAULT_USER_ID).logs_dir).glob("bot_*.log"),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    seen = set()
    for lf in logs:
        if lf in seen or not lf.exists():
            continue
        seen.add(lf)
        try:
            tail = lf.read_bytes()[-60000:].decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hits = [l for l in tail if re.search(r"\[(ERROR|WARNING)\]|Traceback|Error:", l)][-12:]
        if hits:
            problems.append(f"-- {lf.name}")
            problems += hits
    lines += problems or ["(none)"]
    return "\n".join(l.replace(home, "~") for l in lines)[:20000]


@app.get("/api/diagnostics")
def api_diagnostics():
    return jsonify(text=diagnostics_text())


@app.post("/api/open-logs")
def api_open_logs():
    folder = current_paths(db.DEFAULT_USER_ID).logs_dir
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(folder.resolve()))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(error=str(e)[:120]), 500


@app.post("/api/review/open-folder")
def api_review_open_folder():
    rdir = current_paths().review_dir
    d = _json_body()
    name = str(d.get("name") or "").strip()
    target = rdir / f"{name}.mp4" if (name and re.fullmatch(r"[\w\-]+", name)) else None
    try:
        if os.name == "nt":
            if target and target.exists():
                subprocess.Popen(["explorer.exe", f"/select,{target.resolve()}"], creationflags=NO_WINDOW)
            else:
                os.startfile(str(rdir.resolve()))
        elif sys.platform == "darwin":
            if target and target.exists():
                subprocess.Popen(["open", "-R", str(target.resolve())])
            else:
                subprocess.Popen(["open", str(rdir.resolve())])
        else:
            subprocess.Popen(["xdg-open", str(rdir.resolve())])
        return jsonify(ok=True, path=str(rdir.resolve()))
    except Exception as e:
        return jsonify(error=str(e)[:120]), 500


def _collect_bulk_zip_files(uid: str, names: list[str]):
    rdir = current_paths(uid).review_dir
    files: list[tuple[Path, str]] = []
    used_arc: set[str] = set()
    total_zip_bytes = 0
    max_zip_bytes = 1024 * 1024 * 1024  # 1 GB total ZIP cap
    for name in names[:50]:
        if not re.fullmatch(r"[\w\-]+", name):
            continue
        mp4, meta_p = rdir / f"{name}.mp4", rdir / f"{name}.json"
        if not mp4.exists():
            continue
        try:
            fsize = mp4.stat().st_size
        except OSError:
            continue
        if total_zip_bytes + fsize > max_zip_bytes:
            return None, (jsonify(error="Selected clips exceed the 1 GB bulk ZIP limit — download in smaller batches."), 400)
        total_zip_bytes += fsize
        m = read_json(meta_p, {})
        _learn(name, "download", m, uid)
        title = (m.get("body", {}).get("snippet", {}).get("title") or name).replace("#Shorts", "").strip()
        safe = re.sub(r"[^\w\- ]+", "", title, flags=re.UNICODE).strip()[:60] or name
        arc = f"{safe}.mp4"
        idx = 2
        while arc.lower() in used_arc:
            arc = f"{safe}_{idx}.mp4"
            idx += 1
        used_arc.add(arc.lower())
        files.append((mp4, arc))
    if not files:
        return None, (jsonify(error="No selected clips found to download"), 404)
    return files, None


@app.post("/api/review/bulk-download")
def api_review_bulk_download():
    uid = current_user_id()
    d = _json_body()
    names = [str(n).strip() for n in _as_list(d.get("names")) if isinstance(n, str)]
    files, err = _collect_bulk_zip_files(uid, names)
    if err is not None:
        return err
    buf = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    # MP4 is already compressed; ZIP_STORED zips gigabytes in milliseconds without wasting CPU
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for mp4, arc in files:
            zf.write(mp4, arcname=arc)
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name="Flickcut_Shorts.zip")


@app.post("/api/review/bulk-save-download")
def api_review_bulk_save_download():
    uid = current_user_id()
    d = _json_body()
    names = [str(n).strip() for n in _as_list(d.get("names")) if isinstance(n, str)]
    files, err = _collect_bulk_zip_files(uid, names)
    if err is not None:
        return err
    dl_dir = user_downloads_dir()
    dest = _unique_download_path(dl_dir, f"Flickcut_Shorts_{len(files)}", ".zip", fallback="Flickcut_Shorts")
    tmp = dest.with_name(f".{dest.stem}.{uuid.uuid4().hex[:6]}.part")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
            for mp4, arc in files:
                zf.write(mp4, arcname=arc)
        os.replace(tmp, dest)
    except Exception as e:
        bot.safe_unlink(tmp)
        return jsonify(error=_safe_error("Couldn't save ZIP to Downloads", e)), 500
    return jsonify(ok=True, filename=dest.name, count=len(files))


@app.post("/api/review/bulk-reject")
def api_review_bulk_reject():
    uid = current_user_id()
    u_paths = current_paths(uid)
    rdir = u_paths.review_dir
    d = _json_body()
    names = [str(n).strip() for n in _as_list(d.get("names")) if isinstance(n, str)]
    removed, skipped = [], []
    for name in names[:100]:
        if not re.fullmatch(r"[\w\-]+", name):
            continue
        mp4, meta = rdir / f"{name}.mp4", rdir / f"{name}.json"
        ck = _clip_key(name, uid)
        with lock:
            if ck in RENDERING:
                skipped.append(name)
                continue
        if not mp4.exists() and not meta.exists():
            continue
        m = read_json(meta, {})
        _learn(name, "reject", m, uid)
        if m.get("video_id"):
            try:
                bot.State(m["video_id"], state_dir=u_paths.state_dir).mark_clip(
                    float(m.get("offset", 0)), status="rejected", file=None)
            except Exception:
                pass
        bot.safe_unlink(mp4, meta)
        _clean_edit_dir(name, user_id=uid)
        removed.append(name)
    return jsonify(ok=True, removed=removed, skipped=skipped)


# ---------- Merge several clips into one (compilations; a ranking layout builds on this) ----------
MERGES: dict[str, dict] = {}                 # merge id -> {"state": running|done|error, "name", "error", "uid"}
MERGE_MAX_CLIPS = 10


def _merge_worker(mid: str, uid: str, names: list[str], transition, whoosh: bool, title: str,
                  ranking: dict | None = None) -> None:
    rdir = current_paths(uid).review_dir
    name = f"merge_{time.strftime('%Y%m%d_%H%M%S')}_{mid[:4]}"
    out = rdir / f"{name}.mp4"
    ov_dir = None
    try:
        with _RENDER_SEM:
            metas = [read_json(rdir / f"{n}.json", {}) for n in names]
            overlays = None
            if ranking:
                ov_dir = Path(tempfile.mkdtemp(prefix="flickcut_rank_"))
                # clips with their own headline box (gameplay layout) get a taller bar that hides it
                boxed = any(str(read_json(rdir / f"{n}_edit" / "edits.json", {}).get("hook_text") or "").strip()
                            for n in names)
                overlays = render.render_ranking_pngs(ov_dir, headline=ranking["headline"], hook=ranking["hook"],
                                                      labels=ranking["labels"], min_band_h=500 if boxed else 0)
            info: dict = {}
            render.merge_clips([rdir / f"{n}.mp4" for n in names], out, transition=transition, whoosh=whoosh,
                               whoosh_path=sfx.sfx_path("fast_whoosh") if whoosh else None, overlays=overlays,
                               out_quality=metas[0].get("output_quality") or None, info=info)
        chans = {m.get("channel") for m in metas if m.get("channel")}
        first = (metas[0].get("body") or {}).get("snippet") or {}
        body = {"snippet": {"title": (title or (ranking or {}).get("headline") or "Best moments")[:100],
                            "description": str(first.get("description") or "")[:5000],
                            "tags": first.get("tags") or []}}
        meta = {"body": body, "kind": "merge", "source": "merge", "source_type": "local",
                "ranking": ranking or None,
                "channel": chans.pop() if len(chans) == 1 else None,
                "stream_title": f"Merged from {len(names)} clips", "merged_from": names,
                "transitions": info.get("transitions") or [], "start": 0.0, "end": info.get("duration"),
                "output_quality": metas[0].get("output_quality") or "1080p60",
                "language": metas[0].get("language"), "layout": "fit",
                "created": time.time(), "expires_at": 0, "retention_hours": 0, "status": "waiting"}
        tmp = (rdir / f"{name}.json.tmp")
        tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, rdir / f"{name}.json")
        with lock:
            MERGES[mid].update(state="done", name=name)
    except Exception as e:
        log.warning("Merge %s failed: %s", mid, e)
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        with lock:
            MERGES[mid].update(state="error", error=str(e)[:300] if isinstance(e, ValueError) else
                               "Merging the clips failed. Try again, or pick fewer clips.")
    finally:
        if ov_dir is not None:
            shutil.rmtree(ov_dir, ignore_errors=True)


@app.post("/api/review/merge")
def api_review_merge():
    uid = current_user_id()
    rdir = current_paths(uid).review_dir
    d = _json_body()
    names: list[str] = []
    for n in _as_list(d.get("names")):
        n = str(n).strip()
        if re.fullmatch(r"[\w\-]+", n) and n not in names and (rdir / f"{n}.mp4").exists():
            names.append(n)
    if len(names) < 2:
        return jsonify(error="Pick at least two clips to merge"), 400
    if len(names) > MERGE_MAX_CLIPS:
        return jsonify(error=f"You can merge up to {MERGE_MAX_CLIPS} clips at once"), 400
    with lock:
        if any(j.get("state") == "running" and j.get("uid") == uid for j in MERGES.values()):
            return jsonify(error="A merge is already running. Wait for it to finish."), 409
        mid = uuid.uuid4().hex[:12]
        MERGES[mid] = {"state": "running", "uid": uid, "count": len(names), "started": time.time()}
    tr = d.get("transitions") if isinstance(d.get("transitions"), list) else str(d.get("transition") or "cut")
    title = str(d.get("title") or "").strip()
    ranking = None
    rk = d.get("ranking")
    if isinstance(rk, dict):
        labels = [str(x or "").strip()[:40] for x in _as_list(rk.get("labels"))]
        labels = (labels + [""] * len(names))[:len(names)]
        ranking = {"headline": str(rk.get("headline") or "").strip()[:80] or f"TOP {len(names)} MOMENTS",
                   "hook": str(rk.get("hook") or "").strip()[:80], "labels": labels}
    threading.Thread(target=_merge_worker, args=(mid, uid, names, tr, bool(d.get("whoosh", True)), title, ranking),
                     daemon=True, name=f"merge-{mid}").start()
    return jsonify(ok=True, id=mid)


@app.get("/api/review/merge/<mid>")
def api_review_merge_status(mid):
    with lock:
        j = MERGES.get(mid)
        if not j or j.get("uid") != current_user_id():
            return jsonify(error="Unknown merge"), 404
        return jsonify({k: v for k, v in j.items() if k != "uid"})


# --------------------------------------------------------------------------------------
# Live Edit Studio + SFX Library API
# --------------------------------------------------------------------------------------

studio_api.bind_app(sys.modules[__name__])
app.register_blueprint(studio_bp)


@app.get("/api/sfx")
def api_list_sfx():
    return jsonify(items=sfx.list_sfx(custom_dir=current_paths().sfx_custom_dir))


@app.get("/api/sfx/<sfx_id>/audio")
def api_sfx_audio(sfx_id):
    p = sfx.sfx_path(sfx_id, custom_dir=current_paths().sfx_custom_dir)
    if not p or not p.exists():
        abort(404)
    return send_file(p, mimetype="audio/wav", conditional=True)


@app.post("/api/sfx/upload")
def api_sfx_upload():
    rl = _check_rate_limit("sfx_upload", 15, 60.0)
    if rl is not None:
        return rl
    uid = current_user_id()
    c_dir = current_paths(uid).sfx_custom_dir
    files = request.files.getlist("files") or request.files.getlist("file")
    if not files or not files[0].filename:
        return jsonify(error="Choose an audio file (.mp3, .wav, .m4a, .ogg) or .zip SFX pack first"), 400
    imported: list[dict] = []
    max_bytes = 60 * 1024 * 1024
    try:
        for f in files[:40]:
            if not f or not f.filename:
                continue
            data = f.read(max_bytes + 1)
            if len(data) > max_bytes:
                return jsonify(error=f"'{f.filename}' is too large (max 60 MB)"), 400
            imported.extend(sfx.import_sfx_pack(f.filename, data, custom_dir=c_dir))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log.exception("Custom SFX upload failed")
        return jsonify(error=_safe_error("Could not process sound effect", e)), 500
    if not imported:
        return jsonify(error="No valid audio files imported"), 400
    return jsonify(ok=True, item=imported[0], items=imported, count=len(imported))


@app.delete("/api/sfx/<sfx_id>")
def api_sfx_delete(sfx_id):
    if not sfx.delete_custom_sfx(sfx_id, custom_dir=current_paths().sfx_custom_dir):
        return jsonify(error="Custom sound effect not found"), 404
    return jsonify(ok=True)


@app.get("/api/backgrounds")
def api_list_backgrounds():
    return jsonify(items=list_backgrounds(user_id=current_user_id()))


@app.post("/api/backgrounds/upload")
def api_upload_background():
    uid = current_user_id()
    bg_dir = current_paths(uid).backgrounds_dir
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose a background video file (.mp4, .webm, or .mov) first"), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in (".mp4", ".webm", ".mov", ".mkv"):
        return jsonify(error="Use MP4, WebM, or MOV for split-screen background videos"), 400
    bg_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^a-z0-9]+", "_", Path(f.filename).stem.lower()).strip("_")[:40] or "bg_loop"
    dst = bg_dir / f"{stem}{ext}"
    idx = 2
    while dst.exists():
        dst = bg_dir / f"{stem}_{idx}{ext}"
        idx += 1
    f.save(str(dst))
    try:
        pr = render.probe(dst)
    except Exception:
        pr = {}
    if not pr.get("w") or not pr.get("h"):
        bot.safe_unlink(dst)
        return jsonify(error="That file does not contain a readable video stream. Upload a valid MP4, WebM, or MOV."), 400
    return jsonify(ok=True, item={"id": dst.stem, "label": dst.stem.replace("_", " ").title(), "file": dst.name},
                   items=list_backgrounds(user_id=uid))


@app.delete("/api/backgrounds/<bg_id>")
def api_delete_background(bg_id):
    uid = current_user_id()
    bg_dir = current_paths(uid).backgrounds_dir
    bid = re.sub(r"[^a-zA-Z0-9_\-]", "", (bg_id or "").strip())
    p = None
    if bid and bg_dir.exists():
        for ext in (".mp4", ".webm", ".mov", ".mkv"):
            cand = bg_dir / f"{bid}{ext}"
            if cand.exists() and cand.is_file():
                p = cand
                break
    if not p or not p.exists():
        return jsonify(error="Background video not found"), 404
    bot.safe_unlink(p)
    return jsonify(ok=True, items=list_backgrounds(user_id=uid))


def _text_presets_file(uid) -> Path:
    return current_paths(uid).state_dir / "text_presets.json"


def _clean_text_presets(raw) -> list[dict]:
    out = []
    for x in _as_list(raw)[:40]:
        if not isinstance(x, dict):
            continue
        txt = re.sub(r"\s+", " ", str(x.get("text") or "")).strip()[:80]
        if not txt:
            continue
        out.append({"text": txt, "style": x.get("style") if x.get("style") in _TEXT_STYLES else "impact",
                    "pos": x.get("pos") if x.get("pos") in _TEXT_POSITIONS else "top"})
    return out


@app.get("/api/text-presets")
def api_text_presets():
    return jsonify(items=_clean_text_presets(read_json(_text_presets_file(current_user_id()), [])))


@app.post("/api/text-presets")
def api_text_presets_add():
    uid = current_user_id()
    f = _text_presets_file(uid)
    items = _clean_text_presets(read_json(f, []))
    new = _clean_text_presets([_json_body()])
    if not new:
        return jsonify(error="Type the text for your preset first"), 400
    if any(i["text"].lower() == new[0]["text"].lower() for i in items):
        return jsonify(error="You already have that preset"), 409
    if len(items) >= 40:
        return jsonify(error="You can keep up to 40 text presets. Delete one first."), 400
    items.append(new[0])
    f.parent.mkdir(parents=True, exist_ok=True)
    write_json(f, items)
    return jsonify(ok=True, items=items)


@app.delete("/api/text-presets/<int:idx>")
def api_text_presets_del(idx):
    uid = current_user_id()
    f = _text_presets_file(uid)
    items = _clean_text_presets(read_json(f, []))
    if not 0 <= idx < len(items):
        return jsonify(error="Preset not found"), 404
    items.pop(idx)
    write_json(f, items)
    return jsonify(ok=True, items=items)


@app.get("/api/music")
def api_list_music():
    return jsonify(items=list_music(current_user_id()))


@app.post("/api/music/upload")
def api_upload_music():
    uid = current_user_id()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose a song file (MP3, WAV, M4A, OGG) first"), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in _MUSIC_EXT:
        return jsonify(error="Use MP3, WAV, M4A, OGG, AAC or FLAC for music"), 400
    d = music_dir(uid)
    d.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^a-z0-9]+", "_", Path(f.filename).stem.lower()).strip("_")[:40] or "song"
    dst, idx = d / f"{stem}{ext}", 2
    while dst.exists():
        dst, idx = d / f"{stem}_{idx}{ext}", idx + 1
    f.save(str(dst))
    if dst.stat().st_size > 40 * 1024 * 1024:
        bot.safe_unlink(dst)
        return jsonify(error="That song is over 40 MB. Use a shorter or smaller file."), 400
    try:
        pr = render.probe(dst)
    except Exception:
        pr = {}
    if not pr.get("has_audio") or float(pr.get("duration") or 0) < 1.0:
        bot.safe_unlink(dst)
        return jsonify(error="That file has no sound we can read. Try an MP3 or WAV."), 400
    return jsonify(ok=True, item={"id": dst.stem, "label": dst.stem.replace("_", " ").title(), "file": dst.name},
                   items=list_music(uid))


@app.delete("/api/music/<music_id>")
def api_delete_music(music_id):
    uid = current_user_id()
    p = music_path(music_id, uid)
    if not p:
        return jsonify(error="Song not found"), 404
    bot.safe_unlink(p)
    bot.safe_unlink(p.with_name(p.stem + ".beats.json"))
    return jsonify(ok=True, items=list_music(uid))


@app.get("/api/music/<music_id>/beats")
def api_music_beats(music_id):
    """The song's beats (for zooms and cuts on the beat), cached next to the song."""
    p = music_path(music_id, current_user_id())
    if not p:
        return jsonify(error="Song not found"), 404
    cache = p.with_name(p.stem + ".beats.json")
    try:
        st = p.stat()
        key = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return jsonify(error="Song not found"), 404
    old = read_json(cache, {}) if cache.exists() else {}
    if old.get("key") == key and isinstance(old.get("beats"), list):
        return jsonify({k: v for k, v in old.items() if k != "key"})
    import beats
    res = beats.analyze(p)
    try:
        write_json(cache, {**res, "key": key})
    except OSError:
        pass
    return jsonify(res)


@app.get("/api/music/<music_id>/audio")
def api_music_audio(music_id):
    p = music_path(music_id, current_user_id())
    if not p:
        abort(404)
    return send_file(p, conditional=True)


# ---------- Stickers: the user's own images (PNG, JPG, WebP, animated GIF) to put on clips in Studio ----------
_STICKER_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def sticker_dir(user_id: str | None = None) -> Path:
    return current_paths(user_id).backgrounds_dir.parent / "stickers"


def sticker_path(sid: str, user_id: str | None = None) -> Path | None:
    if not re.fullmatch(r"[a-z0-9_]{1,60}", str(sid or "")):
        return None
    d = sticker_dir(user_id)
    for ext in _STICKER_EXT:
        p = d / f"{sid}{ext}"
        if p.is_file():
            return p
    return None


def list_stickers(user_id: str | None = None) -> list[dict]:
    d = sticker_dir(user_id)
    if not d.exists():
        return []
    return [{"id": p.stem, "label": p.stem.replace("_", " ").strip(), "animated": p.suffix.lower() == ".gif"}
            for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
            if p.is_file() and p.suffix.lower() in _STICKER_EXT]


@app.get("/api/stickers")
def api_stickers():
    return jsonify(items=list_stickers(current_user_id()))


@app.post("/api/stickers/upload")
def api_upload_sticker():
    uid = current_user_id()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose an image (PNG, JPG, WebP or GIF) first"), 400
    ext = Path(f.filename).suffix.lower()
    if ext not in _STICKER_EXT:
        return jsonify(error="Use PNG, JPG, WebP or GIF for stickers"), 400
    if len(list_stickers(uid)) >= 200:
        return jsonify(error="You have 200 stickers. Delete some first."), 400
    d = sticker_dir(uid)
    d.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^a-z0-9]+", "_", Path(f.filename).stem.lower()).strip("_")[:40] or "sticker"
    dst, idx = d / f"{stem}{'.jpg' if ext == '.jpeg' else ext}", 2
    while sticker_path(dst.stem, uid):
        dst, idx = d / f"{stem}_{idx}{dst.suffix}", idx + 1
    f.save(str(dst))
    if dst.stat().st_size > 15 * 1024 * 1024:
        bot.safe_unlink(dst)
        return jsonify(error="That image is over 15 MB. Use a smaller one."), 400
    try:
        from PIL import Image
        with Image.open(dst) as im:
            im.verify()
    except Exception:
        bot.safe_unlink(dst)
        return jsonify(error="That file isn't an image we can read."), 400
    return jsonify(ok=True, item={"id": dst.stem}, items=list_stickers(uid))


@app.delete("/api/stickers/<sid>")
def api_delete_sticker(sid):
    uid = current_user_id()
    p = sticker_path(sid, uid)
    if not p:
        return jsonify(error="Sticker not found"), 404
    bot.safe_unlink(p)
    return jsonify(ok=True, items=list_stickers(uid))


@app.get("/api/stickers/<sid>/image")
def api_sticker_image(sid):
    p = sticker_path(sid, current_user_id())
    if not p:
        abort(404)
    return send_file(p, conditional=True)


@app.get("/api/settings")
def api_get_settings():
    return jsonify(bot.load_user_config(current_paths().config_file))


_SETTING_BOUNDS = {
    "MAX_LIVE_JOBS": (1, 8),
    "HYPE_MIN_SCORE": (1.0, 10.0),
    "MAX_CLIPS_PER_HOUR": (1.0, 30.0),
    "COOLDOWN_SECONDS": (20, 3600),
}


@app.post("/api/caption-fixes")
def api_add_caption_fix():
    """Studio's "Remember for future clips": store one wrong => right subtitle correction."""
    u_paths = current_paths()
    d = _json_body()
    wrong = re.sub(r"\s+", " ", str(d.get("wrong") or "").replace("=>", " ")).strip()[:80]
    right = re.sub(r"\s+", " ", str(d.get("right") or "").replace("=>", " ")).strip()[:80]
    if not wrong or not right:
        return jsonify(error="Type both the wrong word and the right one"), 400
    current = read_json(u_paths.config_file, {})
    fixes = dict((captions._fix_key(a), (a, b)) for a, b in captions.parse_word_fixes(current.get("CAPTION_FIXES")))
    fixes[captions._fix_key(wrong)] = (wrong, right)
    text = "\n".join(f"{a} => {b}" for a, b in list(fixes.values())[-200:])
    current["CAPTION_FIXES"] = text
    write_json(u_paths.config_file, current)
    return jsonify(ok=True, CAPTION_FIXES=text, count=len(fixes))


@app.post("/api/settings")
def api_save_settings():
    u_paths = current_paths()
    d = _json_body()
    current = read_json(u_paths.config_file, {})
    for k, typ in bot.USER_SETTINGS.items():
        if k in d:
            if typ in (int, float) and (d[k] == "" or d[k] is None):
                continue
            try:
                v = bot._coerce_setting(d[k], typ)
                if k in _SETTING_BOUNDS:
                    lo, hi = _SETTING_BOUNDS[k]
                    v = typ(max(lo, min(hi, v)))
                if k == "CAPTION_MODEL" and v not in ("large-v3-turbo", "small"):
                    v = "large-v3-turbo"
                if k == "CAPTION_STYLE" and v not in captions.STYLE_PRESETS:
                    v = "classic"
                if k == "CLIP_LENGTH" and v not in bot.CLIP_LENGTH_PRESETS:
                    v = "standard"
                if k == "CLIP_SHORTCUT" and v not in ("30", "60", "off"):
                    v = "60"
                if k == "EFFECTS_MODE" and v not in ("viral", "zoom", "off"):
                    v = "off"
                if k == "PERFORMANCE_MODE":
                    v = loadctl.normalize_mode(v)
                if k == "SPLIT_BG_VIDEO":
                    v = v if (v and bot.resolve_background_path(v, bg_dir=u_paths.backgrounds_dir)) else ""
                if typ is list and not v:
                    current.pop(k, None)
                else:
                    current[k] = v
            except (TypeError, ValueError):
                return jsonify(error=f"Invalid value for {k}"), 400
    write_json(u_paths.config_file, current)
    return jsonify(bot.load_user_config(u_paths.config_file))


@app.post("/api/test-notification")
def api_test_notify():
    notify("Flickcut notifications work", "You'll get alerts like this when streams go live.")
    return jsonify(ok=True)


@app.post("/api/quit")
def api_quit():
    threading.Thread(target=shutdown, daemon=True).start()
    return jsonify(ok=True)


# --------------------------------------------------------------------------------------
# window, tray, startup
# --------------------------------------------------------------------------------------

WINDOW = None          # native pywebview window (when available)
TRAY = None
QUITTING = False


def _browser_window() -> None:
    """Fallback when no native window is available: an app-style browser window."""
    if sys.platform.startswith("win"):
        for e in (Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                  Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe"):
            if e.exists():
                subprocess.Popen([str(e), f"--app={APP_URL}", "--window-size=1400,900", "--start-maximized"], creationflags=NO_WINDOW)
                return
    webbrowser.open(APP_URL)


def open_window() -> None:
    """Bring Flickcut to the front: our native window if we own it, otherwise a browser window."""
    if WINDOW is not None:
        try:
            WINDOW.show()
            WINDOW.restore()
        except Exception:
            pass
        return
    _browser_window()


def _ask_running_instance_to_show() -> bool:
    try:
        req = urllib.request.Request(f"{APP_URL}/api/app/show", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Origin": APP_URL})
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def shutdown() -> None:
    global QUITTING
    QUITTING = True
    time.sleep(0.3)
    JOBS.stop_all()
    try:
        import llm
        llm.stop(force=True)
    except Exception:
        pass
    if TRAY:
        try:
            TRAY.stop()
        except Exception:
            pass
    if WINDOW is not None:
        try:
            WINDOW.destroy()
        except Exception:
            pass
    os._exit(0)


def _make_tray():
    import pystray
    from PIL import Image

    return pystray.Icon("Flickcut", Image.open(ICON_PNG), "Flickcut", menu=pystray.Menu(
        pystray.MenuItem("Open Flickcut", lambda: open_window(), default=True),
        pystray.MenuItem("Clip last 60 seconds", lambda: threading.Thread(target=clip_that, args=(60,), daemon=True).start()),
        pystray.MenuItem("Quit", lambda: threading.Thread(target=shutdown, daemon=True).start()),
    ))


def start_tray_background() -> bool:
    """Tray / menu-bar icon next to a native window. Returns False if the platform has no tray."""
    global TRAY
    try:
        TRAY = _make_tray()
        if sys.platform == "darwin":
            TRAY.run_detached()          # macOS: shares the Cocoa main loop that pywebview runs
        else:
            threading.Thread(target=TRAY.run, name="tray", daemon=True).start()
        return True
    except Exception as e:
        log.warning("tray unavailable: %s", e)
        TRAY = None
        return False


def run_tray() -> None:
    """Headless mode (--no-window or no native window support): the tray icon is the app."""
    global TRAY
    try:
        TRAY = _make_tray()
        TRAY.run()
    except Exception as e:
        log.warning("tray unavailable: %s", e)
        while True:
            time.sleep(3600)


def _set_windows_app_id() -> None:
    """Own taskbar identity on Windows, so a source run (pythonw.exe) isn't grouped under - and shown as - Python. A Microsoft Store
    package already has its own identity."""
    if sys.platform != "win32" or paths.STORE_APP_ID:
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FlickCut.Desktop")
    except Exception:
        pass


def _register_toast_app() -> None:
    """Notifications are sent as app id "Flickcut". Register its name + icon, or Windows lists it (Start search,
    notification settings) as a nameless "App" with a blank icon. Per-user registry only; the installer removes it."""
    if sys.platform != "win32" or paths.STORE_APP_ID or not ICON_PNG.exists():
        return
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\AppUserModelId\Flickcut") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "Flickcut")
            winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, str(ICON_PNG.resolve()))
    except Exception as e:
        log.debug("notification app id not registered (%s)", e)


def _set_window_icon() -> None:
    """Window + taskbar icon from static/icon.ico. The packaged .exe already carries it; a source run would otherwise
    show the Python icon."""
    ico = STATIC / "icon.ico"
    if sys.platform != "win32" or WINDOW is None or not ico.exists():
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        hwnd = int(WINDOW.native.Handle.ToInt64())
        IMAGE_ICON, LR_LOADFROMFILE, WM_SETICON = 1, 0x10, 0x80
        for which, size in ((1, 0), (0, 16)):          # ICON_BIG (default size), ICON_SMALL (16 px)
            h = user32.LoadImageW(None, str(ico), IMAGE_ICON, size, size, LR_LOADFROMFILE | (0x40 if not size else 0))
            if h:
                user32.SendMessageW(hwnd, WM_SETICON, which, h)
    except Exception as e:
        log.debug("window icon not set (%s)", e)


TITLE_BAR = {False: (0xEDEDED, 0x0A0A0A), True: (0x000000, 0xF2F2F2)}   # dark? -> (bar, text) as RGB, matches --l-bg/--d-bg


def _paint_title_bar(dark: bool) -> bool:
    """Windows 11: set the title bar color so it matches the app instead of the system accent color."""
    if sys.platform != "win32" or WINDOW is None:
        return False
    try:
        import ctypes
        hwnd = ctypes.c_void_p(int(WINDOW.native.Handle.ToInt64()))
        dwm = ctypes.windll.dwmapi

        def put(attr: int, value: int) -> None:
            v = ctypes.c_int(value)
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))

        bgr = lambda rgb: ((rgb & 0xFF) << 16) | (rgb & 0xFF00) | ((rgb >> 16) & 0xFF)   # COLORREF is 0x00BBGGRR
        bar, text = TITLE_BAR[dark]
        put(20, 1 if dark else 0)        # DWMWA_USE_IMMERSIVE_DARK_MODE (caption buttons)
        put(35, bgr(bar))                # DWMWA_CAPTION_COLOR
        put(36, bgr(text))               # DWMWA_TEXT_COLOR
        return True
    except Exception as e:
        log.debug("title bar color not set (%s)", e)
        return False


def run_native_window() -> bool:
    """Run the UI in a native window on the main thread (blocks). Returns False if pywebview can't start."""
    global WINDOW, TRAY
    try:
        import webview
    except Exception as e:
        log.info("native window unavailable (%s) - using browser window", e)
        return False
    _set_windows_app_id()
    webview.settings["ALLOW_DOWNLOADS"] = True  # pywebview defaults to False and silently cancels clip/ZIP downloads
    WINDOW = webview.create_window("Flickcut", APP_URL, width=1360, height=880, min_size=(1280, 720), maximized=True,
                                   background_color="#09090B", text_select=True)
    WINDOW.events.shown += _set_window_icon
    tray_ok = start_tray_background()

    def on_closing():
        if tray_ok and not QUITTING:
            WINDOW.hide()                # keep running (live clipping, notifications) - reopen from the tray
            return False
        return True

    WINDOW.events.closing += on_closing
    try:
        # Linux builds bundle Qt's web engine (portable across distros); Windows/macOS use the OS engine
        gui = "qt" if sys.platform.startswith("linux") else None
        webview.start(gui=gui, private_mode=False, storage_path=str(paths.DATA_DIR / "webview"))
    except Exception as e:
        log.warning("native window failed (%s) - using browser window", e)
        WINDOW = None
        if TRAY is not None:
            try:
                TRAY.stop()
            except Exception:
                pass
            TRAY = None
        return False
    shutdown()                           # window really closed (Quit, or no tray to hide into)
    return True


def already_running() -> bool:
    probe_host = {"0.0.0.0": "127.0.0.1", "::": "::1", "[::]": "::1"}.get(HOST, HOST.strip("[]"))
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        af = socket.AF_INET6 if ":" in probe_host else socket.AF_INET
        try:
            with socket.socket(af, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                s.bind((probe_host, PORT))
            return False
        except OSError:
            pass
    try:
        with socket.create_connection((probe_host, PORT), timeout=1.0):
            return True
    except OSError:
        return False


def main() -> None:
    if already_running():          # second launch: bring the running Flickcut to the front
        if not _ask_running_instance_to_show():
            _browser_window()
        return
    from waitress import create_server

    _warm_tool_status_async()
    _register_toast_app()
    reconciled = db.reconcile_orphaned_jobs()
    if reconciled:
        log.info("Reconciled %d orphaned running job(s) from previous session", reconciled)
    JOBS.restore_recent()
    bot.cleanup_stale_work()
    server = create_server(app, host=HOST, port=PORT, threads=16)
    threading.Thread(target=poller, name="poller", daemon=True).start()
    threading.Thread(target=review_watcher, name="review", daemon=True).start()
    threading.Thread(target=server.run, name="web", daemon=True).start()
    try:
        import updater

        updater.start_background(notify=lambda t, m: notify(t, m, APP_URL + "#settings"))
    except Exception as e:
        log.warning("updater unavailable: %s", e)
    try:
        start_clip_hotkey()
    except Exception as e:
        log.warning("clip shortcut unavailable: %s", e)
    if "--no-window" in sys.argv:
        run_tray()                 # background service only
        return
    if not run_native_window():    # blocks until Quit
        _browser_window()
        run_tray()


if __name__ == "__main__":
    main()
