"""
fastdl.py - download big model files over several connections at once.

Hugging Face serves our models from a US CDN. From some networks one connection gets ~2 MB/s however fast the line is,
while 32 connections together fill the line (1.6 GB in ~70 s instead of 10+ min). A connection that gets stuck at a trickle is dropped and the piece is
fetched again. So a file is fetched in 8 MB pieces by CONNECTIONS threads, each piece
saved as its own `.part-NNNNN` file next to the target (the Getting ready screen measures progress by the bytes on
disk), then the pieces are joined. Finished pieces survive a dropped connection or an app restart, so a retry only
fetches what is missing. Signed CDN links expire, so a refused piece asks Hugging Face for a fresh link.

    fetch_hf(repo, filename, dest_path)                         # one file of a Hugging Face model repo
    fetch_hf_snapshot(repo, patterns, cache_dir)                 # a whole model, laid out like huggingface_hub's cache
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("flickcut.fastdl")

HF = "https://huggingface.co"
CONNECTIONS = max(1, min(32, int(os.environ.get("FLICKCUT_DL_CONNECTIONS", "32") or 32)))
PIECE = 8 * 1024 * 1024
STALL_AFTER_S = 6.0                    # a piece slower than STALL_BPS after this long is started again
STALL_BPS = 400 * 1024
SMALL = 32 * 1024 * 1024               # smaller files: one plain request
UA = {"User-Agent": "Flickcut"}
PIECE_TRIES = 8
RESOLVE_TRIES = 12                     # huggingface.co itself resets many connections on some networks


def _open(url: str, *, rng: tuple[int, int] | None = None, timeout: float = 60):
    h = dict(UA)
    if rng:
        h["Range"] = f"bytes={rng[0]}-{rng[1]}"
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def _resolve(url: str) -> tuple[str, int]:
    """Follow the redirects once: (final CDN link, file size)."""
    last = None
    for attempt in range(RESOLVE_TRIES):
        try:
            with _open(url, rng=(0, 0), timeout=30) as r:
                total = r.headers.get("Content-Range", "").rsplit("/", 1)[-1]
                size = int(total) if total.isdigit() else int(r.headers.get("Content-Length") or 0)
                return r.geturl(), size
        except Exception as e:                      # huggingface.co drops some requests on some networks
            last = e
            time.sleep(min(5, 0.5 + attempt))
    raise ConnectionError(f"Couldn't reach the download server ({last})")


def fetch_url(url: str, dest: Path, *, size: int | None = None, connections: int = CONNECTIONS) -> Path:
    """Download `url` to `dest` (pieces in parallel when it is big). Raises on failure; finished pieces stay."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if size and dest.is_file() and dest.stat().st_size == size:
        return dest
    if size and size <= SMALL:
        final_url = url                    # known small file: one plain request (redirects followed), no lookup
    else:
        final_url, real = _resolve(url)
        size = real or size or 0
        if dest.is_file() and size and dest.stat().st_size == size:
            return dest
    if size <= SMALL or connections <= 1:
        tmp = dest.with_name(dest.name + ".part")
        last = None
        for attempt in range(RESOLVE_TRIES):
            try:
                with _open(final_url, timeout=60) as r, open(tmp, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                if size and tmp.stat().st_size != size:
                    raise ConnectionError(f"got {tmp.stat().st_size} of {size} bytes")
                os.replace(tmp, dest)
                return dest
            except Exception as e:                  # dropped connection / expired link: start again from the top
                last = e
                final_url = url
                time.sleep(min(5, 0.5 + attempt))
        raise ConnectionError(f"{dest.name}: download failed ({last})")

    n = (size + PIECE - 1) // PIECE
    parts = [dest.with_name(f"{dest.name}.part-{i:05d}") for i in range(n)]
    link = {"url": final_url}
    lock = threading.Lock()

    def want(i: int) -> int:
        return min(PIECE, size - i * PIECE)

    def piece(i: int) -> None:
        p = parts[i]
        if p.is_file() and p.stat().st_size == want(i):
            return
        a = i * PIECE
        b = a + want(i) - 1
        last = None
        for attempt in range(PIECE_TRIES):
            tmp = p.with_name(p.name + ".tmp")
            try:
                with _open(link["url"], rng=(a, b), timeout=20) as r:
                    if r.status != 206:
                        raise ConnectionError(f"server ignored the range (HTTP {r.status})")
                    t0 = time.monotonic()
                    got = 0
                    with open(tmp, "wb") as f:
                        while chunk := r.read(256 * 1024):
                            f.write(chunk)
                            got += len(chunk)
                            took = time.monotonic() - t0
                            if took > STALL_AFTER_S and got / took < STALL_BPS:
                                # a stuck connection trickles for minutes: drop it, a new one is fast again
                                raise ConnectionError(f"slow connection ({got / took / 1e3:.0f} KB/s)")
                if tmp.stat().st_size != want(i):
                    raise ConnectionError(f"short piece ({tmp.stat().st_size} of {want(i)} bytes)")
                os.replace(tmp, p)
                return
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (400, 401, 403, 404, 410):          # signed link expired: ask for a new one
                    with lock:
                        try:
                            link["url"] = _resolve(url)[0]
                        except Exception as e2:
                            last = e2
            except Exception as e:
                last = e
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            time.sleep(min(10, 0.5 + attempt * 1.5))
        raise ConnectionError(f"{dest.name}: piece {i + 1}/{n} failed ({last})")

    with ThreadPoolExecutor(max_workers=connections, thread_name_prefix="dl") as pool:
        errors = [f.exception() for f in [pool.submit(piece, i) for i in range(n)]]
    bad = [e for e in errors if e is not None]
    if bad:
        raise bad[0]
    tmp = dest.with_name(dest.name + ".joining")
    with open(tmp, "wb") as out:
        for p in parts:
            with open(p, "rb") as f:
                while chunk := f.read(8 << 20):
                    out.write(chunk)
    if tmp.stat().st_size != size:
        tmp.unlink(missing_ok=True)
        raise ConnectionError(f"{dest.name}: joined file has the wrong size")
    os.replace(tmp, dest)
    for p in parts:
        p.unlink(missing_ok=True)
    return dest


def repo_info(repo: str) -> dict:
    """{"sha", "files": {name: size}} of a public model repo (follows renamed repos)."""
    last = None
    for attempt in range(RESOLVE_TRIES):
        try:
            with _open(f"{HF}/api/models/{repo}/tree/main?recursive=true", timeout=30) as r:
                tree = json.loads(r.read().decode("utf-8"))
            with _open(f"{HF}/api/models/{repo}/revision/main", timeout=30) as r:
                sha = json.loads(r.read().decode("utf-8"))["sha"]
            files = {t["path"]: int(t.get("size") or 0) for t in tree if t.get("type") == "file"}
            return {"sha": sha, "files": files}
        except Exception as e:
            last = e
            time.sleep(min(5, 0.5 + attempt))
    raise ConnectionError(f"Couldn't reach Hugging Face ({last})")


def fetch_hf(repo: str, filename: str, dest: Path, *, revision: str = "main", size: int | None = None) -> Path:
    return fetch_url(f"{HF}/{repo}/resolve/{revision}/{filename}", dest, size=size)


def fetch_hf_snapshot(repo: str, patterns: list[str], cache_dir: Path, *, info: dict | None = None,
                      bundled: Path | None = None) -> Path:
    """Download the files of `repo` that match `patterns` into huggingface_hub's cache layout
    (models--org--name/snapshots/<sha>/..., refs/main), so `local_files_only=True` loading finds them.
    `info` = a pinned {"sha", "files": {name: size}} (no listing request: huggingface.co's API is the part some
    networks cut off most)."""
    info = info or repo_info(repo)
    root = Path(cache_dir) / ("models--" + repo.replace("/", "--"))
    snap = root / "snapshots" / info["sha"]
    names = [f for f in info["files"] if any(fnmatch.fnmatch(f, p) for p in patterns)]
    if not names:
        raise RuntimeError(f"{repo}: no files to download")
    for f in list(names):                  # files shipped with the app (same size) need no download at all
        src = Path(bundled) / f if bundled else None
        if src is not None and src.is_file() and src.stat().st_size == info["files"][f]:
            (snap / f).parent.mkdir(parents=True, exist_ok=True)
            if not ((snap / f).is_file() and (snap / f).stat().st_size == info["files"][f]):
                shutil.copyfile(src, snap / f)
            names.remove(f)
    with ThreadPoolExecutor(max_workers=max(1, len(names)), thread_name_prefix="dlf") as pool:    # all files at once
        errors = [f.exception() for f in [pool.submit(fetch_hf, repo, f, snap / f, revision=info["sha"],
                                                      size=info["files"][f]) for f in names]]
    bad = [e for e in errors if e is not None]
    if bad:
        raise bad[0]
    (root / "refs").mkdir(parents=True, exist_ok=True)
    (root / "refs" / "main").write_text(info["sha"], encoding="utf-8")
    return snap
