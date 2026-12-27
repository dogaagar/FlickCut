"""
firstrun.py - the one-time "Getting ready" download of Flickcut's models (about 2.1 GB, then about 2 GB of optional
extras that download last without holding up the app: the small clip-understanding model and its engine).

The app shows a Getting ready screen until everything here is present. Each item is downloaded by the same code
the pipeline would use on first use (so the files land exactly where it looks for them); progress is measured
from the bytes arriving on disk, which works for every download method (Hugging Face, plain HTTP).

    status()  -> {"ready", "running", "error", "items": [...], "total_bytes", "have_bytes"}
    start()   -> begins downloading whatever is missing in a background thread (no-op if already running)
"""

from __future__ import annotations

import errno
import logging
import shutil
import threading
import time
from pathlib import Path

import paths

log = logging.getLogger("flickcut.firstrun")

GB = 1024 ** 3
_lock = threading.Lock()
_state: dict = {"running": False, "error": None, "current": None, "started": None, "finished": None, "note": ""}
ATTEMPTS = 20               # unstable connections drop model downloads often; partial files resume, so keep going
_ready_cache: dict[str, bool] = {}


def _dir_bytes(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    if not p.exists():
        return 0
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


# ---- the items ------------------------------------------------------------------------------------------------

import sys

_WHISPER_REPOS = {
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "small": "Systran/faster-whisper-small",
}
_FACE_SPECS: dict[str, tuple[str, int]] = {
    "yunet": ("face_detection_yunet_2023mar.onnx", 100_000),
    "anime": ("lbpcascade_animeface.xml", 100_000),
    "ferplus": ("emotion-ferplus-8.onnx", 30_000_000),
    "textdet": ("text_detection_en_ppocrv3_2023may.onnx", 2_000_000),
    "textrec": ("text_recognition_CRNN_EN_2021sep.onnx", 30_000_000),
}


def _whisper_models_dir() -> Path:
    mod = sys.modules.get("captions")
    return mod.MODELS_DIR if mod is not None else (paths.MODELS_DIR / "whisper")


def _face_models_dir() -> Path:
    mod = sys.modules.get("facecam")
    return mod.MODELS_DIR if mod is not None else paths.MODELS_DIR


def _face_spec(name: str) -> tuple[str, int]:
    mod = sys.modules.get("facecam")
    if mod is not None and name in getattr(mod, "_MODEL_SPECS", {}):
        fname, _, min_sz = mod._MODEL_SPECS[name]
        return fname, min_sz
    return _FACE_SPECS[name]


def _yamnet_path() -> Path:
    mod = sys.modules.get("hype")
    return mod.YAMNET_FILE if mod is not None else (paths.MODELS_DIR / "yamnet" / "yamnet.onnx")


def _font_dir_and_file() -> tuple[Path, str]:
    mod = sys.modules.get("captions")
    if mod is not None:
        return mod.FONTS_DIR, mod.CAPTION_FONT_FILE
    return paths.FONTS_DIR, "NotoSansCJKtc-Black.otf"


def _whisper_repo_dir(name: str) -> Path:
    repo = _WHISPER_REPOS[name]
    return _whisper_models_dir() / ("models--" + repo.replace("/", "--"))


def _whisper_ready(name: str) -> bool:
    snaps = _whisper_repo_dir(name) / "snapshots"
    if not snaps.is_dir():
        return False
    try:
        for snap in snaps.iterdir():
            if (
                snap.is_dir()
                and (snap / "model.bin").is_file()
                and (snap / "config.json").is_file()
                and (snap / "tokenizer.json").is_file()
                and ((snap / "vocabulary.json").is_file() or (snap / "vocabulary.txt").is_file())
            ):
                return True
    except OSError:
        pass
    from faster_whisper.utils import download_model

    try:
        d = Path(download_model(name, local_files_only=True, cache_dir=str(_whisper_models_dir())))
        return (d / "model.bin").exists()
    except Exception:
        return False


WHISPER_FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]  # = faster_whisper
# the exact model versions the app is tested with (no listing request needed; huggingface.co's API is often cut off)
WHISPER_PINNED = {
    "mobiuslabsgmbh/faster-whisper-large-v3-turbo": {
        "sha": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        "files": {"config.json": 2263, "model.bin": 1617884929, "preprocessor_config.json": 340,
                  "tokenizer.json": 2710337, "vocabulary.json": 1068114}},
    "Systran/faster-whisper-small": {
        "sha": "536b0662742c02347bc0e980a01041f333bce120",
        "files": {"config.json": 2370, "model.bin": 483546902, "tokenizer.json": 2203239, "vocabulary.txt": 459861}},
}


