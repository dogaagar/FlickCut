"""
paths.py - where Flickcut's files live, on Windows, macOS and Linux.

Two roots:
  APP_DIR   read-only program files (static/ UI, icons). In an installed build this is the bundle folder.
  DATA_DIR  everything Flickcut writes: clips, state, settings, logs, database, downloaded models and fonts.

DATA_DIR is chosen in this order:
  1. FLICKCUT_HOME environment variable (tests, portable installs, power users)
  2. running from source (a git checkout) -> the project folder itself, so existing data keeps working
  3. installed app -> the operating system's per-user data folder:
       Windows  %LOCALAPPDATA%\\Flickcut
       macOS    ~/Library/Application Support/Flickcut
       Linux    $XDG_DATA_HOME/Flickcut  (default ~/.local/share/Flickcut)
       Microsoft Store build: %LOCALAPPDATA%\\Packages\\<family>\\LocalCache\\Local\\Flickcut

Stdlib only - every module imports this first.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

APP_NAME = "Flickcut"

# Hugging Face model downloads: use the classic resumable HTTP path, not the "Xet" storage service. Xet assembles
# files in a hidden cache (no visible progress) and its servers are blocked/reset on some networks; the classic path
# keeps partial files so a dropped connection resumes. Must be set before huggingface_hub is imported.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")

FROZEN = bool(getattr(sys, "frozen", False))           # PyInstaller / packaged build
SOURCE_DIR = Path(__file__).resolve().parent            # where the .py files are (a temp dir when frozen)
APP_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_DIR)).resolve()


def _store_family() -> str:
    """Package family name when running as a Microsoft Store (MSIX) package, else ""."""
    if not FROZEN or not sys.platform.startswith("win"):
        return ""
    try:
        import ctypes

        n = ctypes.c_uint32(0)
        get = ctypes.windll.kernel32.GetCurrentPackageFamilyName
        if get(ctypes.byref(n), None) != 122:             # ERROR_INSUFFICIENT_BUFFER = there is a package
            return ""
        buf = ctypes.create_unicode_buffer(n.value)
        return buf.value if get(ctypes.byref(n), buf) == 0 else ""
    except (AttributeError, OSError):
        return ""


STORE_FAMILY = _store_family()
STORE_APP_ID = f"{STORE_FAMILY}!Flickcut" if STORE_FAMILY else ""     # "Flickcut" = Application Id in AppxManifest.xml


def store_data_dir(family: str, env: dict | None = None) -> Path:
    """Windows silently redirects a Store app's %LOCALAPPDATA% writes to this folder. Using its real path keeps
    "Show in folder" and other programs working: they don't see the redirected one."""
    env = os.environ if env is None else env
    base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Packages" / family / "LocalCache" / "Local" / APP_NAME


def user_data_dir(system: str | None = None, env: dict | None = None, home: Path | None = None) -> Path:
    """The OS-conventional per-user data folder for Flickcut (pure function; testable for any OS)."""
    system = system or sys.platform
    env = os.environ if env is None else env
    home = home or Path.home()
    if system.startswith("win"):
        base = env.get("LOCALAPPDATA") or env.get("APPDATA") or str(home / "AppData" / "Local")
        return Path(base) / APP_NAME
    if system == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    base = env.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(base) / APP_NAME


