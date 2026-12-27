"""Chat replay of a long stream is read in parts at the same time, reports progress and never holds the job up
for longer than its time budget (2026-12-05: a 6-hour stream sat at 20% for many minutes while chat downloaded)."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _isolate  # noqa: E402

_isolate.temp_home(prefix="fc_chat_")
import bot  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


# 1) parts cover the whole stream, results come back sorted, progress reaches 1
calls = []


def fake_window(video_id, start, end, stop, seen, key, goal=0.0):
    calls.append((start, end))
    out = []
    stop_at = end if end is not None else goal
    for t in range(start, int(stop_at), 300):
        out.append({"t": float(t), "text": "x"})
        seen[key] = t
    return out


real = bot._read_chat_window
bot._read_chat_window = fake_window
prog = []
msgs = bot.read_replay_chat("vid", threading.Event(), 6 * 3600, progress=prog.append)
check(f"6 h stream is read in {bot.CHAT_WORKERS} parts", len(calls) == bot.CHAT_WORKERS)
check("parts start at 0 and the last one runs to the end", calls[0][0] == 0 and calls[-1][1] is None)
check("messages come back in time order", all(msgs[i]["t"] <= msgs[i + 1]["t"] for i in range(len(msgs) - 1)))
check("messages cover the whole stream", msgs and msgs[-1]["t"] > 5.5 * 3600)
check("progress ends at 1.0", prog and prog[-1] == 1.0)

# 2) a part that never finishes is given up on after the budget
calls.clear()


def slow_window(video_id, start, end, stop, seen, key, goal=0.0):
    while not stop.is_set():
        time.sleep(0.05)
    return [{"t": float(start), "text": "partial"}]


bot._read_chat_window = slow_window
t0 = time.time()
msgs = bot.read_replay_chat("vid", threading.Event(), 3600, budget_s=2)
took = time.time() - t0
check(f"slow chat gives up after the budget ({took:.1f} s)", 1.5 < took < 6)
check("what was read so far is kept", len(msgs) == 2)

# 3) the job's Stop ends it at once
stop = threading.Event()
threading.Timer(0.5, stop.set).start()
t0 = time.time()
bot.read_replay_chat("vid", stop, 3600, budget_s=60)
check("Stop ends the chat read quickly", time.time() - t0 < 4)
bot._read_chat_window = real

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
