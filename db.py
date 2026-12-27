"""
db.py - SQLite data layer for Flickcut.

Uses Python's built-in sqlite3 in WAL mode (zero cost, zero external server).

Tables:
  users      single local desktop owner row (kept for foreign-key compatibility with existing DBs)
  channels   followed channels (migrated automatically from data/channels.json)
  jobs       clipping job history + source metadata
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import paths  # noqa: E402

BASE_DIR = paths.DATA_DIR
DEFAULT_DB = BASE_DIR / "data" / "flickcut.db"
DEFAULT_USER_ID = "local"

_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT 'Local User',
    plan TEXT NOT NULL DEFAULT 'personal',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    user_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    handle TEXT DEFAULT '',
    avatar TEXT DEFAULT '',
    followers INTEGER DEFAULT 0,
    notify INTEGER NOT NULL DEFAULT 1,
    auto_clip INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (user_id, channel_id),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'youtube',
    source_ref TEXT NOT NULL DEFAULT '',
    video_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    auto_started INTEGER NOT NULL DEFAULT 0,
    credits_reserved INTEGER NOT NULL DEFAULT 0,
    credits_settled INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, created_at DESC);
"""


def db_path() -> Path:
    env = os.environ.get("FLICKCUT_DB_PATH", "").strip()
    return Path(env) if env else DEFAULT_DB


def _raw_connect(path: Path, *, set_wal: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    if set_wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db(path: Path | None = None) -> Path:
    p = Path(path) if path else db_path()
    key = str(p.resolve())
    if key in _INITIALIZED_PATHS and p.exists():
        return p
    with _INIT_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = _raw_connect(p, set_wal=True)
        try:
            con.executescript(_SCHEMA)
            now = time.time()
            row = con.execute("SELECT id FROM users WHERE id = ?", (DEFAULT_USER_ID,)).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO users (id, email, name, plan, created_at) VALUES (?, '', 'Local User', 'personal', ?)",
                    (DEFAULT_USER_ID, now),
                )
            _migrate_legacy_json(con, p)
        finally:
            con.close()
        _INITIALIZED_PATHS.add(key)
    return p


def _migrate_legacy_json(con: sqlite3.Connection, db_file: Path) -> None:
    """One-time migration from legacy data/channels.json when the channels table is empty."""
    data_dir = db_file.parent
    try:
        ch_file = data_dir / "channels.json"
        if ch_file.exists():
            cnt = con.execute("SELECT COUNT(*) FROM channels WHERE user_id = ?", (DEFAULT_USER_ID,)).fetchone()[0]
            if cnt == 0:
                chs = json.loads(ch_file.read_text(encoding="utf-8"))
                if isinstance(chs, list):
                    now = time.time()
                    for c in chs:
                        if not isinstance(c, dict) or not c.get("id"):
                            continue
                        con.execute(
                            "INSERT OR IGNORE INTO channels "
                            "(user_id, channel_id, name, url, handle, avatar, followers, notify, auto_clip, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                DEFAULT_USER_ID, str(c["id"]), str(c.get("name") or c["id"]),
                                str(c.get("url") or ""), str(c.get("handle") or ""),
                                str(c.get("avatar") or ""), int(c.get("followers") or 0),
                                1 if c.get("notify", True) else 0, 1 if c.get("auto_clip", False) else 0, now,
                            ),
                        )
                    ch_file.rename(ch_file.with_suffix(".json.migrated"))
    except Exception:
        pass


@contextmanager
def connect(path: Path | None = None):
    p = init_db(path)
    con = _raw_connect(p)
    try:
        yield con
    finally:
        con.close()


@contextmanager
def transaction(path: Path | None = None):
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise


# =====================================================================================
# Channels
# =====================================================================================