def _resolve_data_dir() -> Path:
    override = os.environ.get("FLICKCUT_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if not FROZEN and os.access(SOURCE_DIR, os.W_OK):
        return SOURCE_DIR                      # running from a source checkout: keep data next to the code
    return store_data_dir(STORE_FAMILY) if STORE_FAMILY else user_data_dir()


DATA_DIR = _resolve_data_dir()
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

STATIC_DIR = APP_DIR / "static"
MODELS_DIR = DATA_DIR / "models"
FONTS_DIR = DATA_DIR / "fonts"
ASSETS_DIR = DATA_DIR / "assets"
LOGS_DIR = DATA_DIR / "logs"
BIN_DIR = APP_DIR / "bin"          # bundled ffmpeg / ffprobe / deno in installed builds


UPDATES_DIR = DATA_DIR / "updates"
# yt-dlp breaks when a video site changes; installed builds fetch newer yt-dlp versions themselves (updater.py).
# A verified newer copy lives in DATA_DIR/updates/ytdlp-<version>/ and is put ahead of the bundled one here, before
# anything imports yt_dlp. From source the venv's pip-managed yt-dlp is used unless FLICKCUT_YTDLP_UPDATE=1.
YTDLP_UPDATES_ENABLED = FROZEN or os.environ.get("FLICKCUT_YTDLP_UPDATE", "").strip() == "1"


def _activate_ytdlp_update() -> dict | None:
    if not YTDLP_UPDATES_ENABLED or os.environ.get("FLICKCUT_NO_YTDLP_UPDATE", "").strip() == "1":
        return None
    try:
        import json

        info = json.loads((UPDATES_DIR / "ytdlp_active.json").read_text(encoding="utf-8"))
        raw = str(info.get("path") or "")
        p = Path(raw) if raw else None
        if not p or not (p / "yt_dlp" / "__init__.py").is_file():
            rel = str(info.get("dir") or (p.name if p else "")).strip()
            p = (UPDATES_DIR / rel) if rel else None
        if p and (p / "yt_dlp" / "__init__.py").is_file():
            info["path"] = str(p)
            sys.path.insert(0, str(p))
            return info
    except Exception:
        pass
    return None


YTDLP_UPDATE = _activate_ytdlp_update()


def bot_command(args: list[str]) -> list[str]:
    """Command line that runs the clipping bot as its own process.

    From source: <python> bot.py <args>.  Installed build: <Flickcut executable> --run-bot <args>
    (the packaged app has no separate Python interpreter)."""
    if FROZEN:
        return [sys.executable, "--run-bot", *args]
    venv_py = (SOURCE_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    py = venv_py if venv_py.exists() else Path(sys.executable)
    return [str(py), str(SOURCE_DIR / "bot.py"), *args]


def tool_env(base: dict | None = None) -> dict:
    """Environment for child processes: bundled tools (ffmpeg, deno) first on PATH, UTF-8 output."""
    env = dict(os.environ if base is None else base)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env["FLICKCUT_HOME"] = str(DATA_DIR)           # children use exactly the same data folder
    if BIN_DIR.is_dir():
        env["PATH"] = os.pathsep.join([str(BIN_DIR), env.get("PATH", "")])
    return env


@dataclasses.dataclass(frozen=True)
class LocalPaths:
    """Workspace directories for the desktop user's clips, state, assets, config and logs."""
    review_dir: Path
    state_dir: Path
    uploads_dir: Path
    backgrounds_dir: Path
    sfx_custom_dir: Path
    config_file: Path
    logs_dir: Path

    def ensure_dirs(self) -> "LocalPaths":
        for d in (
            self.review_dir,
            self.state_dir,
            self.uploads_dir,
            self.backgrounds_dir,
            self.sfx_custom_dir,
            self.logs_dir,
            self.config_file.parent,
        ):
            d.mkdir(parents=True, exist_ok=True)
        return self


def local_paths(base_dir: Path | None = None) -> LocalPaths:
    """Return the local workspace directories under `base_dir` (default DATA_DIR)."""
    root = Path(base_dir).resolve() if base_dir else DATA_DIR
    return LocalPaths(
        review_dir=root / "output" / "review",
        state_dir=root / "state",
        uploads_dir=root / "work" / "uploads",
        backgrounds_dir=root / "assets" / "backgrounds",
        sfx_custom_dir=root / "assets" / "sfx" / "custom",
        config_file=root / "config.json",
        logs_dir=root / "logs",
    )


def read_json(path: Path, default):
    """Read JSON from `path`, retrying briefly on Windows file-swap locks; returns `default` if missing/corrupt."""
    p = Path(path)
    for attempt in range(5):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError:
            if attempt == 4:
                return default
            time.sleep(0.03 * (attempt + 1))
        except Exception:
            return default
    return default


def write_json(path: Path, data, *, indent: int | None = 2) -> None:
    """Atomically write JSON to `path` via a unique temp file and Windows PermissionError retries."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(data, indent=indent, ensure_ascii=False)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp, p)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


_TOOL_CACHE: dict[str, str] = {}
_TOOL_LOCK = threading.Lock()


def find_tool(name: str, *, required: bool = False) -> str | None:
    """Locate bundled or installed CLI tool (`ffmpeg`, `ffprobe`, `deno`)."""
    with _TOOL_LOCK:
        cached = _TOOL_CACHE.get(name)
        if cached:
            return cached
    exe_name = f"{name}.exe" if os.name == "nt" and not name.endswith(".exe") else name
    cands: list[Path] = []
    if BIN_DIR.is_dir():
        cands.append(BIN_DIR / exe_name)
    exe = next((str(c) for c in cands if c.is_file()), None) or shutil.which(name)
    if not exe and os.name == "nt":
        winget_cands: list[Path] = []
        pk = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if pk.exists():
            if name in ("ffmpeg", "ffprobe"):
                winget_cands += sorted(pk.glob(f"Gyan.FFmpeg*/*/bin/{exe_name}"), reverse=True)
            winget_cands += sorted(pk.rglob(exe_name), reverse=True)
        if name in ("ffmpeg", "ffprobe"):
            winget_cands += [Path(r"C:\ffmpeg\bin") / exe_name, Path(r"C:\Program Files\ffmpeg\bin") / exe_name]
        exe = next((str(c) for c in winget_cands if c.is_file()), None)
    if not exe and name == "ffprobe":
        ff = find_tool("ffmpeg", required=False)
        if ff:
            sib = Path(ff).with_name(exe_name)
            if sib.is_file():
                exe = str(sib)
    if not exe and name == "ffmpeg":
        try:
            import imageio_ffmpeg  # type: ignore

            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    if exe:
        with _TOOL_LOCK:
            _TOOL_CACHE[name] = exe
        return exe
    if required:
        raise RuntimeError(f"{name} not found on PATH - install it (winget install Gyan.FFmpeg) and restart")
    return None
