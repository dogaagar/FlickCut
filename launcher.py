"""
launcher.py - single entry point for packaged Flickcut builds (Windows, macOS, Linux).

  Flickcut                  -> the desktop app (native window + tray, local server)
  Flickcut --no-window      -> background service only (tray)
  Flickcut --run-bot ...    -> one clipping job (the app starts these as child processes;
                               a packaged build has no separate Python interpreter to run bot.py)
  FlickcutStartup           -> same as --no-window: a Store package can't pass arguments to its startup task,
                               so packaging/build.py adds a copy of the exe under this name
"""

from __future__ import annotations

import multiprocessing
import sys


def _utf8_output() -> None:
    """Frozen Windows builds start with the legacy console code page; logs contain non-ASCII text (titles, CJK)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def is_startup_exe(exe: str) -> bool:
    return exe.replace("\\", "/").rsplit("/", 1)[-1].lower() == "flickcutstartup.exe"


def main() -> None:
    multiprocessing.freeze_support()          # required for frozen builds that use multiprocessing
    _utf8_output()
    if len(sys.argv) == 1 and is_startup_exe(sys.executable):
        sys.argv.append("--no-window")
    if "--check-ytdlp" in sys.argv:              # smoke test (no path) or updater self-test (with staged path)
        idx = sys.argv.index("--check-ytdlp")
        target = sys.argv[idx + 1] if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-") else ""
        if target:
            sys.path.insert(0, target)
        import yt_dlp
        import yt_dlp_ejs  # noqa: F401
        if target:
            from pathlib import Path

            assert Path(yt_dlp.__file__).resolve().is_relative_to(Path(target).resolve()), yt_dlp.__file__
        print(yt_dlp.version.__version__)
        return
    if "--check-gpu" in sys.argv:                # gpu.py: prove subtitles really run on the graphics card
        import json

        import gpu

        try:
            res = gpu.check()
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        print(json.dumps(res))
        sys.stdout.flush()
        import os

        os._exit(0 if res.get("ok") else 1)
    if "--run-bot" in sys.argv:
        sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--run-bot"]
        import os

        import paths

        os.environ["PATH"] = paths.tool_env()["PATH"]     # bundled ffmpeg / ffprobe / deno, however we were started
        import bot

        try:
            bot.main()
        except SystemExit:
            raise
        except BaseException:                              # report to the app's job log, never as a crash pop-up
            import traceback

            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
        return
    import app

    app.main()


if __name__ == "__main__":
    main()
