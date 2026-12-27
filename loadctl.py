"""loadctl.py - keep the user's PC usable while FlickCut clips.

Shared by app.py (which starts the clipping workers) and bot.py (the workers). One user setting drives it all:
PERFORMANCE_MODE (Settings -> Speed), passed to workers as FLICKCUT_PERF_MODE:

    mode       priority (Windows / POSIX)   heavy steps at once        threads per heavy step
    light      IDLE / nice 19               1                          1/4 of the cores (2-4)
    balanced   BELOW_NORMAL / nice 10       1 (<=8 cores) or 2         3/4 of the cores split over the slots (2-8)
    max        normal                       2 (<=8 cores) or 3         all cores split over the slots (2-16)

* Priority   - Windows gives FFmpeg / yt-dlp children the worker's priority class, so games, browsers and the
               FlickCut window stay responsive. FLICKCUT_LOW_PRIORITY=0 keeps normal priority in every mode.
* Heavy slots - a cross-process limit on the heavy steps (Whisper subtitles and the final FFmpeg render) across
               ALL clipping jobs: with 8 bots running only 1-3 crunch at once, the rest wait ("Waiting for a free
               slot ..." in the job log). Slots are OS file locks in <data>/locks, so a crashed worker can never
               hold one. FLICKCUT_HEAVY_SLOTS overrides the count.
* Threads    - Whisper cpu_threads and FFmpeg encode/filter threads. FLICKCUT_WORK_THREADS overrides.

Output quality is untouched in every mode: same models, CRF, presets and bitrates; only scheduling changes.
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("flickcut.loadctl")

MODES = ("light", "balanced", "max")
DEFAULT_MODE = "balanced"
IDLE_PRIORITY_CLASS = 0x00000040
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000          # Windows process creation flag / priority class
NORMAL_PRIORITY_CLASS = 0x00000020
_WIN_CLASS = {"light": IDLE_PRIORITY_CLASS, "balanced": BELOW_NORMAL_PRIORITY_CLASS, "max": 0}
_POSIX_NICE = {"light": 19, "balanced": 10, "max": 0}
MAX_WAIT_S = 45 * 60                                # never deadlock: after this long, run anyway (logged)


def _env_int(name: str) -> int | None:
    try:
        v = int(str(os.environ.get(name, "")).strip())
        return v if v > 0 else None
    except ValueError:
        return None


def normalize_mode(value) -> str:
    v = str(value or "").strip().lower()
    return v if v in MODES else DEFAULT_MODE


def perf_mode() -> str:
    """The active performance mode for this process (FLICKCUT_PERF_MODE, default 'balanced')."""
    return normalize_mode(os.environ.get("FLICKCUT_PERF_MODE"))


def low_priority_enabled() -> bool:
    return str(os.environ.get("FLICKCUT_LOW_PRIORITY", "")).strip().lower() not in ("0", "off", "false", "no")


def cpu_count() -> int:
    return max(1, os.cpu_count() or 4)


def heavy_slots(mode: str | None = None) -> int:
    """How many heavy steps may run at once across all clipping jobs."""
    n = _env_int("FLICKCUT_HEAVY_SLOTS")
    if n:
        return min(n, 8)
    m = normalize_mode(mode) if mode else perf_mode()
    big = cpu_count() > 8
    return {"light": 1, "balanced": 2 if big else 1, "max": 3 if big else 2}[m]


def thread_budget(mode: str | None = None) -> int:
    """Threads for one heavy step (Whisper cpu_threads, FFmpeg encode/filter threads)."""
    n = _env_int("FLICKCUT_WORK_THREADS")
    if n:
        return min(n, 64)
    m = normalize_mode(mode) if mode else perf_mode()
    c = cpu_count()
    if m == "light":
        return max(2, min(4, c // 4))
    if m == "max":
        return max(2, min(16, c // heavy_slots(m)))
    return max(2, min(8, (c * 3 // 4) // heavy_slots(m)))


def release_whisper_between_clips() -> bool:
    """Workers free their Whisper model when no clip needed it for 90 s (default on; FLICKCUT_KEEP_WHISPER=1 keeps it).

    Each worker is its own process, so 8 jobs would otherwise hold 8 copies (~1-2 GB each in RAM or GPU memory)."""
    return str(os.environ.get("FLICKCUT_KEEP_WHISPER", "")).strip().lower() not in ("1", "on", "true", "yes")


def worker_creationflags(mode: str | None = None) -> int:
    """Extra Windows creationflags (priority class) for a clipping worker process; 0 = normal."""
    if os.name != "nt" or not low_priority_enabled():
        return 0
    return _WIN_CLASS[normalize_mode(mode) if mode else perf_mode()]


def worker_env(base: dict, mode: str | None = None) -> dict:
    """Environment for a clipping worker: its performance mode, plus OpenMP/BLAS pool caps (numpy, OpenCV,
    CTranslate2) unless the user set them."""
    env = dict(base)
    m = normalize_mode(mode) if mode else normalize_mode(env.get("FLICKCUT_PERF_MODE"))
    env["FLICKCUT_PERF_MODE"] = m
    t = str(thread_budget(m))
    for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        env.setdefault(k, t)
    return env


def lower_current_process() -> bool:
    """Apply this mode's priority to the running worker (CLI runs and app-started workers alike).
    True when the process now runs below normal priority."""
    m = perf_mode()
    if not low_priority_enabled() or m == "max":
        return False
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.SetPriorityClass.restype = wintypes.BOOL
            k32.GetPriorityClass.argtypes = (wintypes.HANDLE,)
            k32.GetPriorityClass.restype = wintypes.DWORD
            me = k32.GetCurrentProcess()
            want = _WIN_CLASS[m]
            if k32.GetPriorityClass(me) == want:
                return True
            return bool(k32.SetPriorityClass(me, want))
        target = _POSIX_NICE[m]
        cur = os.nice(0)
        if cur < target:
            os.nice(target - cur)
        return True
    except Exception as e:                      # never fail a job over scheduling
        log.debug("could not lower priority: %s", e)
        return False


def limit_library_threads() -> None:
    """Cap OpenCV's own thread pool in this process (it ignores OMP_NUM_THREADS on Windows)."""
    try:
        import cv2  # type: ignore
        cv2.setNumThreads(thread_budget())
    except Exception:
        pass


