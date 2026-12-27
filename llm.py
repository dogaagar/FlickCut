"""Small local language model (the engine behind clipcopy.py: what a clip is about, so titles fit the content).

Runs fully offline: llama.cpp's `llama-server` (MIT, Vulkan build: NVIDIA / AMD / Intel GPUs, CPU fallback) with a
small model from `paths.MODELS_DIR / "llm"`: Qwen3.5-2B (Apache-2.0, Q4_K_M GGUF, 1.3 GB, + 0.7 GB vision part that
lets it look at frames) by default. The server is started on
first use on 127.0.0.1 with a random key and stopped again after a few idle minutes, so it does not hold GPU memory
while clips render. Everything here fails soft: no model, no server or a bad answer -> None, and callers keep their
old (template) titles.

    FLICKCUT_LLM=0            turn it off
    FLICKCUT_LLM_GPU=0        CPU only
    FLICKCUT_LLM_MODEL=<name> pick a model from MODELS below (tests / comparisons)
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import paths

log = logging.getLogger("flickcut.llm")

LLM_DIR = paths.MODELS_DIR / "llm"
# name -> (model file, vision part or None, needs "thinking" switched off), relative to LLM_DIR; first found wins
MODELS = {
    "qwen3.5-2b": ("qwen35-2b/Qwen3.5-2B-Q4_K_M.gguf", "qwen35-2b/mmproj-F16.gguf", True),
}
SERVER_DIR = LLM_DIR / "llama-vulkan"
IDLE_STOP_S = 180.0
CTX = 4096

_lock = threading.RLock()
_proc: subprocess.Popen | None = None
_port = 0
_key = ""
_owned = False
_last_use = 0.0
_watch: threading.Thread | None = None
_broken_until = 0.0                     # after a failed start, don't retry on every clip


def _model() -> tuple[Path, Path | None, bool]:
    want = os.environ.get("FLICKCUT_LLM_MODEL", "").strip().lower()
    for name, (f, mm, think) in MODELS.items():
        if (not want or want == name) and (LLM_DIR / f).is_file():
            mmp = LLM_DIR / mm if mm and (LLM_DIR / mm).is_file() else None
            return LLM_DIR / f, mmp, think
    first = next(iter(MODELS.values()))
    return LLM_DIR / first[0], None, first[2]


def model_path() -> Path:
    return _model()[0]


def lora_path() -> Path | None:
    """FlickCut's small fine-tune: clip-lora.gguf next to the model (a newer one) or shipped with the app
    (assets/llm/). FLICKCUT_LLM_LORA=0 leaves it out, FLICKCUT_LLM_LORA=<path> picks another file."""
    want = os.environ.get("FLICKCUT_LLM_LORA", "1").strip()
    if want in ("0", "false", "off"):
        return None
    if want not in ("1", "true", "on"):
        p = Path(want).resolve()                    # the server runs in SERVER_DIR: relative paths would break
        return p if p.is_file() else None
    for p in (model_path().parent / "clip-lora.gguf", BUNDLED_LORA):
        if p.is_file():
            return p
    return None


# ---- first-run download (firstrun.py) ----------------------------------------------------------------------------
MODEL_REPO = "unsloth/Qwen3.5-2B-GGUF"                 # Apache-2.0 GGUF conversion of Qwen/Qwen3.5-2B
ENGINE_URL = ("https://github.com/ggml-org/llama.cpp/releases/download/b12957/"
              "llama-b12957-bin-win-vulkan-x64.zip")    # the build the app is tested with
ENGINE_SIZE = 38250568
ENGINE_SHA256 = "40ab77c71e1e4cbe17d4ee3b307b3e6853121aa8de560d448dff7bd5162ab00d"
# only what llama-server needs: the release zip also has ~20 other tools (benchmarks, CLIs, TTS) we never run
ENGINE_KEEP = re.compile(r"^(llama-server\.exe|llama-server-impl\.dll|llama-common\.dll|llama\.dll|mtmd\.dll|"
                         r"ggml(-base|-vulkan|-cpu-[\w]+)?\.dll|libomp\.dll|LICENSE[\w.-]*)$", re.I)
BUNDLED_LORA = paths.APP_DIR / "assets" / "llm" / "clip-lora.gguf"


def engine_supported() -> bool:
    if sys.platform != "win32":
        return False
    arch = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "").lower()
    if arch:
        return arch in ("amd64", "x86_64")
    import platform
    return platform.machine().lower() in ("amd64", "x86_64")


def engine_ready() -> bool:
    return server_exe().is_file() and (SERVER_DIR / "llama-server-impl.dll").is_file()


def get_engine() -> None:
    """Download the llama.cpp release zip, verify SHA-256, and keep only llama-server and its libraries."""
    import zipfile
    import fastdl

    SERVER_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = SERVER_DIR / "_engine.zip"
    try:
        fastdl.fetch_url(ENGINE_URL, zip_path, size=ENGINE_SIZE, connections=1)
        h = hashlib.sha256()
        with open(zip_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest().lower() != ENGINE_SHA256:
            zip_path.unlink(missing_ok=True)
            raise RuntimeError("llama.cpp engine checksum mismatch")
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                name = info.filename.rsplit("/", 1)[-1]
                if name and ENGINE_KEEP.match(name):
                    tmp = SERVER_DIR / f".{name}.{os.getpid()}.tmp"
                    tmp.write_bytes(z.read(info))
                    os.replace(tmp, SERVER_DIR / name)
    finally:
        zip_path.unlink(missing_ok=True)


def model_files() -> list[str]:
    f, mm, _ = MODELS["qwen3.5-2b"]
    return [f, mm]


def model_ready() -> bool:
    return all((LLM_DIR / f).is_file() and (LLM_DIR / f).stat().st_size > 100_000_000 for f in model_files())


def get_model() -> None:
    for f in model_files():
        dest = LLM_DIR / Path(f).parent
        dest.mkdir(parents=True, exist_ok=True)
        import fastdl
        done = False
        for attempt in range(3):               # several connections at once (fastdl.py): much faster on slow routes
            try:
                fastdl.fetch_hf(MODEL_REPO, Path(f).name, dest / Path(f).name)
                done = True
                break
            except Exception as e:             # finished pieces stay, so the next round only fetches the rest
                log.warning("fast download of %s failed (%s)", Path(f).name, str(e)[:200])
                time.sleep(3)
        if done:
            continue
        from huggingface_hub import hf_hub_download
        hf_hub_download(MODEL_REPO, Path(f).name, local_dir=str(dest))


def has_vision() -> bool:
    return available() and _model()[1] is not None


def server_exe() -> Path:
    return SERVER_DIR / "llama-server.exe"


def available() -> bool:
    if os.environ.get("FLICKCUT_LLM", "1").strip() in ("0", "false", "off"):
        return False
    return model_path().is_file() and server_exe().is_file() and time.time() >= _broken_until


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _best_device() -> str | None:
    """The GPU with the most memory llama.cpp can see ("Vulkan0"), or None for CPU only."""
    if os.environ.get("FLICKCUT_LLM_GPU", "1").strip() in ("0", "false", "off"):
        return None
    try:
        out = subprocess.run([str(server_exe()), "--list-devices"], capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    # a built-in Intel chip reports borrowed system RAM as "free" and would win on memory alone: prefer a real card
    cands = []
    for m in re.finditer(r"^\s*(\w+\d+):\s*(.*?)\s*\((\d+) MiB, (\d+) MiB free\)", out, re.M):
        dev, label, free = m.group(1), m.group(2), int(m.group(4))
        integrated = bool(re.search(r"Intel|Iris|UHD|Microsoft Basic|Radeon\(TM\) Graphics|Vega \d+ Graphics", label, re.I))
        if free >= 3500:
            cands.append((not integrated, free, dev))
    return max(cands)[2] if cands else None           # the 4B model needs ~3 GB with its context


def _locks_dir() -> Path:
    d = paths.DATA_DIR / "locks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_file() -> Path:
    return _locks_dir() / "llm_server.json"


def _touch_file() -> Path:
    return _locks_dir() / "llm_server.touch"


def _touch_activity() -> None:
    try:
        _touch_file().write_text(f"{time.time():.3f}", encoding="utf-8")
    except OSError:
        pass


def _last_activity() -> float:
    try:
        return max(_last_use, _touch_file().stat().st_mtime)
    except OSError:
        return _last_use


@contextlib.contextmanager
def _shared_lock(timeout_s: float = 150.0):
    lp = _locks_dir() / "llm_server.lock"
    fh = open(lp, "a+b")
    locked = False
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield
    finally:
        if locked:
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
        try:
            fh.close()
        except OSError:
            pass


def _request(path: str, body: dict | None = None, timeout: float = 120.0, *,
             port: int | None = None, key: str | None = None) -> dict:
    p = _port if port is None else port
    k = _key if key is None else key
    req = urllib.request.Request(f"http://127.0.0.1:{p}{path}", method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {k}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _health_ok(port: int, key: str) -> bool:
    if port <= 0 or not key:
        return False
    try:
        return _request("/health", timeout=3, port=port, key=key).get("status") == "ok"
    except (OSError, ValueError, urllib.error.URLError):
        return False


def _alive() -> bool:
    if _owned and (_proc is None or _proc.poll() is not None):
        return False
    return _health_ok(_port, _key)


def _start() -> bool:
    global _proc, _port, _key, _owned, _broken_until, _watch
    if _alive():
        return True
    with _shared_lock():
        st = paths.read_json(_state_file(), {})
        if isinstance(st, dict):
            sp, sk = int(st.get("port") or 0), str(st.get("key") or "")
            if _health_ok(sp, sk):
                _port, _key, _owned = sp, sk, False
                _touch_activity()
                return True
        if _proc is not None and _proc.poll() is None:
            _kill_proc(_proc)
        _proc, _owned = None, False
        _port, _key = _free_port(), secrets.token_urlsafe(24)
        dev = _best_device()
        mpath, mmproj, think = _model()
        cmd = [str(server_exe()), "-m", str(mpath), "--host", "127.0.0.1", "--port", str(_port),
               "--api-key", _key, "-c", str(CTX), "-np", "1", "--log-disable"]
        cmd += ["--device", dev, "-ngl", "99"] if dev else ["-ngl", "0"]
        if mmproj:
            cmd += ["--mmproj", str(mmproj)] + ([] if dev else ["--no-mmproj-offload"])
        if think:
            cmd += ["--reasoning-budget", "0"]           # short answers, no hidden "thinking" first
        lora = lora_path()
        if lora:
            cmd += ["--lora", str(lora)]                 # FlickCut's own fine-tune on top of the unchanged base model
        log.info("Starting the local language model %s (%s)", mpath.name, dev or "CPU")
        t0 = time.time()
        try:
            _proc = subprocess.Popen(cmd, cwd=str(SERVER_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            log.warning("Language model did not start: %s", e)
            _port, _key = 0, ""
            _broken_until = time.time() + 600
            return False
        while time.time() - t0 < 120:
            if _proc.poll() is not None:
                break
            if _health_ok(_port, _key):
                _owned = True
                paths.write_json(_state_file(), {"pid": _proc.pid, "port": _port, "key": _key}, indent=None)
                _touch_activity()
                log.info("Language model ready in %.1f s", time.time() - t0)
                if _watch is None or not _watch.is_alive():
                    _watch = threading.Thread(target=_idle_watch, name="llm-idle", daemon=True)
                    _watch.start()
                return True
            time.sleep(0.5)
        log.warning("Language model did not become ready")
        _kill_proc(_proc)
        _proc, _port, _key, _owned = None, 0, "", False
        _broken_until = time.time() + 600
        return False


def _idle_watch() -> None:
    while True:
        time.sleep(15)
        with _lock:
            if _proc is None or not _owned:
                return
            if time.time() - _last_activity() > IDLE_STOP_S:
                stop(force=True)
                return


def _kill_proc(p: subprocess.Popen | None) -> None:
    if p is not None and p.poll() is None:
        try:
            p.terminate()
            p.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):
            try:
                p.kill()
            except OSError:
                pass


def _kill_pid(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
        else:
            import signal
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass


def stop(*, force: bool = False) -> None:
    global _proc, _port, _key, _owned
    with _lock:
        p, owned, _proc = _proc, _owned, None
        if not force and not owned:
            _port, _key = 0, ""
            return
        _port, _key, _owned = 0, "", False
    if p is not None:
        _kill_proc(p)
    if force:
        st = paths.read_json(_state_file(), {})
        if isinstance(st, dict) and st.get("pid"):
            _kill_pid(int(st["pid"]))
    if owned or force:
        try:
            _state_file().unlink(missing_ok=True)
        except OSError:
            pass


atexit.register(stop)


def chat(system: str, user: str, *, schema: dict | None = None, max_tokens: int = 300,
         temperature: float = 0.7, images: list[bytes] | None = None) -> str | None:
    """One answer from the local model, or None. With `schema` the answer is forced to that JSON shape; `images`
    (JPEG bytes, e.g. a few frames of the clip) are shown to the model when it has its vision part."""
    global _last_use, _port, _key
    if not available():
        return None
    with _lock:
        content: str | list = user
        if images and _model()[1] is not None:
            import base64
            content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,"
                                                                 + base64.b64encode(b).decode()}} for b in images[:4]]
            content.append({"type": "text", "text": user})
        body = {"messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "max_tokens": max_tokens, "temperature": temperature, "top_p": 0.9,
                "chat_template_kwargs": {"enable_thinking": False}}
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}
        for attempt in range(2):
            if not _start():
                return None
            _last_use = time.time()
            _touch_activity()
            try:
                out = _request("/v1/chat/completions", body, timeout=180)
                _last_use = time.time()
                _touch_activity()
                return str(out["choices"][0]["message"]["content"] or "").strip()
            except (OSError, urllib.error.URLError) as e:
                if attempt == 0:
                    log.info("Shared language model connection reset (%s) - reconnecting", e)
                    _port, _key = 0, ""
                    continue
                log.warning("Language model request failed: %s", e)
                return None
            except (ValueError, KeyError, IndexError) as e:
                log.warning("Language model request failed: %s", e)
                return None
    return None


def chat_json(system: str, user: str, schema: dict, *, temperature: float = 0.7, max_tokens: int = 400,
              images: list[bytes] | None = None) -> dict | None:
    out = chat(system, user, schema=schema, temperature=temperature, max_tokens=max_tokens, images=images)
    if not out:
        return None
    try:
        d = json.loads(out)
    except ValueError:
        m = re.search(r"\{.*\}", out, re.S)
        try:
            d = json.loads(m.group(0)) if m else None
        except ValueError:
            d = None
    return d if isinstance(d, dict) else None
