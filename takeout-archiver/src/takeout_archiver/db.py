"""処理状態とハッシュ索引を保持する SQLite（HDD 上に置く）。"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    msg_id       TEXT PRIMARY KEY,       -- Gmail メッセージID
    received_at  REAL NOT NULL,          -- 受信時刻 (epoch)
    expires_at   REAL NOT NULL,          -- リンク期限
    subject      TEXT,
    job_id       TEXT,                   -- Takeout の j= パラメータ
    mode         TEXT NOT NULL,          -- direct / constructed / probe / manual
    manage_url   TEXT,
    archive_ts   TEXT,                   -- takeout-<ts>-NNN.zip の <ts>
    status       TEXT NOT NULL,          -- pending / done / partial / expired / failed
    notes        TEXT,
    created_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS parts (
    msg_id       TEXT NOT NULL,
    part_index   INTEGER NOT NULL,       -- 0 始まり (ファイル名の番号は +1)
    url          TEXT,
    probe        INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,          -- pending / opened / ingested / failed / not_exist / expired
    attempts     INTEGER NOT NULL DEFAULT 0,
    opened_at    REAL,
    archive_path TEXT,
    error        TEXT,
    PRIMARY KEY (msg_id, part_index)
);
CREATE TABLE IF NOT EXISTS files (
    id         INTEGER PRIMARY KEY,
    sha256     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    path       TEXT NOT NULL UNIQUE,     -- 絶対パス
    mtime      REAL,
    source     TEXT NOT NULL,            -- library / existing
    added_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS files_sha ON files(sha256);
CREATE TABLE IF NOT EXISTS occurrences (   -- アーカイブ内の各メンバーとHDD上の実体の対応
    id          INTEGER PRIMARY KEY,
    msg_id      TEXT,
    archive     TEXT NOT NULL,
    member      TEXT NOT NULL,
    member_dir  TEXT NOT NULL,
    member_name TEXT NOT NULL,
    sha256      TEXT NOT NULL,
    size        INTEGER NOT NULL,
    stored_path TEXT NOT NULL,
    outcome     TEXT NOT NULL,           -- new / duplicate
    run_id      INTEGER,
    UNIQUE (archive, member)
);
CREATE TABLE IF NOT EXISTS sidecars (      -- Takeout の写真メタデータJSON
    msg_id      TEXT,
    member_dir  TEXT NOT NULL,
    title       TEXT NOT NULL,
    url         TEXT,
    taken_ts    INTEGER,
    PRIMARY KEY (member_dir, title, msg_id)
);
CREATE TABLE IF NOT EXISTS archives (      -- 処理済みzip（inboxの再処理防止）
    name        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    msg_id      TEXT,
    status      TEXT NOT NULL,           -- ingested / failed
    error       TEXT,
    processed_at REAL NOT NULL,
    PRIMARY KEY (name, size)
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    started_at  REAL NOT NULL,
    finished_at REAL,
    summary     TEXT
);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def q(self, sql: str, args=()):
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        return self.conn.execute(sql, args).fetchone()

    def x(self, sql: str, args=(), commit: bool = True):
        cur = self.conn.execute(sql, args)
        if commit:
            self.conn.commit()
        return cur

    # --- runs ---
    def start_run(self) -> int:
        return self.x("INSERT INTO runs(started_at) VALUES (?)", (time.time(),)).lastrowid

    def finish_run(self, run_id: int, summary: str) -> None:
        self.x("UPDATE runs SET finished_at=?, summary=? WHERE id=?",
               (time.time(), summary, run_id))

    # --- files (hash index) ---
    def find_by_hash(self, sha: str):
        return self.q("SELECT * FROM files WHERE sha256=?", (sha,))

    def file_by_path(self, path: Path):
        return self.one("SELECT * FROM files WHERE path=?", (str(path),))

    def add_file(self, sha: str, size: int, path: Path, mtime: float, source: str) -> None:
        self.x("INSERT OR REPLACE INTO files(sha256,size,path,mtime,source,added_at) "
               "VALUES (?,?,?,?,?,?)", (sha, size, str(path), mtime, source, time.time()))