def lock_dir() -> Path:
    import paths
    return paths.DATA_DIR / "locks"


def _try_lock(path: Path):
    """Open + non-blocking exclusive lock on byte 0. Returns the open handle, or None when someone else has it."""
    fh = open(path, "a+b")
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _unlock(fh) -> None:
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


@contextlib.contextmanager
def heavy_slot(what: str, *, logger: logging.Logger | None = None, slots: int | None = None,
               directory: Path | None = None, poll_s: float = 0.5, max_wait_s: float = MAX_WAIT_S):
    """Hold one of the shared heavy-work slots while the `with` body runs (waits, logging, when all are busy).

    Yields the slot number, or -1 when it gave up waiting after `max_wait_s` (the work then runs anyway).
    """
    lg = logger or log
    n = max(1, slots or heavy_slots())
    d = Path(directory) if directory else lock_dir()
    held = None
    idx = -1
    t0 = time.time()
    next_note = 0.0
    try:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            lg.warning("Load limit off (cannot create %s: %s)", d, e)
            yield -1
            return
        while True:
            for i in range(n):
                held = _try_lock(d / f"heavy_{i}.lock")
                if held is not None:
                    idx = i
                    break
            if held is not None:
                break
            now = time.time()
            if now - t0 >= max_wait_s:
                lg.warning("Waited %.0f min for a free slot for %s; running anyway", (now - t0) / 60, what)
                break
            if now >= next_note:
                if next_note == 0.0:
                    lg.info("Waiting for a free slot for %s (other clipping jobs are using all %d)...", what, n)
                else:
                    lg.info("Still waiting for a free slot for %s (%.0fs so far)...", what, now - t0)
                next_note = now + 60.0
            time.sleep(poll_s)
        if next_note != 0.0 and held is not None:
            lg.info("Got a free slot for %s after %.0fs", what, time.time() - t0)
        yield idx
    finally:
        if held is not None:
            _unlock(held)