def list_channels(user_id: str = DEFAULT_USER_ID, path: Path | None = None) -> list[dict]:
    with connect(path) as con:
        rows = con.execute(
            "SELECT channel_id, name, url, handle, avatar, followers, notify, auto_clip "
            "FROM channels WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
    return [
        {
            "id": r["channel_id"], "name": r["name"], "url": r["url"], "handle": r["handle"],
            "avatar": r["avatar"], "followers": r["followers"] or None,
            "notify": bool(r["notify"]), "auto_clip": bool(r["auto_clip"]),
        }
        for r in rows
    ]


def upsert_channel(ch: dict, user_id: str = DEFAULT_USER_ID, path: Path | None = None) -> dict:
    with transaction(path) as con:
        con.execute(
            "INSERT INTO channels (user_id, channel_id, name, url, handle, avatar, followers, notify, auto_clip, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, channel_id) DO UPDATE SET "
            "name=excluded.name, url=excluded.url, handle=excluded.handle, avatar=excluded.avatar, "
            "followers=excluded.followers, notify=excluded.notify, auto_clip=excluded.auto_clip",
            (
                user_id, str(ch["id"]), str(ch.get("name") or ch["id"]), str(ch.get("url") or ""),
                str(ch.get("handle") or ""), str(ch.get("avatar") or ""), int(ch.get("followers") or 0),
                1 if ch.get("notify", True) else 0, 1 if ch.get("auto_clip", False) else 0, time.time(),
            ),
        )
    return ch


def update_channel(channel_id: str, *, notify: bool | None = None, auto_clip: bool | None = None,
                   user_id: str = DEFAULT_USER_ID, path: Path | None = None) -> None:
    sets, vals = [], []
    if notify is not None:
        sets.append("notify = ?")
        vals.append(1 if notify else 0)
    if auto_clip is not None:
        sets.append("auto_clip = ?")
        vals.append(1 if auto_clip else 0)
    if not sets:
        return
    vals += [user_id, channel_id]
    with transaction(path) as con:
        con.execute(f"UPDATE channels SET {', '.join(sets)} WHERE user_id = ? AND channel_id = ?", vals)


def delete_channel(channel_id: str, user_id: str = DEFAULT_USER_ID, path: Path | None = None) -> None:
    with transaction(path) as con:
        con.execute("DELETE FROM channels WHERE user_id = ? AND channel_id = ?", (user_id, channel_id))


# =====================================================================================
# Jobs
# =====================================================================================

def record_job(job_id: str, *, video_id: str, source_type: str = "youtube", source_ref: str = "",
               title: str = "", channel: str = "", status: str = "running", auto_started: bool = False,
               config: dict | None = None, user_id: str = DEFAULT_USER_ID, path: Path | None = None) -> None:
    now = time.time()
    cfg_json = json.dumps(config or {}, ensure_ascii=False)
    with transaction(path) as con:
        con.execute(
            "INSERT INTO jobs (id, user_id, source_type, source_ref, video_id, title, channel, status, "
            "auto_started, credits_reserved, credits_settled, config_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status=excluded.status, title=excluded.title, "
            "channel=excluded.channel, updated_at=excluded.updated_at",
            (job_id, user_id, source_type, source_ref, video_id, title, channel, status,
             1 if auto_started else 0, cfg_json, now, now),
        )


def recent_jobs(*, since: float, limit: int = 30, path: Path | None = None) -> list:
    """Jobs started after `since` that are no longer running, newest first (Jobs page after a restart)."""
    with connect(path) as con:
        return con.execute(
            "SELECT * FROM jobs WHERE created_at >= ? AND status NOT IN ('running', 'removed') "
            "ORDER BY created_at DESC LIMIT ?",
            (since, int(limit)),
        ).fetchall()


def update_job_status(job_id: str, status: str, path: Path | None = None) -> None:
    if not job_id:
        return
    with transaction(path) as con:
        con.execute("UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?", (status, time.time(), job_id))


def reconcile_orphaned_jobs(path: Path | None = None) -> int:
    """On server startup, mark stale 'running' DB jobs as 'interrupted'."""
    with transaction(path) as con:
        cur = con.execute(
            "UPDATE jobs SET status = 'interrupted', updated_at = ? WHERE status = 'running'",
            (time.time(),),
        )
        return int(cur.rowcount or 0)
