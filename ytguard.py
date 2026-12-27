"""YouTube politeness guard (2026-12-05).

YouTube answers "Sign in to confirm you're not a bot" to an internet connection that asked it too much in a short
time, and every further request while that is on makes the pause last longer. So:

1. pace(): every request Flickcut makes to YouTube's pages and chat (not the video/audio files themselves) waits its
   turn: at most RATE per second, shared by the app and all its jobs (they are separate processes, so the turn is
   kept in a small file under a file lock).
2. note_error(): when YouTube asks for that check (or says "too many requests"), the connection is marked as paused
   for a while: 30 min the first time, 2 h if it happens again within a day, then 6 h. While paused, Flickcut does
   not ask YouTube anything without a sign-in, and the app explains why (status()).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

import paths

RATE = 3.0                                   # YouTube page/chat requests per second, all of Flickcut together
COOLDOWNS = (30 * 60, 2 * 3600, 6 * 3600)    # pause after the 1st, 2nd, 3rd+ check within a day
STRIKE_MEMORY = 24 * 3600

_BOT_RE = re.compile(r"confirm you.?re not a bot|confirm you are not a bot|HTTP Error 429|Too Many Requests|"
                     r"status code 429", re.I)
_lock = threading.Lock()


def _dir() -> Path:
    d = paths.DATA_DIR / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_file() -> Path:
    return _dir() / "youtube_guard.json"


class _FileLock:
    """Lock shared between processes (the app and every job)."""

    def __enter__(self):
        _lock.acquire()
        try:
            self.fh = open(_dir() / "youtube_guard.lock", "a+b")
            deadline = time.time() + 10
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        self.fh.seek(0)
                        msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.time() > deadline:     # a crashed holder: go on rather than hang a job
                        break
                    time.sleep(0.02)
        except Exception:
            _lock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                try:
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            self.fh.close()
        finally:
            _lock.release()


def _read() -> dict:
    d = paths.read_json(_state_file(), {})
    return d if isinstance(d, dict) else {}


def _write(st: dict) -> None:
    paths.write_json(_state_file(), st, indent=None)


def pace(stop=None) -> None:
    """Wait for our turn to send one request to YouTube (returns at once when the line is empty)."""
    try:
        with _FileLock():
            st = _read()
            now = time.time()
            nxt = float(st.get("next", 0.0))
            if nxt > now + 60:                     # clock moved back or a broken file
                nxt = now
            wait = max(0.0, nxt - now)
            st["next"] = max(nxt, now) + 1.0 / RATE
            _write(st)
    except Exception:
        return
    if wait <= 0:
        return
    if stop is not None and hasattr(stop, "wait"):
        stop.wait(wait)
    else:
        time.sleep(wait)


def is_bot_check(err) -> bool:
    return bool(_BOT_RE.search(str(err or "")))


def note_error(err) -> bool:
    """Call with any YouTube error. Returns True if it was YouTube's bot check (the pause is then started)."""
    if not is_bot_check(err):
        return False
    try:
        with _FileLock():
            st = _read()
            now = time.time()
            if now < float(st.get("until", 0.0)):
                return True                         # already paused: don't make it longer for the same burst
            strikes = int(st.get("strikes", 0)) if now - float(st.get("last", 0.0)) < STRIKE_MEMORY else 0
            strikes += 1
            st.update(strikes=strikes, last=now, since=now,
                      until=now + COOLDOWNS[min(strikes, len(COOLDOWNS)) - 1])
            _write(st)
    except Exception:
        pass
    return True


def status() -> dict:
    """{paused, until (unix s), left_s, strikes}."""
    st = _read()
    until = float(st.get("until", 0.0))
    left = max(0, int(until - time.time()))
    return {"paused": left > 0, "until": until if left else 0, "left_s": left, "strikes": int(st.get("strikes", 0))}


def clear() -> None:
    """The user chose to try again now (or a test)."""
    try:
        with _FileLock():
            st = _read()
            st["until"] = 0.0
            _write(st)
    except Exception:
        pass


def left_text(left_s: int) -> str:
    m = max(1, int(round(left_s / 60)))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if m else f"{h} h"


WHY = ("YouTube asks for this when a lot of requests come from one internet connection in a short time: many long "
       "videos in a row, a VPN, or other apps and people on the same network.")


def paused_message() -> str:
    s = status()
    when = f" for {left_text(s['left_s'])}" if s["paused"] else ""
    return (f"YouTube asked this internet connection to prove it isn't a bot, so Flickcut stops asking YouTube"
            f"{when}: more requests now would only make the pause longer. {WHY} What you can do: wait, or sign in "
            f"to YouTube in Firefox and choose Firefox in Settings → Video sites. Twitch, Kick and your own files "
            f"still work.")


class YouTubePaused(RuntimeError):
    """Raised instead of asking YouTube while the connection is paused (and no sign-in is set)."""

    def __init__(self):
        super().__init__("YouTube paused this connection. " + paused_message())
