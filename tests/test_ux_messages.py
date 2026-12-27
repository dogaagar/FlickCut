"""
tests/test_ux_messages.py - what the Jobs page says when a job stops (app.last_activity / friendly_error), offline.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home("af_ux_")

import app  # noqa: E402

ok = True


def check(name, cond, got=None):
    global ok
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or got is None else f"   got: {got!r}"))
    ok &= bool(cond)


tmp = Path(tempfile.mkdtemp(prefix="af_ux_logs_"))


def log(*lines) -> Path:
    f = tmp / f"log{len(list(tmp.iterdir()))}.log"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f


INFO = "12:00:01 [INFO] MainThread: Source [twitch]: Some stream | Someone | status=not_live"

f = log(INFO, "Traceback (most recent call last):", '  File "bot.py", line 1, in <module>',
        "yt_dlp.utils.DownloadError: ERROR: [twitch] abc: Private video. Sign in if you've been granted access")
check("private video", app.last_activity(f, "error").startswith("This video is private"), app.last_activity(f, "error"))

f = log(INFO, "ERROR: [twitch] abc: Sign in to confirm your age. This video may be inappropriate for some users.")
msg = app.last_activity(f, "error")
check("age-restricted says so, without pointing to a removed setting", "age-restricted" in msg and "Settings" not in msg, msg)

f = log(INFO, "ERROR: [twitch] abc: Join this channel to get access to members-only content like this video")
check("members-only", "members" in app.last_activity(f, "error"))

f = log(INFO, "ERROR: [kick:live] someone: The channel is not currently live")
check("channel not live", app.last_activity(f, "finished") == "This channel isn't live right now.")

f = log(INFO, "OSError: [Errno 28] No space left on device")
check("disk full", "disk is full" in app.last_activity(f, "error"))

f = log(INFO, "Traceback (most recent call last):", "  File \"x.py\", line 3", "KeyError: 'weird'")
check("unknown crash -> points to the log", "Press Log" in app.last_activity(f, "error"))

f = log(INFO, "12:00:05 [ERROR] worker: Kick's video server refused the connection. This is usually your network")
check("our own plain error line is kept", app.last_activity(f, "error").startswith("Kick's video server"))

f = log(INFO, "12:00:03 [WARNING] MainThread: HTTP Error 429 while reading - retrying",
        "12:00:09 [INFO] worker: Rendered split Short (1080p60) in 6s")
check("running job shows progress, not an old retried error", app.last_activity(f, "running").startswith("Rendered"))

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