def _whisper_get(name: str) -> None:
    import captions
    from faster_whisper.utils import download_model

    captions.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    import fastdl
    from faster_whisper.utils import _MODELS
    repo = _MODELS.get(name, name)
    for attempt in range(3):               # 32 connections at once: one gets ~2 MB/s from the US CDN on some lines
        try:
            fastdl.fetch_hf_snapshot(repo, WHISPER_FILES, captions.MODELS_DIR, info=WHISPER_PINNED.get(repo),
                                     bundled=paths.APP_DIR / "assets" / "whisper" / ("models--" + repo.replace("/", "--")))
            if _whisper_ready(name):
                return
            log.warning("fast download of %s finished but the model isn't found", name)
            break
        except Exception as e:             # finished pieces stay on disk, so another round only fetches the rest
            log.warning("fast download of %s failed (%s)", name, str(e)[:200])
            time.sleep(3)
    log.warning("using the normal (single connection) download for %s", name)
    download_model(name, cache_dir=str(captions.MODELS_DIR))


def _yamnet_ready() -> bool:
    p = _yamnet_path()
    return p.exists() and p.stat().st_size > 1_000_000


def _yamnet_get() -> None:
    import hype

    hype._download_yamnet()


def _faces_ready() -> bool:
    mdir = _face_models_dir()
    return all((mdir / _face_spec(n)[0]).exists() for n in ("yunet", "anime"))


def _faces_get() -> None:
    import facecam

    got = facecam.ensure_models()
    if not all(got.values()):
        raise RuntimeError("face detection models could not be downloaded")


_VISION_MODELS = ("ferplus", "textdet", "textrec")


def _vision_ready() -> bool:
    mdir = _face_models_dir()
    for n in _VISION_MODELS:
        fname, min_size = _face_spec(n)
        p = mdir / fname
        if not p.is_file() or p.stat().st_size < min_size:
            return False
    return True


def _vision_get() -> None:
    import facecam

    got = facecam.ensure_models(_VISION_MODELS)
    if not all(got.values()):
        raise RuntimeError("emotion and screen-text models could not be downloaded")


def _vision_bytes() -> int:
    mdir = _face_models_dir()
    total = 0
    for n in _VISION_MODELS:
        fname, _ = _face_spec(n)
        p = mdir / fname
        if p.is_file():
            total += p.stat().st_size
    if mdir.is_dir():
        for part in mdir.glob(".*.part"):
            if any(part.name.startswith(f".{n}.") for n in _VISION_MODELS):
                try:
                    total += part.stat().st_size
                except OSError:
                    pass
    return total


def _font_ready() -> bool:
    fdir, ffile = _font_dir_and_file()
    p = fdir / ffile
    return p.exists() and p.stat().st_size > 1_000_000


def _font_get() -> None:
    import captions

    captions.ensure_font()


def _items() -> list[dict]:
    return [
        {"id": "speech", "label": "Speech recognition", "size": int(1.62e9),
         "ready": lambda: _whisper_ready("large-v3-turbo"), "get": lambda: _whisper_get("large-v3-turbo"),
         "where": lambda: _whisper_repo_dir("large-v3-turbo")},
        {"id": "speech_fast", "label": "Language detection", "size": int(4.86e8),
         "ready": lambda: _whisper_ready("small"), "get": lambda: _whisper_get("small"),
         "where": lambda: _whisper_repo_dir("small")},
        {"id": "reactions", "label": "Reaction detection", "size": int(1.6e7),
         "ready": _yamnet_ready, "get": _yamnet_get, "where": lambda: _yamnet_path().parent},
        {"id": "font", "label": "Caption font", "size": int(1.75e7),
         "ready": _font_ready, "get": _font_get, "where": lambda: _font_dir_and_file()[0]},
        {"id": "faces", "label": "Face detection", "size": int(4.8e5),
         "ready": _faces_ready, "get": _faces_get, "where": lambda: _face_models_dir() / _face_spec("yunet")[0]},
        {"id": "vision", "label": "Expression & screen text", "size": int(7.13e7),
         "ready": _vision_ready, "get": _vision_get, "where": _face_models_dir, "bytes": _vision_bytes},
    ] + _llm_items()


def _llm_supported() -> bool:
    if sys.platform != "win32":
        return False
    import os
    arch = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "").lower()
    if arch:
        return arch in ("amd64", "x86_64")
    import platform
    return platform.machine().lower() in ("amd64", "x86_64")


def _llm_dir() -> Path:
    mod = sys.modules.get("llm")
    return mod.LLM_DIR if mod is not None else (paths.MODELS_DIR / "llm")


def _llm_engine_ready() -> bool:
    sdir = _llm_dir() / "llama-vulkan"
    return (sdir / "llama-server.exe").is_file() and (sdir / "llama-server-impl.dll").is_file()


def _llm_model_ready() -> bool:
    ldir = _llm_dir()
    return all(
        (ldir / rel).is_file() and (ldir / rel).stat().st_size > 100_000_000
        for rel in ("qwen35-2b/Qwen3.5-2B-Q4_K_M.gguf", "qwen35-2b/mmproj-F16.gguf")
    )


