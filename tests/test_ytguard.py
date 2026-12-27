"""YouTube politeness guard (2026-12-05): requests to YouTube wait their turn across all of Flickcut's processes, a
"confirm you're not a bot" answer pauses YouTube requests for a while, and the app says why in plain words."""
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home(prefix="fc_ytg_")
import bot  # noqa: E402
import ytguard  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


BOT_ERR = ("ERROR: [youtube] abc: Sign in to confirm you’re not a bot. This helps protect our community. "
           "Use --cookies-from-browser or --cookies for the authentication.")

# 1) pacing in one process
ytguard.clear()
time.sleep(1.0 / ytguard.RATE + 0.05)
t0 = time.time()
for _ in range(7):
    ytguard.pace()
took = time.time() - t0
check(f"7 requests take about 2 s at {ytguard.RATE}/s ({took:.2f} s)", 1.7 < took < 3.0)

# 2) pacing is shared between processes (the app and each job are separate processes)
time.sleep(0.5)
code = ("import sys; sys.path.insert(0, r'%s'); import ytguard\nfor _ in range(6): ytguard.pace()" % ROOT)
t0 = time.time()
procs = [subprocess.Popen([sys.executable, "-c", code]) for _ in range(2)]
for p in procs:
    p.wait(timeout=60)
took = time.time() - t0
check(f"12 requests from 2 processes wait for each other ({took:.2f} s)", took > 3.2)

# 3) the bot check pauses YouTube, the pause grows when it happens again
check("bot-check text is recognised (curly apostrophe)", ytguard.is_bot_check(BOT_ERR))
check("429 is recognised", ytguard.is_bot_check("HTTP Error 429: Too Many Requests"))
check("other errors are not", not ytguard.is_bot_check("HTTP Error 404: Not Found"))
check("not paused at the start", not ytguard.status()["paused"])
check("note_error says it was the bot check", ytguard.note_error(BOT_ERR))
st = ytguard.status()
check(f"first pause is about 30 min ({st['left_s']} s)", 1700 < st["left_s"] <= 1800)
ytguard.note_error(BOT_ERR)
check("a second error during the pause doesn't make it longer", ytguard.status()["left_s"] <= 1800)
raw = ytguard._read()
raw["until"] = time.time() - 1
ytguard._write(raw)
check("pause ends when its time is up", not ytguard.status()["paused"])
ytguard.note_error(BOT_ERR)
check("second time within a day: about 2 h", 7000 < ytguard.status()["left_s"] <= 7200)
check("plain message says why and what to do",
      all(w in ytguard.paused_message() for w in ("bot", "Firefox", "Twitch", "longer")))

# 4) while paused: no YouTube request, chat replay skipped
try:
    bot.yt_gate()
    raised = False
except ytguard.YouTubePaused:
    raised = True
check("yt_gate refuses while paused", raised)
try:
    with bot.guarded_ydl({"quiet": True}) as y:
        y.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
    raised = False
except ytguard.YouTubePaused:
    raised = True
check("guarded yt-dlp doesn't ask YouTube while paused", raised)
check("chat replay is skipped while paused", bot.read_replay_chat("vid", threading.Event(), 3600) == [])
check("YouTube links are recognised", bot.is_youtube_url("https://youtu.be/x") and bot.is_youtube_url("ytsearch5:a")
      and bot.is_youtube_url("jNQXAC9IVRw") and not bot.is_youtube_url("https://www.twitch.tv/videos/1"))
check("Twitch/Kick go over IPv4, YouTube doesn't", bot.net_opts("twitch") and bot.net_opts("https://kick.com/x")
      and not bot.net_opts("youtube"))

# 5) clip downloads re-use the video details instead of asking YouTube again
calls = []


class FakeYDL:
    def __init__(self, opts):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def process_ie_result(self, info, download=False):
        calls.append(("reuse", info["id"]))

    def download(self, urls):
        calls.append(("ask", urls[0]))


class FakeStream:
    source_type = "youtube"
    url = "https://www.youtube.com/watch?v=abcdefghijk"

    def info(self):
        return {"id": "abcdefghijk", "formats": [{"format_id": "18"}], "live_status": "was_live"}


real = bot.guarded_ydl
bot.guarded_ydl = lambda opts, stop=None: FakeYDL(opts)
bot._download_section(FakeStream(), {})
check("a YouTube clip re-uses the saved details", calls == [("reuse", "abcdefghijk")])
calls.clear()
s2 = FakeStream()
s2.info = lambda: {"id": "x", "formats": [{}], "live_status": "is_live"}
bot._download_section(s2, {})
check("a live YouTube stream asks normally", calls and calls[0][0] == "ask")
bot.guarded_ydl = real

# 6) the app explains errors in plain words
import app  # noqa: E402

fe = app.friendly_error
check("broken connection explains it isn't the settings",
      "not from your settings" in (fe(["ConnectionResetError: [WinError 10054] An existing connection was forcibly "
                                       "closed by the remote host"]) or ""))
check("a retried hiccup on a WARNING line is not shown as the error",
      fe(["07:00:00 [WARNING] analyse: Audio download was interrupted (timed out) - trying again in 15 s"]) is None)
try:
    app.JOBS.start("https://www.youtube.com/watch?v=jNQXAC9IVRw")
    msg = ""
except ValueError as e:
    msg = str(e)
check("the app refuses YouTube links with a plain message (ADR-009)", "YouTube links don't work" in msg)
ytguard.clear()

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
