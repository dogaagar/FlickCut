"""Full Screen Game layout (2026-12-05): the game fills the whole 9:16 Short, a still full-height slice at the
gameplay position; available in the Studio for every clip and as a setting for clips without a camera."""
import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

_isolate.temp_home(prefix="fc_fill_")
import app  # noqa: E402
import bot  # noqa: E402
import render  # noqa: E402
from layout_types import Box, LayoutPlan  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


face = Box(x=1500, y=60, w=200, h=200)
plan = LayoutPlan(mode="split", src_w=1920, src_h=1080, cam=Box(x=1400, y=0, w=520, h=320), face=face)
fill = app._apply_layout_override(plan, "fill")
geo = render.layout_geometry(fill)
check("fills the whole canvas", geo.content_rect == (0, 0, 1080, 1920))
check("no face or camera to follow", fill.face is None and fill.cam is None and fill.track is None)
c = render.preview_crops(fill)["content"]
check("full-height 9:16 slice in the middle", c[3] == 1080 and abs(c[0] + c[2] / 2 - 960) <= 2)
moved = app._apply_game_focus(fill, 0.1)
c2 = render.preview_crops(moved)["content"]
check("slice moves with the gameplay position", c2[0] == 0)
check("setting is a user setting, off by default", bot.USER_SETTINGS.get("GAMEPLAY_FULLSCREEN") is bool
      and bot.GAMEPLAY_FULLSCREEN is False)
check("original plan untouched", plan.face is face and plan.mode == "split")

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