def _llm_items() -> list[dict]:
    """The small clip-understanding model and its engine (titles that fit the clip). Optional: the app works
    without them (template titles), so they download last and never hold up the Getting ready screen."""
    if not _llm_supported():
        return []
    return [
        {"id": "llm_engine", "label": "Clip understanding engine", "size": int(8.5e7), "optional": True,
         "ready": _llm_engine_ready, "get": lambda: __import__("llm").get_engine(),
         "where": lambda: _llm_dir() / "llama-vulkan"},
        {"id": "llm_model", "label": "Clip understanding model", "size": int(1.95e9), "optional": True,
         "ready": _llm_model_ready, "get": lambda: __import__("llm").get_model(),
         "where": lambda: _llm_dir() / "qwen35-2b"},
    ]


def _is_ready(item: dict) -> bool:
    if _ready_cache.get(item["id"]):
        return True
    ok = bool(item["ready"]())
    if ok:
        _ready_cache[item["id"]] = True
    return ok


# ---- public ---------------------------------------------------------------------------------------------------

def _have_bytes(it: dict) -> int:
    return it["bytes"]() if "bytes" in it else _dir_bytes(it["where"]())


def status() -> dict:
    out, total, have = [], 0, 0
    for it in _items():
        ready = _is_ready(it)
        got = it["size"] if ready else min(it["size"], _have_bytes(it))
        out.append({"id": it["id"], "label": it["label"], "size": it["size"], "have": got, "ready": ready,
                    "optional": bool(it.get("optional")),
                    "active": _state["current"] == it["id"]})
        total += it["size"]
        have += got
    with _lock:
        st = dict(_state)
    return {"ready": all(i["ready"] for i in out if not i["optional"]), "running": st["running"], "error": st["error"],
            "note": st["note"] if st["running"] else "",
            "items": out, "total_bytes": total, "have_bytes": have}


def _free_bytes() -> int:
    try:
        return shutil.disk_usage(paths.DATA_DIR).free
    except OSError:
        return 1 << 62


def start() -> dict:
    with _lock:
        if _state["running"]:
            return {"started": False}
        _state.update(running=True, error=None, current=None, started=time.time(), finished=None)
    threading.Thread(target=_run, name="firstrun", daemon=True).start()
    return {"started": True}


def _with_retries(it: dict) -> None:
    last = None
    for attempt in range(ATTEMPTS):
        try:
            it["get"]()
            if it["ready"]():
                with _lock:
                    _state["note"] = ""
                return
            raise RuntimeError(f"{it['label']} did not finish downloading")
        except PermissionError:
            raise
        except OSError as e:
            if getattr(e, "errno", None) == errno.ENOSPC:
                raise
            last = e
            log.warning("%s download attempt %d failed: %s", it["label"], attempt + 1, str(e)[:200])
            with _lock:
                _state["note"] = f"Connection dropped, retrying ({attempt + 1})…"
            if attempt + 1 < ATTEMPTS:
                time.sleep(min(30, 2 + 2 * attempt))
        except Exception as e:
            last = e
            log.warning("%s download attempt %d failed: %s", it["label"], attempt + 1, str(e)[:200])
            with _lock:
                _state["note"] = f"Connection dropped, retrying ({attempt + 1})…"
            if attempt + 1 < ATTEMPTS:
                time.sleep(min(30, 2 + 2 * attempt))
    raise RuntimeError(f"{it['label']} download failed: {last}")


def _run() -> None:
    try:
        missing = [it for it in _items() if not _is_ready(it)]
        left = lambda its: sum(max(0, it["size"] - _have_bytes(it)) for it in its)  # noqa: E731
        need = left([it for it in missing if not it.get("optional")])
        if need and _free_bytes() < need + int(0.5 * GB):
            raise RuntimeError(f"Not enough free disk space: Flickcut needs about {need / GB:.1f} GB more "
                               f"(free: {_free_bytes() / GB:.1f} GB).")
        if _free_bytes() < left(missing) + int(2 * GB):                # optional extras only with room to spare
            missing = [it for it in missing if not it.get("optional")]
        for it in missing:
            with _lock:
                _state["current"] = it["id"]
            log.info("first run: downloading %s", it["label"])
            _with_retries(it)
            _ready_cache[it["id"]] = True
    except Exception as e:
        msg = str(e)
        low = msg.lower()
        if any(k in low for k in ("getaddrinfo", "connection", "timed out", "network", "resolve", "ssl")):
            msg = "Couldn't connect to the internet. Check your connection and try again."
        log.error("first run download failed: %s", e)
        with _lock:
            _state["error"] = msg[:300]
    finally:
        with _lock:
            _state.update(running=False, current=None, finished=time.time(), note="")
