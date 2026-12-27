"""
updater.py - keeps an installed Flickcut working and current.

1. yt-dlp self-update (silent, daily). Changes on video sites break yt-dlp now and then, and an installed app can't
   `pip install -U`. So: ask PyPI for the newest yt-dlp + the yt-dlp-ejs version it pins, download both wheels,
   verify their SHA-256 against PyPI, unpack into DATA_DIR/updates/ytdlp-<version>/, prove the copy imports in a
   separate process, then point updates/ytdlp_active.json at it. paths.py puts it ahead of the bundled copy at the
   start of every process, so the next clipping job already uses it. Two versions are kept (fallback).

2. App updates. Read the latest GitHub release of UPDATE_REPO, compare with this build's version, pick the asset
   for this OS/CPU. Windows: download the setup.exe and run it silently (it closes and replaces this app).
   macOS/Linux: hand the download link to the UI. Microsoft Store build: never; the Store updates the app.

Endpoints in app.py: GET /api/updates, POST /api/updates/check, POST /api/updates/install.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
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

log = logging.getLogger("flickcut.updater")

try:
    from _version import VERSION as APP_VERSION          # written by packaging/build.py
except Exception:
    APP_VERSION = "0.0.0-dev"

# GitHub repo ("owner/name") to install app updates from. Empty: the app never looks for new versions.
UPDATE_REPO = os.environ.get("FLICKCUT_UPDATE_REPO", "").strip()
GITHUB_API = os.environ.get("FLICKCUT_UPDATE_API", "https://api.github.com").rstrip("/")
PYPI = os.environ.get("FLICKCUT_PYPI", "https://pypi.org/pypi").rstrip("/")
UA = {"User-Agent": f"Flickcut/{APP_VERSION} (+updater)", "Accept": "application/json"}
CHECK_EVERY_S = 12 * 3600

_lock = threading.Lock()
_state: dict = {"ytdlp": {"checked": None, "error": None, "busy": False},
                "app": {"checked": None, "error": None, "busy": False, "installing": False, "latest": None}}


# ---- helpers ----------------------------------------------------------------------------------------------------

def _get_json(url: str, timeout: int = 20) -> dict:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _download(url: str, dest: Path, sha256: str | None = None, attempts: int = 5) -> Path:
    last = None
    for attempt in range(attempts):
        try:
            tmp = dest.with_suffix(dest.suffix + ".part")
            req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
            h = hashlib.sha256() if sha256 else None
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as fh:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
                    if h is not None:
                        h.update(chunk)
            if h is not None:
                got = h.hexdigest()
                if got.lower() != sha256.lower():
                    tmp.unlink(missing_ok=True)
                    raise ValueError("download checksum mismatch")
            tmp.replace(dest)
            return dest
        except ValueError:
            raise
        except Exception as e:
            last = e
            if attempt + 1 < attempts:
                time.sleep(min(20, 2 + 3 * attempt))
    raise RuntimeError(f"download failed: {last}")


def _vtuple(v: str) -> tuple:
    """'2026.10.26' / 'v0.1.2' / '0.1.0-dev' -> comparable tuple (dev/pre versions sort before releases)."""
    v = str(v or "").strip().lstrip("vV")
    core, _, pre = v.partition("-")
    nums = tuple(int(x) for x in re.findall(r"\d+", core)[:4])
    if not nums:
        return ((0, 0, 0, 0), -1, "")
    return (nums + (0,) * (4 - len(nums)), 0 if pre else 1, pre)


def is_newer(candidate: str, current: str) -> bool:
    return _vtuple(candidate) > _vtuple(current)


# ---- 1. yt-dlp ---------------------------------------------------------------------------------------------------

def bundled_ytdlp_version() -> str:
    """Version of the yt-dlp currently imported in this process (override or bundled)."""
    try:
        import yt_dlp

        return yt_dlp.version.__version__
    except Exception:
        return "unknown"


def active_ytdlp() -> dict:
    try:
        info = json.loads((paths.UPDATES_DIR / "ytdlp_active.json").read_text(encoding="utf-8"))
        raw = str(info.get("path") or "")
        p = Path(raw) if raw else None
        if not p or not (p / "yt_dlp" / "__init__.py").is_file():
            rel = str(info.get("dir") or (p.name if p else "")).strip()
            p = (paths.UPDATES_DIR / rel) if rel else None
        if p and (p / "yt_dlp" / "__init__.py").is_file():
            info["path"] = str(p)
            return info
        return {}
    except Exception:
        return {}


def _wheel(pkg: str, version: str | None = None) -> tuple[str, str, str]:
    """(version, wheel_url, sha256) for a pure-Python wheel on PyPI."""
    d = _get_json(f"{PYPI}/{pkg}/{version}/json" if version else f"{PYPI}/{pkg}/json")
    ver = d["info"]["version"]
    for f in d.get("urls") or []:
        if f.get("packagetype") == "bdist_wheel" and f["filename"].endswith("py3-none-any.whl"):
            return ver, f["url"], f["digests"]["sha256"]
    raise RuntimeError(f"no universal wheel for {pkg} {ver}")


def _ejs_pin(ytdlp_version: str) -> str | None:
    d = _get_json(f"{PYPI}/yt-dlp/{ytdlp_version}/json")
    for req in d["info"].get("requires_dist") or []:
        m = re.match(r"yt-dlp-ejs\s*==\s*([\w.]+)", req)
        if m:
            return m.group(1)
    return None


def _check_cmd(target: Path) -> list[str]:
    if paths.FROZEN:
        return [sys.executable, "--check-ytdlp", str(target)]
    return [sys.executable, str(paths.SOURCE_DIR / "launcher.py"), "--check-ytdlp", str(target)]


def update_ytdlp(force: bool = False) -> dict:
    """Fetch + verify + activate a newer yt-dlp. Returns {"updated": bool, "version": str, ...}."""
    if not (paths.YTDLP_UPDATES_ENABLED or force):
        return {"updated": False, "reason": "disabled when running from source"}
    with _lock:
        if _state["ytdlp"]["busy"]:
            return {"updated": False, "reason": "busy"}
        _state["ytdlp"]["busy"] = True
    try:
        current = active_ytdlp().get("version") or bundled_ytdlp_version()
        latest, url, sha = _wheel("yt-dlp")
        if not force and not is_newer(latest, current):
            _set("ytdlp", checked=time.time(), error=None)
            return {"updated": False, "version": current}
        target = paths.UPDATES_DIR / f"ytdlp-{latest}"
        stage = paths.UPDATES_DIR / f"_stage-{latest}"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        wheels = [(url, sha, stage / f"yt_dlp-{latest}.whl")]
        pin = _ejs_pin(latest)
        if pin:
            _, eurl, esha = _wheel("yt-dlp-ejs", pin)
            wheels.append((eurl, esha, stage / f"yt_dlp_ejs-{pin}.whl"))
        for u, h, dest in wheels:
            _download(u, dest, h)
            with zipfile.ZipFile(dest) as z:
                for name in z.namelist():                      # wheels are zips; refuse path tricks
                    if name.startswith(("/", "\\")) or ".." in Path(name).parts:
                        raise RuntimeError("unsafe path in wheel")
                z.extractall(stage)
            dest.unlink(missing_ok=True)
        env = dict(os.environ, FLICKCUT_NO_YTDLP_UPDATE="1", PYTHONIOENCODING="utf-8")
        r = subprocess.run(_check_cmd(stage), capture_output=True, text=True, timeout=120, env=env,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        got = (r.stdout or "").strip().splitlines()[-1:] or [""]
        if r.returncode != 0 or _vtuple(got[0]) != _vtuple(latest):
            raise RuntimeError(f"downloaded yt-dlp failed its self-test: {(r.stderr or r.stdout)[-300:]}")
        shutil.rmtree(target, ignore_errors=True)
        stage.rename(target)
        prev = active_ytdlp()
        tmp = paths.UPDATES_DIR / "ytdlp_active.json.tmp"
        tmp.write_text(json.dumps({"version": latest, "dir": target.name, "path": str(target),
                                   "previous": prev.get("path"), "installed_at": time.time()}), encoding="utf-8")
        os.replace(tmp, paths.UPDATES_DIR / "ytdlp_active.json")
        _prune_ytdlp(keep={str(target), str(prev.get("path") or "")})
        log.info("yt-dlp updated %s -> %s", current, latest)
        _set("ytdlp", checked=time.time(), error=None)
        return {"updated": True, "version": latest, "previous": current}
    except Exception as e:
        log.warning("yt-dlp update failed: %s", e)
        _set("ytdlp", checked=time.time(), error=str(e)[:200])
        return {"updated": False, "error": str(e)[:200]}
    finally:
        _set("ytdlp", busy=False)


def _prune_ytdlp(keep: set[str]) -> None:
    for d in paths.UPDATES_DIR.glob("ytdlp-*"):
        if str(d) not in keep:
            shutil.rmtree(d, ignore_errors=True)
    for d in paths.UPDATES_DIR.glob("_stage-*"):
        shutil.rmtree(d, ignore_errors=True)


# ---- 2. app updates ----------------------------------------------------------------------------------------------

def platform_key() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "macos-x64"
    return "linux"


def pick_asset(assets: list[dict], key: str | None = None) -> dict | None:
    key = key or platform_key()
    want = {"windows": r"windows-x64-setup\.exe$", "macos-arm64": r"macos-arm64\.dmg$",
            "macos-x64": r"macos-x64\.dmg$", "linux": r"linux-x86_64\.AppImage$"}[key]
    return next((a for a in assets if re.search(want, a.get("name", ""))), None)


def check_app_update() -> dict:
    if paths.STORE_FAMILY or not UPDATE_REPO:
        return {"available": False}
    with _lock:
        if _state["app"]["busy"]:
            return dict(_state["app"])
        _state["app"]["busy"] = True
    try:
        rel = _get_json(f"{GITHUB_API}/repos/{UPDATE_REPO}/releases/latest")
        tag = rel.get("tag_name") or ""
        asset = pick_asset(rel.get("assets") or [])
        digest = str(asset.get("digest") or "") if asset else ""
        asset_sha = digest.split(":", 1)[1].strip() if digest.lower().startswith("sha256:") else None
        latest = {"version": tag.lstrip("vV"), "notes": (rel.get("body") or "")[:2000],
                  "page": rel.get("html_url"), "available": bool(asset) and is_newer(tag, APP_VERSION),
                  "asset_url": asset.get("browser_download_url") if asset else None,
                  "asset_name": Path(asset["name"]).name if (asset and asset.get("name")) else None,
                  "asset_sha256": asset_sha,
                  "size": asset.get("size") if asset else None}
        _set("app", checked=time.time(), error=None, latest=latest)
        return latest
    except Exception as e:
        msg = str(e)
        if "404" in msg:
            msg = "No published releases found"
        _set("app", checked=time.time(), error=msg[:200])
        return {"available": False, "error": msg[:200]}
    finally:
        _set("app", busy=False)


def install_app_update(on_quit=None) -> dict:
    """Windows: download the installer and run it silently (it replaces this app, then we quit). Else: link."""
    if paths.STORE_FAMILY:
        return {"ok": False, "error": "The Microsoft Store updates Flickcut"}
    with _lock:
        if _state["app"].get("installing"):
            return {"ok": False, "error": "Update is already downloading"}
        latest = dict(_state["app"].get("latest") or {})
        if not latest.get("available"):
            return {"ok": False, "error": "No update available"}
        if platform_key() != "windows":
            return {"ok": True, "action": "open", "url": latest.get("asset_url") or latest.get("page")}
        _state["app"]["installing"] = True
    try:
        asset_name = Path(str(latest.get("asset_name") or "Flickcut-setup.exe")).name
        dest = paths.UPDATES_DIR / asset_name
        paths.UPDATES_DIR.mkdir(parents=True, exist_ok=True)
        _download(latest["asset_url"], dest, sha256=latest.get("asset_sha256"))
        subprocess.Popen([str(dest), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/RELAUNCH"],
                         close_fds=True, creationflags=0x00000008 | 0x00000200)   # DETACHED_PROCESS | NEW_PROCESS_GROUP
        if on_quit:
            threading.Timer(1.5, on_quit).start()
        return {"ok": True, "action": "installing"}
    finally:
        _set("app", installing=False)


# ---- status + background loop ------------------------------------------------------------------------------------

def _set(kind: str, **kw) -> None:
    with _lock:
        _state[kind].update(kw)


def status() -> dict:
    with _lock:
        app_st = dict(_state["app"])
        yt = dict(_state["ytdlp"])
    act = active_ytdlp()
    return {"app_version": APP_VERSION, "repo": UPDATE_REPO, "platform": platform_key(),
            "store": bool(paths.STORE_FAMILY),
            "ytdlp": {"version": bundled_ytdlp_version(), "updated_to": act.get("version"),
                      "auto": paths.YTDLP_UPDATES_ENABLED, "checked": yt["checked"], "error": yt["error"]},
            "app": {"checked": app_st["checked"], "error": app_st["error"], **(app_st.get("latest") or {})}}


def start_background(notify=None) -> None:
    """Check now and then every 12 h: silent yt-dlp update; notify once per new app version."""
    def loop():
        told = None
        time.sleep(20)                                   # let the app finish starting first
        while True:
            try:
                r = update_ytdlp()
                if r.get("updated"):
                    log.info("Video downloader updated to %s", r["version"])
                rel = check_app_update()
                if rel.get("available") and rel.get("version") != told and notify:
                    told = rel["version"]
                    notify("Flickcut update available", f"Version {told} is ready to install in Settings.")
            except Exception as e:
                log.warning("update loop: %s", e)
            time.sleep(CHECK_EVERY_S)

    threading.Thread(target=loop, name="updater", daemon=True).start()
