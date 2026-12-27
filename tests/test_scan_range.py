"""Look only in part of a video (2026-12-05): a job can look for moments only between two times (a clipping
campaign that pays only for one part of a stream). The sound of that part is cut out, every signal is moved to its
clock, and the moments found are moved back to the video's clock."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

HOME = _isolate.temp_home(prefix="fc_range_")
import bot  # noqa: E402
import render  # noqa: E402
from layout_types import Moment  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


cfg = bot.JobConfig.from_dict({"scan_from": 20000, "scan_to": 27542})
check("range kept in the job settings", (cfg.scan_from, cfg.scan_to) == (20000.0, 27542.0))
check("range inside the video", bot.scan_range(cfg, 30000) == (20000.0, 27542.0))
check("end past the video -> to the end", bot.scan_range(bot.JobConfig.from_dict({"scan_from": 100, "scan_to": 99999}), 500) == (100.0, 500.0))
check("no range -> whole video", bot.scan_range(bot.JobConfig.from_dict({}), 500) is None)
check("whole video written as a range -> whole video", bot.scan_range(bot.JobConfig.from_dict({"scan_from": 0, "scan_to": 500}), 500) is None)

chat, hm, clips = bot.shift_signals([{"t": 50, "m": "a"}, {"t": 150, "m": "b"}, {"t": 300, "m": "c"}],
                                    [{"start_time": 90, "end_time": 110, "value": 1}, {"start_time": 400, "end_time": 410, "value": 1}],
                                    [{"offset": 120, "views": 3}, {"offset": 20, "views": 9}], 100, 200)
check("chat inside the part, on its clock", chat == [{"t": 50.0, "m": "b"}])
check("audience peaks cut to the part", hm == [{"start_time": 0.0, "end_time": 10.0, "value": 1}])
check("viewer clips inside the part", clips == [{"offset": 20.0, "views": 3}])

seen = []
m = Moment(peak=10.0, start=5.0, end=30.0, score=1.0)
bot._shifted_verify(lambda pool: seen.append([x.peak for x in pool]), 1000.0)([m])
check("face check sees the video's clock, moment comes back", seen == [[1010.0]] and m.peak == 10.0)

# cut a real sound file
src = HOME / "tone.m4a"
ff = render._find_tool("ffmpeg")
import subprocess  # noqa: E402
subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=60",
                "-c:a", "aac", str(src)], check=True)
part = bot.cut_audio_part(src, 20.0, 45.0, HOME / "part_x")
d = float(render.probe(part)["duration"])
print("part length", d); check("cut sound is the part's length", abs(d - 25.0) < 0.6)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
