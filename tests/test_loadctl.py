"""
tests/test_loadctl.py - the "keep the PC usable" controls (loadctl.py) and the Performance setting. Light: no video.

  - Performance modes: light / balanced / max -> priority, heavy-step slots, threads; bad values -> balanced
  - heavy slots are shared ACROSS processes and a waiting job logs "Waiting for a free slot"
  - a worker started with a mode really runs at that Windows priority
  - Settings -> PERFORMANCE_MODE is saved and cleaned up by /api/settings
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402

HOME = _isolate.temp_home(prefix="fc_load_")
os.environ["FLICKCUT_DB_PATH"] = str(HOME / "data" / "test_load.db")
for k in ("FLICKCUT_PERF_MODE", "FLICKCUT_HEAVY_SLOTS", "FLICKCUT_WORK_THREADS", "FLICKCUT_LOW_PRIORITY"):
    os.environ.pop(k, None)

import loadctl  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def test_modes() -> None:
    check(loadctl.perf_mode() == "balanced", "default mode is balanced")
    check(loadctl.normalize_mode("MAX") == "max" and loadctl.normalize_mode("turbo") == "balanced",
          "mode names are cleaned up (unknown -> balanced)")
    for m in loadctl.MODES:
        s, t = loadctl.heavy_slots(m), loadctl.thread_budget(m)
        check(1 <= s <= 3 and 2 <= t <= 16, f"{m}: {s} heavy step(s) at once, {t} thread(s) each")
    check(loadctl.heavy_slots("light") == 1, "light runs one heavy step at a time")
    check(loadctl.heavy_slots("light") <= loadctl.heavy_slots("balanced") <= loadctl.heavy_slots("max"),
          "more slots as the mode gets faster")
    check(loadctl.thread_budget("light") <= loadctl.thread_budget("balanced"), "light uses the fewest threads")
    c = loadctl.cpu_count()
    check(loadctl.heavy_slots("balanced") * loadctl.thread_budget("balanced") < c or c <= 2,
          "balanced never uses every core")
    if os.name == "nt":
        check(loadctl.worker_creationflags("light") == loadctl.IDLE_PRIORITY_CLASS, "light -> idle priority")
        check(loadctl.worker_creationflags("balanced") == loadctl.BELOW_NORMAL_PRIORITY_CLASS,
              "balanced -> below-normal priority")
        check(loadctl.worker_creationflags("max") == 0, "max -> normal priority")
    env = loadctl.worker_env({"PATH": "x"}, "light")
    check(env["FLICKCUT_PERF_MODE"] == "light" and env["OMP_NUM_THREADS"] == str(loadctl.thread_budget("light")),
          "worker env carries the mode and thread caps")
    check(loadctl.worker_env({"OMP_NUM_THREADS": "3"}, "max")["OMP_NUM_THREADS"] == "3",
          "a user's own OMP_NUM_THREADS is kept")


def test_cross_process_slots() -> None:
    d = HOME / "locks_test"
    code = (f"import sys,time; sys.path.insert(0, {str(ROOT)!r}); import loadctl\n"
            f"with loadctl.heavy_slot('x', slots=1, directory=__import__('pathlib').Path({str(d)!r})):\n"
            f"    print('held', flush=True); time.sleep(2.5)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    check(p.stdout.readline().strip() == "held", "another process holds the only slot")
    msgs = []

    class H(logging.Handler):
        def emit(self, r):
            msgs.append(r.getMessage())

    lg = logging.getLogger("test_loadctl")
    lg.addHandler(H())
    lg.setLevel(logging.INFO)
    t0 = time.time()
    with loadctl.heavy_slot("subtitles", logger=lg, slots=1, directory=d, poll_s=0.1) as i:
        waited = time.time() - t0
    p.wait(10)
    check(i == 0 and waited >= 1.0, f"this job waited {waited:.1f}s for the slot")
    check(any("Waiting for a free slot for subtitles" in m for m in msgs), "job log says 'Waiting for a free slot'")
    t0 = time.time()
    with loadctl.heavy_slot("rendering", slots=1, directory=d):
        pass
    check(time.time() - t0 < 1.0, "a finished process leaves the slot free")
    with loadctl.heavy_slot("a", slots=2, directory=d) as a, loadctl.heavy_slot("b", slots=2, directory=d) as b:
        check({a, b} == {0, 1}, "two slots can be held at once")


def test_worker_priority() -> None:
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetPriorityClass.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    for m, want in (("light", 0x40), ("balanced", 0x4000)):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"],
                             creationflags=loadctl.worker_creationflags(m))
        h = k32.OpenProcess(0x1000, False, p.pid)
        got = k32.GetPriorityClass(h)
        k32.CloseHandle(h)
        p.kill()
        check(got == want, f"{m} worker really starts at priority {hex(want)} (got {hex(got)})")
    code = (f"import os,sys; os.environ['FLICKCUT_PERF_MODE']='light'; sys.path.insert(0, {str(ROOT)!r}); "
            f"import loadctl, ctypes; from ctypes import wintypes; k=ctypes.WinDLL('kernel32'); "
            f"k.GetCurrentProcess.restype=wintypes.HANDLE; k.GetPriorityClass.argtypes=(wintypes.HANDLE,); "
            f"loadctl.lower_current_process(); print(k.GetPriorityClass(k.GetCurrentProcess()))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip()
    check(out == str(0x40), "a CLI worker lowers itself to its mode's priority")


def test_settings_api() -> None:
    import app
    c = app.app.test_client()
    r = c.get("/api/settings")
    check(r.status_code == 200 and r.get_json().get("PERFORMANCE_MODE") == "balanced",
          "/api/settings shows PERFORMANCE_MODE (balanced by default)")
    r = c.post("/api/settings", json={"PERFORMANCE_MODE": "light"})
    check(r.status_code == 200 and r.get_json().get("PERFORMANCE_MODE") == "light", "Light can be saved")
    r = c.post("/api/settings", json={"PERFORMANCE_MODE": "rocket"})
    check(r.get_json().get("PERFORMANCE_MODE") == "balanced", "an unknown value is saved as balanced")
    ui = "\n".join((ROOT / "static" / p).read_text(encoding="utf-8")
                   for p in ("index.html", "app.js", "studio.js", "app.css"))
    check('id="s-PERFORMANCE_MODE"' in ui and 'value="light"' in ui, "Settings has the Performance choice")


if __name__ == "__main__":
    test_modes()
    test_cross_process_slots()
    test_worker_priority()
    test_settings_api()
    if FAILS:
        print(f"\n{len(FAILS)} FAILED")
        sys.exit(1)
    print("\nALL PASS")
