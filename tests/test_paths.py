"""tests/test_paths.py - desktop packaging foundations (Windows / macOS / Linux).

  1. per-OS data folder rules (pure function, all three OSes)
  2. FLICKCUT_HOME redirects EVERY writable path of every module (what an installed app relies on)
  3. the app serves its UI and API from that folder without writing into the program folder
  4. bot jobs launch through paths.bot_command (source: python bot.py, frozen: <exe> --run-bot)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROBE = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import paths, bot, db, captions, facecam, hype, render, sfx
import app
c = app.app.test_client()
st = c.get("/api/state").status_code
ui = c.get("/").status_code
setup = c.get("/api/setup").get_json()
lp = paths.local_paths()
print(json.dumps({
  "setup_ready": setup["ready"], "setup_items": len(setup["items"]), "hf_xet_off": __import__("os").environ.get("HF_HUB_DISABLE_XET"),
  "data": str(paths.DATA_DIR), "static": str(paths.STATIC_DIR),
  "writable": [str(x) for x in (bot.WORK_DIR, bot.REVIEW_DIR, bot.STATE_DIR, bot.USER_CONFIG_FILE, bot.LOG_FILE,
      bot.BACKGROUNDS_DIR, db.DEFAULT_DB, lp.review_dir, lp.state_dir, captions.MODELS_DIR,
      captions.FONTS_DIR, facecam.MODELS_DIR, hype.MODELS_DIR, render.PROJECT_FONTS, sfx.SFX_DIR, app.DATA, app.LOGS)],
  "state": st, "ui": ui, "cwd": __import__("os").getcwd(),
  "bot_cmd": paths.bot_command(["X"]),
}))
'''


def main() -> None:
    import paths

    # 1. per-OS rules
    assert paths.user_data_dir("win32", {"LOCALAPPDATA": r"C:\U\AppData\Local"}, Path("/h")) == Path(r"C:\U\AppData\Local") / "Flickcut"
    assert paths.user_data_dir("darwin", {}, Path("/Users/u")) == Path("/Users/u/Library/Application Support/Flickcut")
    assert paths.user_data_dir("linux", {}, Path("/home/u")) == Path("/home/u/.local/share/Flickcut")
    assert paths.user_data_dir("linux", {"XDG_DATA_HOME": "/x"}, Path("/home/u")) == Path("/x/Flickcut")
    print("  ok  1. data folder rules for Windows, macOS and Linux")

    # 2 + 3. full redirect in a separate process (module constants are fixed at import time)
    home = Path(tempfile.mkdtemp(prefix="af_home_"))
    before = {p.name for p in ROOT.iterdir()}
    try:
        env = dict(os.environ, FLICKCUT_HOME=str(home), PYTHONIOENCODING="utf-8")
        r = subprocess.run([sys.executable, "-c", PROBE, str(ROOT)], env=env, capture_output=True, text=True,
                           timeout=180, cwd=str(ROOT))
        assert r.returncode == 0, r.stderr[-2000:]
        info = json.loads(r.stdout.strip().splitlines()[-1])
        assert Path(info["data"]) == home.resolve(), info["data"]
        bad = [w for w in info["writable"] if not Path(w).resolve().is_relative_to(home.resolve())]
        assert not bad, f"paths outside the data folder: {bad}"
        assert Path(info["static"]) == ROOT / "static"
        assert info["state"] == 200 and info["ui"] == 200, info
        assert Path(info["cwd"]).resolve() == home.resolve()
        after = {p.name for p in ROOT.iterdir()}
        assert after <= before | {"__pycache__"}, f"wrote into the program folder: {after - before}"
        assert (home / "data").is_dir() and (home / "output" / "review").is_dir()
        print("  ok  2. every module writes only inside FLICKCUT_HOME (" + str(len(info["writable"])) + " paths)")
        print("  ok  3. UI and API served from the data folder; program folder untouched")
        expected_items = 8 if sys.platform == "win32" else 6
        assert info["setup_ready"] is False and info["setup_items"] == expected_items and info["hf_xet_off"] == "1", info
        print(f"  ok  3b. fresh data folder -> Getting ready screen needed ({expected_items} downloads), Xet disabled")

        # 4. bot launch command
        cmd = info["bot_cmd"]
        assert cmd[-2:] == [str(ROOT / "bot.py"), "X"] or cmd[-1] == "X", cmd
        r = subprocess.run(paths.bot_command(["--help"]), env=env, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0 and "--review" in r.stdout, r.stderr[-500:]
        r = subprocess.run([sys.executable, str(ROOT / "launcher.py"), "--run-bot", "--help"], env=env,
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0 and "--review" in r.stdout, r.stderr[-500:]
        print("  ok  4. bot starts via paths.bot_command and via launcher --run-bot")

        # 5. local_paths, atomic read_json/write_json, and find_tool
        lp = paths.local_paths(home)
        lp.ensure_dirs()
        assert lp.review_dir == home.resolve() / "output" / "review" and lp.state_dir.is_dir()
        jf = home / "data" / "atomic_test.json"
        paths.write_json(jf, {"hello": "world", "n": 42})
        assert paths.read_json(jf, {}) == {"hello": "world", "n": 42}
        assert paths.read_json(home / "missing.json", {"d": 1}) == {"d": 1}
        assert paths.find_tool("ffmpeg") is not None
        print("  ok  5. local_paths, read_json/write_json, and find_tool")
        print("ALL PATHS TESTS OK")
    finally:
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
