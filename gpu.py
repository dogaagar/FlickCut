"""
gpu.py - optional "faster subtitles" on NVIDIA graphics cards (Windows and Linux).

Subtitles (faster-whisper / CTranslate2) run on the CPU unless NVIDIA's cuBLAS 12 and cuDNN 9 libraries are present.
They are ~1.2 GB, too big to ship to everyone, so this downloads them on request from PyPI (NVIDIA's official
`nvidia-cublas-cu12` / `nvidia-cudnn-cu12` wheels), verifies SHA-256, keeps only the shared libraries in
DATA_DIR/gpu/lib, then proves - in a separate process - that a Whisper model really transcribes on the GPU before
switching it on (DATA_DIR/gpu/ready.json). captions.py adds that folder to the library search path.

Stdlib only (plus paths); the check runs `launcher.py --check-gpu`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import paths

log = logging.getLogger("flickcut.gpu")

GPU_DIR = paths.DATA_DIR / "gpu"
LIB_DIR = GPU_DIR / "lib"
READY_FILE = GPU_DIR / "ready.json"
PYPI = os.environ.get("FLICKCUT_PYPI", "https://pypi.org/pypi").rstrip("/")
# CTranslate2 4.x (faster-whisper) is built for CUDA 12 + cuDNN 9
PACKAGES = [("nvidia-cublas-cu12", "12."), ("nvidia-cudnn-cu12", "9.")]
UA = {"User-Agent": "Flickcut (+gpu)"}

_lock = threading.Lock()
_st: dict = {"running": False, "error": None, "have_bytes": 0, "total_bytes": 0, "step": ""}
_gpu_name: str | None = None


def platform_supported() -> bool:
    return sys.platform.startswith(("win", "linux"))


def gpu_name() -> str | None:
    """Name of the NVIDIA card (from the driver's nvidia-smi), or None when there isn't one."""
    global _gpu_name
    if _gpu_name is None:
        _gpu_name = ""
        exe = shutil.which("nvidia-smi")
        if exe:
            try:
                r = subprocess.run([exe, "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                                   text=True, timeout=10, creationflags=0x08000000 if os.name == "nt" else 0)
                _gpu_name = (r.stdout or "").strip().splitlines()[0].strip() if r.returncode == 0 and r.stdout.strip() else ""
            except Exception:
                _gpu_name = ""
    return _gpu_name or None


def ready() -> bool:
    try:
        return bool(json.loads(READY_FILE.read_text(encoding="utf-8")).get("ok"))
    except Exception:
        return False


def lib_dir_if_ready() -> Path | None:
    return LIB_DIR if ready() and LIB_DIR.is_dir() else None


def status() -> dict:
    with _lock:
        st = dict(_st)
    name = gpu_name() if platform_supported() else None
    info = {}
    try:
        info = json.loads(READY_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {**st, "supported": bool(name), "gpu": name, "installed": bool(info.get("ok")),
            "speedup": info.get("speedup"), "size_hint_mb": 1200}


def _set(**kw) -> None:
    with _lock:
        _st.update(kw)


# ---- download ----------------------------------------------------------------------------------------------------

def _plat_tag() -> str:
    return "win_amd64" if os.name == "nt" else "manylinux"


def _pick_wheel(pkg: str, major: str) -> tuple[str, str, str, int]:
    """Newest release of `pkg` in the given major series that has a wheel for this OS -> (version, url, sha, size)."""
    with urllib.request.urlopen(urllib.request.Request(f"{PYPI}/{pkg}/json", headers=UA), timeout=30) as r:
        d = json.loads(r.read().decode("utf-8"))

    def vkey(v: str):
        return [int(x) for x in re.findall(r"\d+", v)]

    for ver in sorted(d.get("releases", {}), key=vkey, reverse=True):
        if not ver.startswith(major) or re.search(r"[a-zA-Z]", ver):
            continue
        for f in d["releases"][ver]:
            fn = f.get("filename", "")
            if f.get("packagetype") == "bdist_wheel" and _plat_tag() in fn and ("x86_64" in fn or "amd64" in fn):
                return ver, f["url"], f["digests"]["sha256"], int(f.get("size") or 0)
    raise RuntimeError(f"No {pkg} {major}x download for this computer")


def _download(url: str, dest: Path, sha256: str, size: int, done_before: int) -> None:
    """Resumable download with progress; verifies SHA-256."""
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(20):
        try:
            have = part.stat().st_size if part.exists() else 0
            if size and have >= size:
                break
            req = urllib.request.Request(url, headers={**UA, **({"Range": f"bytes={have}-"} if have else {})})
            with urllib.request.urlopen(req, timeout=60) as r:
                if have and r.status != 206:           # server ignored the range: start over
                    have = 0
                with open(part, "ab" if have else "wb") as fh:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                        have += len(chunk)
                        _set(have_bytes=done_before + have)
            if not size or have >= size:
                break
        except Exception as e:
            _set(step=f"Connection dropped, retrying ({attempt + 1})")
            log.warning("gpu download: %s", e)
            time.sleep(min(30, 2 + 2 * attempt))
    else:
        raise RuntimeError("The download kept failing. Check the internet connection and try again.")
    h = hashlib.sha256()
    with open(part, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest().lower() != sha256.lower():
        part.unlink(missing_ok=True)
        raise RuntimeError("The download was damaged. Please try again.")
    part.replace(dest)


def _extract_libs(wheel: Path) -> int:
    """Copy only the shared libraries (nvidia/<pkg>/bin/*.dll or lib/*.so*) out of a wheel."""
    n = 0
    with zipfile.ZipFile(wheel) as z:
        for info in z.infolist():
            name = info.filename
            base = name.rsplit("/", 1)[-1]
            if not name.startswith("nvidia/") or info.is_dir() or ".." in name.split("/"):
                continue
            if (os.name == "nt" and base.lower().endswith(".dll")) or (os.name != "nt" and ".so" in base):
                with z.open(info) as src, open(LIB_DIR / base, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                n += 1
    return n


def _check_cmd() -> list[str]:
    if paths.FROZEN:
        return [sys.executable, "--check-gpu"]
    return [sys.executable, str(paths.SOURCE_DIR / "launcher.py"), "--check-gpu"]


def _install() -> None:
    try:
        LIB_DIR.mkdir(parents=True, exist_ok=True)
        dl = GPU_DIR / "_downloads"
        dl.mkdir(parents=True, exist_ok=True)
        _set(step="Looking up NVIDIA libraries")
        wheels = [(pkg, *_pick_wheel(pkg, major)) for pkg, major in PACKAGES]
        total = sum(w[4] for w in wheels)
        _set(total_bytes=total, have_bytes=0)
        done = 0
        versions = {}
        for pkg, ver, url, sha, size in wheels:
            _set(step=f"Downloading {pkg.split('-')[1]} {ver}")
            dest = dl / url.rsplit("/", 1)[-1]
            _download(url, dest, sha, size, done)
            _set(step="Unpacking")
            if _extract_libs(dest) == 0:
                raise RuntimeError(f"{pkg} contained no libraries for this computer.")
            dest.unlink(missing_ok=True)
            done += size
            versions[pkg] = ver
            _set(have_bytes=done)
        shutil.rmtree(dl, ignore_errors=True)
        _set(step="Testing your graphics card")
        env = paths.tool_env()
        env["FLICKCUT_GPU_TRY"] = "1"
        r = subprocess.run(_check_cmd(), capture_output=True, text=True, timeout=600, env=env,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        out = (r.stdout or "").strip().splitlines()
        res = {}
        for line in reversed(out):
            if line.startswith("{"):
                try:
                    res = json.loads(line)
                except ValueError:
                    pass
                break
        if r.returncode != 0 or not res.get("ok"):
            paths.write_json(READY_FILE, {"ok": False, "versions": versions, "error": res.get("error") or
                                          (r.stderr or "")[-300:]}, indent=None)
            raise RuntimeError("Your graphics card couldn't run the subtitle model, so Flickcut keeps using the "
                               f"processor ({(res.get('error') or 'check failed')[:120]})")
        paths.write_json(READY_FILE, {"ok": True, "versions": versions, "installed_at": time.time(),
                                      "speedup": res.get("speedup")}, indent=None)
        _reset_captions_cache()
        log.info("GPU subtitles enabled (%s, %sx faster)", gpu_name(), res.get("speedup"))
        _set(step="", error=None)
    except Exception as e:
        log.warning("GPU set-up failed: %s", e)
        _set(error=str(e)[:300], step="")
    finally:
        _set(running=False)


def _reset_captions_cache() -> None:
    cap = sys.modules.get("captions")
    if cap is not None:
        try:
            cap._DEVICE_CACHE = None
            cap._GPU_LIBS_ADDED = False
        except Exception:
            pass


def start() -> dict:
    with _lock:
        if _st["running"]:
            return dict(_st)
        if not platform_supported() or not gpu_name():
            raise RuntimeError("No NVIDIA graphics card found")
        _st.update(running=True, error=None, have_bytes=0, total_bytes=0, step="Starting")
    threading.Thread(target=_install, name="gpu-setup", daemon=True).start()
    return status()


def remove() -> dict:
    with _lock:
        if _st["running"]:
            raise RuntimeError("Still downloading")
        shutil.rmtree(GPU_DIR, ignore_errors=True)
    _reset_captions_cache()
    return status()


# ---- check (runs in its own process: `Flickcut --check-gpu`) -----------------------------------------------------

def check() -> dict:
    """Load the small Whisper model on the GPU and transcribe a few seconds; compare with the CPU."""
    import numpy as np

    import captions

    dev, ctype = captions.detect_whisper_device()
    if dev != "cuda":
        return {"ok": False, "error": "graphics card libraries didn't load"}
    from faster_whisper import WhisperModel

    rng = np.random.default_rng(0)
    audio = (0.05 * rng.standard_normal(16000 * 8)).astype(np.float32)   # 8 s of noise: exercises the encoder

    def run(device: str, compute: str) -> float:
        m = WhisperModel("small", device=device, compute_type=compute, download_root=str(captions.MODELS_DIR),
                         local_files_only=True)
        t0 = time.time()
        segs, _ = m.transcribe(audio, language="en", beam_size=1, vad_filter=False)
        list(segs)
        return time.time() - t0

    try:
        run("cuda", ctype)                          # warm-up (kernel loading)
        t_gpu = run("cuda", ctype)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        t_cpu = run("cpu", "int8")
        speed = round(max(1.0, t_cpu / max(t_gpu, 1e-3)), 1)
    except Exception:
        speed = None
    return {"ok": True, "device": dev, "compute": ctype, "speedup": speed}
